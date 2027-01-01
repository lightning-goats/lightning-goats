"""Disconnected inbound invoice oracle for invoice_exclusion.py only.

The atomic exclusion primitive here is *hypothetical*. A poll of a reserve,
a transfer cancellation or knowing a preimage does not implement it.
"""
import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager

import bolt11
from coincurve import PrivateKey, PublicKeyXOnly


def digest(data):
    return hashlib.sha256(data).hexdigest()


def compact(obj):
    return json.dumps(obj, separators=(",", ":"))


@contextmanager
def transaction(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def description(payee, amount, zap):
    if not zap:
        return compact([["text/plain", "Disconnected test"]])
    key = PrivateKey()
    pub = key.public_key_xonly.format().hex()
    tags = [["p", payee], ["amount", str(amount * 1000)], ["relays", "wss://relay.invalid"]]
    raw = [0, pub, int(time.time()), 9734, tags, ""]
    event_id = digest(compact(raw).encode())
    signature = key.sign_schnorr(bytes.fromhex(event_id)).hex()
    return compact(dict(id=event_id, pubkey=pub, created_at=raw[2], kind=9734,
                        tags=tags, content="", sig=signature))


def check_description(body, payee, amount, zap):
    if not zap:
        assert body == description(payee, amount, False)
        return
    event = json.loads(body)
    assert event["kind"] == 9734
    assert event["tags"] == [["p", payee], ["amount", str(amount * 1000)],
                            ["relays", "wss://relay.invalid"]]
    fields = ("pubkey", "created_at", "kind", "tags", "content")
    message = bytes.fromhex(digest(compact([0] + [event[f] for f in fields]).encode()))
    assert message.hex() == event["id"]
    assert PublicKeyXOnly(bytes.fromhex(event["pubkey"])).verify(bytes.fromhex(event["sig"]), message)


class Inbound:
    """One provider-side decision per hash, separate from the real test mint."""

    def __init__(self, path):
        self.path = path
        with transaction(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS invoices(
                hash TEXT PRIMARY KEY, ref TEXT UNIQUE, sats INTEGER, proof BLOB,
                invoice TEXT, decision TEXT, operation TEXT UNIQUE)""")
            db.execute("""CREATE TABLE IF NOT EXISTS inflows(
                source TEXT PRIMARY KEY, hash TEXT, sats INTEGER, allocation TEXT)""")
            db.execute("CREATE TABLE IF NOT EXISTS requests(kind TEXT)")

    def create(self, request):
        preimage = secrets.token_bytes(32)
        payment_hash = digest(preimage)
        amount = request["amount_sat"]
        desc = request["description"]["description_hash"]
        t = bolt11.TagChar
        tags = bolt11.Tags([
            bolt11.Tag(t.payment_hash, payment_hash),
            bolt11.Tag(t.payment_secret, secrets.token_hex(32)),
            bolt11.Tag(t.expire_time, request["expiry_secs"]),
            bolt11.Tag(t.description_hash, desc),
        ])
        terms = bolt11.Bolt11("bcrt", int(time.time()), tags, bolt11.MilliSatoshi(amount * 1000))
        invoice = bolt11.encode(terms, private_key=PrivateKey().to_hex())
        with transaction(self.path) as db:
            db.execute("INSERT INTO invoices VALUES(?,?,?,?,?,NULL,NULL)",
                       (payment_hash, request["operation_id"], amount, preimage, invoice))
            db.execute("INSERT INTO requests VALUES('create')")
        return dict(wallet="disposable", network="regtest", operation_id=request["operation_id"],
                    invoice=invoice, payment_hash=payment_hash, amount_sat=amount,
                    expires_at=terms.expiry_time)

    async def call(self, method, path, payload=None):
        if (method, path) == ("POST", "/v1/invoices"):
            return self.create(payload)
        if method == "GET" and path.startswith("/v1/invoices/"):
            key = path.rsplit("/", 1)[1]
            result = self.lookup(key)
            return dict(payment_hash=key, state="settled" if result["decision"] == "external"
                        else "pending")
        # No outgoing value API. Unknown routes must stop the experiment.
        raise AssertionError("unexpected provider call")

    def lookup(self, key):
        with transaction(self.path) as db:
            db.execute("INSERT INTO requests VALUES('query')")
            row = db.execute("SELECT hash, ref, sats, invoice, decision, operation "
                             "FROM invoices WHERE hash=?", (key,)).fetchone()
            assert row is not None
            return row

    def exclude(self, key, operation):
        # The missing guarantee: in this fake, even an in-flight payer must
        # serialize with this exact decision. Success survives a lost reply.
        with transaction(self.path) as db:
            db.execute("INSERT INTO requests VALUES('exclude')")
            db.execute("UPDATE invoices SET decision='excluded',operation=? "
                       "WHERE hash=? AND decision IS NULL", (operation, key))
            row = db.execute("SELECT decision,operation FROM invoices WHERE hash=?",
                             (key,)).fetchone()
            assert tuple(row) in (("external", None), ("excluded", operation))
            return row["decision"]

    def fund(self, key):
        """An external payer wins only while the invoice is still open."""
        with transaction(self.path) as db:
            changed = db.execute("UPDATE invoices SET decision='external' "
                                 "WHERE hash=? AND decision IS NULL", (key,)).rowcount
            if changed:
                db.execute("INSERT INTO inflows SELECT ref,hash,sats,'receipt' FROM invoices "
                           "WHERE hash=?", (key,))
            return bool(changed)

    def anomaly(self, source, key, amount):
        # An additional observed credit is real backing to reconcile. It must
        # never be discarded, exposed as another invoice or claimed twice.
        with transaction(self.path) as db:
            db.execute("INSERT OR IGNORE INTO inflows VALUES(?,?,?,'suspense')",
                       (source, key, amount))
            row = db.execute("SELECT hash,sats,allocation FROM inflows WHERE source=?",
                             (source,)).fetchone()
            assert tuple(row) == (key, amount, "suspense")

    def proof_after_commit(self, key, operation):
        with transaction(self.path) as db:
            db.execute("INSERT INTO requests VALUES('proof')")
            row = db.execute("SELECT proof FROM invoices WHERE hash=? AND operation=? "
                             "AND decision='excluded'", (key, operation)).fetchone()
            assert row and digest(row["proof"]) == key
            return row["proof"]

    def counters(self):
        with transaction(self.path) as db:
            return dict(db.execute("SELECT kind,count(*) FROM requests GROUP BY kind"))

    def backing(self):
        with transaction(self.path) as db:
            return tuple(db.execute("SELECT coalesce(sum(sats),0),"
                                    "coalesce(sum(sats) FILTER(WHERE allocation='suspense'),0)"
                                    " FROM inflows").fetchone())
