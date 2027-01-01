# Check prior input fee postings without changing the books

Use this offline comparison for [the historical limitation](zero-fee.md#inputs-and-commands)
of [#221](https://github.com/lightning-goats/lightning-goats/pull/221). It
has no write path to an issuer, wallet or reserve. It reads **two independent
exports** and emits aggregate differences only. It cannot approve fee
conversion, change counters or establish solvency. Never feed an issuer
database, backup, invoice, payment ID, key, token or proof to this program.

## Evidence to obtain under separate operator authority

1. An independent reviewer fixes the exact issuer, sat unit, opening and
   closing checkpoints, full settled operation count and immutable keyset
   order. Preserve the original records and their authentication separately.
   Use a fresh positive integer for the shared window and a distinct positive
   integer per operation. Keep the private mapping with the reviewer.
2. Prepare ordered value movements from wallet commitments and outcomes,
   recovered signed outputs, actual routing charges and independently verified
   operator conversions and expenses. Count each finalized operation once
   across all retries. Use the original ppk for every input, including
   inactive keysets. Count input proofs by keyset, regardless of face value.
   For a melt report the actual returned change and amount paid to the
   destination. Do not treat the quoted routing reserve as an expense.
3. Separately prepare the issuer postings from per-operation journal evidence
   or authenticated counter deltas bracketing one operation at a time.
   Include opening and closing per-keyset fee counters and cumulative
   conversion and expense totals. A conversion requires signed sat outputs
   matching its recorded amount. A wallet-paid routing fee is never also
   an issuer expense. Verify stable keyset rates and sort the slots on both
   sides by ascending original keyset ID. Omit the IDs from these exports.
4. **Hold** if coverage, ordering, attribution, status, charge, source
   authentication or completeness is uncertain. Counter totals or spent
   proofs alone cannot recover a swap boundary. Never invent a missing
   per-operation posting from the current allocation formula. Replaying a
   synthetic case cannot determine whether any live discrepancy exists.

## Input and output

The following minimal example represents one old mixed-keyset swap. All
numeric fields are nonnegative integers. Arrays include zero slots for
keysets unused by that operation. The input records are ordered by `seq`
starting at one. `ref` is unique across all kinds. Both sides must agree
on every reference and kind. Use only finalized events.

`movements.json`

```json
{"version":1,"unit":"sat","window":41,"rates_ppk":[1,100,200,0],"count":1,
 "events":[{"seq":1,"ref":80,"kind":"swap","counts":[1,1,1,1],
            "inputs_sat":4,"outputs_sat":3,"principal_sat":0,"routing_sat":0}]}
```

`journal.json`

```json
{"version":1,"unit":"sat","window":41,"rates_ppk":[1,100,200,0],"count":1,
 "opening":{"fees_sat":[0,0,0,0],"conversions_sat":0,"expenses_sat":0},
 "closing":{"fees_sat":[1,1,1,0],"conversions_sat":0,"expenses_sat":0},
 "events":[{"seq":1,"ref":80,"kind":"swap","posted_sat":[1,1,1,0]}]}
```

For `melt` use the same fields with positive `principal_sat`. For
`conversion` and `expense` both sides supply only `seq`, `ref`, `kind`
and positive `amount_sat`. See [the sample](test_reconcile_input_fees.py)
for all four kinds. Each JSON document is capped at 16 MiB and 256 keysets.

```sh
python3 -B -m unittest -q test_reconcile_input_fees
python3 -I -B reconcile_input_fees.py movements.json journal.json
```

The example must exit 1 with one legacy pattern and a **+2 sat** posting
difference. The wallet lost one sat, the expected fee was one sat and the
old counters added three. Attributing the one sat to the 200 ppk slot is
the new convention. Historical differences must remain visible.

- Exit 0 means the **supplied window** matches. Authentication, alignment,
  coverage and actual backing still require independent evidence.
- Exit 1 means a discrepancy or unverified nonzero opening. Check each
  operation even if the net difference is zero. Never rely on future income
  to cover a prior conversion.
- Exit 2 holds malformed, missing, mismatched or incomplete evidence.
  All results carry `authority: none`. Keep the inputs and any detailed
  investigation private. No output changes a wallet price, sponsorship
  budget or issuer limit.
