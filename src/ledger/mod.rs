mod admission;
mod checkout;
pub(crate) use checkout::FeedingQuote;
#[cfg(unix)]
mod cashu;
#[cfg(unix)]
#[cfg(any(test, feature = "legacy-strike-recovery"))]
pub(crate) use cashu::TreasurySettlementState;
#[cfg(unix)]
pub use cashu::{CashuImportResult, CashuSettlementStatus, FinancialPlanStatus, TreasuryPlan};
mod credit;
mod inbox;
pub use inbox::StrikeInboxWork;

use anyhow::{Context, Result, bail};
use serde_json::{Value, json};
use sqlx::{Row, SqlitePool};

use crate::domain::payment::SettledPayment;

mod contact;
pub use contact::{ContactAction, ContactDelivery};
mod core_bridge;
pub(crate) use core_bridge::export_body as inspect_core_event_body;
mod cyberherd_overlay;
mod events;
mod failed_costs;
mod feed;
mod feed_cap;
mod feed_cycles;
pub use feed_cycles::{FeedCycle, FeedGoal, FeedProgress};
mod feed_sources;
mod financial_release;
pub use feed_cap::CreditRetirementResult;
mod feeding_notices;
mod feeding_presentation;
mod operator_credit;
mod outbox;
mod publication;
pub(crate) use publication::PublicationLane;
pub use publication::{PublicationWork, RelayMetadataIntent};
mod payout_execution;
mod project_claim;
mod reward_funding;
mod reward_outcomes;
mod reward_results;
pub use operator_credit::{OperatorCreditGrant, OperatorCreditResult, OperatorCreditStatus};
pub(crate) use reward_funding::{
    confirmed_funding as inspect_confirmed_reward_funding,
    decode_reservation as inspect_reward_reservation,
};
mod overlay;
mod roster_overlay;
mod strike;
mod zap;
mod zap_presentation;
pub use events::DurableEvent;
use events::append_event_in_transaction;
pub use feed::{StoredFeedAttempt, StoredFeedAttemptStatus};
pub use outbox::OutboxEntry;
pub use strike::StoredStrikeReceiveRequest;
pub use zap::ZapReceiptJob;

static MIGRATOR: sqlx::migrate::Migrator = sqlx::migrate!("./migrations");

enum SettlementEvidence<'a> {
    Native,
    #[cfg(any(test, feature = "legacy-strike-recovery"))]
    ReconciledInvoice(uuid::Uuid),
    MintClaim {
        invoice_id: uuid::Uuid,
        digest: &'a str,
    },
}

#[derive(Debug, Clone)]
pub struct LedgerStore {
    retained_wallet_epoch: Option<uuid::Uuid>,
    pool: SqlitePool,
    publication: std::sync::Arc<tokio::sync::Mutex<publication::Progress>>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SettlementOutcome {
    ContactFeeAccepted,
    TreasurySettlementAccepted,
    Credited {
        sats: u64,
        address_user: String,
        credit_pool: String,
    },
    Duplicate,
}

impl LedgerStore {
    /// Retired wallet receipts retain physical credit. This setting grants no payout custody.
    pub fn with_retained_wallet_epoch(mut self, epoch: uuid::Uuid) -> Self {
        self.retained_wallet_epoch = Some(epoch);
        self
    }

    /// Open only an existing current ledger for paused recovery status.
    /// The pool opens every connection read-only and never runs migrations.
    pub async fn connect_recovery_read_only(database_url: &str) -> Result<Self> {
        let pool = crate::sqlite::connect_recovery_read_only(database_url).await?;
        crate::sqlite::require_current_schema(&pool, &MIGRATOR).await?;
        Ok(Self {
            pool,
            publication: Default::default(),
            retained_wallet_epoch: None,
        })
    }

    pub async fn connect(database_url: &str) -> Result<Self> {
        let pool = crate::sqlite::connect_durable(database_url, 5)
            .await
            .context("failed opening Lightning Goats SQLite database")?;

        MIGRATOR
            .run(&pool)
            .await
            .context("failed applying Lightning Goats database migrations")?;

        Ok(Self {
            pool,
            publication: Default::default(),
            retained_wallet_epoch: None,
        })
    }

    /// Record one provider-authoritative native BTC settlement exactly once.
    /// Non-BTC receipts must use their asset-specific valuation path, not fake msat.
    ///
    /// Provider delivery ordering is intentionally irrelevant. Identity is the
    /// `(source, source_id)` tuple, with `payment_hash` acting as an additional
    /// collision boundary when the provider exposes one.
    pub async fn record_payment(&self, payment: &SettledPayment) -> Result<SettlementOutcome> {
        self.record_verified_payment(payment, SettlementEvidence::Native)
            .await
    }

    /// The receive adapter matched this invoice to an authoritative settlement.
    #[cfg(any(test, feature = "legacy-strike-recovery"))]
    pub(crate) async fn record_reconciled_invoice(
        &self,
        payment: &SettledPayment,
        invoice_id: uuid::Uuid,
    ) -> Result<SettlementOutcome> {
        self.record_verified_payment(payment, SettlementEvidence::ReconciledInvoice(invoice_id))
            .await
    }

    async fn record_verified_payment(
        &self,
        payment: &SettledPayment,
        evidence: SettlementEvidence<'_>,
    ) -> Result<SettlementOutcome> {
        anyhow::ensure!(
            (payment.source == "breez") == matches!(evidence, SettlementEvidence::MintClaim { .. }),
            "Breez credit requires authenticated proof ownership"
        );
        validate_source(&payment.source)?;
        validate_external_id(&payment.source_id, "payment source_id", 256)?;
        validate_user(&payment.address_user, "address_user")?;
        validate_user(&payment.credit_pool, "credit_pool")?;
        if let Some(hash) = payment.payment_hash.as_deref() {
            validate_payment_hash(hash)?;
        }
        if payment.amount_msat == 0 {
            bail!("payment amount_msat must be greater than zero");
        }
        if payment.amount_msat % 1_000 != 0 {
            bail!(
                "payment amount_msat={} is not sat-aligned; refusing lossy feed-credit conversion",
                payment.amount_msat
            );
        }
        if payment.settled_at.is_some_and(|value| value < 0) {
            bail!("payment settled_at must not be negative");
        }
        if let Some(context_json) = payment.context_json.as_deref() {
            let value: Value = serde_json::from_str(context_json)
                .context("payment context_json is not valid JSON")?;
            if !value.is_object() {
                bail!("payment context_json must be a JSON object");
            }
        }

        let amount_msat = to_i64(payment.amount_msat, "amount_msat")?;
        let credited_sats = payment.amount_msat / 1_000;
        let credited_sats_i64 = to_i64(credited_sats, "credited_sats")?;
        let mut transaction = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        if let SettlementEvidence::MintClaim { digest, .. } = evidence {
            let terms_match: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM breez_project_invoices
                WHERE id=? AND payment_hash=? AND json_extract(intent,'$.amount_sat')=? AND json_extract(intent,'$.user')=?
                AND json_extract(intent,'$.credit_pool')=? AND json_type(intent,'$.purpose') IS NULL)")
                .bind(&payment.source_id).bind(&payment.payment_hash).bind(credited_sats_i64)
                .bind(&payment.address_user).bind(&payment.credit_pool).fetch_one(&mut *transaction).await?;
            anyhow::ensure!(
                terms_match,
                "claimed project invoice conflicts with core terms"
            );
            project_claim::retain_claim(&mut transaction, &payment.source_id, digest).await?;
        }
        let contact_collision: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM private_contact_intents i JOIN strike_receive_requests r ON r.receive_request_id=i.receive_request_id WHERE r.payment_hash=lower(?)) OR EXISTS(SELECT 1 FROM breez_project_invoices WHERE payment_hash=lower(?) AND json_extract(intent,'$.purpose')='contact_fee') OR EXISTS(SELECT 1 FROM private_contact_fees WHERE ?='strike' AND receive_id=?)",
        ).bind(payment.payment_hash.as_deref()).bind(payment.payment_hash.as_deref()).bind(&payment.source).bind(&payment.source_id).fetch_one(&mut *transaction).await?;
        if contact_collision
            || payment.address_user == "contact"
            || payment.credit_pool == "contact"
        {
            bail!("private contact fees cannot enter feed-credit settlement");
        }
        let treasury_collision:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM breez_project_invoices WHERE payment_hash=lower(?) AND json_extract(intent,'$.purpose')='treasury_conversion') OR EXISTS(SELECT 1 FROM cashu_treasury_issuances WHERE payment_hash=lower(?)) OR EXISTS(SELECT 1 FROM cashu_treasury_deposits WHERE ?='strike' AND receive_id=?)")
            .bind(payment.payment_hash.as_deref()).bind(payment.payment_hash.as_deref()).bind(&payment.source).bind(&payment.source_id).fetch_one(&mut *transaction).await?;
        if treasury_collision
            || payment.address_user == "cashu_treasury"
            || payment.credit_pool == "cashu_treasury"
        {
            bail!("internal Cashu treasury transfers cannot enter contribution accounting");
        }

        let existing = sqlx::query(
            r#"
            SELECT id, payment_hash, address_user, credit_pool, amount_msat, settled_at
            FROM settled_payments
            WHERE source = ? AND source_id = ?
            "#,
        )
        .bind(&payment.source)
        .bind(&payment.source_id)
        .fetch_optional(&mut *transaction)
        .await?;

        if let Some(row) = existing {
            let existing_hash: Option<String> = row.try_get("payment_hash")?;
            let existing_user: String = row.try_get("address_user")?;
            let existing_pool: String = row.try_get("credit_pool")?;
            let existing_amount: i64 = row.try_get("amount_msat")?;
            let existing_settled_at: Option<i64> = row.try_get("settled_at")?;

            let matches = existing_hash.as_deref() == payment.payment_hash.as_deref()
                && existing_user == payment.address_user
                && existing_pool == payment.credit_pool
                && existing_amount == amount_msat
                && existing_settled_at == payment.settled_at;

            if matches {
                credit::verify_native_btc(&mut transaction, row.try_get("id")?).await?;
                transaction.commit().await?;
                return Ok(SettlementOutcome::Duplicate);
            }

            bail!(
                "payment source identity {}:{} already exists with conflicting settlement data",
                payment.source,
                payment.source_id
            );
        }

        if let Some(hash) = payment.payment_hash.as_deref() {
            let collision = sqlx::query(
                "SELECT source, source_id FROM settled_payments WHERE payment_hash = ?",
            )
            .bind(hash)
            .fetch_optional(&mut *transaction)
            .await?;
            if let Some(row) = collision {
                let existing_source: String = row.try_get("source")?;
                let existing_source_id: String = row.try_get("source_id")?;
                bail!(
                    "payment_hash {hash} already belongs to {existing_source}:{existing_source_id}; refusing conflicting settlement {}:{}",
                    payment.source,
                    payment.source_id
                );
            }
        }

        let settlement_id = sqlx::query(
            r#"
            INSERT INTO settled_payments
                (source, source_id, payment_hash, address_user, credit_pool,
                 amount_msat, settled_at, context_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            "#,
        )
        .bind(&payment.source)
        .bind(&payment.source_id)
        .bind(payment.payment_hash.as_deref())
        .bind(&payment.address_user)
        .bind(&payment.credit_pool)
        .bind(amount_msat)
        .bind(payment.settled_at)
        .bind(payment.context_json.as_deref())
        .execute(&mut *transaction)
        .await?
        .last_insert_rowid();

        let source_key = format!("payment:{}:{}", payment.source, payment.source_id);
        let ledger_id = sqlx::query(
            r#"
            INSERT INTO ledger_entries
                (entry_type, source_key, delta_sats, payment_hash,
                 payment_source, payment_source_id, address_user, credit_pool)
            VALUES ('HERD_RECEIPT', ?, ?, ?, ?, ?, ?, ?)
            "#,
        )
        .bind(source_key)
        .bind(credited_sats_i64)
        .bind(payment.payment_hash.as_deref())
        .bind(&payment.source)
        .bind(&payment.source_id)
        .bind(&payment.address_user)
        .bind(&payment.credit_pool)
        .execute(&mut *transaction)
        .await?
        .last_insert_rowid();

        let feed_credit_sats =
            feed_cap::cap_new_credit(&mut transaction, ledger_id, credited_sats).await?;
        let mut payload = json!({
            "source": payment.source,
            "source_id": payment.source_id,
            "payment_hash": payment.payment_hash,
            "address_user": payment.address_user,
            "credit_pool": payment.credit_pool,
            "amount_sats": credited_sats,
            "feed_credit_sats": feed_credit_sats
        });
        if feed_cycles::funded_by(&mut transaction, ledger_id).await? {
            payload["funded_cycle"] = true.into();
        }
        let event_seq =
            append_event_in_transaction(&mut transaction, "payment_received", &payload).await?;

        credit::record_native_btc(&mut transaction, settlement_id, ledger_id, event_seq).await?;
        let invoice_id = match evidence {
            SettlementEvidence::MintClaim { invoice_id, .. } => Some(invoice_id),
            #[cfg(any(test, feature = "legacy-strike-recovery"))]
            SettlementEvidence::ReconciledInvoice(invoice_id) => Some(invoice_id),
            SettlementEvidence::Native => None,
        };
        if let Some(invoice_id) = invoice_id {
            zap::stage_receipt(
                &mut transaction,
                payment,
                invoice_id,
                settlement_id,
                event_seq,
            )
            .await?;
        }
        reward_funding::prepare(&mut transaction).await?;
        transaction.commit().await?;

        Ok(SettlementOutcome::Credited {
            sats: credited_sats,
            address_user: payment.address_user.clone(),
            credit_pool: payment.credit_pool.clone(),
        })
    }

    pub async fn feed_credit_sats(&self) -> Result<u64> {
        let row = sqlx::query("SELECT COALESCE(SUM(delta_sats), 0) AS credit FROM ledger_entries")
            .fetch_one(&self.pool)
            .await?;
        let credit: i64 = row.try_get("credit")?;
        if credit < 0 {
            bail!("ledger invariant violated: feed credit is negative ({credit})");
        }
        to_u64(credit, "feed credit")
    }
}

fn validate_source(source: &str) -> Result<()> {
    if source.is_empty() || source.len() > 32 {
        bail!("payment source must contain 1 to 32 characters");
    }
    if !source.bytes().all(|byte| {
        byte.is_ascii_lowercase() || byte.is_ascii_digit() || matches!(byte, b'-' | b'_')
    }) {
        bail!("payment source contains unsupported characters");
    }
    Ok(())
}

fn validate_external_id(value: &str, field: &str, max_len: usize) -> Result<()> {
    if value.is_empty() || value.len() > max_len {
        bail!("{field} must contain 1 to {max_len} characters");
    }
    if value.chars().any(char::is_control) {
        bail!("{field} must not contain control characters");
    }
    Ok(())
}

fn validate_user(value: &str, field: &str) -> Result<()> {
    crate::domain::invoice::validate_user(value).with_context(|| format!("invalid {field}"))
}

fn validate_payment_hash(value: &str) -> Result<()> {
    if value.len() != 64 || !value.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        bail!("payment_hash must be a 32-byte hex string");
    }
    Ok(())
}

pub(super) fn to_i64(value: u64, field: &str) -> Result<i64> {
    i64::try_from(value).with_context(|| format!("{field} exceeds SQLite INTEGER range"))
}

/// Historical maintenance snapshots are verified against their exact migration prefix.
async fn core_schema_version(tx: &mut sqlx::Transaction<'_, sqlx::Sqlite>) -> Result<i64> {
    Ok(
        sqlx::query_scalar("SELECT MAX(version) FROM _sqlx_migrations")
            .fetch_one(&mut **tx)
            .await?,
    )
}

pub(super) fn to_u64(value: i64, field: &str) -> Result<u64> {
    u64::try_from(value).with_context(|| format!("{field} is unexpectedly negative"))
}

#[cfg(test)]
mod tests {
    use tempfile::TempDir;

    use super::*;

    async fn store() -> (TempDir, LedgerStore) {
        let directory = TempDir::new().unwrap();
        let path = directory.path().join("lightning-goats.db");
        let url = format!("sqlite://{}", path.display());
        let store = LedgerStore::connect(&url).await.unwrap();
        (directory, store)
    }

    fn payment(source_id: &str, hash: &str, sats: u64) -> SettledPayment {
        SettledPayment {
            source: "strike".to_owned(),
            source_id: source_id.to_owned(),
            payment_hash: Some(hash.to_owned()),
            address_user: "dexter".to_owned(),
            credit_pool: "herd".to_owned(),
            amount_msat: sats * 1_000,
            settled_at: Some(1_700_000_000),
            context_json: Some(r#"{"receive_request_id":"request-1"}"#.to_owned()),
        }
    }

    #[tokio::test]
    async fn recovery_readonly_sees_committed_wal_and_refuses_writes() {
        let (directory, writer) = store().await;
        let path = directory.path().join("lightning-goats.db");
        let url = format!("sqlite://{}", path.display());
        sqlx::query("PRAGMA wal_checkpoint(TRUNCATE)")
            .execute(&writer.pool)
            .await
            .unwrap();
        let main = std::fs::read(&path).unwrap();
        writer
            .record_payment(&payment("receive-read-only", &"16".repeat(32), 16))
            .await
            .unwrap();
        assert_eq!(std::fs::read(&path).unwrap(), main);

        let reader = LedgerStore::connect_recovery_read_only(&url).await.unwrap();
        assert_eq!(reader.feed_credit_sats().await.unwrap(), 16);
        let mut connection = reader.pool.acquire().await.unwrap();
        sqlx::query("PRAGMA query_only=OFF")
            .execute(&mut *connection)
            .await
            .unwrap();
        assert!(
            sqlx::query("DELETE FROM ledger_entries")
                .execute(&mut *connection)
                .await
                .is_err()
        );
        assert_eq!(writer.feed_credit_sats().await.unwrap(), 16);
    }

    #[tokio::test]
    async fn recovery_readonly_requires_an_existing_current_unfenced_ledger() {
        let (directory, writer) = store().await;
        let missing = directory.path().join("missing.db");
        let url = format!("sqlite://{}", missing.display());
        assert!(LedgerStore::connect_recovery_read_only(&url).await.is_err());
        assert!(!missing.exists());

        let path = directory.path().join("lightning-goats.db");
        let url = format!("sqlite://{}", path.display());
        #[cfg(unix)]
        {
            let marker = directory
                .path()
                .join(crate::state_maintenance::RECOVERY_MARKER);
            std::fs::write(&marker, "keep fenced").unwrap();
            let error = LedgerStore::connect_recovery_read_only(&url)
                .await
                .unwrap_err();
            assert!(
                error
                    .to_string()
                    .contains("requires explicit external reconciliation")
            );
            assert_eq!(std::fs::read_to_string(&marker).unwrap(), "keep fenced");
            std::fs::remove_file(marker).unwrap();
        }

        sqlx::query("UPDATE _sqlx_migrations SET success=0 WHERE version=(SELECT MAX(version) FROM _sqlx_migrations)")
            .execute(&writer.pool)
            .await
            .unwrap();
        assert!(LedgerStore::connect_recovery_read_only(&url).await.is_err());
        let success: bool = sqlx::query_scalar(
            "SELECT success FROM _sqlx_migrations ORDER BY version DESC LIMIT 1",
        )
        .fetch_one(&writer.pool)
        .await
        .unwrap();
        assert!(!success);
    }

    #[tokio::test]
    async fn provider_neutral_settlement_credits_atomically() {
        let (_directory, store) = store().await;
        let payment = payment("receive-1", &"11".repeat(32), 2_340);
        assert_eq!(
            store.record_payment(&payment).await.unwrap(),
            SettlementOutcome::Credited {
                sats: 2_340,
                address_user: "dexter".to_owned(),
                credit_pool: "herd".to_owned(),
            }
        );
        assert_eq!(store.feed_credit_sats().await.unwrap(), 2_340);
        let events = store.events_after(0, 10).await.unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].event_type, "payment_received");
        let payload: Value = serde_json::from_str(&events[0].payload_json).unwrap();
        assert_eq!(payload["address_user"], "dexter");
        assert_eq!(payload["credit_pool"], "herd");
    }

    #[tokio::test]
    async fn duplicate_provider_delivery_is_idempotent() {
        let (_directory, store) = store().await;
        let payment = payment("receive-2", &"22".repeat(32), 1_000);
        store.record_payment(&payment).await.unwrap();
        assert_eq!(
            store.record_payment(&payment).await.unwrap(),
            SettlementOutcome::Duplicate
        );
        assert_eq!(store.feed_credit_sats().await.unwrap(), 1_000);
        assert_eq!(store.events_after(0, 10).await.unwrap().len(), 1);
    }

    #[tokio::test]
    async fn replay_after_migrating_a_spent_strike_receipt_preserves_the_original_feed() {
        let directory = TempDir::new().unwrap();
        let url = format!("sqlite://{}", directory.path().join("paid.db").display());
        let old = crate::sqlite::connect_durable(&url, 1).await.unwrap();
        let prefix = MIGRATOR
            .iter()
            .take_while(|m| m.version <= 9)
            .cloned()
            .collect::<Vec<_>>();
        sqlx::migrate::Migrator {
            migrations: prefix.into(),
            ..sqlx::migrate::Migrator::DEFAULT
        }
        .run(&old)
        .await
        .unwrap();

        // Populate the original schema before asset grants and payout reservations existed.
        let receipt = payment("historical-receive", &"52".repeat(32), 1_000);
        let feed_id = uuid::Uuid::new_v4().to_string();
        let mut tx = old.begin().await.unwrap();
        sqlx::query("INSERT INTO settled_payments(source,source_id,payment_hash,address_user,credit_pool,amount_msat,settled_at,context_json)
            VALUES ('strike',?,?,'dexter','herd',1000000,?,?)")
            .bind(&receipt.source_id).bind(&receipt.payment_hash).bind(receipt.settled_at)
            .bind(&receipt.context_json).execute(&mut *tx).await.unwrap();
        sqlx::query("INSERT INTO ledger_entries(entry_type,source_key,delta_sats,payment_hash,payment_source,payment_source_id,address_user,credit_pool)
            SELECT 'HERD_RECEIPT','payment:strike:'||source_id,1000,payment_hash,source,source_id,address_user,credit_pool FROM settled_payments")
            .execute(&mut *tx).await.unwrap();
        sqlx::query("INSERT INTO feed_attempts(id,status,threshold_sats,resolved_at) VALUES (?,'confirmed',1000,1700000001)")
            .bind(&feed_id).execute(&mut *tx).await.unwrap();
        sqlx::query("INSERT INTO ledger_entries(entry_type,source_key,delta_sats,feed_attempt_id) VALUES ('FEED_DEBIT',?,-1000,?)")
            .bind(format!("feed:{feed_id}")).bind(&feed_id).execute(&mut *tx).await.unwrap();
        tx.commit().await.unwrap();
        old.close().await;

        for _ in 0..2 {
            let store = LedgerStore::connect(&url).await.unwrap();
            assert_eq!(
                store.record_payment(&receipt).await.unwrap(),
                SettlementOutcome::Duplicate
            );
            assert_eq!(store.feed_credit_sats().await.unwrap(), 0);
            let original: (String, String) = sqlx::query_as("SELECT f.id,f.status FROM feed_attempts f JOIN ledger_entries l ON l.feed_attempt_id=f.id WHERE l.delta_sats=-1000")
                .fetch_one(&store.pool).await.unwrap();
            assert_eq!(original, (feed_id.clone(), "confirmed".to_owned()));
            for (table, expected) in [
                ("settled_payments", 1),
                ("credit_grants", 1),
                ("ledger_entries", 2),
                ("feed_attempts", 1),
                ("reward_reservations", 0),
                ("payout_execution_claims", 0),
                ("event_log", 0),
                ("message_outbox", 0),
            ] {
                let count: i64 = sqlx::query_scalar(&format!("SELECT count(*) FROM {table}"))
                    .fetch_one(&store.pool)
                    .await
                    .unwrap();
                assert_eq!(count, expected, "{table}");
            }
            store.pool.close().await;
        }
    }

    #[tokio::test]
    async fn conflicting_source_identity_fails_closed() {
        let (_directory, store) = store().await;
        let payment = payment("receive-3", &"33".repeat(32), 1_000);
        store.record_payment(&payment).await.unwrap();
        let mut conflict = payment;
        conflict.amount_msat = 2_000_000;
        assert!(store.record_payment(&conflict).await.is_err());
        assert_eq!(store.feed_credit_sats().await.unwrap(), 1_000);
    }

    #[tokio::test]
    async fn payment_hash_collision_across_source_ids_fails_closed() {
        let (_directory, store) = store().await;
        let hash = "44".repeat(32);
        store
            .record_payment(&payment("receive-4a", &hash, 1_000))
            .await
            .unwrap();
        assert!(
            store
                .record_payment(&payment("receive-4b", &hash, 1_000))
                .await
                .is_err()
        );
        assert_eq!(store.feed_credit_sats().await.unwrap(), 1_000);
    }

    #[tokio::test]
    async fn refuses_non_sat_aligned_payment() {
        let (_directory, store) = store().await;
        let mut payment = payment("receive-5", &"55".repeat(32), 1_000);
        payment.amount_msat += 1;
        assert!(store.record_payment(&payment).await.is_err());
        assert_eq!(store.feed_credit_sats().await.unwrap(), 0);
    }
}
