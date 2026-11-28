//! Replacement invoices keep their original recipient, grant and fee history.
use super::{
    Store,
    invoices::{load_intent, load_invoice, touch_clock, write_lock},
};
use crate::payout::invoice::{Intent, ValidatedInvoice};
use anyhow::{Context, Result, bail};
use sqlx::Row;
use uuid::Uuid;

pub(crate) struct ReplacementCandidate {
    pub intent: Intent,
    pub selected: bool,
}

impl Store {
    pub(crate) async fn next_cashu_replacement(
        &self,
        original_id: Uuid,
        fence_sha256: &str,
        now: i64,
    ) -> Result<Option<ReplacementCandidate>> {
        crate::nostr_event::validate_hex(fence_sha256, 32)?;
        let mut tx = self.pool.begin().await?;
        write_lock(&mut tx).await?;
        let original =
            load_intent(&mut tx, &original_id.to_string(), &self.policy.scope.owner).await?;
        let invoice = load_invoice(&mut tx, original_id, &self.policy.scope.owner)
            .await?
            .context("missing original replacement invoice")?;
        super::outcomes::ensure_open(&mut tx, original.grant_id(), original.member()).await?;
        let grant = sqlx::query(
            "SELECT g.plan_json,g.qualification_json,r.gross_sats FROM payout_grants g
            JOIN payout_rows r ON r.grant_id=g.id WHERE g.id=? AND r.member=?",
        )
        .bind(original.grant_id().to_string())
        .bind(original.member())
        .fetch_one(&mut *tx)
        .await?;
        let qualification: serde_json::Value =
            serde_json::from_str(grant.try_get("qualification_json")?)?;
        let plan: crate::cyberherd::rewards::Plan =
            serde_json::from_str(grant.try_get("plan_json")?)?;
        if qualification["execution_provider"] != "cashu"
            || self.policy.fee_mode.is_fixed()
            || plan.planning_policy.fee_mode != self.policy.fee_mode
            || u64::try_from(now)? < invoice.expires_at()
        {
            bail!("only expired fee-inclusive Cashu payouts can be replaced");
        }
        let gross = u64::try_from(grant.try_get::<i64, _>("gross_sats")?)?;
        let latest = sqlx::query("SELECT i.id,i.round,i.fence_sha256,d.state,d.fee_sat,
            r.intent_id IS NOT NULL AS retired
            FROM payout_replacement_intents i LEFT JOIN payout_replacement_decisions d ON d.intent_id=i.id
            LEFT JOIN payout_replacement_retirements r ON r.intent_id=i.id
            WHERE i.original_id=? ORDER BY i.round DESC LIMIT 1")
            .bind(original_id.to_string()).fetch_optional(&mut *tx).await?;
        let (round, net) = if let Some(row) = latest {
            if row.try_get::<String, _>("fence_sha256")? != fence_sha256 {
                bail!("payout replacement fence changed");
            }
            let state: Option<String> = row.try_get("state")?;
            let current = load_intent(
                &mut tx,
                &row.try_get::<String, _>("id")?,
                &self.policy.scope.owner,
            )
            .await?;
            let retired: bool = row.try_get("retired")?;
            if !retired && (state.is_none() || state.as_deref() == Some("fits")) {
                tx.commit().await?;
                return Ok(Some(ReplacementCandidate {
                    intent: current,
                    selected: state.is_some(),
                }));
            }
            let net = if state.as_deref() == Some("reprice") {
                let fee: i64 = row.try_get("fee_sat")?;
                gross.saturating_sub(u64::try_from(fee)?)
            } else {
                current.0.net_sats
            };
            (row.try_get::<i64, _>("round")? + 1, net)
        } else {
            (0, original.0.net_sats.min(self.policy.max_net_sats))
        };
        let minimum = original
            .0
            .recipient
            .min_msat
            .div_ceil(1000)
            .max(plan.planning_policy.minimum_net_sats);
        let maximum = (original.0.recipient.max_msat / 1000).min(self.policy.max_net_sats);
        if round >= 8 || !(minimum..=maximum).contains(&net) {
            tx.commit().await?;
            return Ok(None);
        }
        let planned = plan
            .rows
            .iter()
            .find(|row| row.pubkey == original.member())
            .context("replacement lost its original plan row")?;
        let intent = Intent::restore(crate::payout::invoice::Document {
            id: Uuid::new_v4(),
            net_sats: net,
            created_at: now,
            content: planned.render_zap(net)?,
            ..original.0
        })?;
        touch_clock(&mut tx, now).await?;
        sqlx::query("INSERT INTO payout_replacement_intents VALUES(?,?,?,?,?)")
            .bind(intent.id().to_string())
            .bind(original_id.to_string())
            .bind(round)
            .bind(fence_sha256)
            .bind(serde_json::to_string(&intent.0)?)
            .execute(&mut *tx)
            .await?;
        tx.commit().await?;
        Ok(Some(ReplacementCandidate {
            intent,
            selected: false,
        }))
    }

    pub(crate) async fn record_replacement_retirement(
        &self,
        invoice: &ValidatedInvoice,
        now: i64,
    ) -> Result<()> {
        let mut tx = self.pool.begin().await?;
        write_lock(&mut tx).await?;
        let id = invoice.intent_id();
        if u64::try_from(now)? < invoice.expires_at()
            || load_invoice(&mut tx, id, &self.policy.scope.owner)
                .await?
                .as_ref()
                != Some(invoice)
        {
            bail!("retirement requires the exact expired replacement invoice");
        }
        let id = id.to_string();
        let recorded: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM payout_replacement_retirements WHERE intent_id=?)",
        )
        .bind(&id)
        .fetch_one(&mut *tx)
        .await?;
        if !recorded {
            touch_clock(&mut tx, now).await?;
            sqlx::query("INSERT INTO payout_replacement_retirements VALUES(?,?)")
                .bind(id)
                .bind(now)
                .execute(&mut *tx)
                .await?;
        }
        tx.commit().await?;
        Ok(())
    }

    pub(crate) async fn observe_replacement_fee(
        &self,
        invoice: &ValidatedInvoice,
        fee: Option<u64>,
        now: i64,
    ) -> Result<bool> {
        let mut tx = self.pool.begin().await?;
        write_lock(&mut tx).await?;
        let id = invoice.intent_id();
        if load_invoice(&mut tx, id, &self.policy.scope.owner)
            .await?
            .as_ref()
            != Some(invoice)
        {
            bail!("replacement fee must match the frozen invoice");
        }
        let row = sqlx::query(
            "SELECT i.original_id,r.gross_sats,o.grant_id,o.member
            FROM payout_replacement_intents i JOIN payout_invoice_intents o ON o.id=i.original_id
            JOIN payout_rows r ON r.grant_id=o.grant_id AND r.member=o.member WHERE i.id=?",
        )
        .bind(id.to_string())
        .fetch_one(&mut *tx)
        .await?;
        let grant: String = row.try_get("grant_id")?;
        let member: String = row.try_get("member")?;
        super::outcomes::ensure_open(&mut tx, grant.parse()?, &member).await?;
        let gross = u64::try_from(row.try_get::<i64, _>("gross_sats")?)?;
        let expires = u64::try_from(now)? >= invoice.expires_at();
        let state = match fee {
            None if expires => "expired",
            Some(fee) if !expires && invoice.amount_sats().saturating_add(fee) <= gross => "fits",
            Some(_) if !expires => "reprice",
            _ => bail!("replacement fee observation conflicts with invoice expiry"),
        };
        let fee = fee.map(i64::try_from).transpose()?;
        let existing: Option<(String, Option<i64>)> = sqlx::query_as(
            "SELECT state,fee_sat FROM payout_replacement_decisions WHERE intent_id=?",
        )
        .bind(id.to_string())
        .fetch_optional(&mut *tx)
        .await?;
        if let Some(saved) = existing {
            if saved != (state.into(), fee) {
                bail!("replacement fee decision already frozen");
            }
        } else {
            touch_clock(&mut tx, now).await?;
            sqlx::query("INSERT INTO payout_replacement_decisions VALUES(?,?,?,?,?)")
                .bind(id.to_string())
                .bind(row.try_get::<String, _>("original_id")?)
                .bind(state)
                .bind(fee)
                .bind(now)
                .execute(&mut *tx)
                .await?;
        }
        tx.commit().await?;
        Ok(state == "fits")
    }
}
