//! Optional presentation task set. The only credential is a pinned NIP-46
//! authentication client, never a project signing key or Strike credential.
use super::{calendar, store::Store};
use crate::{core_bridge::unix::Client, nostr::NakClient};
use anyhow::{Result, bail};
use serde::Deserialize;
use std::{
    path::{Path, PathBuf},
    time::Duration,
};

#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub enabled: bool,
    pub start_after: i64,
    pub poll_millis: u64,
    pub relays: Vec<String>,
    #[serde(default)]
    pub lifecycle: bool,
    #[serde(default = "default_stream_chat")]
    pub stream_chat: bool,
    #[serde(default)]
    pub signer: Option<Signer>,
}
#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Signer {
    pub nak_path: PathBuf,
    pub bunker_pubkey: String,
    pub client_pubkey: String,
    pub bunker_relays: Vec<String>,
}
fn default_stream_chat() -> bool {
    true
}

impl Config {
    pub fn validate(&self, owner: &str) -> Result<()> {
        crate::payout::invoice::receipt_relays(&self.relays)?;
        if self.lifecycle && (!self.enabled || self.signer.is_none()) {
            bail!("lifecycle notices require explicitly enabled messaging and its NIP-46 client");
        }
        if self.start_after < 0 || !(500..=60000).contains(&self.poll_millis) {
            bail!("invalid member messaging activation/poll configuration");
        }
        if let Some(signer) = &self.signer {
            crate::nostr_event::validate_public_key(&signer.client_pubkey)?;
            if signer.bunker_pubkey != owner
                || signer.client_pubkey == owner
                || !signer.nak_path.is_absolute()
            {
                bail!(
                    "member signer must use a distinct pinned NIP-46 client and exact project identity"
                );
            }
            crate::payout::invoice::receipt_relays(&signer.bunker_relays)?;
        }
        Ok(())
    }
    pub(crate) async fn start(
        &self,
        store: Store,
        owner: &str,
        state: &Path,
        core: &Client,
        tasks: &mut tokio::task::JoinSet<()>,
    ) -> Result<()> {
        self.validate(owner)?;
        if !self.enabled {
            return Ok(());
        }
        store.initialize_delivery(owner, self.start_after).await?;
        let nak = if let Some(signer) = &self.signer {
            crate::private_ipc::protected_config(&signer.nak_path)?;
            let key = zeroize::Zeroizing::new(
                crate::secrets::read_systemd_credential("nostr-client-key").await?,
            );
            crate::nostr::validate_client_credential(owner, &signer.client_pubkey, &key)?;
            Some(NakClient::new(
                &crate::config::NostrConfig {
                    nak_path: signer.nak_path.clone(),
                    nak_config_path: state.join("nak"),
                    bunker_pubkey: owner.into(),
                    relays: self.relays.clone(),
                    bunker_relays: Some(signer.bunker_relays.clone()),
                },
                key.to_string(),
            )?)
        } else {
            None
        };
        let millis = self.poll_millis;
        let generator_store = store.clone();
        let generator_owner = owner.to_owned();
        let relays = self.relays.clone();
        let discovery = if nak.is_some() {
            Some(crate::relay_routing::Router::new(&relays)?)
        } else {
            None
        };
        let discover = discovery.is_some();
        tasks.spawn(async move {
            let mut ticks = tokio::time::interval(Duration::from_millis(millis));
            ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                ticks.tick().await;
                let result = async {
                    for _ in 0..16 {
                        let now = calendar::now()?;
                        let queued = if discover {
                            generator_store
                                .queue_next_delivery_for_discovery(&generator_owner, &relays, now)
                                .await?
                        } else {
                            generator_store
                                .queue_next_delivery(&generator_owner, &relays, now)
                                .await?
                        };
                        if !queued {
                            break;
                        }
                    }
                    generator_store
                        .resolve_legacy_delivery(&generator_owner)
                        .await?;
                    anyhow::Ok(())
                }
                .await;
                if result.is_err() {
                    tracing::warn!("member message generation held; frozen source cursor retained");
                }
            }
        });
        if let Some(router) = discovery {
            let routing_store = store.clone();
            let routing_owner = owner.to_owned();
            tasks.spawn(async move {
                let mut ticks = tokio::time::interval(Duration::from_millis(millis));
                ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                loop {
                    ticks.tick().await;
                    let result = async {
                        routing_store
                            .discover_delivery_routes(&routing_owner, &router, calendar::now()?)
                            .await
                    }
                    .await;
                    if result.is_err() {
                        tracing::warn!("optional member relay discovery deferred");
                    }
                }
            });
        }
        let overlay_store = store.clone();
        let overlay_owner = owner.to_owned();
        let overlay_core = core.clone();
        tasks.spawn(async move {
            let mut ticks = tokio::time::interval(Duration::from_millis(millis));
            ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                ticks.tick().await;
                let result = async {
                    if let Some(message) =
                        overlay_store.pending_member_overlay(&overlay_owner).await?
                    {
                        let seq = overlay_core.member_overlay(&message).await?;
                        overlay_store
                            .acknowledge_member_overlay(&message, seq)
                            .await?;
                    }
                    anyhow::Ok(())
                }
                .await;
                if result.is_err() {
                    tracing::warn!("member overlay delivery held; original message retained");
                }
            }
        });
        let feeding_store = store.clone();
        let feeding_owner = owner.to_owned();
        let feeding_core = core.clone();
        tasks.spawn(async move {
            let mut ticks = tokio::time::interval(Duration::from_millis(millis));
            ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                ticks.tick().await;
                let result = async {
                    if let Some(message) = feeding_store
                        .pending_feeding_overlay(&feeding_owner)
                        .await?
                    {
                        let seq = feeding_core.feeding_overlay(&message).await?;
                        feeding_store
                            .acknowledge_feeding_overlay(&message, seq)
                            .await?;
                    }
                    anyhow::Ok(())
                }
                .await;
                if result.is_err() {
                    tracing::warn!("confirmed feeding overlay held; original notice retained");
                }
            }
        });
        if let Some(nak) = nak {
            // Advisory metadata has a separate bounded queue. It cannot hold
            // the note publisher behind relay queries or consume its lease.
            let (metadata, mut advertisements) = tokio::sync::mpsc::channel::<String>(32);
            let metadata_client = nak.clone();
            tasks.spawn(async move {
                while let Some(relay) = advertisements.recv().await {
                    let _ = tokio::time::timeout(
                        Duration::from_secs(15),
                        metadata_client.advertise_on(&relay),
                    )
                    .await;
                }
            });
            let transport = super::delivery_worker::NostrTransport { nak, metadata };
            if self.lifecycle {
                let notices = super::notice_worker::Worker {
                    store: store.clone(),
                    core: core.clone(),
                    transport: transport.clone(),
                    owner: owner.into(),
                };
                tasks.spawn(async move {
                    let mut ticks = tokio::time::interval(Duration::from_millis(millis));
                    ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                    loop {
                        ticks.tick().await;
                        if notices.tick().await.is_err() {
                            tracing::warn!(
                                "broadcast notice delivery held; frozen record retained"
                            );
                        }
                    }
                });
            }
            use super::store::delivery_state::DeliveryLane;
            // An acknowledged note may still attempt fan-out. Give those
            // attempts their own single worker and preserve capacity for first
            // delivery even when all of the optional relays are unresponsive.
            for lane in [DeliveryLane::First, DeliveryLane::Fanout] {
                let worker = super::delivery_worker::Worker {
                    store: store.clone(),
                    core: core.clone(),
                    transport: transport.clone(),
                    owner: owner.into(),
                };
                tasks.spawn(async move {
                    let mut ticks = tokio::time::interval(Duration::from_millis(millis));
                    ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                    loop {
                        ticks.tick().await;
                        if worker.tick_for(lane).await.is_err() {
                            tracing::warn!(
                                "member Nostr delivery held; exact signed events retained"
                            );
                        }
                    }
                });
            }
        }
        Ok(())
    }
}
