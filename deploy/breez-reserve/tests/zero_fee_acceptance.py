"""Offline Cashu transfers using the patched issuer. No socket or service required.

Run only as a separate test process. The reserve speaks the adapter's JSON contract
in memory. An invoice funds each scenario once. No invoice is paid by a swap.
"""
import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import sys
import tempfile
import time
import traceback
from collections import Counter
from pathlib import Path
from uuid import uuid4

import bolt11
from coincurve import PrivateKey
from loguru import logger
from mnemonic import Mnemonic


def isolate(directory, ppk):
    """Before importing Nutshell, restrict the process to new test settings."""
    if not __debug__ or not directory.is_absolute() or any(directory.iterdir()):
        raise RuntimeError("a fresh temporary directory and assertions are required")
    if any(name == "cashu" or name.startswith("cashu.") for name in sys.modules):
        raise RuntimeError("import the issuer only after isolating the fixture")

    def offline(event, args):
        if event in {"socket.bind", "socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("network unavailable in this test")

    sys.addaudithook(offline)
    os.chdir(directory)
    logger.remove()
    os.environ.clear()
    os.environ.update(
        HOME=str(directory), CASHU_DIR=str(directory), LOG_LEVEL="ERROR",
        MINT_DATABASE=str(directory / "db"), MINT_AUTH_DATABASE=str(directory / "auth"),
        MINT_MNEMONIC=Mnemonic("english").generate(), MINT_INPUT_FEE_PPK=str(ppk),
        MINT_BACKEND_BOLT11_SAT="GoatsReserve", MINT_RPC_SERVER_ENABLE="false",
        MINT_WATCHDOG_ENABLED="false", MINT_QUOTE_BACKEND_CHECK_RATE_LIMIT="0",
        LG_RESERVE_FUND_SOCKET=str(directory / "unused"), LG_RESERVE_NETWORK="regtest",
        LG_RESERVE_WALLET="disposable",
    )


class FundingFixture:
    """Count every adapter call separately from payments and backing value."""

    def __init__(self):
        self.calls = Counter()
        self.invoices = {}
        self.paid = set()
        self.balance = 0
        self.signer = PrivateKey()

    async def call(self, method, path, payload=None):
        if (method, path) == ("GET", "/v1/funding/balance"):
            self.calls["balance"] += 1
            return dict(wallet="disposable", network="regtest", balance_sat=self.balance,
                        last_synced_at=int(time.time()))
        if (method, path) == ("POST", "/v1/invoices"):
            self.calls["created"] += 1
            desc = payload["description"]
            tag = bolt11.TagChar
            payment_hash = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
            terms = bolt11.Tags([
                bolt11.Tag(tag.payment_hash, payment_hash),
                bolt11.Tag(tag.payment_secret, secrets.token_hex(32)),
                bolt11.Tag(tag.expire_time, payload["expiry_secs"]),
                bolt11.Tag(tag.description_hash, desc["description_hash"]),
            ])
            amount = payload["amount_sat"]
            invoice = bolt11.Bolt11("bcrt", int(time.time()), terms, bolt11.MilliSatoshi(amount * 1000))
            encoded = bolt11.encode(invoice, private_key=self.signer.to_hex())
            self.invoices[payment_hash] = amount
            return dict(wallet="disposable", network="regtest", operation_id=payload["operation_id"],
                        invoice=encoded, payment_hash=payment_hash, amount_sat=amount,
                        expires_at=invoice.expiry_time)
        if method == "GET" and path.startswith("/v1/invoices/"):
            self.calls["checked"] += 1
            key = path.rsplit("/", 1)[-1]
            assert key in self.invoices
            return dict(payment_hash=key, state="settled" if key in self.paid else "pending")
        self.calls["unexpected"] += 1
        raise AssertionError("unexpected reserve call")

    def fund(self, key):
        assert key in self.invoices and key not in self.paid
        self.balance += self.invoices[key]
        self.paid.add(key)


async def open_ledger(reserve):
    from cashu.core.base import Method, Unit
    from cashu.core.db import Database
    from cashu.core.migrations import migrate_databases
    from cashu.core.settings import settings
    from cashu.lightning.goats_reserve import GoatsReserve
    from cashu.mint import migrations
    from cashu.mint.ledger import Ledger

    backend = GoatsReserve(Unit.sat)
    backend._call = reserve.call
    db = Database("mint", settings.mint_database)
    await migrate_databases(db, migrations)
    ledger = Ledger(db=db, seed=None, backends={Method.bolt11: {Unit.sat: backend}})
    await ledger._startup_keysets()
    return ledger


async def close_ledger(ledger):
    await ledger.db.engine.dispose()
    await ledger.watcher_db.engine.dispose()


async def totals(ledger):
    amounts = [await ledger.crud.get_balance(keyset=k, db=ledger.db) for k in ledger.keysets.values()]
    return sum(b.amount for b, _ in amounts), sum(f.amount for _, f in amounts)


def blind(ledger, amount, recipient=None):
    from cashu.core.base import BlindedMessage
    from cashu.core.crypto import b_dhke

    outputs, material = [], []
    for bit in range(amount.bit_length()):
        n = 1 << bit
        if not amount & n:
            continue
        secret = secrets.token_hex(32)
        if recipient:
            secret = json.dumps(["P2PK", {"nonce": secret, "data": recipient}], separators=(",", ":"))
        blinded, factor = b_dhke.step1_alice(secret)
        outputs.append(BlindedMessage(id=ledger.keyset.id, amount=n, B_=blinded.format().hex()))
        material.append((secret, factor))
    return outputs, material


def unblind(ledger, outputs, material, signatures):
    from cashu.core.base import Proof
    from cashu.core.crypto import b_dhke
    from cashu.core.crypto.secp import PublicKey

    proofs = []
    for output, (secret, factor), sig in zip(outputs, material, signatures, strict=True):
        assert sig.dleq and (sig.id, sig.amount) == (output.id, output.amount)
        pubkey = ledger.keysets[sig.id].public_keys[sig.amount]
        c = b_dhke.step3_alice(PublicKey(bytes.fromhex(sig.C_)), factor, pubkey)
        assert b_dhke.carol_verify_dleq(secret, factor, c, PrivateKey.from_hex(sig.dleq.e),
                                       PrivateKey.from_hex(sig.dleq.s), pubkey)
        proofs.append(Proof(id=sig.id, amount=sig.amount, secret=secret, C=c.format().hex()))
    return proofs


async def fund(ledger, reserve, amount, *, recipient=None):
    """One synthetic external receipt. Also prove the original invoice guard."""
    from cashu.core.errors import NotAllowedError, QuoteAlreadyIssuedError, QuoteNotPaidError
    from cashu.core.models import PostMeltQuoteRequest, PostMintQuoteRequest
    from cashu.core.nuts import nut20

    secret, pubkey = nut20.generate_keypair()
    quote = await ledger.mint_quote(
        PostMintQuoteRequest(amount=amount, unit="sat", pubkey=pubkey),
        project_id=f"goats-{uuid4()}", description_hash=hashlib.sha256(b"test funding").digest(),
    )
    assert quote.unpaid
    try:
        await ledger.melt_quote(PostMeltQuoteRequest(unit="sat", request=quote.request))
    except NotAllowedError as exc:
        assert "project quotes require an external Lightning payment" in str(exc)
    else:
        raise AssertionError("project invoice accepted for internal settlement")

    outputs, material = blind(ledger, amount, recipient)
    claim = dict(quote_id=quote.quote, outputs=outputs,
                 signature=nut20.sign_mint_quote(quote.quote, outputs, secret))
    try:
        await ledger.mint(**claim)
    except QuoteNotPaidError:
        pass
    else:
        raise AssertionError("premature issuance")
    reserve.fund(quote.checking_id)
    # last_checked has whole-second precision. Even a zero configured delay
    # cannot observe a second status change in the same second.
    async with asyncio.timeout(4):
        while not (await ledger.get_mint_quote(quote.quote)).paid:
            await asyncio.sleep(0.1)
    signatures = await ledger.mint(**claim)
    assert (await ledger.get_mint_quote(quote.quote)).issued
    different, _ = blind(ledger, amount)
    try:
        await ledger.mint(quote_id=quote.quote, outputs=different,
                          signature=nut20.sign_mint_quote(quote.quote, different, secret))
    except QuoteAlreadyIssuedError:
        pass
    else:
        raise AssertionError("duplicate issuance")
    return unblind(ledger, outputs, material, signatures)


async def check_states(ledger, proofs, expected):
    states = await ledger.db_read.get_proofs_states([p.Y for p in proofs])
    assert proofs and [(s.Y, s.state.value) for s in states] == [(p.Y, expected) for p in proofs]


def signed(proofs, owner):
    result = []
    for proof in proofs:
        signature = owner.sign_schnorr(hashlib.sha256(proof.secret.encode()).digest())
        result.append(proof.model_copy(update={"witness": json.dumps({"signatures": [signature.hex()]})}))
    return result


async def one_leg(ledger, reserve, inputs, recipient, amount):
    from cashu.core.errors import ProofsAlreadySpentError, TransactionError

    assert ledger.get_fees_for_proofs(inputs) == 0
    before = await totals(ledger)
    assert before == (reserve.balance, 0)
    calls = reserve.calls.copy()
    outputs, material = blind(ledger, amount, recipient.public_key.format().hex())
    await ledger.swap(proofs=inputs, outputs=outputs)  # Lose the successful reply.
    await close_ledger(ledger)
    ledger = await open_ledger(reserve)
    restored, signatures = await ledger.restore(outputs)
    assert restored == outputs
    sent = unblind(ledger, outputs, material, signatures)
    assert sum(p.amount for p in sent) == amount
    await check_states(ledger, inputs, "SPENT")
    await check_states(ledger, sent, "UNSPENT")
    assert await totals(ledger) == before
    assert ledger.get_fees_for_proofs(sent) == 0

    redeem, secrets_in = blind(ledger, amount)
    try:
        await ledger.swap(proofs=signed(sent, PrivateKey()), outputs=redeem)
    except TransactionError as exc:
        assert "signature threshold not met" in str(exc)
    else:
        raise AssertionError("wrong recipient could claim")
    await check_states(ledger, sent, "UNSPENT")
    await ledger.swap(proofs=signed(sent, recipient), outputs=redeem)
    await close_ledger(ledger)
    ledger = await open_ledger(reserve)
    restored, signatures = await ledger.restore(redeem)
    assert restored == redeem
    available = unblind(ledger, redeem, secrets_in, signatures)
    assert sum(p.amount for p in available) == amount
    await check_states(ledger, available, "UNSPENT")
    await check_states(ledger, sent, "SPENT")
    for used in (inputs, signed(sent, recipient)):
        try:
            await ledger.swap(proofs=used, outputs=blind(ledger, amount)[0])
        except ProofsAlreadySpentError:
            pass
        else:
            raise AssertionError("replay accepted")
    assert await totals(ledger) == before == (reserve.balance, 0)
    assert reserve.calls == calls
    return ledger, available


async def sponsored_conversion(ledger, reserve):
    """A pre-funded sponsor makes up the difference on old proofs.

    This tests conservation only. Production still needs an authenticated
    protocol for selecting and jointly authorizing the two input sets.
    """
    from cashu.core.base import Method, Unit
    from cashu.core.errors import TransactionError
    from cashu.lightning.goats_watchdog import check_sample

    old = ledger.keyset.id
    assert ledger.keyset.input_fee_ppk == 100
    account, sponsor_key = PrivateKey(), PrivateKey()
    balances = [await fund(ledger, reserve, n, recipient=account.public_key.format().hex())
                for n in (1, 21, 100)]
    await check_sample(ledger, ledger.backends[Method.bolt11][Unit.sat], Unit.sat)
    new = await ledger.activate_mnemonic_keyset(Unit.sat, input_fee_ppk=0)
    await close_ledger(ledger)
    ledger = await open_ledger(reserve)
    assert not ledger.keysets[old].active and ledger.keysets[old].input_fee_ppk == 100
    assert ledger.keyset.id == new.id != old and ledger.keyset.input_fee_ppk == 0
    # Give the sponsor three independently funded 1-sat inputs. Never create
    # value by adjusting historical rates or pretending input fees are zero.
    sponsor = [await fund(ledger, reserve, 1, recipient=sponsor_key.public_key.format().hex())
               for _ in balances]
    calls = reserve.calls.copy()
    for i, (n, user, pool) in enumerate(zip((1, 21, 100), balances, sponsor, strict=True), 1):
        outputs, material = blind(ledger, n, account.public_key.format().hex())
        user = signed(user, account)
        assert ledger.get_fees_for_proofs(user) == ledger.get_fees_for_proofs(user + pool) == 1
        try:
            await ledger.swap(proofs=user, outputs=outputs)
        except TransactionError as exc:
            assert "not balanced" in str(exc)
        else:
            raise AssertionError("old terms ignored")
        await check_states(ledger, user + pool, "UNSPENT")
        try:
            await ledger.swap(proofs=user + signed(pool, account), outputs=outputs)
        except TransactionError as exc:
            assert "signature threshold not met" in str(exc)
        else:
            raise AssertionError("account could spend the sponsor input")
        await check_states(ledger, user + pool, "UNSPENT")
        await ledger.swap(proofs=user + signed(pool, sponsor_key), outputs=outputs)
        await close_ledger(ledger)
        ledger = await open_ledger(reserve)
        recovered, signatures = await ledger.restore(outputs)
        assert recovered == outputs
        migrated = unblind(ledger, recovered, material, signatures)
        assert sum(p.amount for p in migrated) == n and ledger.get_fees_for_proofs(migrated) == 0
        await check_states(ledger, user + pool, "SPENT")
        await check_states(ledger, migrated, "UNSPENT")
        # The migrated account must actually be able to redeem the full amount.
        cash, factors = blind(ledger, n)
        signatures = await ledger.swap(proofs=signed(migrated, account), outputs=cash)
        redeemable = unblind(ledger, cash, factors, signatures)
        assert sum(p.amount for p in redeemable) == n
        await check_states(ledger, migrated, "SPENT")
        await check_states(ledger, redeemable, "UNSPENT")
        assert await totals(ledger) == (125 - i, i)
        assert ledger.keysets[old].input_fee_ppk == 100 and not ledger.keysets[old].active
    assert reserve.balance == 125 and reserve.calls == calls
    await check_sample(ledger, ledger.backends[Method.bolt11][Unit.sat], Unit.sat)
    print("PASS old fee-bearing proofs, 122 sat retained, 3 sponsor sats booked, 125 backed")
    return ledger


async def bounded_polling(coroutine):
    # In an offline process SQLite's worker can finish without waking the
    # event loop through its usual socket. Bound the selector sleep while
    # leaving the operations, quote checks and their deadlines unchanged.
    task = asyncio.create_task(coroutine)
    while not task.done():
        await asyncio.wait({task}, timeout=0.001)
    return task.result()


async def run():
    reserve = FundingFixture()
    ledger = await open_ledger(reserve)
    if ledger.keyset.input_fee_ppk == 100:
        ledger = await sponsored_conversion(ledger, reserve)
        await close_ledger(ledger)
        return
    assert ledger.keyset.input_fee_ppk == 0
    for n in [1, 21, 100]:
        a, b = PrivateKey(), PrivateKey()
        proofs = await fund(ledger, reserve, n)
        for receiver in (b, a):
            ledger, proofs = await one_leg(ledger, reserve, proofs, receiver, n)
        print(f"PASS {n} sat round trip, 2 locked sends, 2 redemptions, no fees or reserve calls")
    assert await totals(ledger) == (122, 0)
    assert reserve.balance == 122 and reserve.calls["created"] == 3 and not reserve.calls["unexpected"]
    assert set(reserve.calls) == {"created", "checked"}
    await close_ledger(ledger)


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--sponsor"]):
        raise SystemExit("expected no argument or --sponsor")
    try:
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            isolate(Path(tmp), 100 if sys.argv[1:] else 0)
            asyncio.run(bounded_polling(run()))
    except Exception as error:
        # Never print a request, proof, invoice or exception payload.
        lines = [str(frame.lineno) for frame in traceback.extract_tb(error.__traceback__)
                 if frame.filename == __file__]
        raise SystemExit(f"FAIL {type(error).__name__} at {','.join(lines)}") from None
