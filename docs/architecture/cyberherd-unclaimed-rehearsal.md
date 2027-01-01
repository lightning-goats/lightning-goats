# First reward with no usable address

[CAS #92](https://github.com/lightning-goats/cashu-address-server/issues/92)
follows wallet acceptance. The one-sat wallet trial uses separately funded
wallets. It must never depend on a CyberHerd payment or real feeding.

## Current route and amount

| Stage | Source | Current consequence |
| --- | --- | --- |
| Signed identity and participation | [Profile parsing](../../src/cyberherd/targets.rs), [roster transitions](../../src/cyberherd/membership.rs) | A missing address can prevent a zero-value social join. A qualifying paid interaction can admit a member without one. Active membership, a ban, a full herd and eligibility to receive sats are distinct. |
| Evidence for this feeding | [Barrier and reward planner](cyberherd-reward-planning.md) | Use the frozen eligible roster and proven funding. Unknown or stale discovery stops planning. Historical and virtual credit creates no new payment right. |
| Current preference | [Member choice](../../src/cyberherd/operator_http.rs), [private request](../../src/cyberherd/private_reward.rs), [worker](../../src/cyberherd/reward_worker.rs) | A signed opt-in can already supply an ecash destination. Preserve it, working external Lightning destinations and operational exclusions. Do not manufacture a wallet lock from a social key. |
| Address missing at freeze | [Planning](../../src/cyberherd/rewards.rs), [transaction](../../src/cyberherd/reward_store.rs) | A signed negative without an ecash route can become `NoAddress`. Normalized invalid fields can have the same label. An absent profile is `MissingProfile`. Both are excluded from weights and receive zero gross. |
| Failed recipient discovery or limits | [Planning](../../src/cyberherd/rewards.rs) | `RecipientUnavailable` and amount limits can retain proposed gross with zero net and no reservation. Never appropriate that amount or reallocate an existing payment. |
| Authorized payout | [Export](../../src/cyberherd/payout_bridge.rs), [admission](cyberherd-payout-journal.md), [execution](cyberherd-execution-claims.md), [outcome](cyberherd-payout-outcomes.md) | Only the authenticated funded plan can progress. Reconcile lost acknowledgments against the original execution. No new recipient or payment while settlement is uncertain. |

## Executable experiment

[The test module](../../src/cyberherd/first_reward_tests.rs) runs only in
the Unix test build. Run the following in a disposable checkout.

```sh
cargo test --locked --all-features --lib first_reward
cargo test --locked --all-features --lib cyberherd::rewards_tests
cargo test --locked --all-features --lib lost_execute_response_recovers_only_same_quote
```

The experiment uses the actual planner, core reservation, signed profiles,
NIP-98 verifier, private request parser, member preference revision and
file-backed SQLite. The only added tables belong to the temporary fixture.
A **separate synthetic one-sat allocation** tests the effect of a possible
future policy. No amount is inferred from a skip. Existing plans keep their
original members, amounts, hash and reservation.

- Require a signed absent or null `lud16`. A malformed field, failed
  lookup, working recipient or unfunded case cannot create a hold.
- A unique funding record binds the plan and participant. Replayed events
  yield one operation and private challenge. Expiry disables claim use
  without erasing the obligation. The exercise sends no invitation.
- Require matching signatures from the member and a **fixture enrollment
  witness** over owner, participant, operation, challenge, deadline, amount,
  method, preference revision and exact request digest. Recheck discovery,
  current signed profile, revision and roster in the transaction.
- Race two requests. Exactly one advances the operation to uncertain before
  simulated dispatch. Close and reopen the database. Replays and a later
  change to the original address cannot authorize a second attempt. Only the
  original route can accept the test result. Duplicate confirmation is
  idempotent and conflicting confirmation fails.

## Before real work can be admitted

The existing skip has no funded liability. A new prospective allocation
needs an approved source, per-person and total caps, accounting for any
fees, a durable reservation outside unrelated recipients' budgets and an
auditable disposition for unclaimed amounts. Define retention, renewal,
expiry, beneficiary recovery and operator review before enabling it. Keep
unresolved funds held. Do not backfill old skips.

The fixture witness must be replaced with independently verified enrollment
and control of the selected destination. Invitations need confidential
delivery, deduplication, rate limits and revocation. Keep values and
identifiers out of public notices. Revalidate the route before commitment.
If an address returns or is definitively unusable, hold the old obligation
until the original status and the participant's signed choice are known.
After possible submission, preserve the precise attempt and reconcile only
that attempt.

No live migration, grant, signer, payout, invitation, public event,
membership change or physical action follows from these tests. Future
integration must use the existing isolated payout authority and audited
outcome path. A new participant must independently verify spendable
receipt, backup, restoration and use of the same wallet through the
approved client before first-reward acceptance.
