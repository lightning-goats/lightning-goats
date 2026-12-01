//! Independent protocol-receipt delivery. Its outages cannot undo settlement,
//! block the feeder or manufacture membership; retries use exact stored bytes.
use std::time::Duration;

use anyhow::{Context, Result, bail};
use futures_util::{SinkExt, StreamExt, future::BoxFuture, stream::FuturesUnordered};
use tokio::time::timeout;
use tokio_tungstenite::tungstenite::Message;

use crate::{
    ledger::LedgerStore,
    messaging::{ProtocolTransport, PublicationTransport},
    nostr::NakClient,
    nostr_event::VerifiedEvent,
};

pub async fn publish_protocol_event(event: &VerifiedEvent, relay: &str) -> Result<()> {
    if !matches!(event.event().kind, 1 | 1311 | 9735 | 10002) {
        bail!("this event kind cannot be published by the protocol outbox");
    }
    let mut socket = crate::public_network::connect_relay(relay).await?;
    let wire = serde_json::json!(["EVENT", event.event()]).to_string();
    timeout(Duration::from_secs(8), async {
        socket.send(Message::Text(wire.into())).await?;
        for _ in 0..32 {
            let message = socket
                .next()
                .await
                .context("relay closed before acknowledging the stored event")??;
            match message {
                Message::Text(text) => {
                    let value: serde_json::Value =
                        serde_json::from_str(&text).context("invalid relay protocol response")?;
                    if value[0] == "OK" && value[1] == event.event().id {
                        if value[2] == true {
                            return Ok(());
                        }
                        bail!("relay rejected the stored signed event");
                    }
                }
                Message::Ping(bytes) => socket.send(Message::Pong(bytes)).await?,
                Message::Close(_) => bail!("relay closed before acknowledgement"),
                _ => {}
            }
        }
        bail!("relay exceeded the acknowledgement message bound")
    })
    .await
    .context("relay acknowledgement deadline exceeded")??;
    let _ = timeout(Duration::from_millis(500), socket.close(None)).await;
    Ok(())
}

pub async fn receipt_step(ledger: &LedgerStore, nak: &NakClient) -> Result<bool> {
    receipt_step_for(ledger, nak, None).await
}

async fn receipt_step_for(
    ledger: &LedgerStore,
    nak: &NakClient,
    follow_up: Option<bool>,
) -> Result<bool> {
    let Some(job) = ledger.reserve_zap_receipt_for(follow_up).await? else {
        return Ok(false);
    };
    let signed = if let Some(json) = &job.signed_json {
        match VerifiedEvent::from_json(json) {
            Ok(event) => event,
            Err(_) => {
                ledger.finish_zap_receipt_step(&job, false, true).await?;
                bail!("persisted zap receipt failed verification; it will not be replaced");
            }
        }
    } else {
        match nak.sign_zap_receipt(&job).await {
            Ok(event) => {
                let stored = ledger.save_signed_zap_receipt(&job, &event).await?;
                VerifiedEvent::from_json(&stored)?
            }
            Err(_) => {
                ledger.finish_zap_receipt_step(&job, false, true).await?;
                bail!("zap receipt signing failed; immutable intent retained for retry");
            }
        }
    };
    if signed.event().kind != 9735
        || signed.event().pubkey != job.request.receipt_signer()
        || signed.event().created_at != job.paid_at
        || !signed.event().content.is_empty()
        || signed.event().tags != job.request.receipt_tags(&job.invoice)?
    {
        ledger.finish_zap_receipt_step(&job, false, true).await?;
        bail!("persisted zap receipt differs from its authoritative settlement intent");
    }
    let relays = if follow_up == Some(true) {
        vec![job.relay.clone()]
    } else {
        ledger.due_zap_receipt_relays(&job).await?
    };
    let outcomes = publish_until_ack(&ProtocolTransport, &signed, relays).await;
    ledger.finish_zap_receipt_relays(&job, &outcomes).await?;
    if !outcomes.iter().any(|(_, published)| *published) {
        bail!("zap receipt relay delivery failed; exact signed bytes retained");
    }
    Ok(true)
}

async fn publish_until_ack<T: PublicationTransport + Sync>(
    transport: &T,
    event: &VerifiedEvent,
    relays: Vec<String>,
) -> Vec<(String, bool)> {
    let mut attempts = FuturesUnordered::<BoxFuture<'_, (String, bool)>>::new();
    for relay in relays {
        attempts.push(Box::pin(async move {
            let accepted = transport.publish(event, &relay).await.is_ok();
            (relay, accepted)
        }));
    }
    let mut outcomes = Vec::new();
    while let Some((relay, accepted)) = attempts.next().await {
        outcomes.push((relay, accepted));
        if accepted {
            break;
        }
    }
    outcomes
}

async fn run_lane(ledger: &LedgerStore, nak: &NakClient, follow_up: bool) {
    loop {
        match receipt_step_for(ledger, nak, Some(follow_up)).await {
            Ok(true) => continue,
            Ok(false) => {}
            Err(error) => {
                tracing::warn!(%error, "zap receipt delivery deferred; settlement is unaffected");
            }
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}

pub async fn run_receipt_worker(ledger: LedgerStore, nak: NakClient) -> Result<()> {
    tokio::join!(
        run_lane(&ledger, &nak, false),
        run_lane(&ledger, &nak, true)
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::nostr_event::test_event;

    struct StalledFirstRelay;
    impl PublicationTransport for StalledFirstRelay {
        async fn publish(&self, event: &VerifiedEvent, relay: &str) -> Result<()> {
            assert_eq!(event.event().kind, 9735);
            if relay == "wss://slow.example/" {
                return std::future::pending().await;
            }
            Ok(())
        }
    }

    #[tokio::test]
    async fn first_zap_ack_can_finish_while_another_receipt_relay_stalls() {
        let receipt = VerifiedEvent::verify(test_event(1, 9735, 100, "", vec![])).unwrap();
        let outcomes = timeout(
            Duration::from_secs(2),
            publish_until_ack(
                &StalledFirstRelay,
                &receipt,
                vec!["wss://slow.example/".into(), "wss://ready.example/".into()],
            ),
        )
        .await
        .expect("a slow relay must not hold a healthy relay acknowledgment");
        assert_eq!(outcomes, vec![("wss://ready.example/".into(), true)]);
    }

    #[tokio::test]
    async fn zap_requests_are_rejected_before_any_relay_connection() {
        let request = VerifiedEvent::verify(test_event(1, 9734, 100, "", vec![])).unwrap();
        let error = publish_protocol_event(&request, "wss://10.8.0.6/")
            .await
            .unwrap_err();
        assert!(error.to_string().contains("cannot be published"));
    }
}
