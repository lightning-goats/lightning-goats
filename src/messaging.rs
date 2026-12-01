use std::{sync::Arc, time::Duration};

use anyhow::{Context, Result, bail};
use tokio::time::sleep;

use crate::{
    config::RuntimeMode,
    ledger::{LedgerStore, PublicationLane},
    nostr::NakClient,
    presentation::MessageRenderer,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MessageProcessorStep {
    Idle,
    PublicationDisabled { seq: u64 },
    NonPublicSkipped { seq: u64 },
    Enqueued { seq: u64 },
}

pub async fn process_next_message(
    ledger: &LedgerStore,
    nak: Option<&NakClient>,
    renderer: &MessageRenderer,
    threshold_sats: u64,
    mode: RuntimeMode,
) -> Result<MessageProcessorStep> {
    if threshold_sats == 0 {
        bail!("feeder threshold must be greater than zero");
    }
    let cursor = ledger.message_cursor().await?;
    let Some(event) = ledger.events_after(cursor, 1).await?.into_iter().next() else {
        return Ok(MessageProcessorStep::Idle);
    };

    if !mode.nostr_enabled() {
        ledger.advance_message_cursor(event.seq).await?;
        return Ok(MessageProcessorStep::PublicationDisabled { seq: event.seq });
    }

    if !ledger.feeding_announcement_allowed(event.seq).await? {
        ledger.advance_message_cursor(event.seq).await?;
        return Ok(MessageProcessorStep::NonPublicSkipped { seq: event.seq });
    }
    let zap = ledger.verified_zap_attribution(&event).await?;
    let rendered = renderer.render_with_zap(&event, threshold_sats, zap.as_ref())?;
    let Some(content) = rendered.nostr_content else {
        ledger.advance_message_cursor(event.seq).await?;
        return Ok(MessageProcessorStep::NonPublicSkipped { seq: event.seq });
    };

    let nak = nak.context("active messaging requires a configured NIP-46 nak client")?;
    let mut tags = vec![vec!["t".to_owned(), "LightningGoats".to_owned()]];
    if let Some(zap) = &zap {
        if let Some(sender) = zap.sender() {
            tags.push(vec!["p".into(), sender.into()]);
        }
        tags.push(vec!["lightning-goats".into(), zap.identity().into()]);
    }
    let signed = nak.sign_kind1(&content, tags).await.with_context(|| {
        format!(
            "failed signing Nostr message for durable event {}",
            event.seq
        )
    })?;
    let signed_json =
        serde_json::to_string(&signed).context("failed serializing signed outbox event")?;
    ledger
        .enqueue_signed_message(event.seq, &signed.id, &signed_json)
        .await?;
    Ok(MessageProcessorStep::Enqueued { seq: event.seq })
}

pub async fn run_message_processor(
    ledger: LedgerStore,
    nak: Option<NakClient>,
    renderer: MessageRenderer,
    threshold_sats: u64,
    mode: RuntimeMode,
) -> Result<()> {
    loop {
        match process_next_message(&ledger, nak.as_ref(), &renderer, threshold_sats, mode).await {
            Ok(MessageProcessorStep::Idle) => sleep(Duration::from_millis(250)).await,
            Ok(MessageProcessorStep::PublicationDisabled { seq }) => {
                tracing::debug!(
                    seq,
                    mode = mode.as_str(),
                    "Nostr publication disabled for runtime mode"
                );
            }
            Ok(MessageProcessorStep::NonPublicSkipped { seq }) => {
                tracing::debug!(
                    seq,
                    "durable event is overlay-only or has no Phase 1 public message"
                );
            }
            Ok(MessageProcessorStep::Enqueued { seq }) => {
                tracing::info!(seq, "signed Nostr event committed to durable outbox");
            }
            Err(error) => {
                tracing::error!(%error, "Nostr message processing failed; source cursor preserved");
                sleep(Duration::from_secs(5)).await;
            }
        }
    }
}

pub trait PublicationTransport {
    fn publish(
        &self,
        event: &crate::nostr_event::VerifiedEvent,
        relay: &str,
    ) -> impl std::future::Future<Output = Result<()>> + Send;
}
pub struct ProtocolTransport;
impl PublicationTransport for ProtocolTransport {
    async fn publish(&self, event: &crate::nostr_event::VerifiedEvent, relay: &str) -> Result<()> {
        crate::zap_receipts::publish_protocol_event(event, relay).await
    }
}
pub async fn run_outbox_publisher(ledger: LedgerStore, nak: NakClient) -> Result<()> {
    let base = nak.publication_relays().to_vec();
    let router = crate::relay_routing::Router::new(&base)?;
    run_publication_worker(ledger, nak, router, base, ProtocolTransport).await
}
/// Dependency-injected transport permits isolated protocol qualification. The
/// production entry point always uses pinned public networking above.
pub async fn run_publication_worker<
    Q: crate::cyberherd::relay::Query + Send + Sync,
    T: PublicationTransport + Send + Sync + 'static,
>(
    ledger: LedgerStore,
    nak: NakClient,
    router: crate::relay_routing::Router<Q>,
    base: Vec<String>,
    transport: T,
) -> Result<()> {
    let transport = Arc::new(transport);
    tokio::try_join!(
        publish_routes(&ledger, &nak, Some(&base), transport.clone()),
        publish_routes(&ledger, &nak, None, transport),
        discover_optional_routes(&ledger, &nak, &router, &base)
    )?;
    Ok(())
}

async fn publish_routes<T: PublicationTransport + Send + Sync + 'static>(
    ledger: &LedgerStore,
    nak: &NakClient,
    base: Option<&[String]>,
    transport: Arc<T>,
) -> Result<()> {
    // Optional routes share one slot. A stalled tail cannot fill the slots
    // reserved for a note that has yet to reach any configured direct relay.
    let (lane, concurrency) = if base.is_some() {
        (PublicationLane::FirstDirect, 3)
    } else {
        (PublicationLane::Supplemental, 1)
    };
    let mut publications = tokio::task::JoinSet::new();
    loop {
        if let Some(base) = base
            && let Some(entry) = ledger.unplanned_publication().await?
        {
            match crate::nostr_event::VerifiedEvent::from_json(&entry.signed_event_json) {
                Ok(event)
                    if event.event().id == entry.event_id
                        && event.event().pubkey == nak.project_pubkey()
                        && matches!(event.event().kind, 1 | 10002) =>
                {
                    ledger
                        .plan_publication_for_discovery(
                            &entry.event_id,
                            base,
                            crate::cyberherd::calendar::now()?,
                        )
                        .await?;
                }
                _ => {
                    ledger.hold_invalid_publication(&entry.event_id).await?;
                    tracing::warn!(
                        event_id = %entry.event_id,
                        "invalid signed event retained for inspection"
                    );
                    continue;
                }
            }
        }
        while publications.len() < concurrency {
            let Some(job) = ledger
                .reserve_publication_for(crate::cyberherd::calendar::now()?, Some(lane))
                .await?
            else {
                break;
            };
            let transport = transport.clone();
            let project = nak.project_pubkey().to_owned();
            publications.spawn(async move {
                let accepted = match crate::nostr_event::VerifiedEvent::from_json(&job.signed_json)
                {
                    Ok(event)
                        if event.event().id == job.event_id && event.event().pubkey == project =>
                    {
                        transport.publish(&event, &job.relay).await.is_ok()
                    }
                    _ => false,
                };
                (job, accepted)
            });
        }
        if publications.is_empty() {
            sleep(Duration::from_millis(100)).await;
        } else if let Ok(Some(Ok((job, accepted)))) =
            tokio::time::timeout(Duration::from_millis(100), publications.join_next()).await
        {
            ledger
                .finish_publication(&job, accepted, crate::cyberherd::calendar::now()?)
                .await?;
        }
    }
}

async fn discover_optional_routes<Q: crate::cyberherd::relay::Query>(
    ledger: &LedgerStore,
    nak: &NakClient,
    router: &crate::relay_routing::Router<Q>,
    base: &[String],
) -> Result<()> {
    let mut metadata_checked = None;
    let mut author_metadata = None;
    loop {
        let now = crate::cyberherd::calendar::now()?;
        let result = async {
            if metadata_checked.is_none_or(|checked: i64| now.saturating_sub(checked) >= 900) {
                metadata_checked = Some(now);
                match advertise_relay_list(ledger, nak, router, now).await {
                    Ok(event) => author_metadata = Some(event),
                    Err(_) => tracing::warn!("relay-list advertisement retained for retry"),
                }
            }
            let Some((id, raw)) = ledger.pending_publication_discovery(now).await? else {
                return Ok(false);
            };
            let event = crate::nostr_event::VerifiedEvent::from_json(&raw)?;
            let relays = router
                .public_interaction_relays(
                    nak.project_pubkey(),
                    &event.event().content,
                    &event.event().tags,
                    base,
                    now,
                )
                .await;
            // A failed optional lookup cannot strand this note or future work.
            // Finish the lookup with the base plan if discovery was unavailable.
            let relays = relays.unwrap_or_else(|_| base.to_vec());
            ledger.finish_publication_discovery(&id, &relays).await?;
            if event.event().kind != 10002
                && let Some(metadata) = &author_metadata
            {
                ledger.route_relay_metadata(metadata, &relays).await?;
            }
            anyhow::Ok(true)
        }
        .await;
        match result {
            Ok(true) => {}
            Ok(false) => sleep(Duration::from_millis(250)).await,
            Err(error) => {
                tracing::warn!(%error, "optional relay discovery deferred");
                sleep(Duration::from_secs(1)).await;
            }
        }
    }
}

async fn advertise_relay_list<Q: crate::cyberherd::relay::Query>(
    ledger: &LedgerStore,
    nak: &NakClient,
    router: &crate::relay_routing::Router<Q>,
    now: i64,
) -> Result<crate::nostr_event::VerifiedEvent> {
    let lists = router.lists(&[nak.project_pubkey().into()], now).await?;
    // Missing metadata never authorizes erasing the author's existing read policy.
    let current = lists
        .get(nak.project_pubkey())
        .context("project relay list unavailable")?;
    if current.event().event().created_at >= now as u64 {
        return Ok(current.event().clone());
    }
    let Some(tags) =
        crate::relay_routing::advertised_write_tags(Some(current), nak.publication_relays())?
    else {
        return Ok(current.event().clone());
    };
    let intent = ledger
        .relay_metadata_intent(nak.project_pubkey(), &current.event().event().id, tags, now)
        .await?;
    if ledger.relay_metadata_signed(&intent).await?.is_none() {
        let signed = nak
            .sign_protocol_event(10002, intent.created_at, "", intent.tags.clone())
            .await?;
        ledger.retain_relay_metadata(&intent, &signed).await?;
    }
    ledger
        .relay_metadata_signed(&intent)
        .await?
        .context("relay metadata signature absent")
}

#[cfg(test)]
mod tests {
    use serde_json::json;
    use tempfile::TempDir;

    use super::*;

    async fn store() -> (TempDir, LedgerStore) {
        let directory = TempDir::new().unwrap();
        let path = directory.path().join("lightning-goats.db");
        let store = LedgerStore::connect(&format!("sqlite://{}", path.display()))
            .await
            .unwrap();
        (directory, store)
    }

    #[tokio::test]
    async fn shadow_mode_advances_cursor_without_signing_or_outbox() {
        let (_directory, store) = store().await;
        store
            .append_event(
                "payment_received",
                &json!({
                    "amount_sats": 100,
                    "feed_credit_sats": 100,
                    "address_user": "herd"
                }),
            )
            .await
            .unwrap();
        let renderer = MessageRenderer::embedded().unwrap();

        assert_eq!(
            process_next_message(&store, None, &renderer, 1_000, RuntimeMode::Shadow)
                .await
                .unwrap(),
            MessageProcessorStep::PublicationDisabled { seq: 1 }
        );
        assert_eq!(store.message_cursor().await.unwrap(), 1);
        assert!(store.next_outbox_entry().await.unwrap().is_none());
    }

    #[tokio::test]
    async fn canary_mode_advances_cursor_without_signing_or_outbox() {
        let (_directory, store) = store().await;
        store
            .append_event(
                "payment_received",
                &json!({
                    "amount_sats": 100,
                    "feed_credit_sats": 100,
                    "address_user": "herd"
                }),
            )
            .await
            .unwrap();
        let renderer = MessageRenderer::embedded().unwrap();

        assert_eq!(
            process_next_message(&store, None, &renderer, 1_000, RuntimeMode::Canary)
                .await
                .unwrap(),
            MessageProcessorStep::PublicationDisabled { seq: 1 }
        );
        assert_eq!(store.message_cursor().await.unwrap(), 1);
        assert!(store.next_outbox_entry().await.unwrap().is_none());
    }

    #[tokio::test]
    async fn active_overlay_only_event_advances_without_nostr_client() {
        let (_directory, store) = store().await;
        store
            .append_event("interface_info", &json!({}))
            .await
            .unwrap();
        let renderer = MessageRenderer::embedded().unwrap();

        assert_eq!(
            process_next_message(&store, None, &renderer, 1_000, RuntimeMode::Active)
                .await
                .unwrap(),
            MessageProcessorStep::NonPublicSkipped { seq: 1 }
        );
        assert_eq!(store.message_cursor().await.unwrap(), 1);
        assert!(store.next_outbox_entry().await.unwrap().is_none());
    }

    struct StalledDiscovery;
    impl crate::cyberherd::relay::Query for StalledDiscovery {
        async fn query<'a>(
            &'a self,
            _filters: &'a [crate::cyberherd::relay::Filter],
        ) -> Result<crate::cyberherd::relay::ReadBatch> {
            std::future::pending().await
        }
    }

    struct DirectAck;
    impl PublicationTransport for DirectAck {
        async fn publish(
            &self,
            _event: &crate::nostr_event::VerifiedEvent,
            relay: &str,
        ) -> Result<()> {
            assert_eq!(relay, "wss://direct.example/");
            Ok(())
        }
    }

    struct StalledFanout(Arc<std::sync::atomic::AtomicUsize>);
    impl PublicationTransport for StalledFanout {
        async fn publish(
            &self,
            _event: &crate::nostr_event::VerifiedEvent,
            relay: &str,
        ) -> Result<()> {
            if relay == "wss://direct.example/" {
                return Ok(());
            }
            self.0.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
            std::future::pending().await
        }
    }

    #[tokio::test]
    async fn old_fanout_cannot_occupy_first_direct_capacity() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        let (_directory, ledger) = store().await;
        let base = vec!["wss://direct.example/".to_owned()];
        let plan = [base[0].clone(), "wss://optional.example/".to_owned()];
        let now = crate::cyberherd::calendar::now().unwrap();
        for index in 0..4 {
            let seq = ledger.append_event("test", &()).await.unwrap();
            let event = crate::nostr_event::test_event(1, 1, 100 + index, "old note", vec![]);
            ledger
                .enqueue_signed_message(seq, &event.id, &serde_json::to_string(&event).unwrap())
                .await
                .unwrap();
            ledger.plan_publication(&event.id, &plan).await.unwrap();
            let direct = ledger.reserve_publication(now).await.unwrap().unwrap();
            assert_eq!(direct.event_id, event.id);
            assert_eq!(direct.relay, base[0]);
            ledger.finish_publication(&direct, true, now).await.unwrap();
        }

        let note = crate::nostr_event::test_event(1, 1, 200, "new note", vec![]);
        let nak = NakClient::new(
            &crate::config::NostrConfig {
                nak_path: "/unused/nak".into(),
                nak_config_path: "/unused".into(),
                bunker_pubkey: note.pubkey.clone(),
                relays: base.clone(),
                bunker_relays: None,
            },
            "unused-synthetic-client".into(),
        )
        .unwrap();
        let count = Arc::new(AtomicUsize::new(0));
        let publisher = tokio::spawn(run_publication_worker(
            ledger.clone(),
            nak,
            crate::relay_routing::Router::with_source(StalledDiscovery).unwrap(),
            base,
            StalledFanout(count.clone()),
        ));

        tokio::time::timeout(Duration::from_secs(3), async {
            while count.load(Ordering::Relaxed) == 0 {
                sleep(Duration::from_millis(20)).await;
            }
            let seq = ledger.append_event("test", &()).await.unwrap();
            ledger
                .enqueue_signed_message(seq, &note.id, &serde_json::to_string(&note).unwrap())
                .await
                .unwrap();
            while ledger.next_outbox_entry().await.unwrap().is_some() {
                sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .expect("a new note must get a direct ACK while older relay fan-out stalls");
        assert_eq!(count.load(Ordering::Relaxed), 1);
        publisher.abort();
    }

    #[tokio::test]
    async fn core_note_gets_a_direct_ack_through_stalled_discovery_and_invalid_predecessor() {
        let (_directory, ledger) = store().await;
        let invalid = ledger.append_event("test", &()).await.unwrap();
        ledger
            .enqueue_signed_message(invalid, "broken", "invalid bytes")
            .await
            .unwrap();
        let seq = ledger.append_event("test", &()).await.unwrap();
        let note = crate::nostr_event::test_event(1, 1, 100, "signed fixture", vec![]);
        ledger
            .enqueue_signed_message(seq, &note.id, &serde_json::to_string(&note).unwrap())
            .await
            .unwrap();
        let relays = vec!["wss://direct.example/".to_owned()];
        let nak = NakClient::new(
            &crate::config::NostrConfig {
                nak_path: "/unused/nak".into(),
                nak_config_path: "/unused".into(),
                bunker_pubkey: note.pubkey,
                relays: relays.clone(),
                bunker_relays: None,
            },
            "unused-synthetic-client".into(),
        )
        .unwrap();
        let publisher = tokio::spawn(run_publication_worker(
            ledger.clone(),
            nak,
            crate::relay_routing::Router::with_source(StalledDiscovery).unwrap(),
            relays,
            DirectAck,
        ));

        tokio::time::timeout(Duration::from_secs(3), async {
            loop {
                let events = ledger.events_after(seq, 32).await.unwrap();
                if events
                    .iter()
                    .any(|event| event.event_type == "nostr_publication_ack")
                {
                    break;
                }
                sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .expect("direct ACK must commit while discovery stays stalled");
        assert!(ledger.unplanned_publication().await.unwrap().is_none());
        publisher.abort();
    }
}
