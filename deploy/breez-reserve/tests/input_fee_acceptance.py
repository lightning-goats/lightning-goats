"""Exercise actual issuer postings with disposable proofs and an in-memory reserve."""
import asyncio
import contextlib
import hashlib
import secrets
import sys
import tempfile
import time
import traceback
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import bolt11
from coincurve import PrivateKey

from reconcile_input_fees import charges, compare
from zero_fee_acceptance import (
    FundingFixture, blind, bounded_polling, check_states, close_ledger, fund,
    isolate, open_ledger, signed, totals, unblind,
)


@contextlib.contextmanager
def refuses(error, message):
    try:
        yield
    except error as exc:
        assert message in str(exc)
    else:
        raise AssertionError("expected refusal")


def arithmetic():
    from cashu.core.base import Unit
    from cashu.core.errors import TransactionError
    from cashu.mint.db.write import _input_fees_by_keyset as allocate
    from cashu.mint.verification import LedgerVerification

    # Check the actual price function against an independent integer ceiling.
    # Every group with a rounded-up share must outrank every group left down.
    choices = (0, 1, 100, 200, 499, 500, 501, 999, 1000, 1001, 2001)
    cases = 0
    for rates in product(choices, repeat=3):
        keys = {k: SimpleNamespace(unit=Unit.sat, input_fee_ppk=r) for k, r in zip("cab", rates)}
        ledger = SimpleNamespace(keysets=keys)
        for counts in product((0, 1, 2, 10), repeat=3):
            if not any(counts):
                continue
            proofs = [SimpleNamespace(id=k) for k, n in zip(keys, counts) for _ in range(n)]
            raw = {k: n * keys[k].input_fee_ppk for k, n in zip(keys, counts) if n}
            charged = LedgerVerification.get_fees_for_proofs(ledger, proofs)
            assert charged == -(-sum(raw.values()) // 1000)
            fees = allocate(proofs, keys, charged, None)
            assert sum(fees.values()) == charged and fees.keys() == raw.keys()
            by_key = dict(zip(keys, counts, strict=True))
            expected, split, _ = charges([keys[k].input_fee_ppk for k in sorted(keys)],
                                          [by_key[k] for k in sorted(keys)])
            assert expected == charged and split == [fees.get(k, 0) for k in sorted(keys)]
            assert allocate(proofs[::-1], keys, charged, None) == fees
            assert allocate(proofs, keys, None, fees) == fees
            up, down = [], []
            for k, value in raw.items():
                floor, remainder = divmod(value, 1000)
                assert fees[k] == floor or (remainder and fees[k] == floor + 1)
                (up if fees[k] > floor else down).append((-remainder, k))
            assert not up or not down or max(up) < min(down)
            cases += 1
    assert cases == 83853

    proofs = [SimpleNamespace(id=k) for k in "ba"]
    keys = {k: SimpleNamespace(unit=Unit.sat, input_fee_ppk=500) for k in "ab"}
    assert allocate(proofs, keys, 1, None) == {"a": 1, "b": 0}
    for bad in ([], {}, {"a": 1}, {"a": 1, "b": 1}, {"a": 0, "b": 1},
                {"a": True, "b": 0}, {"a": 1, "b": 0, "c": 0}, {"a": 2, "b": -1}):
        with refuses(TransactionError, "fee"):
            allocate(proofs, keys, None, bad)
    for bad in (None, True, 1.0, 0, 2):
        with refuses(TransactionError, "fee"):
            allocate(proofs, keys, bad, None)
    for bad in (-1, True, 0.5):
        keys["a"].input_fee_ppk = bad
        with refuses(TransactionError, "fee rate"):
            allocate(proofs, keys, 1, None)
    keys["a"].input_fee_ppk = keys["b"].input_fee_ppk = 0
    for legacy in ({}, None):
        assert allocate(proofs, keys, None, legacy) == {"a": 0, "b": 0}
    keys["a"].unit = Unit.auth
    with refuses(TransactionError, "units"):
        allocate(proofs, keys, 0, None)
    assert allocate(proofs[1:], keys, None, None) == {}
    print(f"PASS {cases} allocations, reverse order, legacy maps, invalid inputs and blind auth")


class Reserve(FundingFixture):
    """One simulated merchant invoice. An unknown dispatch can only be resolved by lookup."""

    def __init__(self, delayed):
        super().__init__()
        self.delayed = delayed
        self.operation = None
        self.preimage = secrets.token_bytes(32)
        self.payment_hash = hashlib.sha256(self.preimage).hexdigest()
        tag = bolt11.TagChar
        tags = bolt11.Tags([
            bolt11.Tag(tag.payment_secret, secrets.token_hex(32)),
            bolt11.Tag(tag.payment_hash, self.payment_hash),
            bolt11.Tag(tag.expire_time, 900),
            bolt11.Tag(tag.description, "offline test"),
        ])
        invoice = bolt11.Bolt11("bcrt", int(time.time()), tags, bolt11.MilliSatoshi(1000))
        self.invoice = bolt11.encode(invoice, private_key=self.signer.to_hex())

    async def call(self, method, path, payload=None):
        if (method, path) == ("POST", "/v1/funding/fee"):
            assert payload["invoice"] == self.invoice
            return dict(payment_hash=self.payment_hash, amount_sat=1, fee_sat=3)
        if (method, path) == ("POST", "/v1/funding/payments"):
            assert payload["invoice"] == self.invoice and payload["max_fee_sat"] == 3
            assert self.operation is None
            self.operation = payload["operation_id"]
            self.calls["dispatch"] += 1
            self.balance -= 2  # 1 invoice + 1 routing
            if self.delayed:
                raise RuntimeError("simulated lost response")
        elif method == "GET" and path == f"/v1/funding/payments/{self.operation}":
            self.calls["status"] += 1
            if self.delayed:
                return dict(operation_id=self.operation, state="pending")
        else:
            return await super().call(method, path, payload)
        return dict(operation_id=self.operation, state="settled", amount_sat=1,
                    payment_hash=self.payment_hash, fee_sat=1, preimage=self.preimage.hex())


async def funded(reserve, last_amount):
    from cashu.core.base import Unit

    ledger = await open_ledger(reserve)
    inputs = []
    for index, rate in enumerate((1, 100, 200, 0)):
        if index:
            await ledger.activate_mnemonic_keyset(Unit.sat, input_fee_ppk=rate)
            await close_ledger(ledger)
            ledger = await open_ledger(reserve)
        assert ledger.keyset.input_fee_ppk == rate
        inputs.extend(await fund(ledger, reserve, last_amount if rate == 0 else 1))
    assert len(inputs) == len({p.id for p in inputs}) == 4
    assert [ledger.keysets[p.id].active for p in inputs] == [False, False, False, True]
    assert await totals(ledger) == (3 + last_amount, 0) and reserve.balance == 3 + last_amount
    assert ledger.get_fees_for_proofs(inputs) == 1
    return ledger, inputs


async def posted(ledger, inputs, liability):
    await check_states(ledger, inputs, "SPENT")
    assert await totals(ledger) == (liability, 1)
    for p, expected in zip(inputs, (0, 0, 1, 0), strict=True):
        _, fees = await ledger.crud.get_balance(keyset=ledger.keysets[p.id], db=ledger.db)
        assert fees.amount == expected


class Window:
    """Compare wallet value movements to observed counter deltas in this fresh issuer only."""

    def __init__(self, ledger, inputs):
        self.keys = sorted({p.id for p in inputs})
        self.rates = [ledger.keysets[k].input_fee_ppk for k in self.keys]
        self.start = dict(fees_sat=[0] * len(self.keys), conversions_sat=0, expenses_sat=0)
        self.last = self.start["fees_sat"]
        self.events = []
        self.journal = []

    async def balances(self, ledger):
        return [(await ledger.crud.get_balance(keyset=ledger.keysets[k], db=ledger.db))[1].amount
                for k in self.keys]

    async def spend(self, ledger, proofs, outputs, principal=0, routing=0):
        seq = len(self.events) + 1
        common = dict(seq=seq, ref=seq, kind="melt" if principal else "swap")
        counts = [sum(p.id == k for p in proofs) for k in self.keys]
        assert sum(counts) == len(proofs)
        self.events.append(dict(**common, counts=counts, inputs_sat=sum(p.amount for p in proofs),
                                outputs_sat=sum(p.amount for p in outputs), principal_sat=principal,
                                routing_sat=routing))
        fees = await self.balances(ledger)
        self.journal.append(dict(**common, posted_sat=[b - a for a, b in zip(self.last, fees, strict=True)]))
        self.last = fees

    async def check(self, ledger, converted=0):
        booked = 0
        if converted:
            from cashu.lightning.goats_fee_conversion import converted_sat
            async with ledger.db.connect() as conn:
                booked = await converted_sat(conn)
            seq = len(self.events) + 1
            common = dict(seq=seq, ref=seq, kind="conversion")
            self.events.append(dict(**common, amount_sat=converted))
            self.journal.append(dict(**common, amount_sat=booked))
        header = dict(version=1, window=1, count=len(self.events), unit="sat", rates_ppk=self.rates)
        end = dict(fees_sat=await self.balances(ledger), conversions_sat=booked, expenses_sat=0)
        report = compare(dict(**header, events=self.events),
                         dict(**header, events=self.journal, opening=self.start, closing=end))
        assert report["result"] == "matched_window" and report["mixed"] == 1
        assert report["expected_input_sat"] == report["observed_input_sat"] == report["posted_input_sat"] == 1
        assert report["conversions_sat"] == converted and report["routing_sat"] == 1 - converted
        print("PASS wallet movements, per-keyset counters, routing and prior conversions agree")


async def convert(ledger, reserve, window):
    """Only the single earned sat can become a new operator liability."""
    from cashu.core.base import Method, Unit
    from cashu.lightning.goats_fee_conversion import issue_conversion, recover_material
    from cashu.lightning.goats_watchdog import check_sample
    from project_quote import prepare_outputs

    recipient = PrivateKey().public_key.format().hex()
    identifier = str(uuid4())
    keyset = ledger.keyset.id

    async def issue(material, identity):
        return await issue_conversion(ledger, ledger.backends[Method.bolt11][Unit.sat],
                                      identity, material, recipient, 0)

    one = prepare_outputs(1, keyset, recipient=recipient)
    # Even extra backing cannot turn unused reserve value into a second input fee.
    reserve.balance += 1
    with refuses(ValueError, "insufficient reconciled"):
        await issue(prepare_outputs(2, keyset, recipient=recipient), identifier)
    reserve.balance -= 1
    assert await totals(ledger) == (3, 1)
    first = await issue(one, identifier)
    assert len(first) == 1 and first[0].amount == 1
    await close_ledger(ledger)
    ledger = await open_ledger(reserve)
    async with ledger.db.connect() as conn:
        restored = await recover_material(conn, identifier)
        assert restored == one
    assert [sig.C_ for sig in await issue(restored, identifier)] == [first[0].C_]
    with refuses(ValueError, "retry changed"):
        await issue(prepare_outputs(1, keyset, recipient=recipient), identifier)
    with refuses(ValueError, "insufficient reconciled"):
        await issue(prepare_outputs(1, keyset, recipient=recipient), str(uuid4()))
    assert await totals(ledger) == (4, 1) and reserve.balance == 4
    await window.check(ledger, sum(s.amount for s in first))
    await check_sample(ledger, ledger.backends[Method.bolt11][Unit.sat], Unit.sat)
    await close_ledger(ledger)


async def swap():
    from cashu.core.base import Method, Unit
    from cashu.core.errors import ProofsAlreadySpentError, TransactionDuplicateInputsError, TransactionError
    from cashu.lightning.goats_watchdog import check_sample

    reserve = FundingFixture()
    ledger, inputs = await funded(reserve, 1)
    window = Window(ledger, inputs)

    async def sample():
        await check_sample(ledger, ledger.backends[Method.bolt11][Unit.sat], Unit.sat)

    await sample()
    calls = reserve.calls.copy()
    with refuses(TransactionDuplicateInputsError, "Duplicate inputs provided"):
        await ledger.swap(proofs=inputs + inputs[:1], outputs=blind(ledger, 4)[0])
    await check_states(ledger, inputs, "UNSPENT")
    recipient = PrivateKey()
    outputs, factors = blind(ledger, 3, recipient.public_key.format().hex())
    await ledger.swap(proofs=inputs[::-1], outputs=outputs)
    await close_ledger(ledger)  # Discard the successful swap reply.
    ledger = await open_ledger(reserve)
    await posted(ledger, inputs, 3)
    restored, sigs = await ledger.restore(outputs)
    assert restored == outputs
    locked = unblind(ledger, restored, factors, sigs)
    await window.spend(ledger, inputs, locked)
    redeem, material = blind(ledger, 3)
    with refuses(TransactionError, "signature threshold not met"):
        await ledger.swap(proofs=signed(locked, PrivateKey()), outputs=redeem)
    await check_states(ledger, locked, "UNSPENT")
    await ledger.swap(proofs=signed(locked, recipient), outputs=redeem)
    await close_ledger(ledger)
    ledger = await open_ledger(reserve)
    restored, sigs = await ledger.restore(redeem)
    assert restored == redeem
    credit = unblind(ledger, restored, material, sigs)
    await window.spend(ledger, locked, credit)
    assert sum(p.amount for p in credit) == 3 and ledger.get_fees_for_proofs(credit) == 0
    await check_states(ledger, credit, "UNSPENT")
    await check_states(ledger, locked, "SPENT")
    for replay in (inputs, signed(locked, recipient)):
        with refuses(ProofsAlreadySpentError, ""):
            await ledger.swap(proofs=replay, outputs=blind(ledger, 3)[0])
    await posted(ledger, inputs, 3)
    assert reserve.calls == calls and reserve.balance == 4
    await sample()
    reserve.balance = 2
    with refuses(RuntimeError, "below issued liability"):
        await sample()
    assert reserve.calls - calls == {"balance": 2}
    await posted(ledger, inputs, 3)
    reserve.balance = 4
    await convert(ledger, reserve, window)
    print("PASS mixed swap, locked claim, 2 replays refused, full backing accepted, shortfall refused")
    print("PASS one earned sat converted once, original recovered, excess and changed retry refused")


async def late_reader(ledger, quote_id):
    """Pause one status reader after observing PENDING, before acquiring its lease."""
    read, release = asyncio.Event(), asyncio.Event()
    claim = ledger.db_write.claim_melt_quote_lease

    async def gated(quote):
        if asyncio.current_task() is slow:
            assert quote.pending
            read.set()
            await release.wait()
        return await claim(quote)

    with patch.object(ledger.db_write, "claim_melt_quote_lease", gated):
        async with asyncio.timeout(12):
            slow = asyncio.create_task(ledger.get_melt_quote(quote_id))
            try:
                await read.wait()
                fast = await ledger.get_melt_quote(quote_id)
                assert fast.paid
            finally:
                release.set()
                other = await slow
    return fast, other


async def melt(delayed, ordered=False):
    from cashu.core.errors import InvoiceAlreadyPaidError, TransactionError
    from cashu.core.models import PostMeltQuoteRequest

    reserve = Reserve(delayed)
    ledger, inputs = await funded(reserve, 2)
    window = Window(ledger, inputs)
    quote = await ledger.melt_quote(PostMeltQuoteRequest(unit="sat", request=reserve.invoice))
    assert quote.amount == 1 and quote.fee_reserve == 3
    blanks, factors = blind(ledger, 3)
    for output in blanks:
        output.amount = 1
    await ledger.melt(proofs=inputs[::-1], quote=quote.quote, outputs=blanks)
    if delayed:
        await close_ledger(ledger)
        ledger = await open_ledger(reserve)
        assert (await ledger.get_melt_quote(quote.quote)).pending
        await check_states(ledger, inputs, "PENDING")
        assert await totals(ledger) == (0, 0)
        assert reserve.calls["status"] == 1
        # An obsolete attempt and a legacy map giving the right total to
        # the wrong keyset must both leave all reservations in place.
        stale = await ledger._finalize_melt_paid(quote.quote, expected_attempt="stale")
        assert stale.pending
        stale = await ledger._finalize_melt_paid(quote.quote, lock_token="obsolete")
        assert stale.pending
        wrong = {p.id: int(i == 0) for i, p in enumerate(inputs)}
        with refuses(TransactionError, "inconsistent keyset fee"):
            await ledger.db_write.finalize_pending_proofs(
                proofs=inputs, keysets=ledger.keysets, quote_id=quote.quote, keyset_fees=wrong,
            )
        await check_states(ledger, inputs, "PENDING")
        assert await totals(ledger) == (0, 0)
        reserve.delayed = False

        # Interrupt the transaction after the fee UPDATE, before the quote
        # commit. Neither the debit, fee nor change can survive on its own.
        bump = ledger.crud.bump_keyset_fees_paid

        async def interrupt(*args, **kwargs):
            await bump(*args, **kwargs)
            raise RuntimeError("interrupted fee posting")

        with patch.object(ledger.crud, "bump_keyset_fees_paid", interrupt):
            with refuses(RuntimeError, "interrupted fee posting"):
                await ledger.get_melt_quote(quote.quote)
        await close_ledger(ledger)
        ledger = await open_ledger(reserve)
        await check_states(ledger, inputs, "PENDING")
        assert await totals(ledger) == (0, 0)
        assert await ledger.restore(blanks) == ([], [])
        assert reserve.calls["status"] == 2
        if ordered:
            recovered = await late_reader(ledger, quote.quote)
        else:
            recovered = await asyncio.gather(ledger.get_melt_quote(quote.quote),
                                             ledger.get_melt_quote(quote.quote))
        print(f"RECOVERY paid observations={sum(q.paid for q in recovered)} "
              f"status checks={reserve.calls['status']} dispatches={reserve.calls['dispatch']} "
              f"posted input fee={(await totals(ledger))[1]}")
        assert any(q.paid for q in recovered) and reserve.calls["status"] == 3
        if ordered:
            assert recovered[1].pending

    # Two cold lookups must recover the very same preimage, change and fee entry.
    original = None
    for _ in range(2):
        await close_ledger(ledger)
        ledger = await open_ledger(reserve)
        result = await ledger.get_melt_quote(quote.quote)
        assert result.paid and result.fee_paid == 1
        assert hashlib.sha256(bytes.fromhex(result.payment_preimage)).hexdigest() == reserve.payment_hash
        await posted(ledger, inputs, 2)
        restored, sigs = await ledger.restore(blanks)
        assert len(restored) == len(sigs) == 1 and sigs[0].amount == 2
        index = [o.B_ for o in blanks].index(restored[0].B_)
        restored[0].amount = 2
        change = unblind(ledger, restored, [factors[index]], sigs)
        await check_states(ledger, change, "UNSPENT")
        returned = sum(p.amount for p in change)
        assert 5 - result.amount - result.fee_paid - returned == 1
        assert reserve.balance == 3 and reserve.calls["dispatch"] == 1
        identity = (result.payment_preimage, change[0].C, change[0].secret)
        if original is not None:
            assert original == identity
        original = identity
    await window.spend(ledger, inputs, change, result.amount, result.fee_paid)
    await window.check(ledger)
    with refuses(InvoiceAlreadyPaidError, "not unpaid"):
        await ledger.melt(proofs=inputs, quote=quote.quote)
    assert reserve.calls["dispatch"] == 1
    if delayed:
        assert reserve.calls["status"] == 3
    await posted(ledger, inputs, 2)
    await close_ledger(ledger)
    mode = "reconciled" if delayed else "immediate"
    print(f"PASS {mode} melt, one dispatch, 1 invoice, 1 routing, 1 input fee, 2 change, two reopens")


if __name__ == "__main__":
    if sys.argv[1:] not in (["arithmetic"], ["swap"], ["melt"], ["pending"], ["late"]):
        raise SystemExit("expected arithmetic, swap, melt, pending or late")
    try:
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            isolate(Path(tmp), 1)
            if sys.argv[1] == "arithmetic":
                arithmetic()
            else:
                case = swap() if sys.argv[1] == "swap" else melt(sys.argv[1] != "melt", sys.argv[1] == "late")
                asyncio.run(bounded_polling(case))
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__, limit=48)
        lines = [str(f.lineno) for f in frames if f.filename == __file__]
        raise SystemExit(f"FAIL {type(exc).__name__} at {','.join(lines)}") from None
