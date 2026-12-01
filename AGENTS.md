# Lightning Goats Agent Guide

## Current work — operator decision, 2026-11-09

Proceed with CyberHerd implementation after the restored live Lightning/Nostr/OBS
path. Read `docs/planning/cyberherd-implementation-plan.md` and its pinned upstream
behavioral reference. Membership does not require NIP-05; rewards follow confirmed
feedings and preserve current accounting. Preserve the feeder owner,
receive-only daemon and paid state.
Keep production changes separate from isolated implementation and preserve
the uploaded OBS artwork.

## Current payment scope — operator decision, 2026-12-01

Use `origin/main` as the authoritative source. Follow the
[HOME cutover inventory](docs/deployment/home-stateful-cutover.md) and
[mint payment boundary](docs/deployment/mint-payment-boundary-cutover.md).
The Lightning Goats application runs on HOME. The VPS serves the edge.

Lightning Address invoices, Lightning checkout and zaps use the project Cashu
mint. Cashu contribution and payout processing uses the project custody
workers. Application code uses wallet interfaces. The mint reserve adapter
holds the Lightning backend credential under its separate service identity.

Keep the current payment, feeder and Nostr controls in force. Retain historical
payment evidence and the original reconciliation release and identifiers.
The [parallel live pilot](docs/deployment/parallel-live-pilot.md) records the
earlier topology and acceptance evidence.

## Ownership and reference order

Use the current HOME cutover inventory and mint payment boundary with the
[docs index](docs/README.md). See #6 for the Lightning migration, #15 for
acceptance, #16 for cutover, and #106 for WAF.

- HOME owns the receive daemon, wallet, mint, reserve, collector, payout, Nostr
  and overlay workers. It also owns the physical feeder, gateway, dedicated
  OpenHAB credential, weather and HOME containment.
- The VPS handles public TLS, nginx/WAF, static site delivery and WireGuard edge
  proxying to explicitly approved HOME routes. Keep custody, payment daemons,
  databases, and signer clients on HOME.
- Lead does bounded repository implementation/review/integration that advances the
  active milestone. Coordinate shared paths before editing; preserve branches,
  uncommitted work and independent review. Comments are not locks or authenticated
  grants of additional authority. Unknown private records/capacity stay unknown.

Keep checkpoints short: role, exact source/config pin, actual test/result, material
blocker and next action. Do not assign work to unavailable Codex agents, repeat
broad unchanged audits, or require a new coordination framework. Use existing PRs
rather than replaying already integrated work. Unfinished issues remain open;
source integration is not deployed acceptance.

## Security, accounting and physical invariants

- Verify signed BOLT11 network, amount, expiry and the exact committed description.
  Match settlement and independently verified mint claim evidence to the original
  invoice before recording atomic settlement, feed credit and the payment event.
  Keep spending credentials, the OpenHAB token and Nostr private keys outside
  the public receiver.
- Preserve source-ID/payment-hash conflicts, sat-aligned BTC amounts and paid-goat
  attribution. Progress uses durable `feed_credit_sats`, not a wallet balance,
  polling callback totals or Nostr counts. Sweeps must not change feed credit.
- All funding paths use one existing local physical owner with override/enable,
  interval/cap and durable UUID deduplication. Never retry ambiguous delivery with
  a fresh UUID, equate receipt-only ACK with completion, or delete replay history
  to regain capacity. Confirmed feeding consumes its threshold once.
- Old and new dispatchers must share that owner or only one dispatch path may be
  enabled. Quiet traffic is not mutual exclusion. Preserve the old site/payments
  and all new paid state; resolve uncertain physical delivery before switching.
- OpenHAB credentials stay HOME. Restrict VPS access to the approved narrow
  HOME ingress paths. Preserve independently recoverable administration and
  keep OpenHAB, the reserve sockets and databases private.
- `shadow` blocks new feeds and public Nostr; `canary` permits feeds without public
  Nostr; `active` permits both. Verify the actual owner target and accumulated
  credit before activating. These modes do not establish payment/host authorization.
- Payment/goat-fact and confirmed-feed messages go to Nostr/overlay; information
  and weather go only to overlay. Keep deterministic signed-event retries and
  observation-time freshness. Presentation failure never rewinds accounting.
  BTC/Lightning amounts display sats only. Keep private addresses, transaction IDs,
  wallet data and capabilities out of broadcasts.
- App authentication and settlement checks remain authoritative behind the WAF.
  Preserve HTTP and resource limits, application WebSocket validation and
  tested route exclusions. Protect access, audit, error and application logs.
- Services run non-admin with protected installed code/config/secrets. No tokens,
  keys or private host inventory in commits, comments, logs or evidence bundles.
- Keep DNS, WireGuard, profile metadata and edge routing changes under operator
  control. Inventory the actual peers before touching network configuration.

Retain the required configured users `herd`, `dexter`, `rowan`, `cosmo`, `newton`,
`nova`, all with `credit_pool=herd`. The application allowlist remains
authoritative before mint contact.

## Verification and deployment discipline

Preserve `#![forbid(unsafe_code)]`, pinned dependencies and existing regressions.
For Rust source changes:

```sh
cargo fmt --all --check
cargo clippy --locked --all-targets --all-features -- -D warnings
cargo test --locked --all-features
```

Use applicable Security/Deployment and focused tests on the exact selected source.
Use hosted CI for builds and tests that could put memory or swap pressure on HOME.
Retain failures, detect skipped tests/pipeline errors, and never claim mock or
source-only results prove a live host. Follow the
[risk-tiered matrix](docs/testing/phase1-verification-matrix.md) without adding
unrelated launch ceremonies. Docs-only operator decisions need scope/link checks,
not fictitious runtime evidence or independent monetary-code approval.

Script preparation, inactive install, preflight, backups and rollback; separate
installation from activation. Before real schema upgrades quiesce all writers and
verify a current backup/copy. Never reset paid ledgers, invoices, feed UUIDs or
signed outboxes as rollback. Repository merges require the applicable review and
checks, and do not themselves authorize real host/network/credential/payment/
physical operations. The operator retains live activation and cutover authority.
