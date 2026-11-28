"""Receive project invoice requests over a systemd-owned Unix socket."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import socket
import ssl
import struct
from pathlib import Path

import bolt11
import httpx

from claim_store import ClaimStore
from project_quote import issue

MAX_FRAME = 65536


def member_delivery_ack(disposition, token_hash, journal):
    if not journal.is_file():
        return False
    db = sqlite3.connect(journal.as_uri()+"?mode=ro", uri=True)
    try:
        return db.execute("SELECT 1 FROM delivery WHERE feed=? AND token_hash=? AND ack_at IS NOT NULL",
                          (disposition,token_hash)).fetchone() is not None
    finally:
        db.close()


def create(request, store, client, token, keyset, *, delivery_journal=Path("/var/lib/lightning-goats-operator-delivery/outbox.sqlite")):
    if set(request) == {"payout_replacement_evidence", "invoice_digest", "payment_hash"}:
        fence = store.payout_replacement_fence(request["payout_replacement_evidence"])
        if fence is not None and (fence["invoice_digest"] != request["invoice_digest"]
                                  or fence["payment_hash"] != request["payment_hash"]):
            raise ValueError("replacement fence differs from the original core claim")
        return fence
    if set(request) == {"bind_payout_replacement", "replacement_id", "fence_sha256", "invoice", "fee_limit_sat"}:
        invoice_text = request["invoice"]
        invoice = bolt11.decode(invoice_text)
        if invoice.currency != "bc" or not invoice.amount_msat or invoice.amount_msat % 1000:
            raise ValueError("replacement requires a sat-denominated Bitcoin invoice")
        return store.bind_payout_replacement(
            request["bind_payout_replacement"], request["replacement_id"], request["fence_sha256"],
            invoice.payment_hash, hashlib.sha256(invoice_text.encode()).hexdigest(), invoice.expiry_time,
            invoice.amount_msat // 1000, request["fee_limit_sat"],
        )
    if set(request) == {"retire_payout_replacement", "replacement_id", "invoice"}:
        invoice_text = request["invoice"]
        invoice = bolt11.decode(invoice_text)
        if invoice.currency != "bc" or not invoice.amount_msat or invoice.amount_msat % 1000:
            raise ValueError("retirement requires a sat-denominated Bitcoin invoice")
        retired = store.retire_payout_replacement(
            request["retire_payout_replacement"], request["replacement_id"], invoice.payment_hash,
            hashlib.sha256(invoice_text.encode()).hexdigest(), invoice.expiry_time,
        )
        return {"replacement_id": request["replacement_id"], "payment_hash": invoice.payment_hash,
                "retired": retired}
    if set(request) == {"member_ecash_receipt","member","terms_hash"}:
        disposition = f"member-ecash:{request['member_ecash_receipt']}:{request['member']}"
        row = store.db.execute("""
            SELECT m.amount_sat,m.fee_sat,m.token FROM member_ecash m JOIN proof_disposition p ON p.id=m.feed
            WHERE m.feed=? AND m.token IS NOT NULL AND p.purpose='cyberherd_payout'
            AND json_extract(p.binding,'$.assignment.terms_hash')=?
        """,(disposition,request["terms_hash"])).fetchone()
        if row is None or not member_delivery_ack(disposition, hashlib.sha256(row[2].encode()).hexdigest(), delivery_journal):
            return None
        return {"amount_sat":row[0], "fee_sat":row[1]}
    if set(request) == {"reclaim_receipt","plan","member"}:
        from member_reclaim import receipt
        return receipt(store.db,request["reclaim_receipt"],request["plan"],request["member"])
    for receipt_field, purpose in (("payout_receipt", "cyberherd_payout"), ("operator_receipt", "operator_transfer")):
        if set(request) != {receipt_field, "feed_id", "invoice_digest", "payment_hash"}:
            continue
        row = store.db.execute("""
            SELECT d.binding,m.quote_id,r.fee_sat,r.preimage FROM proof_disposition d
            JOIN payout_melt m ON m.disposition_id=d.id
            JOIN payout_melt_result r ON r.disposition_id=d.id
            WHERE d.id=? AND d.purpose=?
        """, (request[receipt_field], purpose)).fetchone()
        if row is None:
            return None
        terms = json.loads(row[0])
        if (terms["feed"] != request["feed_id"] or terms.get("invoice_digest") != request["invoice_digest"]
                or terms["invoice_hash"] != request["payment_hash"]):
            raise ValueError("payout receipt differs from core claim")
        return {"state": "PAID", "quote": row[1], "amount_sat": terms["amount_sat"], "fee_sat": row[2],
                "payment_hash": terms["invoice_hash"], "payment_preimage": row[3]}
    if set(request) == {"contact_id", "description_hash"}:
        invoice = issue(store, client, token, request["contact_id"], 100,
                        request["description_hash"], keyset, {"purpose": "contact_fee"})
        return {"invoice": invoice}
    if set(request) == {"treasury_id", "amount_sat", "description_hash"}:
        invoice = issue(store, client, token, request["treasury_id"], request["amount_sat"],
                        request["description_hash"], keyset, {"purpose": "treasury_conversion"})
        return {"invoice": invoice}
    if set(request) == {"feeder_invoice_lookup"}:
        row = store.db.execute("""
            SELECT id,invoice,payment_hash FROM project_claim WHERE id=? AND invoice IS NOT NULL
              AND json_type(terms,'$.attribution.purpose') IS NULL
              AND json_extract(terms,'$.attribution.credit_pool')='herd'
        """, (request["feeder_invoice_lookup"],)).fetchone()
        return None if row is None else dict(zip(("request_id", "invoice", "payment_hash"), row))
    claim_purposes = {"claim_status": None, "contact_claim_status": "contact_fee",
                      "treasury_claim_status": "treasury_conversion"}
    if len(request) == 1 and next(iter(request)) in claim_purposes:
        field = next(iter(request))
        row = store.db.execute("""
            SELECT id,payment_hash,terms,proofs FROM project_claim
            WHERE id=? AND invoice IS NOT NULL
        """, (request[field],)).fetchone()
        if row is None or json.loads(row[2])["attribution"].get("purpose") != claim_purposes[field]:
            raise ValueError("unknown project invoice")
        return {"request_id": row[0], "payment_hash": row[1],
                "amount_sat": json.loads(row[2])["amount"], "proof_digest": hashlib.sha256(row[3].encode()).hexdigest() if row[3] else None}
    if set(request) != {"request_id", "amount_sat", "user", "credit_pool", "description", "zap"}:
        raise ValueError("invalid invoice request")
    if (not re.fullmatch(r"[a-z0-9._-]{1,64}", request["user"])
            or request["user"] in (".", "..")
            or request["credit_pool"] != "herd" or type(request["zap"]) is not bool):
        raise ValueError("invalid invoice attribution")
    raw = request["description"]
    if not isinstance(raw, str) or not raw:
        raise ValueError("missing description")
    attribution = {"user": request["user"], "credit_pool": request["credit_pool"]}
    if request["zap"]:
        attribution["zap_request"] = raw
    invoice = issue(store, client, token, request["request_id"], request["amount_sat"],
                    hashlib.sha256(raw.encode()).hexdigest(), keyset, attribution)
    return {"invoice": invoice}


def handle(connection, peer_uid, store, client, token, keyset):
    handle_request(connection, peer_uid, lambda request: create(request, store, client, token, keyset))


def handle_request(connection, peer_uid, dispatch, max_frame=MAX_FRAME):
    _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != peer_uid:
        return
    connection.settimeout(10)
    with connection.makefile("rb") as reader:
        header = reader.read(4)
        if len(header) != 4:
            return
        size, = struct.unpack("!I", header)
        if not 0 < size <= max_frame:
            return
        body = reader.read(size)
        if len(body) != size:
            return
        try:
            reply = dispatch(json.loads(body))
        except (KeyError, TypeError, ValueError, httpx.HTTPError):
            reply = {"error": "project request unavailable"}
        encoded = json.dumps(reply).encode()
        connection.sendall(struct.pack("!I", len(encoded)) + encoded)


def home_tls_name(request):
    request.extensions["sni_hostname"] = "mint-home.internal"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-directory", required=True, type=Path)
    parser.add_argument("--core-uid", required=True, type=int)
    parser.add_argument("--keyset", required=True)
    args = parser.parse_args()
    if int(os.environ.get("LISTEN_PID", 0)) != os.getpid() or os.environ.get("LISTEN_FDS") != "1":
        raise RuntimeError("one systemd listen socket required")
    if args.core_uid <= 0:
        raise ValueError("non-root core uid required")
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    context = ssl.create_default_context(cafile=str(credentials / "home-ca.pem"))
    context.load_cert_chain(credentials / "client.pem", credentials / "client.key")
    token = (credentials / "project-quote-token").read_text().strip()
    store = ClaimStore(args.state_directory)
    with socket.socket(fileno=3) as listener, httpx.Client(
        base_url="https://10.8.0.6:8793", verify=context, timeout=15, trust_env=False,
        headers={"Host": "mint-home.internal:8793"}, event_hooks={"request": [home_tls_name]}
    ) as client:
        while True:
            connection, _ = listener.accept()
            with connection:
                try:
                    handle(connection, args.core_uid, store, client, token, args.keyset)
                except (TimeoutError, ConnectionError):
                    continue


if __name__ == "__main__":
    main()
