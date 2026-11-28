//! Unix peer credentials are the authority. Frames are bounded and each accepted
//! connection gets one request. The peer never receives a database path/handle,
//! signer credential, gateway client, grant method or feeder command.
use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use std::{
    io::ErrorKind,
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use anyhow::{Context, Result, bail};
use serde::{Serialize, de::DeserializeOwned};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{UnixListener, UnixStream},
    sync::{Mutex, Notify, Semaphore},
    time::{Instant, timeout},
};

use super::{
    AuthenticatedAllowance, AuthenticatedBatch, AuthenticatedFundingPage, AuthenticatedOutcome,
    AuthenticatedReservation, BridgeConfig, MAX_FRAME, Request, Response, Safety,
};
use crate::{config::RuntimeMode, ledger::LedgerStore};

pub fn self_credentials() -> Result<(u32, u32)> {
    let (one, _two) = UnixStream::pair()?;
    let peer = one.peer_cred()?;
    Ok((peer.uid(), peer.gid()))
}

pub struct Server {
    listener: UnixListener,
    peer_uid: u32,
    reward_policy: Option<crate::reward_funding::RewardPolicy>,
    payout_peer_uid: Option<u32>,
    payout_execution_enabled: bool,
    payout_account_id: Option<uuid::Uuid>,
    collector: Option<crate::config::BreezCollectorConfig>,
}

struct Resources {
    collector: Option<crate::config::BreezCollectorConfig>,
    reads: Arc<Semaphore>,
    verification: Arc<Semaphore>,
    reader: Option<Arc<crate::payout::outcome::Reader>>,
    account: Option<uuid::Uuid>,
}

#[derive(Clone, Copy)]
enum Role {
    Intake,
    Payout,
}

impl Role {
    fn permits(self, request: &Request) -> bool {
        match self {
            Self::Intake => matches!(
                request,
                Request::RosterOverlay { .. }
                    | Request::Events { .. }
                    | Request::MemberOverlay { .. }
                    | Request::FeedingOverlay { .. }
                    | Request::RewardResults { .. }
                    | Request::Safety
                    | Request::LifecycleContext
                    | Request::RewardAllowance { .. }
                    | Request::ReserveReward { .. }
            ),
            Self::Payout => matches!(
                request,
                Request::FailedPayoutCost { .. }
                    | Request::PayoutFunding { .. }
                    | Request::OperatorFunding { .. }
                    | Request::ClaimOperatorExecution { .. }
                    | Request::ClaimMemberEcash { .. }
                    | Request::ClaimDirectOperator { .. }
                    | Request::ClaimCashuExecution { .. }
                    | Request::ClaimCashuReplacement { .. }
                    | Request::RetireCashuReplacement { .. }
                    | Request::ClaimPayoutExecution { .. }
                    | Request::PayoutExecutionState { .. }
                    | Request::PayoutOutcome { .. }
                    | Request::PayoutOutcomeProgress { .. }
            ),
        }
    }
}

struct ReadBudget {
    tokens: u8,
    last: Instant,
}

struct RoleBudgets {
    intake: ReadBudget,
    payout: ReadBudget,
}

impl RoleBudgets {
    fn new(now: Instant) -> Self {
        Self {
            intake: ReadBudget::new(now),
            payout: ReadBudget::new(now),
        }
    }

    fn allow(&mut self, role: Role, now: Instant) -> bool {
        match role {
            Role::Intake => self.intake.allow(now),
            Role::Payout => self.payout.allow(now),
        }
    }
}

impl ReadBudget {
    fn new(now: Instant) -> Self {
        Self {
            tokens: 4,
            last: now,
        }
    }
    fn allow(&mut self, now: Instant) -> bool {
        let intervals = now
            .checked_duration_since(self.last)
            .unwrap_or_default()
            .as_secs();
        if intervals > 0 {
            self.tokens = self
                .tokens
                .saturating_add(u8::try_from(intervals).unwrap_or(4))
                .min(4);
            self.last += Duration::from_secs(intervals);
        }
        if self.tokens == 0 {
            return false;
        }
        self.tokens -= 1;
        true
    }
}

impl Server {
    pub async fn bind(config: &BridgeConfig) -> Result<Self> {
        config.validate()?;
        let (uid, _) = self_credentials()?;
        let parent = config
            .socket
            .parent()
            .context("bridge socket has no parent")?;
        let metadata = std::fs::symlink_metadata(parent)?;
        if !metadata.is_dir()
            || metadata.file_type().is_symlink()
            || metadata.uid() != uid
            || metadata.gid() != config.group_gid
            || metadata.mode() & 0o027 != 0
            || metadata.mode() & 0o010 == 0
            || parent.canonicalize()? != parent
        {
            bail!(
                "bridge parent must be canonical, core-owned and traverse-only/readable to the dedicated group"
            );
        }
        match std::fs::symlink_metadata(&config.socket) {
            Ok(old) => {
                if !old.file_type().is_socket()
                    || old.uid() != uid
                    || old.gid() != config.group_gid
                    || old.mode() & 0o007 != 0
                {
                    bail!("refusing to replace an unexpected bridge path");
                }
                match timeout(
                    Duration::from_millis(500),
                    UnixStream::connect(&config.socket),
                )
                .await
                {
                    Ok(Err(error)) if error.kind() == ErrorKind::ConnectionRefused => {}
                    _ => bail!("bridge socket is active or cannot be safely identified as stale"),
                }
                let current = std::fs::symlink_metadata(&config.socket)?;
                if current.ino() != old.ino()
                    || current.dev() != old.dev()
                    || !current.file_type().is_socket()
                {
                    bail!("bridge path changed during stale-socket check");
                }
                std::fs::remove_file(&config.socket)?;
            }
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
        let listener = UnixListener::bind(&config.socket)?;
        // Changing only our own socket's group never exposes the core's private
        // state/config directories. Provisioning supplies the separate group.
        std::os::unix::fs::chown(&config.socket, None, Some(config.group_gid))?;
        std::fs::set_permissions(&config.socket, std::fs::Permissions::from_mode(0o660))?;
        Ok(Self {
            listener,
            peer_uid: config.peer_uid,
            reward_policy: config.reward_policy.clone(),
            payout_peer_uid: config.payout_peer_uid,
            payout_execution_enabled: config.payout_execution_enabled,
            payout_account_id: config.payout_account_id,
            collector: None,
        })
    }

    pub async fn run(self, ledger: LedgerStore, mode: RuntimeMode) -> Result<()> {
        self.run_with_reader(ledger, mode, None).await
    }

    pub async fn run_with_reader(
        self,
        ledger: LedgerStore,
        mode: RuntimeMode,
        reader: Option<Arc<crate::payout::outcome::Reader>>,
    ) -> Result<()> {
        if reader
            .as_ref()
            .is_some_and(|reader| Some(reader.account_id()) != self.payout_account_id)
        {
            bail!("outcome reader does not match configured account");
        }
        let intake_clients = Arc::new(Semaphore::new(4));
        let payout_clients = Arc::new(Semaphore::new(4));
        // At most one bridge database operation competes for the financial pool,
        // including the explicitly enabled bounded reservation write.
        // The eight admitted connections (four per role) bound all waiters.
        // An incomplete payout frame cannot occupy an intake connection slot.
        // A short FIFO wait
        // lets synchronized intake/view calls take turns; expiry still rejects.
        let resources = Arc::new(Resources {
            collector: self.collector,
            reads: Arc::new(Semaphore::new(1)),
            verification: Arc::new(Semaphore::new(1)),
            reader,
            account: self.payout_account_id,
        });
        // Reserve one request/second for each authenticated role. Payout
        // retries cannot consume membership's event/safety/publication quota.
        // Aggregate sustained admission remains two requests/second, with
        // independently bounded four-request bursts and eight clients total.
        let mut budget = RoleBudgets::new(Instant::now());
        loop {
            let (stream, _) = self.listener.accept().await?;
            let uid = stream.peer_cred()?.uid();
            let role = if uid == self.peer_uid {
                Role::Intake
            } else if self.payout_peer_uid == Some(uid) {
                Role::Payout
            } else {
                continue;
            };
            // Admission precedes frame parsing/crypto so malformed requests
            // cannot transfer unbounded work into the financial runtime UID.
            if !budget.allow(role, Instant::now()) {
                continue;
            }
            let clients = match role {
                Role::Intake => &intake_clients,
                Role::Payout => &payout_clients,
            };
            let Ok(permit) = Arc::clone(clients).try_acquire_owned() else {
                continue;
            };
            let ledger = ledger.clone();
            let resources = Arc::clone(&resources);
            let reward_policy = self.reward_policy.clone();
            let payout_execution_enabled = self.payout_execution_enabled;
            tokio::spawn(async move {
                let _permit = permit;
                let _ = timeout(
                    Duration::from_secs(if matches!(role, Role::Payout) { 22 } else { 10 }),
                    serve_one(
                        stream,
                        &ledger,
                        mode,
                        &resources,
                        reward_policy.as_ref(),
                        role,
                        payout_execution_enabled,
                    ),
                )
                .await;
            });
        }
    }
}

async fn serve_one(
    mut stream: UnixStream,
    ledger: &LedgerStore,
    mode: RuntimeMode,
    resources: &Resources,
    reward_policy: Option<&crate::reward_funding::RewardPolicy>,
    role: Role,
    payout_execution_enabled: bool,
) -> Result<()> {
    let request: Request = match timeout(Duration::from_secs(2), read_frame(&mut stream)).await {
        Ok(Ok(request)) => request,
        _ => return Ok(()),
    };
    if !role.permits(&request) {
        return write_frame(&mut stream, &Response::Rejected).await;
    }
    // Provider waits do not hold the ordinary event/safety IPC permit or a DB
    // transaction. At most one verification request exists, with no wait queue.
    if let Request::PayoutOutcome { packet } = &request {
        let response = if let Ok(_permit) = Arc::clone(&resources.verification).try_acquire_owned()
        {
            let verified = match (
                &packet.row.disposition,
                &resources.collector,
                &resources.reader,
            ) {
                (
                    crate::payout::outcome::Disposition::CashuPaid { .. }
                    | crate::payout::outcome::Disposition::MemberEcash { .. }
                    | crate::payout::outcome::Disposition::OperatorReclaimed,
                    Some(collector),
                    _,
                ) => ledger.reconcile_cashu_outcome(packet, collector).await,
                (
                    crate::payout::outcome::Disposition::Payment { .. }
                    | crate::payout::outcome::Disposition::Unsubmitted { .. },
                    _,
                    Some(reader),
                ) => ledger.reconcile_payout_outcome(packet, reader).await,
                _ => Err(anyhow::anyhow!("original payout verifier unavailable")),
            };
            match verified {
                Ok(progress) => Response::PayoutOutcome {
                    progress: Box::new(progress),
                },
                Err(_) => Response::Rejected,
            }
        } else {
            Response::Rejected
        };
        return write_frame(&mut stream, &response).await;
    }
    let response = if let Ok(Ok(_permit)) = timeout(
        Duration::from_millis(100),
        Arc::clone(&resources.reads).acquire_owned(),
    )
    .await
    {
        match request {
            Request::FeedingOverlay { message } => {
                if reward_policy.is_some_and(|policy| policy.owner == message.broadcast.proof.owner)
                {
                    match ledger.accept_feeding_overlay(&message, mode).await {
                        Ok(seq) => Response::FeedingOverlay {
                            identity: message.broadcast.proof.identity.clone(),
                            seq,
                        },
                        Err(_) => Response::Rejected,
                    }
                } else {
                    Response::Rejected
                }
            }
            Request::RosterOverlay { message } => {
                if reward_policy.is_some_and(|p| p.owner == message.roster.owner) {
                    match ledger.accept_roster_overlay(&message).await {
                        Ok(seq) => Response::RosterOverlay {
                            identity: message.identity()?,
                            seq,
                        },
                        Err(_) => Response::Rejected,
                    }
                } else {
                    Response::Rejected
                }
            }
            Request::MemberOverlay { message } => {
                if reward_policy.is_some_and(|policy| policy.owner == message.owner) {
                    match ledger.accept_member_overlay(&message, mode).await {
                        Ok(seq) => Response::MemberOverlay {
                            identity: message.identity.clone(),
                            seq,
                        },
                        Err(_) => Response::Rejected,
                    }
                } else {
                    Response::Rejected
                }
            }
            Request::RewardResults { reservation, after } => {
                match ledger.reward_results(&reservation, after).await {
                    Ok(page) => Response::RewardResults {
                        page: page.map(Box::new),
                    },
                    Err(_) => Response::Rejected,
                }
            }
            Request::ClaimMemberEcash { request } => {
                if let Some(policy) = reward_policy {
                    match ledger
                        .claim_member_ecash(
                            &request,
                            policy,
                            payout_execution_enabled
                                && mode.feeder_enabled()
                                && (!matches!(
                                    &request.destination,
                                    crate::cyberherd::rewards::EcashDestination::PublicNutzap(_)
                                ) || mode.nostr_enabled()),
                        )
                        .await
                    {
                        Ok((terms_hash, observed_at)) => Response::OperatorExecutionClaim {
                            terms_hash,
                            observed_at,
                        },
                        Err(_) => Response::Rejected,
                    }
                } else {
                    Response::Rejected
                }
            }
            Request::ClaimDirectOperator { request } => {
                if let Some(policy) = reward_policy {
                    match ledger
                        .claim_direct_operator(
                            &request,
                            policy,
                            payout_execution_enabled && mode.feeder_enabled(),
                        )
                        .await
                    {
                        Ok((terms_hash, observed_at)) => Response::OperatorExecutionClaim {
                            terms_hash,
                            observed_at,
                        },
                        Err(_) => Response::Rejected,
                    }
                } else {
                    Response::Rejected
                }
            }
            Request::ClaimOperatorExecution { request } => {
                if let Some(policy) = reward_policy {
                    match ledger
                        .claim_operator_execution(
                            &request,
                            policy,
                            payout_execution_enabled && mode.feeder_enabled(),
                        )
                        .await
                    {
                        Ok((terms_hash, observed_at)) => Response::OperatorExecutionClaim {
                            terms_hash,
                            observed_at,
                        },
                        Err(_) => Response::Rejected,
                    }
                } else {
                    Response::Rejected
                }
            }
            Request::ClaimCashuExecution { request } => {
                if let Some(policy) = reward_policy {
                    match ledger
                        .claim_cashu_execution(
                            &request,
                            policy,
                            payout_execution_enabled && mode.feeder_enabled(),
                            mode.nostr_enabled(),
                        )
                        .await
                    {
                        Ok(observed_at) => Response::CashuExecutionClaim {
                            request,
                            observed_at,
                        },
                        Err(_) => Response::Rejected,
                    }
                } else {
                    Response::Rejected
                }
            }
            Request::ClaimCashuReplacement {
                original_id,
                request,
            } => {
                if let (Some(policy), Some(collector)) = (reward_policy, &resources.collector) {
                    match ledger
                        .claim_cashu_replacement_execution(
                            &request,
                            original_id,
                            policy,
                            payout_execution_enabled && mode.feeder_enabled(),
                            mode.nostr_enabled(),
                            collector,
                        )
                        .await
                    {
                        Ok(observed_at) => Response::CashuExecutionClaim {
                            request,
                            observed_at,
                        },
                        Err(_) => Response::Rejected,
                    }
                } else {
                    Response::Rejected
                }
            }
            Request::RetireCashuReplacement {
                original_id,
                request,
                collector_unreserved,
            } => {
                match ledger
                    .retire_cashu_replacement(
                        original_id,
                        &request,
                        collector_unreserved,
                        resources.collector.as_ref(),
                    )
                    .await
                {
                    Ok(retired) => Response::CashuReplacementRetirement {
                        disposition_id: request.disposition_id,
                        retired,
                    },
                    Err(_) => Response::Rejected,
                }
            }
            Request::ClaimPayoutExecution { request } => match ledger
                .claim_payout_execution(
                    &request,
                    crate::payout::execution::Limits {
                        policy: reward_policy,
                        account: resources.account,
                        enabled: payout_execution_enabled && mode.feeder_enabled(),
                        nostr: mode.nostr_enabled(),
                    },
                )
                .await
            {
                Ok(lease) => Response::PayoutExecutionClaim {
                    lease: Box::new(lease),
                },
                Err(_) => Response::Rejected,
            },
            Request::PayoutExecutionState {
                expected_epoch,
                reservation_id,
                owner,
                member,
            } => match ledger
                .payout_execution_state(
                    expected_epoch,
                    reservation_id,
                    &owner,
                    &member,
                    crate::payout::execution::Limits {
                        policy: reward_policy,
                        account: resources.account,
                        enabled: payout_execution_enabled && mode.feeder_enabled(),
                        nostr: mode.nostr_enabled(),
                    },
                )
                .await
            {
                Ok(state) => Response::PayoutExecutionState {
                    state: Box::new(state),
                },
                Err(_) => Response::Rejected,
            },
            Request::FailedPayoutCost { header, member } => {
                match ledger.failed_cost_receipt(&header, &member).await {
                    Ok(receipt) => Response::FailedPayoutCost {
                        receipt: receipt.map(Box::new),
                    },
                    Err(_) => Response::Rejected,
                }
            }
            Request::PayoutOutcomeProgress { header } => {
                match ledger.payout_outcome_progress(&header).await {
                    Ok(progress) => Response::PayoutOutcome {
                        progress: Box::new(progress),
                    },
                    Err(_) => Response::Rejected,
                }
            }
            Request::PayoutOutcome { .. } => Response::Rejected,
            Request::Events {
                expected_epoch,
                after,
                limit,
            } => match ledger.core_event_batch(expected_epoch, after, limit).await {
                Ok(batch) => Response::Events {
                    batch: Box::new(batch),
                },
                Err(_) => Response::Rejected,
            },
            Request::LifecycleContext => match ledger.lifecycle_context(mode).await {
                Ok(state) => Response::LifecycleContext { state },
                Err(_) => Response::Rejected,
            },
            Request::Safety => match ledger.core_safety(mode).await {
                Ok(state) => Response::Safety { state },
                Err(_) => Response::Rejected,
            },
            Request::OperatorFunding {
                expected_epoch,
                request_id,
                owner,
                after,
            } => match reward_policy {
                Some(policy) if policy.owner == owner => match ledger
                    .operator_funding_page(policy, expected_epoch, request_id, after)
                    .await
                {
                    Ok(mut page) => {
                        page.invoice_enabled = payout_execution_enabled && mode.feeder_enabled();
                        Response::OperatorFunding {
                            page: Box::new(page),
                        }
                    }
                    Err(_) => Response::Rejected,
                },
                _ => Response::Rejected,
            },
            Request::PayoutFunding {
                expected_epoch,
                reservation_id,
                owner,
                after,
            } => match ledger
                .payout_funding_page(
                    expected_epoch,
                    reservation_id,
                    &owner,
                    after,
                    reward_policy,
                    // Cashu preparation can request the recipient invoice. Sending
                    // funds still requires an independently retained execution claim.
                    payout_execution_enabled
                        && mode.feeder_enabled()
                        && reward_policy.is_some_and(|policy| !policy.funding_source.is_strike()),
                )
                .await
            {
                Ok(mut page) => {
                    page.nostr_enabled = mode.nostr_enabled();
                    Response::PayoutFunding {
                        page: Box::new(page),
                    }
                }
                Err(_) => Response::Rejected,
            },
            Request::RewardAllowance {
                expected_epoch,
                request_id,
                owner,
            } => match reward_policy {
                Some(policy) if policy.owner == owner && mode.feeder_enabled() => match ledger
                    .reward_allowance(policy, expected_epoch, request_id)
                    .await
                {
                    Ok(allowance) => Response::Allowance {
                        allowance: Box::new(allowance),
                    },
                    Err(_) => Response::Rejected,
                },
                _ => Response::Rejected,
            },
            Request::ReserveReward {
                expected_epoch,
                request_id,
                owner,
                plan_hash,
                amount_sats,
            } => match reward_policy {
                Some(policy) if policy.owner == owner && mode.feeder_enabled() => match ledger
                    .reserve_reward(policy, expected_epoch, request_id, &plan_hash, amount_sats)
                    .await
                {
                    Ok(reservation) => Response::Reservation {
                        reservation: Box::new(reservation),
                    },
                    Err(_) => Response::Rejected,
                },
                _ => Response::Rejected,
            },
        }
    } else {
        Response::Rejected
    };
    write_frame(&mut stream, &response).await
}

struct RequestPacing {
    interval: Duration,
    next: Mutex<Instant>,
    background: Mutex<()>,
    operators: AtomicUsize,
    changed: Notify,
}

struct OperatorWait<'a>(&'a RequestPacing);
impl Drop for OperatorWait<'_> {
    fn drop(&mut self) {
        self.0.operators.fetch_sub(1, Ordering::AcqRel);
        self.0.changed.notify_one();
    }
}

impl RequestPacing {
    fn new(interval: Duration) -> Self {
        Self {
            interval,
            next: Mutex::new(Instant::now()),
            background: Mutex::new(()),
            operators: AtomicUsize::new(0),
            changed: Notify::new(),
        }
    }

    async fn wait(&self, operator: bool) {
        let _operator = operator.then(|| {
            self.operators.fetch_add(1, Ordering::AcqRel);
            self.changed.notify_one();
            OperatorWait(self)
        });
        // Background actors retain FIFO order, but never hold the slot clock
        // while sleeping. An operator can take the next scheduled slot instead
        // of bypassing pacing and colliding with the server's quota.
        let _background = if operator {
            None
        } else {
            Some(self.background.lock().await)
        };
        loop {
            let changed = self.changed.notified();
            let due = {
                let mut next = self.next.lock().await;
                if !operator && self.operators.load(Ordering::Acquire) > 0 {
                    None
                } else {
                    let now = Instant::now();
                    if *next <= now {
                        *next = now + self.interval;
                        return;
                    }
                    Some(*next)
                }
            };
            match due {
                Some(due) => tokio::select! {
                    _ = tokio::time::sleep_until(due) => {},
                    _ = changed => {},
                },
                None => changed.await,
            }
        }
    }
}

#[derive(Clone)]
pub struct Client {
    pacing: Option<Arc<RequestPacing>>,
    operator: bool,
    socket: PathBuf,
    expected_uid: u32,
}

impl Client {
    pub async fn failed_cost(
        &self,
        header: &crate::payout::outcome::Header,
        member: &str,
    ) -> Result<super::AuthenticatedFailedCost> {
        header.validate()?;
        crate::nostr_event::validate_public_key(member)?;
        let expected_header = crate::payout::cost_recovery::hash(header)?;
        match self
            .request(&Request::FailedPayoutCost {
                header: Box::new(header.clone()),
                member: member.into(),
            })
            .await?
        {
            Response::FailedPayoutCost { receipt } => {
                if receipt.as_ref().is_some_and(|r| {
                    r.decision.reservation_id != header.reservation.id
                        || r.decision.epoch != header.reservation.epoch
                        || r.decision.member != member
                        || r.header_hash != expected_header
                }) {
                    bail!("core cost receipt changed requested scope");
                }
                Ok(super::AuthenticatedFailedCost {
                    receipt: receipt.map(|r| *r),
                    core_uid: self.expected_uid,
                })
            }
            _ => bail!("core did not return a failed cost receipt"),
        }
    }
    pub async fn member_overlay(
        &self,
        message: &crate::cyberherd::overlay_delivery::Message,
    ) -> Result<u64> {
        message.validate()?;
        match self
            .request(&Request::MemberOverlay {
                message: Box::new(message.clone()),
            })
            .await?
        {
            Response::MemberOverlay { identity, seq }
                if identity == message.identity && seq > 0 =>
            {
                Ok(seq)
            }
            _ => bail!("core rejected member overlay; retain original message for retry"),
        }
    }
    pub async fn reward_results(
        &self,
        reservation: &crate::reward_funding::Reservation,
        after: u16,
    ) -> Result<Option<super::AuthenticatedRewardResults>> {
        reservation.validate()?;
        if after > 1000 {
            bail!("invalid verified result cursor");
        }
        match self
            .request(&Request::RewardResults {
                reservation: Box::new(reservation.clone()),
                after,
            })
            .await?
        {
            Response::RewardResults { page: Some(page) } => {
                page.validate()?;
                if page.reservation != *reservation || page.after != after {
                    bail!("verified result response has wrong reservation/cursor");
                }
                Ok(Some(super::AuthenticatedRewardResults {
                    page: *page,
                    core_uid: self.expected_uid,
                }))
            }
            Response::RewardResults { page: None } => Ok(None),
            _ => bail!("core rejected verified result read"),
        }
    }
    pub(crate) async fn submit_operator(
        &self,
        terms: &crate::payout::operator::Execution,
        collector: &std::path::Path,
    ) -> Result<crate::payout::cashu::CollectorResult> {
        let expected = terms.digest()?;
        let payload = terms.payload();
        self.authorize_collector_spend(
            Request::ClaimOperatorExecution {
                request: Box::new(terms.clone()),
            },
            expected,
        )
        .await?;
        let result: crate::payout::cashu::CollectorResult =
            crate::private_ipc::request(collector, 0, &payload, 65536, 30).await?;
        result.verified_fee(&terms.payment_hash, terms.amount_sat, terms.maximum_fee_sat)?;
        Ok(result)
    }

    async fn authorize_collector_spend(&self, request: Request, expected: String) -> Result<()> {
        let Response::OperatorExecutionClaim {
            terms_hash,
            observed_at,
        } = self.request(&request).await?
        else {
            bail!("core rejected operator execution");
        };
        let now = crate::cyberherd::calendar::now()?;
        if terms_hash != expected || observed_at < 0 || observed_at > now || now - observed_at > 5 {
            bail!("operator execution lease expired or differs from original terms");
        }
        Ok(())
    }
    pub(crate) async fn submit_member_ecash(
        &self,
        terms: &crate::payout::cashu::MemberExecution,
        collector: &std::path::Path,
        collector_uid: u32,
    ) -> Result<crate::payout::operator::DirectStatus> {
        self.authorize_collector_spend(
            Request::ClaimMemberEcash {
                request: Box::new(terms.clone()),
            },
            terms.digest()?,
        )
        .await?;
        crate::private_ipc::request(collector, collector_uid, &terms.payload(), 65536, 30).await
    }
    pub(crate) async fn submit_direct_operator(
        &self,
        terms: &crate::payout::operator::DirectExecution,
        collector: &std::path::Path,
        collector_uid: u32,
    ) -> Result<crate::payout::operator::DirectStatus> {
        let a = &terms.allocation;
        let payload = serde_json::json!({"operator_ecash":{"feed":a.request_id,"mint":terms.wallet.mint,
            "recipient":terms.wallet.recipient,"plan_hash":a.plan_hash,"gross":a.operator_sats,
            "member":a.member_reserved_sats,"lots":terms.lots,"fee_limit":terms.fee_limit}});
        self.authorize_collector_spend(
            Request::ClaimDirectOperator {
                request: Box::new(terms.clone()),
            },
            terms.digest()?,
        )
        .await?;
        crate::private_ipc::request(collector, collector_uid, &payload, 65536, 30).await
    }
    pub async fn claim_cashu_execution(
        &self,
        original: &crate::payout::cashu::ExecutionRequest,
    ) -> Result<super::AuthenticatedCashuLease> {
        self.cashu_lease(
            original,
            Request::ClaimCashuExecution {
                request: Box::new(original.clone()),
            },
        )
        .await
    }

    pub async fn claim_cashu_replacement(
        &self,
        original_id: uuid::Uuid,
        replacement: &crate::payout::cashu::ExecutionRequest,
    ) -> Result<super::AuthenticatedCashuLease> {
        self.cashu_lease(
            replacement,
            Request::ClaimCashuReplacement {
                original_id,
                request: Box::new(replacement.clone()),
            },
        )
        .await
    }

    pub async fn retire_cashu_replacement(
        &self,
        original_id: uuid::Uuid,
        candidate: &crate::payout::cashu::ExecutionRequest,
        collector_unreserved: bool,
    ) -> Result<bool> {
        candidate.validate()?;
        match self
            .request(&Request::RetireCashuReplacement {
                original_id,
                request: Box::new(candidate.clone()),
                collector_unreserved,
            })
            .await?
        {
            Response::CashuReplacementRetirement {
                disposition_id,
                retired,
            } if disposition_id == candidate.disposition_id => Ok(retired),
            _ => bail!("core rejected Cashu replacement retirement or returned another identity"),
        }
    }

    async fn cashu_lease(
        &self,
        expected: &crate::payout::cashu::ExecutionRequest,
        request: Request,
    ) -> Result<super::AuthenticatedCashuLease> {
        expected.validate()?;
        match self.request(&request).await? {
            Response::CashuExecutionClaim {
                request,
                observed_at,
            } if *request == *expected => {
                let lease = super::AuthenticatedCashuLease {
                    request: *request,
                    observed_at,
                };
                lease.terms(crate::cyberherd::calendar::now()?)?;
                Ok(lease)
            }
            _ => bail!("core rejected Cashu execution claim or returned different terms"),
        }
    }
    pub async fn claim_execution(
        &self,
        request: &crate::payout::execution::Request,
    ) -> Result<super::AuthenticatedExecutionLease> {
        request.quote()?;
        match self
            .request(&Request::ClaimPayoutExecution {
                request: Box::new(request.clone()),
            })
            .await?
        {
            Response::PayoutExecutionClaim { lease } => {
                lease.validate()?;
                if lease.record.request != *request {
                    bail!("core returned a different execution claim");
                }
                Ok(super::AuthenticatedExecutionLease {
                    lease: *lease,
                    core_uid: self.expected_uid,
                })
            }
            _ => bail!("core rejected execution identity; retain original work for reconciliation"),
        }
    }
    pub async fn execution_state(
        &self,
        epoch: uuid::Uuid,
        id: uuid::Uuid,
        owner: &str,
        member: &str,
    ) -> Result<super::AuthenticatedExecutionState> {
        crate::nostr_event::validate_public_key(owner)?;
        crate::nostr_event::validate_public_key(member)?;
        match self
            .request(&Request::PayoutExecutionState {
                expected_epoch: epoch,
                reservation_id: id,
                owner: owner.into(),
                member: member.into(),
            })
            .await?
        {
            Response::PayoutExecutionState { state } => {
                state.validate(epoch, id, owner, member)?;
                let claim = state.claim.map(|lease| super::AuthenticatedExecutionLease {
                    lease,
                    core_uid: self.expected_uid,
                });
                let page = AuthenticatedFundingPage {
                    page: state.page,
                    core_uid: self.expected_uid,
                };
                Ok(super::AuthenticatedExecutionState { page, claim })
            }
            _ => bail!("core did not return execution state"),
        }
    }
    pub fn new(socket: PathBuf, expected_uid: u32) -> Result<Self> {
        if !socket.is_absolute() || socket.as_os_str().len() > 100 {
            bail!("invalid core socket path");
        }
        Ok(Self {
            socket,
            expected_uid,
            pacing: None,
            operator: false,
        })
    }
    /// One shared FIFO for trusted background actors; server limits stay intact.
    pub(crate) fn with_request_spacing(mut self, interval: Duration) -> Self {
        self.pacing = Some(Arc::new(RequestPacing::new(interval)));
        self
    }
    /// Operator requests retain their existing short deadline and server gates.
    pub(crate) fn for_interactive_requests(&self) -> Self {
        Self {
            socket: self.socket.clone(),
            expected_uid: self.expected_uid,
            pacing: self.pacing.clone(),
            operator: true,
        }
    }
    async fn request(&self, request: &Request) -> Result<Response> {
        if let Some(pacing) = &self.pacing {
            pacing.wait(self.operator).await;
        }
        timeout(
            Duration::from_secs(if matches!(request, Request::PayoutOutcome { .. }) {
                25
            } else {
                12
            }),
            async {
                let mut stream = UnixStream::connect(&self.socket).await?;
                if stream.peer_cred()?.uid() != self.expected_uid {
                    bail!("core socket peer UID does not match expected identity");
                }
                write_frame(&mut stream, request).await?;
                read_frame(&mut stream).await
            },
        )
        .await
        .context("core request deadline exceeded")?
    }
    pub async fn payout_outcome(
        &self,
        packet: &crate::payout::outcome::Packet,
    ) -> Result<AuthenticatedOutcome> {
        packet.validate()?;
        self.outcome_request(
            &Request::PayoutOutcome {
                packet: Box::new(packet.clone()),
            },
            &packet.header,
        )
        .await
    }
    pub async fn payout_outcome_progress(
        &self,
        header: &crate::payout::outcome::Header,
    ) -> Result<AuthenticatedOutcome> {
        header.validate()?;
        self.outcome_request(
            &Request::PayoutOutcomeProgress {
                header: Box::new(header.clone()),
            },
            header,
        )
        .await
    }
    async fn outcome_request(
        &self,
        request: &Request,
        header: &crate::payout::outcome::Header,
    ) -> Result<AuthenticatedOutcome> {
        match self.request(request).await? {
            Response::PayoutOutcome { progress } => {
                progress.validate(header)?;
                Ok(AuthenticatedOutcome {
                    progress: *progress,
                    core_uid: self.expected_uid,
                })
            }
            _ => bail!("core did not verify payout outcome"),
        }
    }
    pub async fn events(
        &self,
        expected_epoch: Option<uuid::Uuid>,
        after: u64,
        limit: u16,
    ) -> Result<AuthenticatedBatch> {
        match self
            .request(&Request::Events {
                expected_epoch,
                after,
                limit,
            })
            .await?
        {
            Response::Events { batch } => {
                batch.validate(expected_epoch, after)?;
                Ok(AuthenticatedBatch {
                    batch: *batch,
                    core_uid: self.expected_uid,
                })
            }
            _ => bail!("core did not return an authenticated event batch"),
        }
    }
    pub async fn roster_overlay(&self, message: &crate::cyberherd::view::Overlay) -> Result<u64> {
        let expected = message.identity()?;
        match self
            .request(&Request::RosterOverlay {
                message: Box::new(message.clone()),
            })
            .await?
        {
            Response::RosterOverlay { identity, seq } if identity == expected && seq > 0 => Ok(seq),
            _ => bail!("core did not accept roster overlay"),
        }
    }
    pub async fn feeding_overlay(
        &self,
        message: &crate::cyberherd::feeding_delivery::Overlay,
    ) -> Result<u64> {
        message.validate()?;
        match self
            .request(&Request::FeedingOverlay {
                message: Box::new(message.clone()),
            })
            .await?
        {
            Response::FeedingOverlay { identity, seq }
                if identity == message.broadcast.proof.identity && seq > 0 =>
            {
                Ok(seq)
            }
            _ => bail!("core did not accept confirmed feeding presentation"),
        }
    }
    pub async fn lifecycle_context(&self) -> Result<super::LifecycleContext> {
        match self.request(&Request::LifecycleContext).await? {
            Response::LifecycleContext { state } => {
                if let Some(solar) = &state.solar {
                    solar.validate()?;
                }
                Ok(state)
            }
            _ => bail!("core did not return authenticated lifecycle context"),
        }
    }
    pub async fn safety(&self) -> Result<Safety> {
        match self.request(&Request::Safety).await? {
            Response::Safety { mut state } => {
                state.availability = state.current_availability(crate::cyberherd::calendar::now()?);
                Ok(state)
            }
            _ => bail!("core did not return authenticated safety state"),
        }
    }
    pub async fn reserve_reward(
        &self,
        epoch: uuid::Uuid,
        request_id: uuid::Uuid,
        owner: &str,
        plan_hash: &str,
        amount_sats: u64,
    ) -> Result<AuthenticatedReservation> {
        crate::nostr_event::validate_public_key(owner)?;
        crate::nostr_event::validate_hex(plan_hash, 32)?;
        match self
            .request(&Request::ReserveReward {
                expected_epoch: epoch,
                request_id,
                owner: owner.into(),
                plan_hash: plan_hash.into(),
                amount_sats,
            })
            .await?
        {
            Response::Reservation { reservation } => {
                reservation.validate()?;
                if reservation.epoch != epoch
                    || reservation.request_id != request_id
                    || reservation.owner != owner
                    || reservation.plan_hash != plan_hash
                    || reservation.reserved_sats != amount_sats
                {
                    bail!("core reservation does not match frozen request");
                }
                Ok(AuthenticatedReservation {
                    reservation: *reservation,
                    core_uid: self.expected_uid,
                })
            }
            _ => bail!("core did not authorize this reward reservation"),
        }
    }

    /// Read the exact confirmed Cashu lots backing a frozen operator allocation.
    pub async fn operator_funding(
        &self,
        plan: &crate::reward_funding::OperatorAllocation,
        after: i64,
    ) -> Result<crate::reward_funding::OperatorFundingPage> {
        if plan.collected_sats.checked_sub(plan.member_reserved_sats) != Some(plan.operator_sats)
            || plan.operator_sats == 0
            || plan.core_uid != self.expected_uid
            || after < 0
        {
            bail!("invalid operator allocation scope");
        }
        let Response::OperatorFunding { page } = self
            .request(&Request::OperatorFunding {
                expected_epoch: plan.epoch,
                request_id: plan.request_id,
                owner: plan.owner.clone(),
                after,
            })
            .await?
        else {
            bail!("core rejected operator funding read");
        };
        if page.epoch != plan.epoch
            || page.request_id != plan.request_id
            || page.owner != plan.owner
            || plan.funding_hash != page.funding.proof_hash
            || page.funding.retained_cashu_sats != plan.collected_sats
            || page.reservation.as_ref().map_or(0, |r| r.reserved_sats) != plan.member_reserved_sats
            || page.reservation.as_ref().map(|r| r.id) != plan.member_grant
            || page.after != after
            || page.through < after
            || (page.more && page.through == after)
            || page.allocations.len() > crate::reward_funding::MAX_FUNDING_PARTS
        {
            bail!("core funding differs from the frozen operator allocation");
        }
        if let Some(reservation) = &page.reservation {
            reservation.validate()?;
            if reservation.owner != plan.owner
                || reservation.epoch != plan.epoch
                || reservation.request_id != plan.request_id
                || reservation.plan_hash != plan.plan_hash
                || reservation.funding_hash != page.funding.proof_hash
            {
                bail!("member reservation differs from operator plan");
            }
        }
        let mut cursor = after;
        for allocation in &page.allocations {
            allocation.anchor.validate()?;
            if allocation.ledger_id <= cursor
                || allocation.ledger_id > page.through
                || allocation.consumed_sats == 0
                || allocation.consumed_sats > plan.collected_sats
            {
                bail!("invalid operator funding allocation");
            }
            cursor = allocation.ledger_id;
        }
        Ok(*page)
    }

    pub async fn payout_funding(
        &self,
        epoch: uuid::Uuid,
        reservation_id: uuid::Uuid,
        owner: &str,
        after: i64,
    ) -> Result<AuthenticatedFundingPage> {
        crate::nostr_event::validate_public_key(owner)?;
        if epoch.is_nil() || reservation_id.is_nil() || after < 0 {
            bail!("invalid payout funding read scope");
        }
        match self
            .request(&Request::PayoutFunding {
                expected_epoch: epoch,
                reservation_id,
                owner: owner.into(),
                after,
            })
            .await?
        {
            Response::PayoutFunding { mut page } => {
                page.validate()?;
                let now = crate::cyberherd::calendar::now()?;
                page.execution_enabled = page.execution_permitted(now);
                page.cashu_invoice_enabled = page.cashu_invoice_permitted(now);
                if page.reservation.epoch != epoch
                    || page.reservation.id != reservation_id
                    || page.reservation.owner != owner
                    || page.after != after
                {
                    bail!("core returned a different payout funding scope");
                }
                Ok(AuthenticatedFundingPage {
                    page: *page,
                    core_uid: self.expected_uid,
                })
            }
            _ => bail!("core did not authorize payout funding read"),
        }
    }

    pub async fn reward_allowance(
        &self,
        epoch: uuid::Uuid,
        request_id: uuid::Uuid,
        owner: &str,
    ) -> Result<AuthenticatedAllowance> {
        crate::nostr_event::validate_public_key(owner)?;
        match self
            .request(&Request::RewardAllowance {
                expected_epoch: epoch,
                request_id,
                owner: owner.into(),
            })
            .await?
        {
            Response::Allowance { allowance } => {
                allowance.validate()?;
                if allowance.epoch != epoch
                    || allowance.request_id != request_id
                    || allowance.owner != owner
                {
                    bail!("core allowance does not match confirmed feeding scope");
                }
                Ok(AuthenticatedAllowance {
                    allowance: *allowance,
                    core_uid: self.expected_uid,
                })
            }
            _ => bail!("core did not authorize reward planning"),
        }
    }
}

async fn read_frame<T: DeserializeOwned>(stream: &mut UnixStream) -> Result<T> {
    let length = usize::try_from(stream.read_u32().await?)?;
    if length == 0 || length > MAX_FRAME {
        bail!("core frame exceeds bound");
    }
    let mut bytes = vec![0; length];
    stream.read_exact(&mut bytes).await?;
    serde_json::from_slice(&bytes).context("invalid core frame schema")
}

async fn write_frame<T: Serialize>(stream: &mut UnixStream, value: &T) -> Result<()> {
    let bytes = serde_json::to_vec(value)?;
    if bytes.is_empty() || bytes.len() > MAX_FRAME {
        bail!("core frame exceeds bound");
    }
    stream.write_u32(u32::try_from(bytes.len())?).await?;
    stream.write_all(&bytes).await?;
    stream.flush().await?;
    Ok(())
}

/// Bridge failure must not stop core settlement/feeding workers. No optional
/// config means no socket or credential capability is created.
pub async fn run_optional(config: Option<BridgeConfig>, ledger: LedgerStore, mode: RuntimeMode) {
    run_optional_with_reader(config, ledger, mode, None).await;
}

pub async fn run_optional_with_reader(
    config: Option<BridgeConfig>,
    ledger: LedgerStore,
    mode: RuntimeMode,
    reader: Option<crate::payout::outcome::Reader>,
) {
    run_optional_with_readers(config, ledger, mode, reader, None).await;
}

pub async fn run_optional_with_readers(
    config: Option<BridgeConfig>,
    ledger: LedgerStore,
    mode: RuntimeMode,
    reader: Option<crate::payout::outcome::Reader>,
    collector: Option<crate::config::BreezCollectorConfig>,
) {
    let reader = reader.map(Arc::new);
    let Some(config) = config else {
        std::future::pending::<()>().await;
        return;
    };
    let Ok((uid, gid)) = self_credentials() else {
        return;
    };
    if uid == 0 || config.peer_uid == uid || config.group_gid == gid {
        tracing::error!(
            "core bridge disabled: runtime, peer and bridge-group identities must be separate"
        );
        return;
    }
    loop {
        if config.reward_policy.is_some() && ledger.initialize_reward_funding().await.is_err() {
            tracing::warn!(
                "reward funding unavailable; core financial workers continue independently"
            );
            tokio::time::sleep(Duration::from_secs(5)).await;
            continue;
        }
        match Server::bind(&config).await {
            Ok(mut server) => {
                server.collector = collector.clone();
                let _ = server
                    .run_with_reader(ledger.clone(), mode, reader.clone())
                    .await;
            }
            Err(_) => tracing::warn!(
                "core bridge unavailable; financial processing continues independently"
            ),
        }
        tokio::time::sleep(Duration::from_secs(5)).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{core_bridge::EventBody, domain::payment::SettledPayment};

    #[test]
    fn read_request_budget_has_finite_burst_and_monotonic_refill() {
        let now = Instant::now();
        let mut budget = ReadBudget::new(now);
        for _ in 0..4 {
            assert!(budget.allow(now));
        }
        assert!(!budget.allow(now));
        assert!(!budget.allow(now + Duration::from_millis(999)));
        assert!(budget.allow(now + Duration::from_millis(1000)));
        assert!(!budget.allow(now + Duration::from_millis(1000)));
        for _ in 0..4 {
            assert!(budget.allow(now + Duration::from_secs(100)));
        }
        assert!(!budget.allow(now + Duration::from_secs(100)));
    }

    #[test]
    fn payout_retry_flood_cannot_spend_intake_admission_or_fractional_refill() {
        let now = Instant::now();
        let mut budgets = RoleBudgets::new(now);
        for _ in 0..4 {
            assert!(budgets.allow(Role::Payout, now));
        }
        for millis in 0..1000 {
            assert!(!budgets.allow(Role::Payout, now + Duration::from_millis(millis)));
        }
        for _ in 0..4 {
            assert!(budgets.allow(Role::Intake, now));
        }
        assert!(!budgets.allow(Role::Intake, now));
        // Late observations must retain the fractional second for the next
        // refill rather than progressively slowing an on-time shared client.
        for millis in [1500, 2000, 3000] {
            assert!(budgets.allow(Role::Intake, now + Duration::from_millis(millis)));
            assert!(budgets.allow(Role::Payout, now + Duration::from_millis(millis)));
        }
    }

    async fn fixture(peer_offset: u32) -> (tempfile::TempDir, BridgeConfig, LedgerStore) {
        let root = tempfile::TempDir::new().unwrap();
        std::fs::set_permissions(root.path(), std::fs::Permissions::from_mode(0o750)).unwrap();
        let (uid, gid) = self_credentials().unwrap();
        let config = BridgeConfig {
            socket: root.path().join("core.sock"),
            peer_uid: uid + peer_offset,
            group_gid: gid,
            reward_policy: None,
            payout_peer_uid: None,
            delegated_feeder_messages: false,
            payout_execution_enabled: false,
            payout_account_id: None,
        };
        let ledger = LedgerStore::connect(&format!(
            "sqlite://{}",
            root.path().join("core.db").display()
        ))
        .await
        .unwrap();
        ledger
            .record_payment(&SettledPayment {
                source: "strike".into(),
                source_id: "synthetic-private-core".into(),
                payment_hash: None,
                address_user: "herd".into(),
                credit_pool: "herd".into(),
                amount_msat: 1_000_000,
                settled_at: None,
                context_json: None,
            })
            .await
            .unwrap();
        (root, config, ledger)
    }

    #[tokio::test]
    async fn admitted_event_read_waits_for_a_competing_turn_instead_of_losing_it() {
        use std::future::{Future as _, poll_fn};
        use std::task::Poll;
        let (_root, _config, ledger) = fixture(0).await;
        let resources = Resources {
            collector: None,
            reads: Arc::new(Semaphore::new(1)),
            verification: Arc::new(Semaphore::new(1)),
            reader: None,
            account: None,
        };
        let held = Arc::clone(&resources.reads).acquire_owned().await.unwrap();
        let (mut client, server) = UnixStream::pair().unwrap();
        write_frame(
            &mut client,
            &Request::Events {
                expected_epoch: None,
                after: 0,
                limit: 16,
            },
        )
        .await
        .unwrap();
        // Establish actual socket readiness before polling the protocol once.
        // No sleep or scheduler timing can substitute for waiting on the turn.
        server.readable().await.unwrap();
        let mut serving = Box::pin(serve_one(
            server,
            &ledger,
            RuntimeMode::Active,
            &resources,
            None,
            Role::Intake,
            false,
        ));
        // A cooperative-budget yield must not masquerade as waiting for the
        // occupied DB turn. This one readable-frame poll is otherwise bounded.
        let mut first_poll = Box::pin(tokio::task::unconstrained(serving.as_mut()));
        poll_fn(|cx| {
            assert!(
                first_poll.as_mut().poll(cx).is_pending(),
                "an admitted request must wait briefly instead of rejecting immediately"
            );
            Poll::Ready(())
        })
        .await;
        drop(first_poll);
        drop(held);
        timeout(Duration::from_secs(1), serving)
            .await
            .unwrap()
            .unwrap();
        let Response::Events { batch } = read_frame::<Response>(&mut client).await.unwrap() else {
            panic!("a released read turn must produce the original event batch");
        };
        assert_eq!(batch.through, 1);
        assert!(matches!(batch.events[0].body, EventBody::Payment(_)));
        assert_eq!(ledger.feed_credit_sats().await.unwrap(), 1000);
        assert_eq!(ledger.latest_event_seq().await.unwrap(), 1);
    }

    #[tokio::test]
    async fn occupied_read_turn_expires_and_does_not_strand_a_later_request() {
        let (_root, _config, ledger) = fixture(0).await;
        let resources = Resources {
            collector: None,
            reads: Arc::new(Semaphore::new(1)),
            verification: Arc::new(Semaphore::new(1)),
            reader: None,
            account: None,
        };
        let held = Arc::clone(&resources.reads).acquire_owned().await.unwrap();
        let request = Request::Events {
            expected_epoch: None,
            after: 0,
            limit: 16,
        };
        let (mut client, server) = UnixStream::pair().unwrap();
        write_frame(&mut client, &request).await.unwrap();
        timeout(
            Duration::from_secs(1),
            serve_one(
                server,
                &ledger,
                RuntimeMode::Active,
                &resources,
                None,
                Role::Intake,
                false,
            ),
        )
        .await
        .unwrap()
        .unwrap();
        assert!(matches!(
            read_frame::<Response>(&mut client).await.unwrap(),
            Response::Rejected
        ));
        drop(held);
        assert_eq!(resources.reads.available_permits(), 1);
        let (mut client, server) = UnixStream::pair().unwrap();
        write_frame(&mut client, &request).await.unwrap();
        timeout(
            Duration::from_secs(1),
            serve_one(
                server,
                &ledger,
                RuntimeMode::Active,
                &resources,
                None,
                Role::Intake,
                false,
            ),
        )
        .await
        .unwrap()
        .unwrap();
        assert!(matches!(
            read_frame::<Response>(&mut client).await.unwrap(),
            Response::Events { .. }
        ));
        assert_eq!(resources.reads.available_permits(), 1);
        assert_eq!(ledger.feed_credit_sats().await.unwrap(), 1000);
        assert_eq!(ledger.latest_event_seq().await.unwrap(), 1);
    }

    #[tokio::test]
    async fn actual_unix_peer_credentials_protect_reads_on_both_ends() {
        let (_root, config, ledger) = fixture(0).await;
        let server = Server::bind(&config).await.unwrap();
        let task = tokio::spawn(server.run(ledger.clone(), RuntimeMode::Active));
        let uid = self_credentials().unwrap().0;
        let client = Client::new(config.socket.clone(), uid).unwrap();
        let batch = client.events(None, 0, 16).await.unwrap();
        assert_eq!(batch.events.len(), 1);
        assert!(matches!(batch.events[0].body, EventBody::Payment(_)));
        let wrong = Client::new(config.socket.clone(), uid + 1).unwrap();
        assert!(wrong.events(None, 0, 16).await.is_err());
        assert!(
            client
                .events(Some(uuid::Uuid::new_v4()), 0, 16)
                .await
                .is_err()
        );
        assert_eq!(ledger.feed_credit_sats().await.unwrap(), 1000);
        assert_eq!(
            client.safety().await.unwrap().availability,
            super::super::Availability::Unknown
        );
        task.abort();
    }

    #[tokio::test]
    async fn server_rejects_the_wrong_peer_before_parsing_a_request() {
        let (_root, config, ledger) = fixture(1).await;
        let server = Server::bind(&config).await.unwrap();
        let task = tokio::spawn(server.run(ledger.clone(), RuntimeMode::Active));
        let client = Client::new(config.socket, self_credentials().unwrap().0).unwrap();
        assert!(client.events(None, 0, 16).await.is_err());
        assert_eq!(ledger.feed_credit_sats().await.unwrap(), 1000);
        task.abort();
    }

    #[tokio::test]
    async fn oversized_frames_and_forged_mutation_methods_never_reach_financial_state() {
        let (_root, config, ledger) = fixture(0).await;
        let server = Server::bind(&config).await.unwrap();
        let task = tokio::spawn(server.run(ledger.clone(), RuntimeMode::Active));
        for request in [
            serde_json::json!({"method":"credit","amount_sats":1000000}),
            serde_json::json!({"method":"events","after":0,"limit":1,"sql":"DELETE FROM ledger_entries"}),
        ] {
            let mut stream = UnixStream::connect(&config.socket).await.unwrap();
            write_frame(&mut stream, &request).await.unwrap();
            assert!(
                timeout(Duration::from_secs(2), read_frame::<Response>(&mut stream))
                    .await
                    .unwrap()
                    .is_err()
            );
        }
        let mut stream = UnixStream::connect(&config.socket).await.unwrap();
        stream.write_u32((MAX_FRAME + 1) as u32).await.unwrap();
        assert!(
            timeout(Duration::from_secs(2), read_frame::<Response>(&mut stream))
                .await
                .unwrap()
                .is_err()
        );
        assert_eq!(ledger.feed_credit_sats().await.unwrap(), 1000);
        assert_eq!(ledger.latest_event_seq().await.unwrap(), 1);
        task.abort();
    }

    #[tokio::test]
    async fn binding_preserves_live_or_unexpected_paths_and_only_reclaims_stale_owned_socket() {
        let (root, config, _ledger) = fixture(0).await;
        let first = Server::bind(&config).await.unwrap();
        assert!(Server::bind(&config).await.is_err());
        drop(first);
        let replacement = Server::bind(&config).await.unwrap();
        drop(replacement);
        std::fs::remove_file(&config.socket).unwrap();
        std::fs::write(&config.socket, b"must remain").unwrap();
        assert!(Server::bind(&config).await.is_err());
        assert_eq!(std::fs::read(&config.socket).unwrap(), b"must remain");
        std::fs::remove_file(&config.socket).unwrap();
        let target = root.path().join("target");
        std::fs::write(&target, b"preserve").unwrap();
        std::os::unix::fs::symlink(&target, &config.socket).unwrap();
        assert!(Server::bind(&config).await.is_err());
        assert_eq!(std::fs::read(target).unwrap(), b"preserve");
        std::fs::remove_file(&config.socket).unwrap();
        std::fs::set_permissions(root.path(), std::fs::Permissions::from_mode(0o770)).unwrap();
        assert!(Server::bind(&config).await.is_err());
    }

    #[tokio::test]
    async fn typed_allowance_requires_policy_mode_owner_epoch_and_actual_confirmation() {
        use crate::{nostr_event::test_event, reward_funding::RewardPolicy};
        for (enabled, mode) in [
            (false, RuntimeMode::Active),
            (true, RuntimeMode::Shadow),
            (true, RuntimeMode::Active),
        ] {
            let (_root, mut config, ledger) = fixture(0).await;
            ledger.initialize_reward_funding().await.unwrap();
            let id = ledger.begin_feed_attempt(1000).await.unwrap().unwrap();
            ledger.confirm_feed_attempt(id).await.unwrap();
            let epoch = ledger.overlay_stream_id().await.unwrap();
            let owner = test_event(1, 1, 100, "", vec![]).pubkey;
            if enabled {
                config.reward_policy = Some(RewardPolicy {
                    funding_source: Default::default(),
                    owner: owner.clone(),
                    member_percent_ceiling: 10,
                    max_sats_per_feed: 100,
                    max_sats_per_24h: 1000,
                });
            }
            let server = Server::bind(&config).await.unwrap();
            let task = tokio::spawn(server.run(ledger.clone(), mode));
            let uid = self_credentials().unwrap().0;
            let client = Client::new(config.socket.clone(), uid).unwrap();
            let value = client.reward_allowance(epoch, id, &owner).await;
            if enabled && mode != RuntimeMode::Shadow {
                let value = value.unwrap();
                assert_eq!(value.core_uid(), uid);
                assert_eq!(
                    (
                        value.allowance().funding.strike_sats,
                        value.allowance().threshold_sats,
                        value.allowance().available_sats
                    ),
                    (1000, 1000, 1000)
                );
                let wrong = test_event(2, 1, 100, "", vec![]).pubkey;
                assert!(client.reward_allowance(epoch, id, &wrong).await.is_err());
                assert!(
                    client
                        .reward_allowance(uuid::Uuid::new_v4(), id, &owner)
                        .await
                        .is_err()
                );
                assert!(
                    client
                        .reward_allowance(epoch, uuid::Uuid::new_v4(), &owner)
                        .await
                        .is_err()
                );
            } else {
                assert!(value.is_err());
            }
            assert_eq!(ledger.feed_credit_sats().await.unwrap(), 0);
            task.abort();
            let _ = task.await;
        }
    }

    #[tokio::test]
    async fn typed_reward_reservations_require_root_policy_mode_owner_and_exact_frozen_plan() {
        use crate::{nostr_event::test_event, reward_funding::RewardPolicy};
        for (enabled, mode) in [
            (false, RuntimeMode::Active),
            (true, RuntimeMode::Shadow),
            (true, RuntimeMode::Active),
        ] {
            let (root, mut config, ledger) = fixture(0).await;
            ledger.initialize_reward_funding().await.unwrap();
            let id = ledger.begin_feed_attempt(1000).await.unwrap().unwrap();
            ledger.confirm_feed_attempt(id).await.unwrap();
            let epoch = ledger.overlay_stream_id().await.unwrap();
            let owner = test_event(1, 1, 100, "", vec![]).pubkey;
            if enabled {
                config.reward_policy = Some(RewardPolicy {
                    funding_source: Default::default(),
                    owner: owner.clone(),
                    member_percent_ceiling: 10,
                    max_sats_per_feed: 100,
                    max_sats_per_24h: 1000,
                });
            }
            let server = Server::bind(&config).await.unwrap();
            let task = tokio::spawn(server.run(ledger.clone(), mode));
            let uid = self_credentials().unwrap().0;
            let client = Client::new(config.socket.clone(), uid).unwrap();
            let hash = "ab".repeat(32);
            if !enabled || mode == RuntimeMode::Shadow {
                assert!(
                    client
                        .reserve_reward(epoch, id, &owner, &hash, 100)
                        .await
                        .is_err()
                );
                let pool = sqlx::SqlitePool::connect(&format!(
                    "sqlite://{}",
                    root.path().join("core.db").display()
                ))
                .await
                .unwrap();
                let n: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM reward_reservations")
                    .fetch_one(&pool)
                    .await
                    .unwrap();
                assert_eq!(n, 0);
            } else {
                let wrong = test_event(2, 1, 100, "", vec![]).pubkey;
                assert!(
                    client
                        .reserve_reward(epoch, id, &wrong, &hash, 100)
                        .await
                        .is_err()
                );
                let first = client
                    .reserve_reward(epoch, id, &owner, &hash, 100)
                    .await
                    .unwrap();
                assert_eq!(first.core_uid(), uid);
                assert_eq!(first.reservation().reserved_sats, 100);
                assert_eq!(
                    client
                        .reserve_reward(epoch, id, &owner, &hash, 100)
                        .await
                        .unwrap()
                        .reservation(),
                    first.reservation()
                );
                assert!(
                    client
                        .reserve_reward(epoch, id, &owner, &"cd".repeat(32), 100)
                        .await
                        .is_err()
                );
            }
            assert_eq!(ledger.feed_credit_sats().await.unwrap(), 0);
            task.abort();
            let _ = task.await;
        }
    }
    #[tokio::test]
    async fn shared_client_pacing_keeps_background_actors_within_server_admission() {
        let (_root, config, ledger) = fixture(0).await;
        let server = Server::bind(&config).await.unwrap();
        let task = tokio::spawn(server.run(ledger, RuntimeMode::Active));
        let client = Client::new(config.socket, self_credentials().unwrap().0)
            .unwrap()
            .with_request_spacing(Duration::from_millis(1100));
        let operator = client.for_interactive_requests();
        let mut readers = tokio::task::JoinSet::new();
        for _ in 0..6 {
            let client = client.clone();
            readers.spawn(async move { client.safety().await });
        }
        timeout(Duration::from_secs(8), async {
            for _ in 0..6 {
                timeout(Duration::from_secs(2), operator.safety())
                    .await
                    .unwrap()
                    .unwrap();
            }
        })
        .await
        .unwrap();
        timeout(Duration::from_secs(10), async {
            while let Some(result) = readers.join_next().await {
                result.unwrap().unwrap();
            }
        })
        .await
        .unwrap();
        task.abort();
    }

    #[tokio::test]
    async fn operator_takes_next_paced_slot_and_cancellation_cannot_strand_background_fifo() {
        let pacing = Arc::new(RequestPacing::new(Duration::from_millis(10)));
        *pacing.next.lock().await = Instant::now() + Duration::from_secs(3600);
        let (sent, mut received) = tokio::sync::mpsc::unbounded_channel();
        let background = tokio::spawn({
            let pacing = pacing.clone();
            let sent = sent.clone();
            async move {
                pacing.wait(false).await;
                sent.send("background").unwrap();
            }
        });
        timeout(Duration::from_secs(1), async {
            while pacing.background.try_lock().is_ok() {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        let operator = tokio::spawn({
            let pacing = pacing.clone();
            async move {
                pacing.wait(true).await;
                sent.send("operator").unwrap();
            }
        });
        timeout(Duration::from_secs(1), async {
            while pacing.operators.load(Ordering::Acquire) == 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        *pacing.next.lock().await = Instant::now();
        pacing.changed.notify_waiters();
        assert_eq!(
            timeout(Duration::from_secs(1), received.recv())
                .await
                .unwrap(),
            Some("operator")
        );
        assert_eq!(
            timeout(Duration::from_secs(1), received.recv())
                .await
                .unwrap(),
            Some("background")
        );
        operator.await.unwrap();
        background.await.unwrap();
        *pacing.next.lock().await = Instant::now() + Duration::from_secs(3600);
        let cancelled = tokio::spawn({
            let pacing = pacing.clone();
            async move {
                pacing.wait(true).await;
            }
        });
        timeout(Duration::from_secs(1), async {
            while pacing.operators.load(Ordering::Acquire) == 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        cancelled.abort();
        assert!(cancelled.await.unwrap_err().is_cancelled());
        assert_eq!(pacing.operators.load(Ordering::Acquire), 0);
        *pacing.next.lock().await = Instant::now();
        timeout(Duration::from_secs(1), pacing.wait(false))
            .await
            .unwrap();
    }
}
