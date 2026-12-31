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

The sponsor and owner are separate test signers inside one trusted harness.
A real subsidy would also require a funded budget, authorization that binds
the exact outputs and both input sets, and durable recovery for both parties.
A zero rate applies to all users of the new keyset, including its use on
other routes. Review lost mint revenue and preserve external routing and
service pricing separately. This experiment changes no runtime policy and
provides no evidence of an inbound invoice exclusion operation.
