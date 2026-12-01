//! NIP-46 signs frozen fields; only an actual matching relay OK creates a
//! joining receipt. Pause/public-mode observations are refreshed before I/O.
use super::{
    calendar,
    store::{
        Store,
        delivery_state::{DeliveryLane, Job, Unsigned},
    },
};
use crate::{
    core_bridge::{Availability, unix::Client},
    nostr::NakClient,
    nostr_event::VerifiedEvent,
};
use anyhow::{Result, bail};
use futures_util::{StreamExt, future::BoxFuture, stream::FuturesUnordered};

#[cfg(test)]
#[path = "delivery_tests.rs"]
mod tests;

pub(crate) struct RelayAck {
    event_id: String,
    relay: String,
    at: i64,
}
impl RelayAck {
    #[cfg(test)]
    pub(crate) fn synthetic(event: &VerifiedEvent, relay: &str) -> Self {
        Self {
            event_id: event.event().id.clone(),
            relay: relay.into(),
            at: calendar::now().unwrap(),
        }
    }
    pub(crate) fn check(&self, event: &VerifiedEvent, relay: &str) -> Result<()> {
        if self.event_id != event.event().id
            || self.relay != relay
            || self.at < i64::try_from(event.event().created_at)?
        {
            bail!("relay acknowledgement does not match frozen event");
        }
        Ok(())
    }
    pub(crate) fn at(&self) -> i64 {
        self.at
    }
}
pub(crate) trait Transport: Sync {
    fn after_ack(&self, _relay: &str) {}
    fn sign(
        &self,
        unsigned: &Unsigned,
    ) -> impl std::future::Future<Output = Result<VerifiedEvent>> + Send;
    fn publish(
        &self,
        event: &VerifiedEvent,
        relay: &str,
    ) -> impl std::future::Future<Output = Result<RelayAck>> + Send;
}
#[derive(Clone)]
pub(crate) struct NostrTransport {
    pub nak: NakClient,
    pub metadata: tokio::sync::mpsc::Sender<String>,
}
impl Transport for NostrTransport {
    fn after_ack(&self, relay: &str) {
        let _ = self.metadata.try_send(relay.to_owned());
    }
    async fn sign(&self, unsigned: &Unsigned) -> Result<VerifiedEvent> {
        self.nak
            .sign_protocol_event(
                unsigned.kind,
                unsigned.created_at,
                &unsigned.content,
                unsigned.tags.clone(),
            )
            .await
    }
    async fn publish(&self, event: &VerifiedEvent, relay: &str) -> Result<RelayAck> {
        crate::zap_receipts::publish_protocol_event(event, relay).await?;
        Ok(RelayAck {
            event_id: event.event().id.clone(),
            relay: relay.into(),
            at: calendar::now()?,
        })
    }
}
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Step {
    Idle,
    Waiting,
    Published,
}
pub(crate) struct Worker<T> {
    pub store: Store,
    pub core: Client,
    pub transport: T,
    pub owner: String,
}
impl<T: Transport> Worker<T> {
    #[cfg(test)]
    pub async fn tick(&self) -> Result<Step> {
        self.tick_for(DeliveryLane::All).await
    }

    pub async fn tick_for(&self, lane: DeliveryLane) -> Result<Step> {
        let Some(mut job) = self
            .store
            .reserve_delivery_for(&self.owner, calendar::now()?, lane)
            .await?
        else {
            return Ok(Step::Idle);
        };
        let result = self.deliver(&mut job).await;
        match result {
            Ok(Some(ack)) => {
                self.store
                    .finish_delivery(&job, Some(&ack), calendar::now()?)
                    .await?;
                self.transport.after_ack(&job.relay);
                Ok(Step::Published)
            }
            Ok(None) => {
                self.store
                    .finish_delivery(&job, None, calendar::now()?)
                    .await?;
                Ok(Step::Waiting)
            }
            Err(_) => {
                self.store
                    .finish_delivery(&job, None, calendar::now()?)
                    .await?;
                bail!("member publication held; exact intent and signed bytes retained")
            }
        }
    }
    async fn deliver(&self, job: &mut Job) -> Result<Option<RelayAck>> {
        // Idle/backoff work does not consume the core's bounded IPC admission.
        // Once selected, fresh permission still precedes signing and publication.
        if job.signed.is_none() && !permitted(&self.core, job.feeding).await? {
            return Ok(None);
        }
        let raw = match &job.signed {
            Some(raw) => raw.clone(),
            None => {
                let event = self.transport.sign(&job.unsigned).await.inspect_err(|_| {
                    tracing::warn!(
                        kind = job.unsigned.kind,
                        confirmed_feeding = job.feeding,
                        "Nostr signer could not sign frozen announcement"
                    );
                })?;
                self.store.save_delivery_signature(job, &event).await?
            }
        };
        let event = VerifiedEvent::from_json(&raw)?;
        job.unsigned.validate_signed(&event)?;
        if event.event().kind == 1311 && !self.store.stream_chat {
            return Ok(None);
        }
        // A failing first relay must not starve other frozen destinations.
        // Keep one signature and a bounded attempt within the 300-second lease.
        tokio::time::timeout(std::time::Duration::from_secs(180), async {
            for (index, relays) in relay_batches(&job.remaining_relays).into_iter().enumerate() {
                if index > 0 {
                    // Respect this role's one-token-per-second read admission.
                    tokio::time::sleep(std::time::Duration::from_secs(1)).await;
                }
                if !permitted(&self.core, job.feeding).await? {
                    return Ok(None);
                }
                if let Some((relay, ack)) = first_relay_ack(&self.transport, &event, relays).await {
                    job.relay = relay;
                    return Ok(Some(ack));
                }
            }
            tracing::warn!(
                event_id = %event.event().id,
                remaining_relays = job.remaining_relays.len(),
                "No remaining relay acknowledged signed announcement"
            );
            bail!("no eligible relay acknowledged the frozen event")
        })
        .await?
    }
}
const RELAYS_PER_BATCH: usize = 8;

/// A write-only broadcaster's response cannot stand in for direct acceptance.
/// Keep it in its own batch, after eligible direct destinations.
pub(crate) fn relay_batches(relays: &[String]) -> Vec<Vec<String>> {
    let (direct, broadcaster): (Vec<_>, Vec<_>) = relays
        .iter()
        .cloned()
        .partition(|relay| !crate::relay_routing::is_broadcaster(relay));
    let mut batches = Vec::new();
    for destinations in [direct, broadcaster] {
        let mut destinations = destinations.into_iter();
        loop {
            let batch: Vec<_> = destinations.by_ref().take(RELAYS_PER_BATCH).collect();
            if batch.is_empty() {
                break;
            }
            batches.push(batch);
        }
    }
    batches
}

pub(crate) async fn first_relay_ack<T: Transport>(
    transport: &T,
    event: &VerifiedEvent,
    relays: Vec<String>,
) -> Option<(String, RelayAck)> {
    let mut attempts = FuturesUnordered::<BoxFuture<'_, Option<(String, RelayAck)>>>::new();
    for relay in relays {
        attempts.push(Box::pin(async move {
            let ack = transport.publish(event, &relay).await.ok()?;
            ack.check(event, &relay).ok()?;
            Some((relay, ack))
        }));
    }
    while let Some(result) = attempts.next().await {
        if result.is_some() {
            return result;
        }
    }
    None
}

async fn permitted(core: &Client, confirmed_feeding: bool) -> Result<bool> {
    let state = core.safety().await?;
    Ok(state.nostr_enabled
        && (confirmed_feeding
            || state.current_availability(calendar::now()?) == Availability::Ready))
}
