use std::{
    ffi::OsStr,
    path::PathBuf,
    process::Stdio,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use anyhow::{Context, Result, bail};
use reqwest::Url;
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    process::Command,
    time::timeout,
};
use zeroize::{Zeroize, Zeroizing};

use crate::{config::NostrConfig, secrets::read_systemd_credential};

const NAK_TIMEOUT: Duration = Duration::from_secs(45);
const NAK_CLEANUP_TIMEOUT: Duration = Duration::from_secs(5);
const MAX_NAK_INPUT: usize = 64 * 1024;
const MAX_NAK_STDOUT: usize = 64 * 1024;
const MAX_NAK_STDERR: usize = 8 * 1024;
const PUBLISH_DUMMY_SECRET: &str = "01";

pub(crate) fn validate_client_credential(owner: &str, client: &str, key: &str) -> Result<()> {
    let bytes = Zeroizing::new(
        hex::decode(key).map_err(|_| anyhow::anyhow!("NIP-46 client credential must be hex"))?,
    );
    let mut secret = bitcoin::secp256k1::SecretKey::from_slice(&bytes)
        .map_err(|_| anyhow::anyhow!("invalid NIP-46 client credential"))?;
    let public = bitcoin::secp256k1::PublicKey::from_secret_key(
        &bitcoin::secp256k1::Secp256k1::new(),
        &secret,
    )
    .x_only_public_key()
    .0
    .to_string();
    secret.non_secure_erase();
    if public != client || public == owner {
        bail!("credential must match the pinned NIP-46 client, distinct from project identity");
    }
    Ok(())
}

#[derive(Clone)]
pub struct NakClient {
    nak_path: PathBuf,
    nak_config_path: PathBuf,
    protocol_bunkers: Arc<Vec<String>>,
    preferred_bunker: Arc<AtomicUsize>,
    project_pubkey: String,
    client_key: Arc<Zeroizing<String>>,
    relays: Vec<String>,
    signing_lock: Arc<tokio::sync::Mutex<()>>,
    relay_router: Arc<tokio::sync::Mutex<Option<Arc<crate::relay_routing::Router>>>>,
}

pub use lightning_goats_nostr_event::SignedNostrEvent;

impl NakClient {
    pub fn project_pubkey(&self) -> &str {
        &self.project_pubkey
    }
    pub fn publication_relays(&self) -> &[String] {
        &self.relays
    }

    /// Typed protocol callers freeze all unsigned fields before signing. Native
    /// verification prevents a signer/tool response from changing that intent.
    pub(crate) async fn sign_protocol_event(
        &self,
        kind: u64,
        created_at: u64,
        content: &str,
        tags: Vec<Vec<String>>,
    ) -> Result<crate::nostr_event::VerifiedEvent> {
        if !matches!(kind, 1 | 1311 | 9321 | 9734 | 9735 | 10002)
            || created_at > i64::MAX as u64
            || content.len() > 32_768
            || tags.len() > 1024
            || tags.iter().any(|tag| {
                tag.is_empty() || tag.len() > 32 || tag.iter().any(|value| value.len() > 8192)
            })
        {
            bail!("unsupported or oversized protocol signing intent");
        }
        let _signing_guard = self.signing_lock.lock().await;
        tokio::fs::create_dir_all(&self.nak_config_path).await?;
        let partial =
            serde_json::json!({"kind":kind,"created_at":created_at,"content":content,"tags":tags})
                .to_string();
        let (output, relay) = self
            .run_protocol_signer(&partial, NAK_TIMEOUT, Duration::from_secs(15))
            .await?;
        // Malformed helper output can contain a credential. Never include that
        // output or its deserialization error in logs or returned diagnostics.
        let event: SignedNostrEvent = serde_json::from_str(output.trim())
            .map_err(|_| anyhow::anyhow!("remote signer returned malformed protocol event"))?;
        if event.pubkey != self.project_pubkey
            || event.kind != kind
            || event.created_at != created_at
            || event.content != content
            || event.tags != tags
        {
            bail!("remote signer changed the frozen protocol intent");
        }
        let event = crate::nostr_event::VerifiedEvent::verify(event)
            .map_err(|_| anyhow::anyhow!("remote signer returned an invalid protocol signature"))?;
        self.preferred_bunker.store(relay, Ordering::Relaxed);
        Ok(event)
    }

    /// Some helpers wait for every relay in a bunker URI to connect. Give each
    /// attempt exactly one configured relay and the same frozen unsigned bytes.
    /// Transport failure can fall back; malformed or mutated signer output is
    /// still rejected by the caller without retrying around its validation.
    async fn run_protocol_signer(
        &self,
        partial: &str,
        total: Duration,
        per_relay: Duration,
    ) -> Result<(String, usize)> {
        let start = tokio::time::Instant::now();
        let count = self.protocol_bunkers.len();
        let first = self.preferred_bunker.load(Ordering::Relaxed) % count;
        let mut last_error = None;
        for offset in 0..count {
            let remaining = total.saturating_sub(start.elapsed() + NAK_CLEANUP_TIMEOUT);
            if remaining.is_zero() {
                break;
            }
            let index = (first + offset) % count;
            let limit = if count == 1 {
                remaining
            } else {
                remaining.min(per_relay)
            };
            match self
                .run_nak_with_timeout(
                    [OsStr::new("event")],
                    partial,
                    Some((&self.protocol_bunkers[index], self.client_key.as_str())),
                    limit,
                )
                .await
            {
                Ok(output) => return Ok((output, index)),
                Err(error) => {
                    if offset == 0 {
                        self.preferred_bunker
                            .store((first + 1) % count, Ordering::Relaxed);
                    }
                    last_error = Some(error);
                }
            }
        }
        Err(last_error.unwrap_or_else(|| anyhow::anyhow!("signer deadline expired")))
            .context("remote protocol signing unavailable on configured relays")
    }

    /// Best-effort NIP-65 attachment on member-note destinations. It reuses a
    /// verified existing signature and never changes or delays accounting.
    pub(crate) async fn advertise_on(&self, relay: &str) {
        let router = {
            let mut cached = self.relay_router.lock().await;
            if cached.is_none() {
                *cached = crate::relay_routing::Router::new(&self.relays)
                    .ok()
                    .map(Arc::new);
            }
            let Some(router) = cached.as_ref().cloned() else {
                return;
            };
            router
        };
        let Ok(now) = crate::cyberherd::calendar::now() else {
            return;
        };
        if let Ok(lists) = router.lists(&[self.project_pubkey.clone()], now).await
            && let Some(list) = lists.get(&self.project_pubkey)
        {
            let _ = crate::zap_receipts::publish_protocol_event(list.event(), relay).await;
        }
    }

    pub async fn sign_zap_receipt(
        &self,
        job: &crate::ledger::ZapReceiptJob,
    ) -> Result<crate::nostr_event::VerifiedEvent> {
        if job.request.receipt_signer() != self.project_pubkey {
            bail!("zap receipt requires another remote signing identity");
        }
        let invoice: lightning_invoice::Bolt11Invoice =
            job.invoice.parse().context("invalid receipt invoice")?;
        crate::bolt11::verify(
            &job.invoice,
            job.request.amount_msat(),
            &invoice.payment_hash().to_string(),
            &job.request.description_hash(),
        )?;
        self.sign_protocol_event(
            9735,
            job.paid_at,
            "",
            job.request.receipt_tags(&job.invoice)?,
        )
        .await
    }

    pub async fn from_config(config: &NostrConfig) -> Result<Self> {
        let client_key = read_systemd_credential("nostr-client-key").await?;
        Self::new(config, client_key)
    }

    pub fn new(config: &NostrConfig, client_key: String) -> Result<Self> {
        if client_key.trim().is_empty() {
            bail!("NIP-46 client key is empty");
        }
        if config.bunker_relays().is_empty() {
            bail!("NIP-46 transport requires at least one relay");
        }
        let protocol_bunkers = config
            .bunker_relays()
            .iter()
            .map(|relay| build_bunker_uri(&config.bunker_pubkey, std::slice::from_ref(relay)))
            .collect::<Result<Vec<_>>>()?;
        Ok(Self {
            nak_path: config.nak_path.clone(),
            nak_config_path: config.nak_config_path.clone(),
            protocol_bunkers: Arc::new(protocol_bunkers),
            preferred_bunker: Arc::new(AtomicUsize::new(0)),
            project_pubkey: config.bunker_pubkey.to_ascii_lowercase(),
            client_key: Arc::new(Zeroizing::new(client_key)),
            relays: config.relays.clone(),
            relay_router: Arc::new(tokio::sync::Mutex::new(None)),
            signing_lock: Arc::new(tokio::sync::Mutex::new(())),
        })
    }

    pub async fn sign_kind1(
        &self,
        content: &str,
        tags: Vec<Vec<String>>,
    ) -> Result<SignedNostrEvent> {
        let _signing_guard = self.signing_lock.lock().await;
        tokio::fs::create_dir_all(&self.nak_config_path)
            .await
            .with_context(|| {
                format!(
                    "failed creating nak runtime config directory {}",
                    self.nak_config_path.display()
                )
            })?;

        let created_at = crate::cyberherd::calendar::now()? as u64;
        let partial = serde_json::to_string(&serde_json::json!({
            "kind": 1,
            "created_at": created_at,
            "content": content,
            "tags": &tags,
        }))
        .context("failed serializing partial Nostr event")?;

        let (output, relay) = self
            .run_protocol_signer(&partial, NAK_TIMEOUT, Duration::from_secs(15))
            .await
            .context("nak failed signing Nostr event through NIP-46")?;
        // Do not attach a deserializer error: malformed field values can contain
        // subprocess credentials. Keep all untrusted output out of error logs.
        let event: SignedNostrEvent = serde_json::from_str(output.trim())
            .map_err(|_| anyhow::anyhow!("nak returned invalid signed Nostr event JSON"))?;
        validate_signed_event(&event, &self.project_pubkey)?;
        if event.content != content || event.tags != tags {
            bail!("signed Nostr event does not match requested content or tags");
        }
        if event.created_at != created_at {
            bail!("signed Nostr event does not match the requested timestamp");
        }
        self.verify_event(&event).await?;
        self.preferred_bunker.store(relay, Ordering::Relaxed);
        Ok(event)
    }

    pub async fn publish_signed(&self, event: &SignedNostrEvent) -> Result<()> {
        validate_signed_event(event, &self.project_pubkey)?;
        self.verify_event(event).await?;

        let event_json =
            serde_json::to_string(event).context("failed serializing signed Nostr event")?;
        let mut args = vec![
            "event".to_owned(),
            "--sec".to_owned(),
            PUBLISH_DUMMY_SECRET.to_owned(),
        ];
        args.extend(self.relays.iter().cloned());
        let output = self
            .run_nak(args.iter().map(String::as_str), &event_json, None)
            .await
            .context("nak failed publishing persisted signed Nostr event")?;
        let echoed: SignedNostrEvent = serde_json::from_str(output.trim())
            .map_err(|_| anyhow::anyhow!("nak returned invalid publication event JSON"))?;
        if &echoed != event {
            bail!("nak publication returned a different persisted event");
        }
        Ok(())
    }

    pub async fn verify_event(&self, event: &SignedNostrEvent) -> Result<()> {
        validate_signed_event(event, &self.project_pubkey)?;
        let event_json =
            serde_json::to_string(event).context("failed serializing signed Nostr event")?;
        self.run_nak([OsStr::new("verify")], &event_json, None)
            .await
            .context("nak rejected persisted Nostr event signature")?;
        Ok(())
    }

    async fn run_nak<I, S>(
        &self,
        args: I,
        stdin_text: &str,
        signer: Option<(&str, &str)>,
    ) -> Result<String>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<OsStr>,
    {
        self.run_nak_with_timeout(args, stdin_text, signer, NAK_TIMEOUT)
            .await
    }

    async fn run_nak_with_timeout<I, S>(
        &self,
        args: I,
        stdin_text: &str,
        signer: Option<(&str, &str)>,
        deadline: Duration,
    ) -> Result<String>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<OsStr>,
    {
        if stdin_text.len() > MAX_NAK_INPUT {
            bail!("nak input exceeds {MAX_NAK_INPUT} bytes");
        }
        let mut command = Command::new(&self.nak_path);
        command
            .arg("--config-path")
            .arg(&self.nak_config_path)
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true)
            .env_clear()
            .env("NO_COLOR", "1");

        if let Some((bunker_uri, client_key)) = signer {
            command
                .env("NOSTR_SECRET_KEY", bunker_uri)
                .env("NOSTR_CLIENT_KEY", client_key);
        }

        let mut child = command
            .spawn()
            .with_context(|| format!("failed spawning {}", self.nak_path.display()))?;
        let mut stdin = child.stdin.take().context("failed opening nak stdin")?;
        let stdout = child.stdout.take().context("failed opening nak stdout")?;
        let stderr = child.stderr.take().context("failed opening nak stderr")?;

        // Drain both pipes concurrently with stdin, under the same deadline.
        // Writing stdin first can deadlock if the child fills a pipe before
        // reading. Waiting with output would allocate unbounded child output.
        let execution = timeout(deadline, async {
            tokio::try_join!(
                async {
                    stdin
                        .write_all(stdin_text.as_bytes())
                        .await
                        .context("failed writing event to nak stdin")?;
                    stdin
                        .write_all(b"\n")
                        .await
                        .context("failed terminating nak stdin event")?;
                    drop(stdin);
                    Ok::<(), anyhow::Error>(())
                },
                read_bounded(stdout, MAX_NAK_STDOUT, "stdout"),
                async {
                    // stderr may contain credentials; bound and erase it, but
                    // never incorporate it into logs or durable outbox errors.
                    let _stderr =
                        Zeroizing::new(read_bounded(stderr, MAX_NAK_STDERR, "stderr").await?);
                    Ok::<(), anyhow::Error>(())
                },
                async { child.wait().await.context("failed waiting for nak") },
            )
        })
        .await;

        let ((), stdout, (), status) = match execution {
            Ok(Ok(output)) => output,
            failure => {
                // Retain the Child handle until kill/reap, including failures
                // while writing stdin. kill_on_drop remains a cancellation
                // backstop; systemd owns cleanup of the whole service cgroup.
                if !matches!(timeout(NAK_CLEANUP_TIMEOUT, child.kill()).await, Ok(Ok(()))) {
                    tracing::warn!("nak child cleanup did not complete within its bound");
                }
                return match failure {
                    Ok(Err(error)) => Err(error),
                    Err(_) => Err(anyhow::anyhow!("nak operation timed out")),
                    Ok(Ok(_)) => unreachable!(),
                };
            }
        };
        if !status.success() {
            bail!("nak exited with {status}; subprocess stderr withheld");
        }
        String::from_utf8(stdout).context("nak stdout was not UTF-8")
    }
}

fn build_bunker_uri(pubkey: &str, relays: &[String]) -> Result<String> {
    let mut url = Url::parse(&format!("bunker://{pubkey}"))
        .context("failed constructing NIP-46 bunker URL")?;
    {
        let mut query = url.query_pairs_mut();
        for relay in relays {
            query.append_pair("relay", relay);
        }
    }
    Ok(url.to_string())
}

fn validate_signed_event(event: &SignedNostrEvent, expected_pubkey: &str) -> Result<()> {
    if event.pubkey != expected_pubkey {
        bail!("signed Nostr event pubkey does not match configured Lightning Goats identity");
    }
    validate_hex(&event.id, 64, "Nostr event id")?;
    validate_hex(&event.pubkey, 64, "Nostr pubkey")?;
    validate_hex(&event.sig, 128, "Nostr signature")?;
    if event.created_at == 0 {
        bail!("signed Nostr event has zero created_at");
    }
    if event.kind != 1 {
        bail!("unexpected signed Nostr event kind {}", event.kind);
    }
    Ok(())
}

fn validate_hex(value: &str, expected_len: usize, field: &str) -> Result<()> {
    if value.len() != expected_len || !value.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        bail!("{field} is not valid hexadecimal of length {expected_len}");
    }
    Ok(())
}

async fn read_bounded<R: AsyncRead + Unpin>(
    reader: R,
    limit: usize,
    stream: &str,
) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    reader
        .take((limit + 1) as u64)
        .read_to_end(&mut bytes)
        .await
        .with_context(|| format!("failed reading nak {stream}"))?;
    if bytes.len() > limit {
        bytes.zeroize();
        bail!("nak {stream} output exceeds {limit} bytes");
    }
    Ok(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config() -> NostrConfig {
        NostrConfig {
            nak_path: PathBuf::from("/usr/local/bin/nak"),
            nak_config_path: PathBuf::from("/run/lightning-goats/nak"),
            bunker_pubkey: "ab".repeat(32),
            bunker_relays: None,
            relays: vec![
                "wss://relay-one.example".to_owned(),
                "wss://relay-two.example".to_owned(),
            ],
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn protocol_signing_freezes_timestamp_verifies_signature_and_redacts_bad_helper_output() {
        use std::{fs, os::unix::fs::PermissionsExt};
        let directory = tempfile::TempDir::new().unwrap();
        let script = directory.path().join("nak-stub");
        fs::write(&script, include_str!("../tests/fixtures/nak_stub.py")).unwrap();
        fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).unwrap();
        let event = crate::nostr_event::test_event(
            3,
            9735,
            100,
            "",
            vec![vec![
                "p".into(),
                crate::nostr_event::test_event(2, 1, 100, "", vec![]).pubkey,
            ]],
        );
        fs::write(
            directory.path().join("protocol-event.json"),
            serde_json::to_string(&event).unwrap(),
        )
        .unwrap();
        let mut config = config();
        config.nak_path = script;
        config.nak_config_path = directory.path().to_owned();
        config.bunker_pubkey = event.pubkey.clone();
        let client = NakClient::new(&config, "synthetic-secret-client-key".into()).unwrap();
        for mode in [
            "protocol_fixture",
            "protocol_wrong_signature",
            "protocol_mutated_created",
            "protocol_malformed_secret",
        ] {
            fs::write(directory.path().join("mode"), mode).unwrap();
            let result = client
                .sign_protocol_event(9735, 100, "", event.tags.clone())
                .await;
            if mode == "protocol_fixture" {
                assert_eq!(result.unwrap().event(), &event);
            } else {
                let error = result.unwrap_err();
                assert!(!format!("{error:#}").contains("synthetic-secret-client-key"));
            }
        }
        let calls = fs::read_to_string(directory.path().join("calls.jsonl")).unwrap();
        assert_eq!(calls.lines().count(), 4);
        for line in calls.lines() {
            let call: serde_json::Value = serde_json::from_str(line).unwrap();
            assert_eq!(call["phase"], "sign");
            assert_eq!(call["payload"]["created_at"], 100);
            assert_eq!(call["has_client_key"], true);
        }
        assert!(
            client
                .sign_protocol_event(0, 100, "", vec![])
                .await
                .is_err()
        );
        assert_eq!(
            fs::read_to_string(directory.path().join("calls.jsonl")).unwrap(),
            calls
        );
    }

    #[test]
    fn bunker_uri_contains_each_relay_without_signer_secret() {
        let uri = build_bunker_uri(&config().bunker_pubkey, &config().relays).unwrap();
        let parsed = Url::parse(&uri).unwrap();
        assert_eq!(parsed.scheme(), "bunker");
        assert_eq!(parsed.host_str(), Some(config().bunker_pubkey.as_str()));
        let relays: Vec<_> = parsed
            .query_pairs()
            .filter(|(key, _)| key == "relay")
            .map(|(_, value)| value.into_owned())
            .collect();
        assert_eq!(relays, config().relays);
        assert!(!uri.contains("secret="));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn protocol_signer_uses_single_relay_fallback_and_reuses_frozen_intent_on_clones() {
        use std::{fs, os::unix::fs::PermissionsExt};
        let root = tempfile::TempDir::new().unwrap();
        let script = root.path().join("nak-stub");
        fs::write(&script, include_str!("../tests/fixtures/nak_stub.py")).unwrap();
        fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).unwrap();
        let event = crate::nostr_event::test_event(3, 1, 100, "welcome", vec![]);
        fs::write(
            root.path().join("protocol-event.json"),
            serde_json::to_string(&event).unwrap(),
        )
        .unwrap();
        fs::write(root.path().join("mode"), "protocol_first_relay_fail").unwrap();
        let mut config = config();
        config.nak_path = script;
        config.nak_config_path = root.path().to_owned();
        config.bunker_pubkey = event.pubkey.clone();
        let client = NakClient::new(&config, "synthetic-secret-client-key".into()).unwrap();
        for signer in [&client, &client.clone()] {
            assert_eq!(
                signer
                    .sign_protocol_event(1, 100, "welcome", vec![])
                    .await
                    .unwrap()
                    .event(),
                &event
            );
        }
        let calls: Vec<serde_json::Value> = fs::read_to_string(root.path().join("calls.jsonl"))
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert_eq!(calls.len(), 3);
        for (index, call) in calls.iter().enumerate() {
            assert_eq!(
                call["bunker_relays"],
                serde_json::json!([config.relays[usize::from(index > 0)]])
            );
            assert_eq!(call["payload"], calls[0]["payload"]);
        }
        // An unavailable signer leaves the original intent retryable, and its
        // helper diagnostics (including credentials) stay out of the error.
        fs::write(root.path().join("mode"), "protocol_all_relays_fail").unwrap();
        let error = client
            .sign_protocol_event(1, 100, "welcome", vec![])
            .await
            .unwrap_err();
        assert!(!format!("{error:#}").contains("synthetic-secret-client-key"));
        assert_eq!(
            client.preferred_bunker.load(Ordering::Relaxed),
            0,
            "rotate the starting relay after a failed round so a slow tail cannot starve"
        );
        fs::write(root.path().join("mode"), "protocol_fixture").unwrap();
        assert_eq!(
            client
                .sign_protocol_event(1, 100, "welcome", vec![])
                .await
                .unwrap()
                .event(),
            &event
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn stalled_protocol_relay_is_reaped_before_fallback_within_one_total_deadline() {
        use std::{fs, os::unix::fs::PermissionsExt};
        let root = tempfile::TempDir::new().unwrap();
        let script = root.path().join("nak-stub");
        fs::write(&script, include_str!("../tests/fixtures/nak_stub.py")).unwrap();
        fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).unwrap();
        let event = crate::nostr_event::test_event(3, 1, 100, "welcome", vec![]);
        fs::write(
            root.path().join("protocol-event.json"),
            serde_json::to_string(&event).unwrap(),
        )
        .unwrap();
        fs::write(root.path().join("mode"), "protocol_first_relay_stall").unwrap();
        let mut config = config();
        config.nak_path = script;
        config.nak_config_path = root.path().to_owned();
        let client = NakClient::new(&config, "synthetic-secret-client-key".into()).unwrap();
        let partial = serde_json::json!({"kind":1,"created_at":100,"content":"welcome","tags":[]})
            .to_string();
        let (raw, index) = timeout(
            Duration::from_secs(7),
            client.run_protocol_signer(
                &partial,
                Duration::from_secs(6),
                Duration::from_millis(300),
            ),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(index, 1);
        assert_eq!(
            crate::nostr_event::VerifiedEvent::from_json(&raw)
                .unwrap()
                .event(),
            &event
        );
        let pid = fs::read_to_string(root.path().join("stalled-pid")).unwrap();
        #[cfg(target_os = "linux")]
        assert!(!std::path::Path::new(&format!("/proc/{pid}")).exists());
    }

    #[test]
    fn validation_requires_expected_project_identity() {
        let event = SignedNostrEvent {
            id: "01".repeat(32),
            pubkey: "ab".repeat(32),
            created_at: 1,
            kind: 1,
            tags: vec![],
            content: "hello".to_owned(),
            sig: "02".repeat(64),
        };
        validate_signed_event(&event, &"ab".repeat(32)).unwrap();
        assert!(validate_signed_event(&event, &"cd".repeat(32)).is_err());
    }
    #[cfg(unix)]
    #[tokio::test]
    async fn timeout_includes_stdin_and_reaps_stalled_child() {
        use std::{fs, os::unix::fs::PermissionsExt};

        let directory = tempfile::TempDir::new().unwrap();
        let script = directory.path().join("nak-stub");
        fs::write(&script, include_str!("../tests/fixtures/nak_stub.py")).unwrap();
        fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).unwrap();
        fs::write(directory.path().join("mode"), "stall_before_stdin").unwrap();
        let mut config = config();
        config.nak_path = script;
        config.nak_config_path = directory.path().to_owned();
        let client = NakClient::new(&config, "synthetic-key".to_owned()).unwrap();
        let input = "x".repeat(MAX_NAK_INPUT);
        let error = timeout(
            Duration::from_secs(3),
            client.run_nak_with_timeout(["event"], &input, None, Duration::from_millis(300)),
        )
        .await
        .expect("stdin, output and exit must share one deadline")
        .unwrap_err();
        assert!(format!("{error:#}").contains("timed out"));
        let pid = fs::read_to_string(directory.path().join("pid")).unwrap();
        #[cfg(target_os = "linux")]
        assert!(!std::path::Path::new(&format!("/proc/{pid}")).exists());
    }

    #[tokio::test]
    async fn input_limit_rejects_before_spawn() {
        let mut config = config();
        config.nak_path = PathBuf::from("/definitely-missing-nak-binary");
        let client = NakClient::new(&config, "synthetic-key".to_owned()).unwrap();
        let error = client
            .run_nak(["event"], &"x".repeat(MAX_NAK_INPUT + 1), None)
            .await
            .unwrap_err();
        assert!(format!("{error:#}").contains("input exceeds"));
    }

    #[tokio::test]
    async fn output_limit_accepts_exact_boundary_and_rejects_one_more_byte() {
        let accepted = vec![b'x'; 16];
        assert_eq!(
            read_bounded(accepted.as_slice(), 16, "stdout")
                .await
                .unwrap(),
            accepted
        );
        assert!(
            read_bounded([b'x'; 17].as_slice(), 16, "stderr")
                .await
                .is_err()
        );
    }
}
