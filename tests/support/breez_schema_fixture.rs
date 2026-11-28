//! Used only by disposable upgrade fixtures.
use anyhow::{Context, Result, ensure};
use sqlx::Connection;

pub async fn strip_empty(transaction: &mut sqlx::Transaction<'_, sqlx::Sqlite>) -> Result<()> {
    let mut savepoint = (**transaction).begin().await?;
    if let Err(error) = strip_empty_inner(&mut savepoint).await {
        savepoint.rollback().await?;
        return Err(error);
    }
    savepoint.commit().await?;
    Ok(())
}

async fn strip_empty_inner(transaction: &mut sqlx::Transaction<'_, sqlx::Sqlite>) -> Result<()> {
    let replacements_v42: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM _sqlx_migrations WHERE version=42)")
            .fetch_one(&mut **transaction)
            .await?;
    if replacements_v42 {
        let used: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM cashu_payout_replacements)
                OR EXISTS(SELECT 1 FROM cashu_replacement_retirements)",
        )
        .fetch_one(&mut **transaction)
        .await?;
        ensure!(!used, "fixture contains a Cashu payout replacement");
        sqlx::raw_sql(
            "DROP TRIGGER cashu_claim_replacement_conflict;
            DROP TRIGGER strike_claim_replacement_conflict;
            DROP TRIGGER operator_invoice_replacement_conflict;
            DROP TRIGGER operator_p2pk_replacement_conflict;
            DROP TABLE cashu_payout_replacements;
            DROP TABLE cashu_replacement_retirements;
            DELETE FROM _sqlx_migrations WHERE version=42;",
        )
        .execute(&mut **transaction)
        .await?;
    }
    let cycles_v41: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM _sqlx_migrations WHERE version=41)")
            .fetch_one(&mut **transaction)
            .await?;
    if cycles_v41 {
        let tables = [
            "feed_cycle_plans",
            "feed_cycle_attempts",
            "feed_cycle_allocations",
            "feed_cycle_pending",
            "feed_cycles",
            "feed_cycle_price",
            "feed_cycle_policy",
        ];
        for table in tables {
            let used: bool = sqlx::query_scalar(&format!("SELECT EXISTS(SELECT 1 FROM {table})"))
                .fetch_one(&mut **transaction)
                .await?;
            ensure!(!used, "fixture contains funding cycle state in {table}");
        }
        for table in tables {
            sqlx::query(&format!("DROP TABLE {table}"))
                .execute(&mut **transaction)
                .await?;
        }
        sqlx::query("DELETE FROM _sqlx_migrations WHERE version=41")
            .execute(&mut **transaction)
            .await?;
    }
    let contact_v40: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM _sqlx_migrations WHERE version=40)")
            .fetch_one(&mut **transaction)
            .await?;
    if contact_v40 {
        for table in [
            "private_contact_cashu_receipts",
            "private_contact_tenders",
            "private_contact_requests",
            "private_contact_delivery",
            "private_contact_entitlements",
            "private_contact_fees",
            "private_contact_intents",
        ] {
            let rows: i64 = sqlx::query_scalar(&format!("SELECT COUNT(*) FROM {table}"))
                .fetch_one(&mut **transaction)
                .await?;
            ensure!(rows == 0, "fixture contains private contact history");
        }
        sqlx::raw_sql("DROP VIEW private_contact_excess_receipts; DROP TABLE private_contact_cashu_receipts; DROP TABLE private_contact_tenders; DROP TABLE private_contact_requests; DROP TABLE private_contact_delivery; DROP TABLE private_contact_entitlements; DROP TABLE private_contact_fees; DROP TABLE private_contact_intents; DELETE FROM _sqlx_migrations WHERE version=40;").execute(&mut **transaction).await?;
        sqlx::raw_sql(include_str!("../../migrations/0024_private_contacts.sql"))
            .execute(&mut **transaction)
            .await?;
    }
    let has_members: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='member_ecash_execution_claims')",
    )
    .fetch_one(&mut **transaction)
    .await?;
    if has_members {
        let empty: bool =
            sqlx::query_scalar("SELECT NOT EXISTS(SELECT 1 FROM member_ecash_execution_claims)")
                .fetch_one(&mut **transaction)
                .await?;
        ensure!(empty, "fixture contains member ecash authorizations");
        sqlx::raw_sql("DROP TRIGGER member_invoice_after_ecash; DROP TRIGGER member_provider_after_ecash;
            DROP TABLE member_ecash_execution_claims; DELETE FROM _sqlx_migrations WHERE version=39;")
            .execute(&mut **transaction).await?;
    }
    let direct: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='operator_p2pk_claims')",
    )
    .fetch_one(&mut **transaction)
    .await?;
    if direct {
        let empty: bool =
            sqlx::query_scalar("SELECT NOT EXISTS(SELECT 1 FROM operator_p2pk_claims)")
                .fetch_one(&mut **transaction)
                .await?;
        ensure!(empty, "fixture contains direct operator claims");
        sqlx::raw_sql("DROP TRIGGER exclude_p2pk_operator_invoice; DROP TRIGGER exclude_p2pk_member_execution; DROP TRIGGER exclude_p2pk_strike_execution; DROP TRIGGER reserve_before_operator_p2pk; DROP TABLE operator_p2pk_claims; DELETE FROM _sqlx_migrations WHERE version=38;").execute(&mut **transaction).await?;
    }
    let has_operator: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='operator_cashu_execution_claims')",
    )
    .fetch_one(&mut **transaction)
    .await?;
    if has_operator {
        let empty: bool =
            sqlx::query_scalar("SELECT NOT EXISTS(SELECT 1 FROM operator_cashu_execution_claims)")
                .fetch_one(&mut **transaction)
                .await?;
        ensure!(empty, "fixture contains operator execution claims");
        sqlx::raw_sql("DROP TRIGGER reserve_before_operator_execution;
            DROP TRIGGER member_strike_operator_conflict; DROP TRIGGER member_cashu_operator_conflict;
            DROP TABLE operator_cashu_execution_claims;").execute(&mut **transaction).await?;
        let removed = sqlx::query("DELETE FROM _sqlx_migrations WHERE version=37")
            .execute(&mut **transaction)
            .await?;
        ensure!(
            removed.rows_affected() == 1,
            "missing operator execution migration"
        );
    }
    let has_handoffs: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='collector_handoff_amounts')",
    )
    .fetch_one(&mut **transaction)
    .await?;
    if has_handoffs {
        let empty: bool =
            sqlx::query_scalar("SELECT NOT EXISTS(SELECT 1 FROM collector_handoff_amounts)")
                .fetch_one(&mut **transaction)
                .await?;
        ensure!(empty, "fixture contains verified collector handoffs");
        sqlx::query("DROP TABLE feed_acquisition_proceeds")
            .execute(&mut **transaction)
            .await?;
        sqlx::query("DROP TABLE collector_handoff_amounts")
            .execute(&mut **transaction)
            .await?;
        let removed = sqlx::query("DELETE FROM _sqlx_migrations WHERE version=36")
            .execute(&mut **transaction)
            .await?;
        ensure!(
            removed.rows_affected() == 1,
            "missing collector handoff migration"
        );
    }
    let conversions: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='feed_conversion_proceeds')",
    )
    .fetch_one(&mut **transaction)
    .await?;
    if conversions {
        let empty: bool =
            sqlx::query_scalar("SELECT NOT EXISTS(SELECT 1 FROM feed_conversion_proceeds)")
                .fetch_one(&mut **transaction)
                .await?;
        ensure!(empty, "fixture contains confirmed conversion proceeds");
        sqlx::query("DROP TABLE feed_conversion_proceeds")
            .execute(&mut **transaction)
            .await?;
        let removed = sqlx::query("DELETE FROM _sqlx_migrations WHERE version=35")
            .execute(&mut **transaction)
            .await?;
        ensure!(
            removed.rows_affected() == 1,
            "missing conversion proceeds migration"
        );
    }
    let has_ranges: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='cashu_funding_ranges')",
    )
    .fetch_one(&mut **transaction)
    .await?;
    if has_ranges {
        // A populated Strike-era fixture can reconstruct these derived rows from
        // its retained source results. Refuse to strip any additional history.
        let recoverable: bool = sqlx::query_scalar("WITH legacy AS (
            SELECT g.ledger_id,g.intent_id,g.start_sats,g.input_sats,g.deposit_sats,r.change_sats
            FROM cashu_settled_ranges g JOIN cashu_treasury_source_results r USING(ledger_id,intent_id))
            SELECT NOT EXISTS(SELECT * FROM cashu_funding_ranges EXCEPT SELECT * FROM legacy)
               AND NOT EXISTS(SELECT * FROM legacy EXCEPT SELECT * FROM cashu_funding_ranges)")
            .fetch_one(&mut **transaction).await?;
        ensure!(recoverable, "fixture contains non-legacy settlement ranges");
        sqlx::raw_sql("DROP TRIGGER freeze_legacy_funding_range; DROP TRIGGER freeze_conversion_range_on_wallet;
            DROP TRIGGER freeze_conversion_range_on_proof; DROP TABLE cashu_funding_ranges;").execute(&mut **transaction).await?;
        let removed = sqlx::query("DELETE FROM _sqlx_migrations WHERE version=34")
            .execute(&mut **transaction)
            .await?;
        ensure!(
            removed.rows_affected() == 1,
            "missing funding range migration"
        );
    }
    let has_inspections: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name='breez_treasury_inspections')",
    )
    .fetch_one(&mut **transaction)
    .await?;
    if has_inspections {
        let empty: bool =
            sqlx::query_scalar("SELECT NOT EXISTS(SELECT 1 FROM breez_treasury_inspections)")
                .fetch_one(&mut **transaction)
                .await?;
        ensure!(empty, "fixture contains conversion inspection history");
        sqlx::query("DROP TABLE breez_treasury_inspections")
            .execute(&mut **transaction)
            .await?;
        let removed = sqlx::query("DELETE FROM _sqlx_migrations WHERE version=33")
            .execute(&mut **transaction)
            .await?;
        ensure!(
            removed.rows_affected() == 1,
            "missing conversion inspection migration"
        );
    }
    let has_conversions: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='breez_treasury_wallet_results')")
        .fetch_one(&mut **transaction).await?;
    if has_conversions {
        let empty: bool =
            sqlx::query_scalar("SELECT NOT EXISTS(SELECT 1 FROM breez_treasury_wallet_results)")
                .fetch_one(&mut **transaction)
                .await?;
        ensure!(empty, "fixture contains conversion settlement history");
        sqlx::raw_sql(
            "DROP VIEW breez_treasury_source_results; DROP TABLE breez_treasury_wallet_results;",
        )
        .execute(&mut **transaction)
        .await?;
        let removed = sqlx::query("DELETE FROM _sqlx_migrations WHERE version=32")
            .execute(&mut **transaction)
            .await?;
        ensure!(
            removed.rows_affected() == 1,
            "missing conversion fixture migration"
        );
    }
    let has_claims: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='cashu_payout_execution_claims')")
        .fetch_one(&mut **transaction).await?;
    if has_claims {
        let empty: bool =
            sqlx::query_scalar("SELECT NOT EXISTS(SELECT 1 FROM cashu_payout_execution_claims)")
                .fetch_one(&mut **transaction)
                .await?;
        ensure!(empty, "fixture contains Cashu payout execution history");
        sqlx::raw_sql("DROP TRIGGER strike_execution_provider_conflict; DROP TABLE cashu_payout_execution_claims;").execute(&mut **transaction).await?;
        let removed = sqlx::query("DELETE FROM _sqlx_migrations WHERE version=31")
            .execute(&mut **transaction)
            .await?;
        ensure!(
            removed.rows_affected() == 1,
            "missing Cashu execution fixture migration"
        );
    }
    let rows:i64=sqlx::query_scalar("SELECT (SELECT COUNT(*) FROM retained_cashu_lots)+(SELECT COUNT(*) FROM breez_collected_claims)+(SELECT COUNT(*) FROM breez_project_invoices)").fetch_one(&mut **transaction).await?;
    ensure!(
        rows == 0,
        "fixture contains Breez invoice or custody history"
    );
    // Restore the original Strike-only receipt schema while retaining its rows.
    sqlx::raw_sql("DROP TRIGGER retained_cashu_no_strike_sweep; DROP TABLE retained_cashu_lots; DROP TRIGGER zap_receipt_requires_invoice;
        DROP TRIGGER strike_invoice_id_conflict; DROP TRIGGER strike_invoice_hash_conflict;
        DROP VIEW zap_invoice_terms; DROP TABLE breez_collected_claims; DROP TABLE breez_project_invoices;
        ALTER TABLE zap_receipt_relays RENAME TO fixture_relays;
        ALTER TABLE zap_receipt_jobs RENAME TO fixture_jobs;
        DROP TRIGGER zap_receipt_identity_immutable; DROP TRIGGER zap_receipt_signed_immutable;")
        .execute(&mut **transaction).await?;
    let schema = include_str!("../../migrations/0014_nip57_receive_context.sql");
    let start = schema
        .find("CREATE TABLE zap_receipt_jobs")
        .context("missing original receipt schema")?;
    sqlx::raw_sql(&schema[start..])
        .execute(&mut **transaction)
        .await?;
    sqlx::raw_sql(
        "INSERT INTO zap_receipt_jobs SELECT * FROM fixture_jobs;
        INSERT INTO zap_receipt_relays SELECT * FROM fixture_relays;
        DROP TABLE fixture_relays; DROP TABLE fixture_jobs;",
    )
    .execute(&mut **transaction)
    .await?;
    let result = sqlx::query("DELETE FROM _sqlx_migrations WHERE version=30")
        .execute(&mut **transaction)
        .await?;
    ensure!(result.rows_affected() == 1, "missing Breez fixture schema");
    Ok(())
}
