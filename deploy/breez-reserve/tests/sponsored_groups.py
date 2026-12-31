"""Offline funding control. Keep separate old keysets in separate swaps.

Use the same disposable fixture as zero_fee_acceptance.py. No deployed
keysets or operator money. This does not implement a sponsorship service.
"""
import asyncio
import contextlib
import sys
import tempfile
import traceback
from pathlib import Path

from coincurve import PrivateKey
from zero_fee_acceptance import (
    FundingFixture, blind, bounded_polling, check_states, close_ledger, fund,
    isolate, open_ledger, signed, totals, unblind,
)


def cost(ledger, batches, cap):
    """Only this small experiment's active zero-rate pool can fund the fees."""
    if not batches or ledger.keyset.input_fee_ppk != 0:
        raise ValueError("missing zero-fee destination or inputs")
    seen = set()
    fees = []
    for proofs in batches:
        if len({p.id for p in proofs}) != 1:
            raise ValueError("one old keyset per batch")
        key = ledger.keysets[proofs[0].id]
        if key.active or key.input_fee_ppk <= 0:
            raise ValueError("expected old rate")
        for proof in proofs:
            if proof.Y in seen:
                raise ValueError("repeated input")
            seen.add(proof.Y)
        fees.append(ledger.get_fees_for_proofs(proofs))
    if sum(fees) > cap:
        raise ValueError("operator budget")
    return fees


async def run():
    from cashu.core.base import Method, Unit
    from cashu.lightning.goats_watchdog import check_sample

    backend = FundingFixture()
    ledger = await open_ledger(backend)
    owner, sponsor = PrivateKey(), PrivateKey()
    recipient = owner.public_key.format().hex()
    pool = sponsor.public_key.format().hex()
    groups = []
    for rate in (100, 200):
        if rate != ledger.keyset.input_fee_ppk:
            await ledger.activate_mnemonic_keyset(Unit.sat, input_fee_ppk=rate)
            await close_ledger(ledger)
            ledger = await open_ledger(backend)
        assert ledger.keyset.input_fee_ppk == rate
        groups.append(await fund(ledger, backend, 1, recipient=recipient))
    await ledger.activate_mnemonic_keyset(Unit.sat, input_fee_ppk=0)
    await close_ledger(ledger)
    ledger = await open_ledger(backend)
    assert [ledger.keysets[p[0].id].input_fee_ppk for p in groups] == [100, 200]
    first, second = groups
    for batches, cap in [([first + second], 2), ([first, first], 2), (groups, 1)]:
        try:
            cost(ledger, batches, cap)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid conversion plan")
    assert await totals(ledger) == (2, 0)
    await check_states(ledger, first + second, "UNSPENT")
    fees = cost(ledger, groups, 2)
    assert fees == [1, 1]
    paid = [await fund(ledger, backend, n, recipient=pool) for n in fees]
    calls = backend.calls.copy()
    assert await totals(ledger) == (4, 0) and backend.balance == 4
    received = []
    for index, (proofs, funds) in enumerate(zip(groups, paid, strict=True), 1):
        assert all(p.id == ledger.keyset.id for p in funds)
        inputs = signed(proofs, owner) + signed(funds, sponsor)
        assert ledger.get_fees_for_proofs(inputs) == sum(p.amount for p in funds) == 1
        outputs, factors = blind(ledger, 1, recipient)
        await ledger.swap(proofs=inputs, outputs=outputs)
        # Lose the response. Restore exactly the original plan.
        await close_ledger(ledger)
        ledger = await open_ledger(backend)
        restored, signatures = await ledger.restore(outputs)
        assert outputs == restored
        received += unblind(ledger, outputs, factors, signatures)
        assert await totals(ledger) == (4 - index, index)
        await check_states(ledger, inputs, "SPENT")
        await check_states(ledger, received, "UNSPENT")
    assert ledger.get_fees_for_proofs(received) == 0
    outputs, material = blind(ledger, 2)
    signatures = await ledger.swap(proofs=signed(received, owner), outputs=outputs)
    fresh = unblind(ledger, outputs, material, signatures)
    await check_states(ledger, fresh, "UNSPENT")
    await check_states(ledger, received, "SPENT")
    assert sum(p.amount for p in fresh) == 2
    assert await totals(ledger) == (2, 2)
    assert backend.calls == calls and backend.balance == 4
    await check_sample(ledger, ledger.backends[Method.bolt11][Unit.sat], Unit.sat)
    await close_ledger(ledger)
    print("PASS separate old keysets, owner 2 spent, sponsor 2, booked 2, backing 4")
    print("PASS mixed batch, repeated input and short budget held before spending")


if __name__ == "__main__":
    if sys.argv[1:]:
        raise SystemExit("no test arguments expected")
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        isolate(Path(tmp), 100)
        try:
            asyncio.run(bounded_polling(run()))
        except Exception as exc:
            loc = [str(f.lineno) for f in traceback.extract_tb(exc.__traceback__, limit=100)
                   if f.filename == __file__]
            raise SystemExit(f"FAIL {type(exc).__name__} at {','.join(loc)}") from None
