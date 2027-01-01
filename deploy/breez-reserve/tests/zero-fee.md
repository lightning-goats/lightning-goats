# Offline Cashu settlement experiment

This is a test of **Cashu transfers only**. The funding control uses a
disposable signed regtest invoice, the patched reserve adapter and a simulated
reserve response. Internal settlement of an ordinary public invoice remains
disabled. A missing receipt, knowledge of a preimage or invoice expiry cannot
rule out an external settlement already in flight.

## Inputs and commands

Use Python 3.11, the isolated dependencies for Nutshell 0.22.1 and a fresh
test copy of commit `3ab0137b0c6b214cecc2f883be606a668ae74e60`. Apply
`mint/nutshell.patch` and `mint/runtime-deps.patch` exactly as in
[the build recipe](../build.sh). The patched copy needs the adapter at
`cashu/lightning/goats_reserve.py`, both `goats_*.py` helpers in that
directory, and `operator_proofs.py` at the root. Use no installed mint,
configuration or production data. From this test directory, with
`PATCHED` pointing to that source tree and `PYTHON` to its test interpreter,
run each in a separate offline process.

```sh
PYTHONPATH="$PATCHED" "$PYTHON" -B zero_fee_acceptance.py
PYTHONPATH="$PATCHED" "$PYTHON" -B zero_fee_acceptance.py --sponsor
PYTHONPATH="$PATCHED" "$PYTHON" -B sponsored_groups.py
```

The test constructs a new temporary directory and random test identities.
It denies socket connections and listener creation in Python. Use a
disconnected workspace as an independent boundary. Only aggregate results
should be retained.

## What the assertions establish

- Initial funding requires settlement and an authorized mint quote. An
  unpaid quote, duplicate issuance and internal project-invoice melt fail.
- A zero-input-fee keyset supports 1, 21 and 100 sat transfers both ways.
  Each leg consumes the sender inputs and produces a recipient lock. The
  recipient redeems the lock in a separate swap. Reopening SQLite and
  restoring blinded outputs after lost responses recovers the same results.
  Wrong recipients and duplicate spends fail. Outstanding value and backing
  remain equal, without reserve calls during the transfers.
- In the second process a synthetic retired 100 ppk keyset keeps its terms.
  Three separately funded 1 sat sponsor inputs pay three 1 sat input fees.
  The 122 sat principal survives conversion and redemption. The watchdog
  checks backing before and after conversion. This case uses one fee-bearing
  keyset and one zero-fee keyset. It does not qualify mixing two positive
  rates or changing historical keyset terms.
- The third process separates two different synthetic legacy keysets.
  It rejects a mixed batch, a repeated input and insufficient sponsorship
  before consuming any proof. Each swap uses only one old keyset and
  the zero-rate pool. It recovers both lost replies, spends both sats
  from the new set and verifies 2 sats outstanding plus 2 sats in fees
  against 4 sats of backing. The sponsor pays for each separately rounded
  operation. Budget for that difference before promising reimbursement.

The sponsor and owner are separate test signers inside one trusted harness.
A real subsidy would also require a funded budget, authorization that binds
the exact outputs and both input sets, and durable recovery for both parties.
A zero rate applies to all users of the new keyset, including its use on
other routes. Review lost mint revenue and preserve external routing and
service pricing separately. This experiment changes no runtime policy and
provides no evidence of an inbound invoice exclusion operation.

## Mixed-keyset accounting

[NUT-02](https://cashubtc.github.io/nuts/legacy/02/) rounds the sum of
input rates once per transaction. Rounding again for each keyset can
overstate earned fees. For example, one proof each at 1, 100, 200 and
0 parts per thousand costs 1 sat. The old counters recorded 3 sats.
After swapping 4 sats for 3, the backing check would then require 6 sats
even though all 4 were still present.

The mint now passes the charged amount to the same database writer for
swaps and settled melts. It allocates each keyset its whole units, then
awards the remaining units by descending fractional remainder, breaking
ties by ascending keyset ID. This is a local accounting convention. The
example records 0, 0, 1 and 0 sats respectively, independent of proof
order. The writer checks the aggregate against the original proof rates
and rejects inconsistent caller-supplied breakdowns before posting.

Use the disposable setup above. From this directory run each case in a
fresh process. The collector import supplies only the test output builder.

```sh
for scenario in arithmetic swap melt pending late; do
    PYTHONPATH="$PATCHED:$(pwd)/../collector" "$PYTHON" -B input_fee_acceptance.py "$scenario" || exit 1
done
```

- The arithmetic check covers repeated proofs from a keyset, equal
  remainders, rates above 1,000, fee-free inputs and legacy breakdowns.
- The swap restores the original recipient lock, refuses a wrong owner and
  both replays, and checks that a real shortfall in the fixture still fails.
  Only the earned sat can become a new locked operator output.
- The two simulated melts each spend 5 sats of inputs. One sat covers the
  invoice, one the routing cost and one the input fee. The unused 2 sats
  return as [change](https://cashubtc.github.io/nuts/legacy/08/).
  The delayed case loses the dispatch response, rejects a stale attempt,
  an obsolete lease and an incorrect fee map, then interrupts the database
  transaction after the fee update. Two competing status lookups after
  reopening must leave a single charge and the original change.
- The `late` case holds one pending reader until a different reader settles
  that same attempt. Before the state check it made a fourth status request
  against the simulated reserve. One dispatch and one fee posting were
  observed even in the failing case. The current check refuses a recovery
  lease for a state different from the observation that requested it.
  The late reader can report pending. Two further cold reads must recover
  the same paid result, matching change and fee without provider contact.

Only new postings use this split. No existing counter, keyset rate,
wallet price, reserve policy or watchdog limit is changed. Historical
reconciliation would require independent evidence of the inputs, charges,
postings and prior conversions. Do not infer past earnings or adjust
balances from these experiments. The [offline comparison](fee-evidence.md)
checks independent movement and posting evidence when it exists. Its
synthetic cases cover overcounting, timing and offsetting errors. The
swap and both melts also compare actual disposable wallet movements with
counter deltas after restart.

## Can an ordinary public invoice have one winner?

**Blocked for the pinned reserve.** The missing operation would decide
between external settlement and permanent exclusion of external settlement,
including in-flight parts. Both outcomes must survive a lost reply and be
queryable by the original invoice and operation. No such wallet guarantee
was found. Keep the project invoice guard in place.

| Question | Source at the reviewed pin | Finding |
| --- | --- | --- |
| Can the caller supply a preimage? | [SDK receive](https://github.com/breez/spark-sdk/blob/5bb1ca5229cd4d6d4e8cf66dfe9d01224db6cd2d/crates/breez-sdk/core/src/sdk/payments/receive.rs#L440-L480) and [receive guide](https://sdk-doc-spark.breez.technology/guide/receive_payment.html) | Yes. The public receive method uses a memo. The preimage and hash-only options are mutually exclusive. Both suppress the direct Spark address. |
| Can the lower layer bind a description hash? | [Invoice construction](https://github.com/breez/spark-sdk/blob/5bb1ca5229cd4d6d4e8cf66dfe9d01224db6cd2d/crates/spark/src/services/lightning.rs#L483-L571) | Yes. Signer and caller modes provide preimage shares. Hash-only mode withholds shares. The receive path validates the returned invoice. A supplied secret still needs durable custody and does not prevent a claim by the external route. |
| What does this project use? | [Bridge patch](../wallet/spark.patch) and [provider](../wallet/src/provider.rs) | Signer-generated preimage, exact description hash when requested, no Spark preference, reference lookup and completed receive checks with a matching proof. Polling can process a transfer. A direct Spark transfer would move value without supplying the Lightning proof. |
| Who can cancel? | [SSP worker](https://github.com/breez/spark-sdk/blob/5bb1ca5229cd4d6d4e8cf66dfe9d01224db6cd2d/crates/spark-service-provider/sspd/src/lightning/receive.rs#L760-L770) and [LDK call](https://github.com/breez/spark-sdk/blob/5bb1ca5229cd4d6d4e8cf66dfe9d01224db6cd2d/crates/spark-service-provider/sspd/src/lightning/ldk.rs#L606-L621) | The provider's worker can fail a held invoice and assess a failed RPC from node state. Its internal node API gives the wallet no such guarantee. |
| Can the wallet exclude and recover? | [GraphQL](https://github.com/breez/spark-sdk/blob/5bb1ca5229cd4d6d4e8cf66dfe9d01224db6cd2d/crates/spark/schema/spark.graphql#L802-L861) and [transfer identity](https://github.com/breez/spark-sdk/blob/5bb1ca5229cd4d6d4e8cf66dfe9d01224db6cd2d/crates/spark/protos/spark/spark.proto#L1686-L1701) | Unverified. The wallet can request a receive or send. Transfer cancellation can coexist with another transfer for the same hash. An outgoing failure, a canceled transfer or a missing transfer ID cannot certify inbound exclusion. |

Run these separately in the disconnected workspace above. Use an unmodified
SDK source tree at the [pinned revision](../wallet/prepare-spark.sh).
The first test checks the nine cited source inputs against upstream Git
blob IDs and six project inputs by SHA256. It checks a limited surface.
It cannot attest provider behavior or a deployed version.

```sh
"$PYTHON" -B provider_surface.py "$SDK_SOURCE"
PYTHONPATH="$PATCHED" "$PYTHON" -B invoice_exclusion.py
```

The second command uses Unix child exits and fresh connections across an
order book, an inbox, the actual test mint and a **fictional** provider.
It assumes the provider can atomically exclude all other payers for one
operation. Signed regtest invoices bind the payment hash, network, amount,
expiry and committed ordinary metadata or a signed kind 9734 request. The
test binds a separate immutable recipient route and preselected locked
outputs. At creation the invoice and quote expiries must match. On reopen
Nutshell 0.22.1 omits the separate quote expiry, so the test verifies the
signed request against the original admission again.

```text
one reservation -> one submitted intent -> authoritative lookup
  unknown   -> retain inputs and query only
  external  -> claim the funded quote once, then release unspent inputs
  excluded  -> swap into the exact locked outputs, keep the quote unpaid
              -> restore and verify the original outputs and spent inputs
              -> acknowledge one inbox entry -> proof for the winning caller
recipient   -> save claim plan -> redeem -> restore -> available once
```

The experiment tests both directions for 1, 21 and 100 sats, an external
winner, an unknown outcome followed by a late external payment, and a
two-thread race where either answer is valid. It loses provider, mint,
delivery and collection replies. It checks direct proof recovery by the
winner, refusal for another caller, zero fees and one redemption per
receipt. An anomalous extra reserve credit remains in suspense for
reconciliation. Provider calls and value dispatches are separate counts.
The payment hash and proof never appear in output.

There is no cross-store transaction. The experiment assumes one honest
wallet writer, stable mock identities, committed records and a recoverable
blinding plan. It demonstrates process recovery between committed steps.
It cannot guarantee that a sender will not spend the inputs through another
writer before exclusion, prevent an independent external claimant in a
different store or recover a missing admission. A real implementation
would need issuer-enforced reservations, a unique decision covering the
ordinary claimant as well, a durable entitlement, authenticated recovery
and a durable status query before delivering a proof. Late unexplained
inflows require reconciliation even when an invoice was already credited.

A provider extension would need an idempotent inbound decision and proof
custody with replayable lookup. Test a payment in flight, partial HTLCs,
lost responses, provider restart, delayed new routes and replacement
transfers. An alternative controlled invoice backend needs separate
approval for node custody, liquidity, availability, recovery and reserve
accounting. Keep existing invoices with their original backend through
settlement. Neither option is enabled by these tests.
