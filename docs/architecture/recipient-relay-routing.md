# Public recipient relay routing — live 2026-11-15

Operator decisions: supplement direct public publishing with Send It; publish
user interactions to their relays; fully use Nostr relay-list conventions; do not
measure downstream visibility. No read-after-publication probes, propagation
scores or event-presence measurement are introduced. Relay-list metadata queries
and matching publication ACKs are protocol work, not downstream measurement.

## Audience and lists

NIP-65 kind 10002 `r` tags with `read` or no marker identify recipient inboxes for
public mentions; `write`-only destinations do not. Only the named person's valid
BIP-340 signed record is accepted. Newer created-at wins; equal time uses lowest
ID per NIP-01. Future/expired/invalid lists and non-public/insecure destinations
are refused. Explicit empty/new write-only records supersede earlier inboxes;
refreshes cannot roll an observed head backward. Metadata is cached for fifteen
minutes (negative results one minute), with bounded users/relays/cache size.
NIP-19 npub/nprofile references identify mentioned people. Public nprofile and
p-tag relay hints are bounded metadata-discovery sources; only a verified signed
NIP-65 record authorizes extra public delivery destinations. Hints never become
private inbox authority. Discovery uses configured public
readable relays and excludes Send It, which denies subscriptions.

New CyberHerd notes freeze base plus recipient read relays with their immutable
message record, outside network work/write locks and with source-cursor recheck.
The author’s verified write relays are also included. Their existing per-relay
outbox and receipts retry exact signed bytes. The core plans its configured
relays before optional NIP-65 discovery. A separate worker records discovered
destinations against the same signed event, even if a direct relay has already
acknowledged it. The core allows up to four publication attempts in flight and
prioritizes configured direct relays for notes awaiting their first direct
ACK. Up to eight addressed
users/eight inbox relays each, eight author write relays, and up to eight configured relays fit the 80-destination public limit.
Outages do not change financial accounting, feeder work or signed text.

The author's existing signed kind-10002 list is preserved when configured storage
write relays are added; existing read policy is not replaced. Missing author
metadata never authorizes inventing/replacing a list. New advertisement fields
are frozen before NIP-46 signing. Core copies the retained author list to public
note destinations through durable metadata route extensions. CyberHerd attaches
its observed author list best-effort on successful member-note destinations.
The write-only broadcaster is not advertised as a readable author outbox.

NIP-17 gift wraps use the separate kind-10050 inbox list, as the existing browser
contact flow already does. Public NIP-65 read lists and broadcasters never become
private-contact fallbacks. Additional browser/backend/retained-delivery guards
reject Send It for private contacts. NIP-57 receipts continue to honor the exact
signed zap request's receipt relays, independently of membership admission.

## Durable state without financial/schema migration

Core publication uses the existing extensible event-log contract for immutable
`nostr_publication_plan`, `nostr_publication_plan_extension` (additive public
destinations and author metadata),
`nostr_publication_attempt`, `nostr_publication_ack`, `nostr_relay_metadata_intent`
and `nostr_relay_metadata_observed` records. The original signed outbox is retained.
An incremental in-memory projection replays the sequence-indexed journal in bounded batches at startup and consumes only new records during polling; accepted routes leave its pending queue. No correlated historical JSON scans occur in the reservation loop. The projection has no independent authority or backup requirement. Leased attempts and exponential per-relay retry prevent a failed destination from
blocking later notes; accepted destinations survive restarts. Broadcaster acceptance
is recorded separately and cannot alone mark an event directly delivered. A relay
ACK is not evidence of wider propagation or retention guarantees. No old published
payment notes or suppressed lifecycle notices are bulk replayed.

These event types never render as public payment/feed messages or create paid
credit. All four existing journals and replay history remain authoritative; no
new journal, migration, credential or spending capability is added.

## Current status

The Send It addition is live in core/CyberHerd public publishing configuration,
with existing direct relays, contact/bunker routes and lifecycle/chat opt-outs
preserved. Root-private review:
`/var/lib/lightning-goats-upgrades/sendit-broadcast-20261115-review/RESULT.json`,
SHA256 `51c9f76957bfbc9d964273da8af9f36d05624eaeecc4f327fca025579f30d8ed`.
Only core/member services restarted; no program/schema change occurred. The initial
immediate readiness check raced startup; later health checks passed without another
restart. No downstream visibility query was performed for this rollout.

The routing programs and private-contact broadcaster guard are now deployed from
PR #133. Exact-source Rust (449 library tests plus integrations), Clippy, audit,
real isolated nak, website, packaging and native systemd checks all passed.
A fresh native four-journal checkpoint was verified by both the installed and
candidate verifiers before replacing two programs and the contact asset. All four
services resumed with pinned executables and passing health checks. Financial
schemas, existing credentials, unit files, limits and feeder controls stayed exact.
See the [deployment record](../testing/recipient-relay-routing-live-20261115.md)
for source/artifact identities, rollback boundary and retained evidence.

References: [NIP-65](https://github.com/nostr-protocol/nips/blob/master/65.md),
[NIP-17](https://github.com/nostr-protocol/nips/blob/master/17.md),
[Send It](https://github.com/Spl0itable/nosflare#send-it-blaster).
