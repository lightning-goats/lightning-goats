//! Durable publication plans/attempts/ACKs use the existing append-only event
//! contract. They carry no payment, feeder, membership or signing authority.
use super::{LedgerStore, OutboxEntry, append_event_in_transaction};
use anyhow::{Context as _, Result, bail};
use serde::{Deserialize, Serialize};
use sqlx::Row as _;
use uuid::Uuid;

// Relay-list copies are advisory. Unavailable relays must eventually stop
// writing failures to the same journal used for payment accounting.
const MAX_RELAY_LIST_ATTEMPTS: u64 = 8;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Plan {
    event_id: String,
    relays: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    discover_until: Option<i64>,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
struct Attempt {
    event_id: String,
    relay: String,
    lease: Uuid,
    attempt: u64,
    next_attempt: i64,
}
#[derive(Clone, Copy)]
pub(crate) enum PublicationLane {
    FirstDirect,
    Supplemental,
}

#[derive(Debug, Clone)]
pub struct PublicationWork {
    pub event_id: String,
    pub signed_json: String,
    pub relay: String,
    lease: Uuid,
    attempt: u64,
}

// Reconstructible in-memory projection: only indexed, incremental sequence reads
// touch the core event log. Network polling never repeatedly joins its history.
#[derive(Debug, Default)]
pub(super) struct Progress {
    cursor: i64,
    plans: std::collections::BTreeMap<String, Vec<String>>,
    retired: std::collections::BTreeSet<String>,
    routes: std::collections::BTreeMap<(String, String), Route>,
    discovery: std::collections::BTreeMap<String, i64>,
    directly_acked: std::collections::BTreeSet<String>,
}
#[derive(Debug, Default)]
struct Route {
    order: (i64, usize),
    supplemental: bool,
    attempt: Option<Attempt>,
}
impl Progress {
    async fn refresh(&mut self, pool: &sqlx::SqlitePool) -> Result<()> {
        let end: i64 = sqlx::query_scalar("SELECT COALESCE(MAX(seq),0) FROM event_log")
            .fetch_one(pool)
            .await?;
        if end < self.cursor {
            bail!("publication history moved backwards");
        }
        // Bound each allocation while replaying; sequence range uses the primary key.
        while self.cursor < end {
            let rows = sqlx::query("SELECT seq,event_type,payload_json FROM event_log WHERE seq>? AND seq<=? ORDER BY seq LIMIT 512")
                .bind(self.cursor).bind(end).fetch_all(pool).await?;
            if rows.is_empty() {
                bail!("publication history has an unexpected gap");
            }
            for row in rows {
                let seq: i64 = row.try_get("seq")?;
                let kind: String = row.try_get("event_type")?;
                let raw: String = row.try_get("payload_json")?;
                match kind.as_str() {
                    "nostr_publication_retired" => {
                        let retirement: serde_json::Value = serde_json::from_str(&raw)?;
                        let event_id = retirement["event_id"]
                            .as_str()
                            .ok_or_else(|| anyhow::anyhow!("invalid publication retirement"))?;
                        self.routes.retain(|(id, _), _| id != event_id);
                        self.retired.insert(event_id.into());
                        self.discovery.remove(event_id);
                        self.directly_acked.remove(event_id);
                    }
                    "nostr_publication_plan" | "nostr_publication_plan_extension" => {
                        let plan: Plan = serde_json::from_str(&raw)?;
                        let extension = kind == "nostr_publication_plan_extension";
                        if extension {
                            self.discovery.remove(&plan.event_id);
                        } else if let Some(until) = plan.discover_until
                            && !self.retired.contains(&plan.event_id)
                        {
                            self.discovery.insert(plan.event_id.clone(), until);
                        }
                        let saved = self.plans.entry(plan.event_id.clone()).or_default();
                        for (position, relay) in plan.relays.into_iter().enumerate() {
                            if self.retired.contains(&plan.event_id) {
                                break;
                            }
                            if !saved.contains(&relay) {
                                saved.push(relay.clone());
                            }
                            self.routes
                                .entry((plan.event_id.clone(), relay))
                                .or_insert(Route {
                                    order: (seq, position),
                                    supplemental: extension,
                                    ..Default::default()
                                });
                        }
                    }
                    "nostr_publication_attempt" => {
                        let attempt: Attempt = serde_json::from_str(&raw)?;
                        if !self.retired.contains(&attempt.event_id) {
                            let route = self
                                .routes
                                .get_mut(&(attempt.event_id.clone(), attempt.relay.clone()))
                                .ok_or_else(|| {
                                    anyhow::anyhow!("publication attempt has no plan")
                                })?;
                            route.attempt = Some(attempt);
                        }
                    }
                    "nostr_publication_ack" => {
                        let ack: serde_json::Value = serde_json::from_str(&raw)?;
                        let event = ack["event_id"]
                            .as_str()
                            .ok_or_else(|| anyhow::anyhow!("invalid publication ACK"))?;
                        let relay = ack["relay"]
                            .as_str()
                            .ok_or_else(|| anyhow::anyhow!("invalid publication ACK"))?;
                        if !self.retired.contains(event) {
                            if !crate::relay_routing::is_broadcaster(relay) {
                                self.directly_acked.insert(event.into());
                            }
                            self.routes
                                .remove(&(event.into(), relay.into()))
                                .ok_or_else(|| anyhow::anyhow!("publication ACK has no plan"))?;
                        }
                    }
                    _ => {}
                }
                self.cursor = seq;
            }
        }
        Ok(())
    }
}
impl LedgerStore {
    pub async fn unplanned_publication(&self) -> Result<Option<OutboxEntry>> {
        let mut progress = self.publication.lock().await;
        progress.refresh(&self.pool).await?;
        // Financial outbox status is authoritative; projection only filters plans.
        let rows=sqlx::query("SELECT o.* FROM message_outbox o WHERE o.status IN ('pending','failed') AND NOT EXISTS(SELECT 1 FROM message_outbox_suppressions s WHERE s.event_id=o.event_id) ORDER BY o.source_event_seq,o.created_at")
            .fetch_all(&self.pool).await?;
        for r in rows {
            let event_id: String = r.try_get("event_id")?;
            if !progress.plans.contains_key(&event_id) && !progress.retired.contains(&event_id) {
                return Ok(Some(OutboxEntry {
                    event_id,
                    signed_event_json: r.try_get("signed_event_json")?,
                    source_event_seq: u64::try_from(r.try_get::<i64, _>("source_event_seq")?)?,
                    attempts: u64::try_from(r.try_get::<i64, _>("attempts")?)?,
                }));
            }
        }
        Ok(None)
    }
    pub(crate) async fn hold_invalid_publication(&self, event_id: &str) -> Result<()> {
        let mut progress = self.publication.lock().await;
        progress.refresh(&self.pool).await?;
        if progress.retired.contains(event_id) || progress.plans.contains_key(event_id) {
            return Ok(());
        }
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        sqlx::query("UPDATE message_outbox SET status='failed',attempts=attempts+1,last_error='invalid signed public event' WHERE event_id=? AND status IN ('pending','failed')")
            .bind(event_id)
            .execute(&mut *tx)
            .await?;
        append_event_in_transaction(
            &mut tx,
            "nostr_publication_retired",
            &serde_json::json!({"event_id":event_id,"reason":"invalid_signed_public_event"}),
        )
        .await?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn plan_publication(&self, event_id: &str, relays: &[String]) -> Result<()> {
        self.record_publication_plan(event_id, relays, None).await
    }

    pub(crate) async fn plan_publication_for_discovery(
        &self,
        event_id: &str,
        relays: &[String],
        now: i64,
    ) -> Result<()> {
        self.record_publication_plan(
            event_id,
            relays,
            Some(now.saturating_add(crate::relay_routing::NOTE_FANOUT_SECONDS)),
        )
        .await
    }

    async fn record_publication_plan(
        &self,
        event_id: &str,
        relays: &[String],
        discover_until: Option<i64>,
    ) -> Result<()> {
        let plan = Plan {
            event_id: event_id.into(),
            relays: crate::relay_routing::public_relays(relays)?,
            discover_until,
        };
        let mut progress = self.publication.lock().await;
        progress.refresh(&self.pool).await?;
        if progress.plans.contains_key(event_id) || progress.retired.contains(event_id) {
            return Ok(());
        }
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let present: bool =
            sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM message_outbox WHERE event_id=?)")
                .bind(event_id)
                .fetch_one(&mut *tx)
                .await?;
        if !present {
            bail!("publication has no retained signed event");
        }
        append_event_in_transaction(&mut tx, "nostr_publication_plan", &plan).await?;
        tx.commit().await?;
        Ok(())
    }
    pub(crate) async fn pending_publication_discovery(
        &self,
        now: i64,
    ) -> Result<Option<(String, String)>> {
        let mut progress = self.publication.lock().await;
        progress.refresh(&self.pool).await?;
        progress.discovery.retain(|_, until| *until > now);
        while let Some((event_id, _)) = progress.discovery.iter().min_by_key(|(_, until)| *until) {
            let event_id = event_id.clone();
            let raw = sqlx::query_scalar("SELECT signed_event_json FROM message_outbox o WHERE event_id=? AND NOT EXISTS(SELECT 1 FROM message_outbox_suppressions s WHERE s.event_id=o.event_id)")
                .bind(&event_id)
                .fetch_optional(&self.pool)
                .await?;
            if let Some(raw) = raw {
                return Ok(Some((event_id, raw)));
            }
            progress.discovery.remove(&event_id);
        }
        Ok(None)
    }

    pub(crate) async fn finish_publication_discovery(
        &self,
        event_id: &str,
        relays: &[String],
    ) -> Result<()> {
        let mut progress = self.publication.lock().await;
        progress.refresh(&self.pool).await?;
        if !progress.discovery.contains_key(event_id) {
            return Ok(());
        }
        let previous = progress
            .plans
            .get(event_id)
            .context("discovery has no base plan")?;
        let mut relays = if relays.is_empty() {
            Vec::new()
        } else {
            crate::relay_routing::public_relays(relays)?
        };
        relays.retain(|relay| !previous.contains(relay));
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        append_event_in_transaction(
            &mut tx,
            "nostr_publication_plan_extension",
            &Plan {
                event_id: event_id.into(),
                relays,
                discover_until: None,
            },
        )
        .await?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn reserve_publication(&self, now: i64) -> Result<Option<PublicationWork>> {
        self.reserve_publication_for(now, None).await
    }

    pub(crate) async fn reserve_publication_for(
        &self,
        now: i64,
        lane: Option<PublicationLane>,
    ) -> Result<Option<PublicationWork>> {
        if now < 0 {
            bail!("invalid publication clock");
        }
        let mut progress = self.publication.lock().await;
        progress.refresh(&self.pool).await?;
        let mut candidates: Vec<_> = progress
            .routes
            .iter()
            .filter(|(_, route)| route.attempt.as_ref().is_none_or(|a| a.next_attempt <= now))
            .filter_map(|(key @ (event_id, relay), route)| {
                let supplemental = route.supplemental
                    || progress.directly_acked.contains(event_id)
                    || crate::relay_routing::is_broadcaster(relay);
                match lane {
                    Some(PublicationLane::FirstDirect) if supplemental => None,
                    Some(PublicationLane::Supplemental) if !supplemental => None,
                    _ => Some((key, route, supplemental)),
                }
            })
            .collect();
        candidates.sort_by_key(|(_, route, supplemental)| {
            (
                *supplemental,
                route.attempt.as_ref().map_or(0, |a| a.next_attempt),
                route.order,
            )
        });
        let mut expired = Vec::new();
        let mut work = None;
        for (key @ (event_id, relay), route, _) in candidates {
            // Point lookup, including suppression, before any publication lease.
            let outbox: Option<(String, Option<i64>, Option<i64>)> = sqlx::query_as(
                "SELECT o.signed_event_json,o.published_at,
                 CASE WHEN json_valid(o.signed_event_json)
                   THEN CASE json_extract(o.signed_event_json,'$.kind')
                     WHEN 1 THEN 1 WHEN 10002 THEN 10002 END
                 END
                 FROM message_outbox o WHERE o.event_id=?
                 AND NOT EXISTS(SELECT 1 FROM message_outbox_suppressions s WHERE s.event_id=o.event_id)",
            )
            .bind(event_id)
            .fetch_optional(&self.pool)
            .await?;
            let Some((signed_json, published_at, kind)) = outbox else {
                continue;
            };
            let note_fanout_expired = kind == Some(1)
                && published_at.is_some_and(|published_at| {
                    published_at <= now.saturating_sub(crate::relay_routing::NOTE_FANOUT_SECONDS)
                });
            let relay_list_exhausted = kind == Some(10002)
                && route
                    .attempt
                    .as_ref()
                    .is_some_and(|attempt| attempt.attempt >= MAX_RELAY_LIST_ATTEMPTS);
            if note_fanout_expired || relay_list_exhausted {
                expired.push(key.clone());
                continue;
            }
            let attempt = Attempt {
                event_id: event_id.clone(),
                relay: relay.clone(),
                lease: Uuid::new_v4(),
                attempt: route
                    .attempt
                    .as_ref()
                    .map_or(1, |a| a.attempt.saturating_add(1)),
                next_attempt: now.saturating_add(30),
            };
            let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
            append_event_in_transaction(&mut tx, "nostr_publication_attempt", &attempt).await?;
            tx.commit().await?;
            work = Some(PublicationWork {
                event_id: attempt.event_id,
                signed_json,
                relay: attempt.relay,
                lease: attempt.lease,
                attempt: attempt.attempt,
            });
            break;
        }
        for route in expired {
            progress.routes.remove(&route);
        }
        Ok(work)
    }
    pub async fn finish_publication(
        &self,
        job: &PublicationWork,
        accepted: bool,
        now: i64,
    ) -> Result<()> {
        if now < 0 {
            bail!("invalid publication clock");
        }
        let mut progress = self.publication.lock().await;
        progress.refresh(&self.pool).await?;
        if progress.retired.contains(&job.event_id) {
            return Ok(());
        }
        let Some(route) = progress
            .routes
            .get(&(job.event_id.clone(), job.relay.clone()))
        else {
            // Accepted routes have already left the pending projection.
            if progress
                .plans
                .get(&job.event_id)
                .is_some_and(|r| r.contains(&job.relay))
            {
                return Ok(());
            }
            bail!("publication result has no plan");
        };
        if route.attempt.as_ref().is_none_or(|a| a.lease != job.lease) {
            return Ok(());
        }
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        if accepted {
            append_event_in_transaction(&mut tx,"nostr_publication_ack",&serde_json::json!({"event_id":job.event_id,"relay":job.relay,"accepted_at":now,"broadcaster_acceptance":crate::relay_routing::is_broadcaster(&job.relay)})).await?;
            if !crate::relay_routing::is_broadcaster(&job.relay) {
                sqlx::query("UPDATE message_outbox SET status='published',attempts=attempts+1,last_error=NULL,published_at=? WHERE event_id=? AND status IN ('pending','failed')").bind(now).bind(&job.event_id).execute(&mut *tx).await?;
            }
        } else {
            sqlx::query("UPDATE message_outbox SET attempts=attempts+1,last_error='relay acceptance pending',status=CASE WHEN status='pending' THEN 'failed' ELSE status END WHERE event_id=?").bind(&job.event_id).execute(&mut *tx).await?;
            let retry = Attempt {
                event_id: job.event_id.clone(),
                relay: job.relay.clone(),
                lease: job.lease,
                attempt: job.attempt,
                next_attempt: now.saturating_add(1i64 << job.attempt.min(8)),
            };
            append_event_in_transaction(&mut tx, "nostr_publication_attempt", &retry).await?;
        }
        tx.commit().await?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn first_direct_slots_keep_configured_relay_order_across_reopen() {
        let dir = tempfile::tempdir().unwrap();
        let url = format!("sqlite://{}", dir.path().join("core.db").display());
        let db = LedgerStore::connect(&url).await.unwrap();
        let seq = db.append_event("test", &()).await.unwrap();
        db.enqueue_signed_message(seq, "note", r#"{"kind":1}"#)
            .await
            .unwrap();
        let plan = [
            "wss://preferred.example/".to_owned(),
            "wss://backup.example/".to_owned(),
            "wss://cold.example/".to_owned(),
            "wss://another.example/".to_owned(),
        ];
        db.plan_publication_for_discovery("note", &plan, 100)
            .await
            .unwrap();
        drop(db);

        let db = LedgerStore::connect(&url).await.unwrap();
        for relay in plan.iter().take(3) {
            let job = db
                .reserve_publication_for(101, Some(PublicationLane::FirstDirect))
                .await
                .unwrap()
                .unwrap();
            assert_eq!(&job.relay, relay);
        }
    }

    #[tokio::test]
    async fn discovery_survives_first_ack_and_reopen_without_replacing_the_base_plan() {
        let dir = tempfile::tempdir().unwrap();
        let url = format!("sqlite://{}", dir.path().join("core.db").display());
        let db = LedgerStore::connect(&url).await.unwrap();
        let seq = db.append_event("test", &()).await.unwrap();
        let signed = r#"{"kind":1}"#;
        db.enqueue_signed_message(seq, "note", signed)
            .await
            .unwrap();
        let direct = "wss://direct.example/".to_owned();
        let recipient = "wss://recipient.example/".to_owned();
        db.plan_publication_for_discovery("note", std::slice::from_ref(&direct), 100)
            .await
            .unwrap();
        let first = db.reserve_publication(100).await.unwrap().unwrap();
        assert_eq!(first.relay, direct);
        db.finish_publication(&first, true, 100).await.unwrap();
        drop(db);

        let db = LedgerStore::connect(&url).await.unwrap();
        assert!(db.next_outbox_entry().await.unwrap().is_none());
        assert_eq!(
            db.pending_publication_discovery(101).await.unwrap(),
            Some(("note".into(), signed.into()))
        );
        db.finish_publication_discovery("note", &[direct, recipient.clone()])
            .await
            .unwrap();
        assert!(
            db.pending_publication_discovery(101)
                .await
                .unwrap()
                .is_none()
        );
        let supplemental = db.reserve_publication(101).await.unwrap().unwrap();
        assert_eq!(supplemental.relay, recipient);
        assert_eq!(supplemental.signed_json, signed);
        db.finish_publication(&supplemental, true, 101)
            .await
            .unwrap();
        assert!(db.reserve_publication(101).await.unwrap().is_none());
    }

    #[tokio::test]
    async fn acknowledged_note_fanout_expires_after_reopen() {
        let dir = tempfile::tempdir().unwrap();
        let url = format!("sqlite://{}", dir.path().join("core.db").display());
        let db = LedgerStore::connect(&url).await.unwrap();
        let seq = db.append_event("test", &()).await.unwrap();
        db.enqueue_signed_message(seq, "note", r#"{"kind":1}"#)
            .await
            .unwrap();
        let relays = ["wss://a.example/".into(), "wss://b.example/".into()];
        db.plan_publication("note", &relays).await.unwrap();
        let direct = db.reserve_publication(100).await.unwrap().unwrap();
        db.finish_publication(&direct, true, 100).await.unwrap();
        let within_window = db.reserve_publication(3000).await.unwrap().unwrap();
        assert_ne!(within_window.relay, direct.relay);
        drop(db);
        let db = LedgerStore::connect(&url).await.unwrap();
        assert!(db.reserve_publication(3700).await.unwrap().is_none());
        assert!(db.reserve_publication(3800).await.unwrap().is_none());
        assert!(db.next_outbox_entry().await.unwrap().is_none());
    }

    #[tokio::test]
    async fn operator_retirement_prevents_planning_and_retries_after_reopen() {
        let dir = tempfile::tempdir().unwrap();
        let url = format!("sqlite://{}", dir.path().join("core.db").display());
        let db = LedgerStore::connect(&url).await.unwrap();
        let relays = ["wss://direct.example/".into()];
        for event_id in ["planned", "unplanned"] {
            let seq = db.append_event("test", &()).await.unwrap();
            db.enqueue_signed_message(seq, event_id, "original signed bytes")
                .await
                .unwrap();
        }
        db.plan_publication("planned", &relays).await.unwrap();
        let job = db.reserve_publication(100).await.unwrap().unwrap();
        for event_id in ["planned", "unplanned"] {
            db.append_event(
                "nostr_publication_retired",
                &serde_json::json!({"event_id": event_id, "reason": "operator_queue_clear"}),
            )
            .await
            .unwrap();
        }
        db.finish_publication(&job, true, 100).await.unwrap();
        drop(db);

        let db = LedgerStore::connect(&url).await.unwrap();
        assert!(db.unplanned_publication().await.unwrap().is_none());
        assert!(db.reserve_publication(200).await.unwrap().is_none());
        let retained: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM message_outbox")
            .fetch_one(&db.pool)
            .await
            .unwrap();
        assert_eq!(retained, 2);

        let seq = db.append_event("test", &()).await.unwrap();
        db.enqueue_signed_message(seq, "new", "new signed bytes")
            .await
            .unwrap();
        assert_eq!(
            db.unplanned_publication().await.unwrap().unwrap().event_id,
            "new"
        );
        db.plan_publication("new", &relays).await.unwrap();
        assert_eq!(
            db.reserve_publication(200).await.unwrap().unwrap().event_id,
            "new"
        );
    }

    #[tokio::test]
    async fn acknowledged_relays_survive_restart_while_other_relays_retry_without_starving_new_notes()
     {
        let dir = tempfile::tempdir().unwrap();
        let url = format!("sqlite://{}", dir.path().join("core.db").display());
        let db = LedgerStore::connect(&url).await.unwrap();
        let a = db.append_event("test", &()).await.unwrap();
        db.enqueue_signed_message(a, "event-a", "original signed bytes")
            .await
            .unwrap();
        let relays = vec![
            "wss://direct.example/".into(),
            "wss://sendit.nosflare.com/".into(),
        ];
        db.plan_publication("event-a", &relays).await.unwrap();
        db.plan_publication("event-a", &["wss://different.example/".into()])
            .await
            .unwrap();
        let first = db.reserve_publication(100).await.unwrap().unwrap();
        assert_eq!(first.relay, "wss://direct.example/");
        db.finish_publication(&first, false, 100).await.unwrap();
        let second = db.reserve_publication(100).await.unwrap().unwrap();
        assert!(crate::relay_routing::is_broadcaster(&second.relay));
        db.finish_publication(&second, true, 100).await.unwrap();
        assert!(db.next_outbox_entry().await.unwrap().is_some()); // broadcaster does not satisfy direct relay acceptance
        drop(db);
        let db = LedgerStore::connect(&url).await.unwrap();
        assert!(db.reserve_publication(101).await.unwrap().is_none());
        let b = db.append_event("test", &()).await.unwrap();
        db.enqueue_signed_message(b, "event-b", "other original bytes")
            .await
            .unwrap();
        db.plan_publication("event-b", &relays[..1]).await.unwrap();
        let newer = db.reserve_publication(101).await.unwrap().unwrap();
        assert_eq!(newer.event_id, "event-b");
        db.finish_publication(&newer, true, 101).await.unwrap();
        let retry = db.reserve_publication(103).await.unwrap().unwrap();
        assert_eq!(retry.event_id, "event-a");
        assert_eq!(retry.signed_json, "original signed bytes");
        assert_eq!(retry.relay, "wss://direct.example/");
        db.finish_publication(&retry, true, 103).await.unwrap();
        db.finish_publication(&retry, true, 103).await.unwrap();
        assert!(db.reserve_publication(200).await.unwrap().is_none());
        assert!(db.next_outbox_entry().await.unwrap().is_none());
        assert_eq!(db.feed_credit_sats().await.unwrap(), 0);
        let progress = db.publication.lock().await;
        assert!(progress.routes.is_empty());
        let through = progress.cursor;
        drop(progress);
        db.append_event("overlay_only_fixture", &()).await.unwrap();
        assert!(db.reserve_publication(300).await.unwrap().is_none());
        assert!(db.publication.lock().await.cursor > through);
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RelayMetadataIntent {
    pub author: String,
    pub basis_event_id: String,
    pub created_at: u64,
    pub tags: Vec<Vec<String>>,
    pub source_seq: u64,
}
impl LedgerStore {
    pub async fn relay_metadata_intent(
        &self,
        author: &str,
        basis_event_id: &str,
        tags: Vec<Vec<String>>,
        now: i64,
    ) -> Result<RelayMetadataIntent> {
        use sha2::{Digest as _, Sha256};
        crate::nostr_event::validate_public_key(author)?;
        crate::nostr_event::validate_hex(basis_event_id, 32)?;
        if now <= 0 || tags.len() > 64 {
            bail!("invalid relay metadata intent");
        }
        let identity = hex::encode(Sha256::digest(serde_json::to_vec(&(
            author,
            basis_event_id,
            &tags,
        ))?));
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let old=sqlx::query("SELECT seq,payload_json FROM event_log WHERE event_type='nostr_relay_metadata_intent' AND json_extract(payload_json,'$.identity')=? ORDER BY seq LIMIT 1")
            .bind(&identity).fetch_optional(&mut *tx).await?;
        let intent = if let Some(old) = old {
            let mut saved: RelayMetadataIntent =
                serde_json::from_value(
                    serde_json::from_str::<serde_json::Value>(
                        &old.get::<String, _>("payload_json"),
                    )?["intent"]
                        .clone(),
                )?;
            saved.source_seq = u64::try_from(old.get::<i64, _>("seq"))?;
            saved
        } else {
            let mut value = RelayMetadataIntent {
                author: author.into(),
                basis_event_id: basis_event_id.into(),
                created_at: now as u64,
                tags,
                source_seq: 0,
            };
            value.source_seq = append_event_in_transaction(
                &mut tx,
                "nostr_relay_metadata_intent",
                &serde_json::json!({"identity":identity,"intent":value}),
            )
            .await?;
            value
        };
        tx.commit().await?;
        Ok(intent)
    }
    pub async fn relay_metadata_signed(
        &self,
        intent: &RelayMetadataIntent,
    ) -> Result<Option<crate::nostr_event::VerifiedEvent>> {
        let raw: Option<String> = sqlx::query_scalar(
            "SELECT signed_event_json FROM message_outbox WHERE source_event_seq=?",
        )
        .bind(i64::try_from(intent.source_seq)?)
        .fetch_optional(&self.pool)
        .await?;
        raw.map(|r| crate::nostr_event::VerifiedEvent::from_json(&r))
            .transpose()
    }
    pub async fn retain_relay_metadata(
        &self,
        intent: &RelayMetadataIntent,
        event: &crate::nostr_event::VerifiedEvent,
    ) -> Result<()> {
        let e = event.event();
        if e.kind != 10002
            || e.pubkey != intent.author
            || e.created_at != intent.created_at
            || e.tags != intent.tags
            || !e.content.is_empty()
        {
            bail!("relay metadata signer changed frozen fields");
        }
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let saved:String=sqlx::query_scalar("SELECT payload_json FROM event_log WHERE seq=? AND event_type='nostr_relay_metadata_intent'").bind(i64::try_from(intent.source_seq)?).fetch_one(&mut *tx).await?;
        let saved: serde_json::Value = serde_json::from_str(&saved)?;
        let mut expected = intent.clone();
        expected.source_seq = 0;
        if saved["intent"] != serde_json::to_value(&expected)? {
            bail!("relay metadata intent differs from retained source");
        }
        let raw = serde_json::to_string(e)?;
        sqlx::query("INSERT INTO message_outbox(event_id,signed_event_json,status,source_event_seq) VALUES(?,?,'pending',?) ON CONFLICT(source_event_seq) WHERE source_event_seq IS NOT NULL DO NOTHING")
            .bind(&e.id).bind(&raw).bind(i64::try_from(intent.source_seq)?).execute(&mut *tx).await?;
        let old: String = sqlx::query_scalar(
            "SELECT signed_event_json FROM message_outbox WHERE source_event_seq=?",
        )
        .bind(i64::try_from(intent.source_seq)?)
        .fetch_one(&mut *tx)
        .await?;
        if old != raw {
            bail!("relay metadata signature already frozen");
        }
        tx.commit().await?;
        Ok(())
    }
}

impl LedgerStore {
    /// Reuse the author's already-signed NIP-65 record on each public destination.
    /// Additive metadata routes never rewrite an ordinary message's frozen plan.
    pub async fn route_relay_metadata(
        &self,
        event: &crate::nostr_event::VerifiedEvent,
        relays: &[String],
    ) -> Result<()> {
        if event.event().kind != 10002 {
            bail!("expected signed relay metadata");
        }
        let destinations = crate::relay_routing::public_relays(relays)?;
        let e = event.event();
        let raw = serde_json::to_string(e)?;
        let mut progress = self.publication.lock().await;
        progress.refresh(&self.pool).await?;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let old: Option<String> =
            sqlx::query_scalar("SELECT signed_event_json FROM message_outbox WHERE event_id=?")
                .bind(&e.id)
                .fetch_optional(&mut *tx)
                .await?;
        if let Some(old) = old {
            if old != raw {
                bail!("retained relay metadata bytes differ");
            }
        } else {
            let seq = append_event_in_transaction(
                &mut tx,
                "nostr_relay_metadata_observed",
                &serde_json::json!({"event_id":e.id}),
            )
            .await?;
            sqlx::query("INSERT INTO message_outbox(event_id,signed_event_json,status,source_event_seq) VALUES(?,?,'pending',?)")
                .bind(&e.id).bind(&raw).bind(i64::try_from(seq)?).execute(&mut *tx).await?;
        }
        let previous = progress.plans.get(&e.id).cloned().unwrap_or_default();
        let new: Vec<_> = destinations
            .into_iter()
            .filter(|r| !previous.contains(r))
            .collect();
        if !new.is_empty() {
            append_event_in_transaction(
                &mut tx,
                "nostr_publication_plan_extension",
                &Plan {
                    event_id: e.id.clone(),
                    relays: new,
                    discover_until: None,
                },
            )
            .await?;
        }
        tx.commit().await?;
        Ok(())
    }
}

#[cfg(test)]
mod metadata_tests {
    use super::*;
    #[tokio::test]
    async fn exhausted_relay_list_route_stays_retired_after_reopen() {
        let root = tempfile::tempdir().unwrap();
        let url = format!("sqlite://{}", root.path().join("core.db").display());
        let db = LedgerStore::connect(&url).await.unwrap();
        let signed = crate::nostr_event::VerifiedEvent::verify(crate::nostr_event::test_event(
            1,
            10002,
            100,
            "",
            vec![],
        ))
        .unwrap();
        let failed = "wss://offline.example/".to_owned();
        let healthy = "wss://another.example/".to_owned();
        db.route_relay_metadata(&signed, std::slice::from_ref(&failed))
            .await
            .unwrap();
        let mut now = 100;
        for _ in 0..MAX_RELAY_LIST_ATTEMPTS {
            let job = db.reserve_publication(now).await.unwrap().unwrap();
            assert_eq!(job.relay, failed);
            db.finish_publication(&job, false, now).await.unwrap();
            now += 300;
        }
        drop(db);

        let db = LedgerStore::connect(&url).await.unwrap();
        assert!(db.reserve_publication(now).await.unwrap().is_none());
        assert!(db.unplanned_publication().await.unwrap().is_none());
        db.route_relay_metadata(&signed, &[failed, healthy.clone()])
            .await
            .unwrap();
        let job = db.reserve_publication(now).await.unwrap().unwrap();
        assert_eq!(job.relay, healthy);
        assert_eq!(job.event_id, signed.event().id);
        db.finish_publication(&job, true, now).await.unwrap();
        assert!(db.reserve_publication(now + 300).await.unwrap().is_none());
    }

    #[tokio::test]
    async fn frozen_metadata_and_additive_routes_recover_without_new_signatures_or_paid_effects() {
        let root = tempfile::tempdir().unwrap();
        let url = format!("sqlite://{}", root.path().join("core.db").display());
        let db = LedgerStore::connect(&url).await.unwrap();
        let author = crate::nostr_event::test_event(1, 0, 1, "", vec![]).pubkey;
        let tags = vec![vec![
            "r".into(),
            "wss://storage.example/".into(),
            "write".into(),
        ]];
        let intent = db
            .relay_metadata_intent(&author, &"11".repeat(32), tags.clone(), 100)
            .await
            .unwrap();
        let same = db
            .relay_metadata_intent(&author, &"11".repeat(32), tags.clone(), 200)
            .await
            .unwrap();
        assert_eq!(intent.source_seq, same.source_seq);
        assert_eq!(same.created_at, 100);
        let signed = crate::nostr_event::VerifiedEvent::verify(crate::nostr_event::test_event(
            1, 10002, 100, "", tags,
        ))
        .unwrap();
        db.retain_relay_metadata(&intent, &signed).await.unwrap();
        db.route_relay_metadata(&signed, &["wss://first.example/".into()])
            .await
            .unwrap();
        let first = db.reserve_publication(100).await.unwrap().unwrap();
        db.finish_publication(&first, true, 100).await.unwrap();
        drop(db);
        let db = LedgerStore::connect(&url).await.unwrap();
        assert_eq!(
            db.relay_metadata_signed(&intent)
                .await
                .unwrap()
                .unwrap()
                .event(),
            signed.event()
        );
        db.route_relay_metadata(
            &signed,
            &[
                "wss://first.example/".into(),
                "wss://second.example/".into(),
            ],
        )
        .await
        .unwrap();
        let second = db.reserve_publication(101).await.unwrap().unwrap();
        assert_eq!(second.relay, "wss://second.example/");
        assert_eq!(second.event_id, first.event_id);
        db.finish_publication(&second, true, 101).await.unwrap();
        assert!(db.reserve_publication(200).await.unwrap().is_none());
        assert_eq!(db.feed_credit_sats().await.unwrap(), 0);
        let renderer = crate::presentation::MessageRenderer::embedded().unwrap();
        for event in db.events_after(0, 100).await.unwrap() {
            assert!(
                renderer
                    .render_with_zap(&event, 1000, None)
                    .unwrap()
                    .nostr_content
                    .is_none()
            );
        }
    }
}
