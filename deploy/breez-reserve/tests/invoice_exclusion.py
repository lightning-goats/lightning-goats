"""One-winner experiment, with a fictional provider and a real patched test mint.

This is not a payment adapter. There is no connection to a Lightning network.
All labels, keys, backing and authorizations are disposable test inputs.
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import NAMESPACE_URL, uuid4, uuid5

import bolt11
from coincurve import PrivateKey
from mnemonic import Mnemonic

from simulated_inbound import Inbound, check_description, compact, description, digest, transaction
from zero_fee_acceptance import (
    blind, bounded_polling, check_states, fund, isolate, open_ledger, signed, totals, unblind,
)


# Label, amount, receiver, zap. The last three rows model distinct ordering faults.
CASES = [(f"{side}-{n}", n, side, side == "a") for n in (1, 21, 100) for side in ("a", "b")]
CASES += [("external", 21, "a", False), ("late", 1, "b", True), ("race", 100, "a", True)]
PRINCIPAL = "test-grant"
STEPS = ("create", "reserve", "submit", "decide", "reconcile", "commit", "recover",
         "publish", "ack", "prepare", "collect", "collected", "retry", "audit")


class Book:
    """Synthetic admission, reservations and inbox, each with its own commit boundary."""

    def __init__(self, root, identities):
        self.provider = Inbound(root / "mock")
        self.orders = root / "orders"
        self.inbox = root / "inbox"
        self.identities = identities
        with transaction(self.orders) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS terms(
                name TEXT UNIQUE, hash TEXT PRIMARY KEY, quote TEXT UNIQUE, invoice TEXT UNIQUE,
                operation TEXT UNIQUE, body TEXT, recipient TEXT, lock TEXT, sats INTEGER,
                expiry INTEGER, claim_key TEXT, inputs TEXT, plan TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS reservations(
                hash TEXT PRIMARY KEY, principal TEXT, stage TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS selection(
                y TEXT PRIMARY KEY, hash TEXT, released INTEGER DEFAULT 0)""")
        with transaction(self.inbox) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipts(
                hash TEXT PRIMARY KEY, origin TEXT, lock TEXT, sats INTEGER, proofs TEXT,
                redeem TEXT, collected INTEGER DEFAULT 0)""")

    def order(self, name):
        with transaction(self.orders) as db:
            row = db.execute("SELECT * FROM terms WHERE name=?", (name,)).fetchone()
        assert row
        return row

    def status(self, row):
        with transaction(self.orders) as db:
            return db.execute("SELECT * FROM reservations WHERE hash=?", (row["hash"],)).fetchone()

    def move(self, row, old, new):
        with transaction(self.orders) as db:
            result = db.execute("UPDATE reservations SET stage=? WHERE hash=? AND stage=?",
                                (new, row["hash"], old))
            assert result.rowcount == 1

    async def create(self, ledger, case):
        from cashu.core.models import PostMintQuoteRequest
        from cashu.core.nuts import nut20

        name, amount, side, zap = case
        recipient = self.identities[side]
        lock = recipient.public_key.format().hex()
        payee = recipient.public_key_xonly.format().hex()
        body = description(payee, amount, zap)
        claim_key, pubkey = nut20.generate_keypair()
        operation = str(uuid4())
        quote = await ledger.mint_quote(
            PostMintQuoteRequest(amount=amount, unit="sat", pubkey=pubkey),
            project_id="goats-" + operation, description_hash=bytes.fromhex(digest(body.encode())),
        )
        assert quote.unpaid
        sender = "a" if side == "b" else "b"
        payer = self.identities[sender].public_key.format().hex()
        inputs = await fund(ledger, self.provider, amount, recipient=payer)
        outputs, factors = blind(ledger, amount, lock)
        plan = [[o.model_dump(), secret, r.to_hex()]
                for o, (secret, r) in zip(outputs, factors, strict=True)]
        expiry = bolt11.decode(quote.request).expiry_time
        assert expiry == quote.expiry
        with transaction(self.orders) as db:
            db.execute("INSERT INTO terms VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                name, quote.checking_id, quote.quote, quote.request, operation, body, side,
                lock, amount, expiry, claim_key, compact([p.model_dump() for p in inputs]),
                compact(plan),
            ))

    def verified(self, row, case):
        from cashu.core.base import BlindedMessage, Proof
        from cashu.core.crypto.b_dhke import step1_alice

        name, amount, side, zap = case
        key = self.identities[side]
        lock = key.public_key.format().hex()
        assert (row["name"], row["sats"], row["recipient"], row["lock"]) == (name, amount, side, lock)
        assert row["quote"] == "goats-" + row["operation"]
        check_description(row["body"], key.public_key_xonly.format().hex(), amount, zap)
        invoice = bolt11.decode(row["invoice"])
        assert invoice.currency == "bcrt" and invoice.amount_msat == amount * 1000
        assert invoice.description_hash == digest(row["body"].encode())
        assert invoice.payment_hash == row["hash"] and invoice.expiry_time == row["expiry"]
        upstream = self.provider.lookup(row["hash"])
        reference = str(uuid5(NAMESPACE_URL, "lightning-goats/mint/receive/" + row["quote"]))
        assert (upstream["ref"], upstream["invoice"], upstream["sats"]) == (
            reference, row["invoice"], amount)
        outputs, material = [], []
        for raw, secret, scalar in json.loads(row["plan"]):
            out = BlindedMessage(**raw)
            factor = PrivateKey.from_hex(scalar)
            kind, condition = json.loads(secret)
            assert kind == "P2PK" and condition == {"nonce": condition["nonce"], "data": lock}
            assert step1_alice(secret, factor)[0].format().hex() == out.B_
            outputs.append(out)
            material.append((secret, factor))
        inputs = [Proof(**p) for p in json.loads(row["inputs"])]
        sender = self.identities["a" if side == "b" else "b"]
        assert all(json.loads(p.secret)[1]["data"] == sender.public_key.format().hex()
                   for p in inputs)
        assert sum(p.amount for p in inputs) == sum(o.amount for o in outputs) == amount
        return signed(inputs, sender), outputs, material

    def reserve(self, row, inputs, actor, now):
        if now >= row["expiry"] or actor != PRINCIPAL:
            return False
        try:
            with transaction(self.orders) as db:
                db.execute("INSERT INTO reservations VALUES(?,?,'held')", (row["hash"], actor))
                db.executemany("INSERT INTO selection(y,hash) VALUES(?,?)", [(p.Y, row["hash"]) for p in inputs])
        except sqlite3.IntegrityError:
            return False
        return True

    def reconcile(self, row):
        answer = self.provider.lookup(row["hash"])
        if answer["decision"] is None:
            return False
        if answer["decision"] == "excluded":
            assert answer["operation"] == row["operation"]
        else:
            assert answer["decision"] == "external" and answer["operation"] is None
        self.move(row, "submitted", answer["decision"])
        return True

    def publish(self, row, origin, proofs):
        fields = row["hash"], origin, row["lock"], row["sats"], compact([p.model_dump() for p in proofs])
        with transaction(self.inbox) as db:
            db.execute("INSERT OR IGNORE INTO receipts(hash,origin,lock,sats,proofs) VALUES(?,?,?,?,?)",
                       fields)
            old = db.execute("SELECT hash,origin,lock,sats,proofs FROM receipts WHERE hash=?",
                             (row["hash"],)).fetchone()
            assert tuple(old) == fields

    def proof(self, row, principal):
        status = self.status(row)
        if not status or status["principal"] != principal or status["stage"] != "paid-internal":
            return None
        return self.provider.proof_after_commit(row["hash"], row["operation"])


def race(provider, row):
    key = row["hash"]
    gate = Barrier(2, timeout=5)

    def concurrent(call):
        gate.wait()
        return call()

    with ThreadPoolExecutor(2) as tasks:
        attempt = tasks.submit(concurrent, lambda: provider.exclude(key, row["operation"]))
        outgoing = tasks.submit(concurrent, lambda: provider.fund(key))
        assert outgoing.result() == (attempt.result() == "external")


async def step(book, ledger, stage, case):
    from cashu.core.errors import QuoteAlreadyIssuedError, QuoteNotPaidError
    from cashu.core.nuts import nut20

    if stage == "create":
        await book.create(ledger, case)
        return
    name, amount, side, _ = case
    row = book.order(name)
    key, provider = row["hash"], book.provider
    inputs, outputs, factors = book.verified(row, case)
    quote = await ledger.crud.get_mint_quote(quote_id=row["quote"], db=ledger.db)
    assert quote.request == row["invoice"] and quote.checking_id == key and quote.amount == amount
    assert ledger.get_fees_for_proofs(inputs) == 0
    status = book.status(row)
    if stage not in ("prepare", "collect", "collected", "retry", "audit"):
        assert book.proof(row, PRINCIPAL) is None
    assert book.proof(row, "other") is None

    if stage == "reserve":
        assert not status and quote.unpaid
        await check_states(ledger, inputs, "UNSPENT")
        for field in ("operation", "invoice", "body", "hash", "expiry", "sats", "lock", "recipient"):
            changed = dict(row)
            changed[field] = amount + 2 if field in ("expiry", "sats") else "invalid"
            try:
                book.verified(changed, case)
            except (ValueError, AssertionError, bolt11.exceptions.Bolt11Exception):
                continue
            raise AssertionError("unbound terms")
        assert not book.reserve(row, inputs, PRINCIPAL, row["expiry"])
        assert not book.reserve(row, inputs, "other", time.time())
        assert book.reserve(row, inputs, PRINCIPAL, time.time())
        assert not book.reserve(row, inputs, PRINCIPAL, time.time())
        return

    if stage == "submit":
        assert time.time() < row["expiry"]
        book.move(row, "held", "submitted")
        return

    if stage == "decide":
        assert status["stage"] == "submitted"
        if name == "race":
            race(provider, row)
        elif name == "late":
            # No definitive dispatch or outcome. Never retry or reroute.
            assert not book.reconcile(row)
        else:
            if name == "external":
                assert provider.fund(key)
            provider.exclude(key, row["operation"])
        return

    if stage == "reconcile":
        assert status["stage"] == "submitted"
        await check_states(ledger, inputs, "UNSPENT")
        if name == "late":
            assert not book.reconcile(row)
            assert not book.reserve(row, inputs, PRINCIPAL, time.time())
            assert provider.fund(key)
        assert book.reconcile(row)
        return

    internal = provider.lookup(key)["decision"] == "excluded"
    origin = "internal" if internal else "external"
    if stage == "commit":
        assert status["stage"] == ("excluded" if internal else "external")
        await check_states(ledger, inputs, "UNSPENT")
        assert not (await ledger.restore(outputs))[0]
        if internal:
            before = provider.backing(), provider.counters(), await totals(ledger)
            await ledger.swap(proofs=inputs, outputs=outputs)
            assert before == (provider.backing(), provider.counters(), await totals(ledger))
        else:
            async with asyncio.timeout(5):
                while not (await ledger.get_mint_quote(row["quote"])).paid:
                    await asyncio.sleep(0.1)
            await ledger.mint(quote_id=row["quote"], outputs=outputs,
                              signature=nut20.sign_mint_quote(row["quote"], outputs, row["claim_key"]))
        # Simulate losing both types of successful issuer replies.
        return

    # From here a fresh process must identify the original exact outputs.
    restored, signatures = await ledger.restore(outputs)
    assert restored == outputs
    entitlement = unblind(ledger, outputs, factors, signatures)
    assert sum(p.amount for p in entitlement) == amount
    assert ledger.get_fees_for_proofs(entitlement) == 0
    await check_states(ledger, inputs, "SPENT" if internal else "UNSPENT")
    # Nutshell 0.22.1 does not reload a separate expiry from its row.
    # Recheck the original signed invoice against the immutable admission.
    assert quote.expiry is None
    assert bolt11.decode(quote.request).expiry_time == row["expiry"]
    assert (quote.unpaid if internal else quote.issued)
    if stage in ("recover", "publish", "ack", "prepare", "collect"):
        await check_states(ledger, entitlement, "UNSPENT")
    if stage == "recover":
        book.move(row, "excluded" if internal else "external", "confirmed-" + origin)
        return
    if stage in ("publish", "ack"):
        assert status["stage"] == "confirmed-" + origin
        book.publish(row, origin, entitlement)
        if stage == "ack":
            # Same delivery after reply loss. Release only confirmed unspent
            # inputs, and keep durable ownership of all spent markers.
            with transaction(book.orders) as db:
                if not internal:
                    count = db.execute("UPDATE selection SET released=1 WHERE hash=? AND released=0", (key,)).rowcount
                    assert count == len(inputs)
                assert db.execute("UPDATE reservations SET stage=? WHERE hash=? AND stage=?",
                                  ("paid-" + origin, key, status["stage"])).rowcount == 1
        return

    assert status["stage"] == "paid-" + origin
    match = book.proof(row, PRINCIPAL)
    if internal:
        assert match and digest(match) == key and not provider.fund(key)
    else:
        assert match is None
    assert not book.reserve(row, inputs, PRINCIPAL, time.time())
    with transaction(book.orders) as db:
        selected = db.execute("SELECT y,released FROM selection WHERE hash=?", (key,)).fetchall()
        assert sorted((s["y"], bool(s["released"])) for s in selected) == sorted(
            (p.Y, not internal) for p in inputs)
    from cashu.core.base import BlindedMessage

    if stage == "prepare":
        # The recipient comes online, records a recovery plan and exits.
        targets, secrets_and_factors = blind(ledger, amount)
        plan = [[o.model_dump(), secret, r.to_hex()]
                for o, (secret, r) in zip(targets, secrets_and_factors, strict=True)]
        with transaction(book.inbox) as db:
            assert db.execute("UPDATE receipts SET redeem=? WHERE hash=? AND redeem IS NULL",
                              (compact(plan), key)).rowcount == 1
        return

    with transaction(book.inbox) as db:
        receipt = db.execute("SELECT * FROM receipts WHERE hash=?", (key,)).fetchone()
    assert receipt["proofs"] == compact([p.model_dump() for p in entitlement])
    plan = json.loads(receipt["redeem"])
    targets = [BlindedMessage(**item[0]) for item in plan]
    if stage == "collect":
        assert not receipt["collected"] and not (await ledger.restore(targets))[0]
        before = provider.counters(), provider.backing(), await totals(ledger)
        await ledger.swap(proofs=signed(entitlement, book.identities[side]), outputs=targets)
        assert before == (provider.counters(), provider.backing(), await totals(ledger))
        return  # Lose the successful claim reply too.

    await check_states(ledger, entitlement, "SPENT")
    restored, signatures = await ledger.restore(targets)
    assert restored == targets
    factors = [(item[1], PrivateKey.from_hex(item[2])) for item in plan]
    spendable = unblind(ledger, targets, factors, signatures)
    await check_states(ledger, spendable, "UNSPENT")
    assert sum(p.amount for p in spendable) == amount and ledger.get_fees_for_proofs(spendable) == 0
    if stage == "collected":
        with transaction(book.inbox) as db:
            assert db.execute("UPDATE receipts SET collected=1 WHERE hash=? AND collected=0",
                              (key,)).rowcount == 1
    else:
        book.publish(row, origin, entitlement)
        with transaction(book.inbox) as db:
            assert db.execute("SELECT collected FROM receipts WHERE hash=?", (key,)).fetchone()[0] == 1
        # Try the ordinary claimant, even for an excluded project quote.
        different, _ = blind(ledger, amount)
        expected = QuoteNotPaidError if internal else QuoteAlreadyIssuedError
        try:
            await ledger.mint(quote_id=row["quote"], outputs=different,
                              signature=nut20.sign_mint_quote(row["quote"], different, row["claim_key"]))
        except expected:
            pass
        else:
            raise AssertionError("ordinary claimant could issue twice")
        if name == "a-1":
            provider.anomaly("late-duplicate", key, 1)


async def batch(root, identities, stage):
    book = Book(root, identities)
    ledger = await open_ledger(book.provider)
    assert ledger.keyset.input_fee_ppk == 0
    for case in CASES:
        await step(book, ledger, stage, case)
    if stage in ("retry", "audit"):
        with transaction(book.inbox) as db:
            rows = list(db.execute("SELECT origin,sats,collected FROM receipts"))
        assert len(rows) == len(CASES) and all(row["collected"] for row in rows)
        external = [r for r in rows if r["origin"] == "external"]
        internal = len(rows) - len(external)
        assert 6 <= internal <= 7 and 2 <= len(external) <= 3
        total = sum(c[1] for c in CASES) + sum(r["sats"] for r in external)
        assert await totals(ledger) == (total, 0)
        assert book.provider.backing() == (total + 1, 1)
        calls = book.provider.counters()
        assert calls["create"] == 2 * len(CASES) and calls["exclude"] == len(CASES) - 1
        assert calls["proof"] == internal * (5 if stage == "audit" else 4)
        if stage == "audit":
            print(f"PASS {internal} simulated internal, {len(external)} external, "
                  f"{len(rows)} unique redemptions, 1 sat in suspense")
            print("PASS provider calls", compact(calls), "outgoing value dispatches 0", flush=True)


def main():
    if not __debug__ or sys.argv[1:] or not hasattr(os, "fork"):
        raise SystemExit("requires assertions and a Unix test process with no arguments")
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        identities = dict(a=PrivateKey(), b=PrivateKey())
        mnemonic = Mnemonic("english").generate()
        for stage in STEPS:
            # Parent holds only the simulated identities. Every database,
            # reservation, provider answer and order is reopened on disk.
            pid = os.fork()
            if pid == 0:
                try:
                    home = root / stage
                    home.mkdir()
                    isolate(home, 0)
                    os.environ.update(MINT_DATABASE=str(root / "db"), MINT_MNEMONIC=mnemonic)
                    asyncio.run(bounded_polling(batch(root, identities, stage)))
                except Exception as error:
                    lines = [f"{Path(f.filename).name}-{f.lineno}"
                             for f in traceback.extract_tb(error.__traceback__, limit=100)[-5:]]
                    print(f"FAIL {stage} {type(error).__name__} at {','.join(lines)}", flush=True)
                    os._exit(1)
                os._exit(72)
            _, status = os.waitpid(pid, 0)
            if os.waitstatus_to_exitcode(status) != 72:
                raise SystemExit(f"Stopped at {stage}")
        print(f"PASS {len(STEPS)} process boundaries, replay and claimant refusal, no public route")


if __name__ == "__main__":
    main()
