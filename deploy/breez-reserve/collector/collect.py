"""Claim settled project quotes using only their original, journaled outputs."""

import fcntl
import hashlib
import json
from pathlib import Path
import secrets
from urllib.parse import quote as escape
from uuid import UUID, uuid4

from project_quote import prepare_outputs
from claim_store import SplitRequired, encode
import time

import bolt11

from cashu.core.base import BlindedMessage
from cashu.core.crypto import b_dhke
from operator_proofs import unblind
from cashu.core.nuts import nut20


def quote_state(quote, quote_id, invoice, amount, *, batch=False):
    if not isinstance(quote, dict) or quote.get("quote") != quote_id or quote.get("request") != invoice:
        raise ValueError("project quote binding differs")
    # Older single-quote responses can omit amount and unit. Their exact
    # journaled BOLT11 was already verified at issuance.
    if batch or "amount" in quote:
        if type(quote.get("amount")) is not int or quote["amount"] != amount:
            raise ValueError("project quote amount differs")
    if (batch or "unit" in quote) and quote.get("unit") != "sat":
        raise ValueError("project quote unit differs")
    state = quote.get("state")
    if "amount_paid" in quote or "amount_issued" in quote:
        paid, issued = quote.get("amount_paid"), quote.get("amount_issued")
        if type(paid) is not int or type(issued) is not int:
            raise ValueError("incomplete project quote accounting")
        derived = {(0, 0): "UNPAID", (amount, 0): "PAID", (amount, amount): "ISSUED"}.get((paid, issued))
        if derived is None or (state is not None and state != derived):
            raise ValueError("inconsistent project quote accounting")
        state = derived
    if state not in ("PAID", "ISSUED", "UNPAID"):
        raise ValueError("unknown project quote state")
    return state


def collect(store, client, request_id, pinned_keys, *, observation=None):
    row = store.db.execute("""
        SELECT terms, material, invoice, payment_hash, proofs FROM project_claim
        WHERE id=? AND invoice IS NOT NULL
    """, (request_id,)).fetchone()
    if row is None:
        raise ValueError("unknown project invoice")
    terms, material, invoice, payment_hash, saved = row
    if saved is not None:
        return True
    quote_id = "goats-" + request_id
    quote = observation if observation is not None else client.get(f"/v1/mint/quote/bolt11/{quote_id}").raise_for_status().json()
    state = quote_state(quote, quote_id, invoice, json.loads(terms)["amount"])
    if state == "UNPAID":
        store.schedule_unpaid(request_id, int(time.time()), bolt11.decode(invoice).expiry_time)
        return False
    material = json.loads(material)
    secrets = material["outputs"]
    outputs = [{k: item[k] for k in ("id", "amount", "B_")} for item in secrets]
    if state == "PAID":
        signature = nut20.sign_mint_quote(
            quote_id, [BlindedMessage(**item) for item in outputs], material["owner"]
        )
        reply = client.post("/v1/mint/bolt11", json={
            "quote": quote_id, "outputs": outputs, "signature": signature,
        }).raise_for_status().json()
    elif state == "ISSUED":
        reply = client.post("/v1/restore", json={"outputs": outputs}).raise_for_status().json()
        if [o["B_"] for o in reply["outputs"]] != [o["B_"] for o in outputs]:
            raise ValueError("restore returned different project outputs")
    else:
        raise ValueError("unknown project quote state")

    proofs = []
    for item, promise in zip(secrets, reply["signatures"], strict=True):
        amount, keyset = item["amount"], item["id"]
        if amount != promise["amount"] or keyset != promise["id"]:
            raise ValueError("project promise terms differ")
        proofs.append(unblind(item, promise, pinned_keys))
    if sum(p["amount"] for p in proofs) != json.loads(terms)["amount"]:
        raise ValueError("project claim amount differs")
    store.record_proofs(request_id, payment_hash, proofs)
    return True


def payout_input_rates(client):
    keysets = client.get("/v1/keysets").raise_for_status().json()["keysets"]
    rates = {}
    for item in keysets:
        if item["unit"] == "sat":
            rate = item.get("input_fee_ppk", 0)
            if type(rate) is not int or rate < 0 or item["id"] in rates:
                raise ValueError("invalid mint input fee schedule")
            rates[item["id"]] = rate
    return rates


def payout_input_fee(client, input_keysets):
    rates = payout_input_rates(client)
    return (sum(rates[keyset] for keyset in input_keysets) + 999) // 1000


def recover_swap(client, inputs, material, pinned_keys, *, require_unspent=False):
    outputs = [{k: item[k] for k in ("amount", "id", "B_")} for item in material]
    restored = client.post("/v1/restore", json={"outputs": outputs}).raise_for_status().json()
    if restored["outputs"] or restored["signatures"]:
        if [{k: o[k] for k in ("amount","id","B_")} for o in restored["outputs"]] != outputs:
            raise ValueError("swap restoration differs from original outputs")
        promises = restored["signatures"]
    else:
        if require_unspent:
            ys = [b_dhke.hash_to_curve(p["secret"].encode()).format().hex() for p in inputs]
            states = client.post("/v1/checkstate", json={"Ys": ys}).raise_for_status().json()["states"]
            if sorted(s["Y"] for s in states) != sorted(ys) or any(s["state"] != "UNSPENT" for s in states):
                raise ValueError("reserved swap has unresolved input state")
        input_total = sum(p["amount"] for p in inputs)
        output_total = sum(o["amount"] for o in outputs)
        if not outputs or input_total - output_total != payout_input_fee(client, [p["id"] for p in inputs]):
            raise ValueError("frozen swap outputs differ from the current mint fee")
        promises = client.post("/v1/swap", json={"inputs": inputs, "outputs": outputs}).raise_for_status().json()["signatures"]
    if [p["amount"] for p in promises] != [o["amount"] for o in outputs]:
        raise ValueError("swap promise amounts changed")
    return [unblind(item, promise, pinned_keys) for item, promise in zip(material, promises, strict=True)]


def split_payout_proof(store, client, secret, portion, keyset, pinned_keys, *, disposition_id, binding):
    """Make change with the swap fee charged only to the triggering disposition."""
    row = store.db.execute("SELECT request_id,proof FROM collected_output WHERE secret=?", (secret,)).fetchone()
    if row is None:
        raise ValueError("missing split input")
    claim_id, proof = row[0], json.loads(row[1])
    known = store.db.execute("SELECT 1 FROM proof_split WHERE secret=?", (secret,)).fetchone()
    fee = 0 if known else payout_input_fee(client, [proof["id"]])
    terms = json.loads(binding)
    with store.write():
        prior = store.db.execute("SELECT material,complete FROM proof_split WHERE secret=?", (secret,)).fetchone()
        if prior:
            charged = store.db.execute("SELECT disposition_id,binding FROM payout_split_cost WHERE secret=?", (secret,)).fetchone()
            if charged and charged != (disposition_id, binding):
                raise ValueError("split belongs to a different payout")
            if prior[1]:
                return
            material = json.loads(prior[0])
        else:
            if type(portion) is not int or not 0 < portion < proof["amount"]:
                raise ValueError("invalid split portion")
            if store.db.execute("SELECT 1 FROM disposition_input WHERE secret=?", (secret,)).fetchone():
                raise ValueError("split input already reserved")
            spent, = store.db.execute("SELECT COALESCE(SUM(fee_sat),0) FROM payout_split_cost WHERE disposition_id=?", (disposition_id,)).fetchone()
            if fee > portion or spent + fee > terms["maximum_fee_sat"]:
                raise ValueError("split fee exceeds the authorized budget")
            # Recheck under the writer lock after the network fee lookup.
            try:
                store.payout_inputs(terms["feed"], terms["amount_sat"] + terms["maximum_fee_sat"], terms["claims"], disposition_id)
            except SplitRequired as current:
                if (secret, portion) not in current.splits:
                    return
            else:
                return
            material = prepare_outputs(portion - fee, keyset) + prepare_outputs(proof["amount"] - portion, keyset)
            split_id = str(uuid4())
            store.db.execute("INSERT INTO proof_disposition VALUES (?,'operator_transfer',?)",
                             (split_id, json.dumps({"purpose": "make_change", "claim": claim_id})))
            store.db.execute("INSERT INTO disposition_input VALUES (?,?)", (secret, split_id))
            store.db.execute("INSERT INTO proof_split(secret,material) VALUES (?,?)", (secret, json.dumps(material)))
            if fee:
                store.db.execute("INSERT INTO payout_split_cost VALUES(?,?,?,?,?,?)",
                                 (secret, disposition_id, terms["feed"], claim_id, fee, binding))
    proofs = recover_swap(client, [proof], material, pinned_keys)
    with store.write():
        store._index_outputs(claim_id, proofs)
        store.db.execute("UPDATE proof_split SET complete=1 WHERE secret=?", (secret,))


def recover_payout_refund(store, client, disposition_id, keyset, pinned_keys):
    """Restore mixed-claim fee change using the original private swap outputs."""
    funding_id = store.payout_funding_disposition(disposition_id)
    with store.write():
        if store.db.execute("SELECT 1 FROM payout_claim_refund WHERE disposition_id=?",
                            (funding_id,)).fetchone():
            return
        row = store.db.execute("SELECT change_proofs FROM payout_melt_result WHERE disposition_id=?",
                               (disposition_id,)).fetchone()
        inputs = json.loads(row[0])
        remaining = sum(p["amount"] for p in inputs)
        if not remaining:
            return
        prior = store.db.execute("SELECT material FROM payout_refund_swap WHERE disposition_id=?",
                                 (disposition_id,)).fetchone()
        if prior:
            plan = json.loads(prior[0])
        else:
            # This change cannot be assigned as whole proofs to its source claims.
            # Only the net outputs of the required swap become spendable again.
            remaining -= payout_input_fee(client, [proof["id"] for proof in inputs])
            if remaining <= 0:
                raise ValueError("refund swap fee consumes the remaining change")
            plan = []
            for claim, reserved in store.db.execute("""
                SELECT claim_id,reserved_sat FROM payout_claim_allocation
                WHERE disposition_id=? ORDER BY reserved_sat DESC,claim_id
            """, (funding_id,)):
                share = min(remaining, reserved)
                plan.extend((claim, output) for output in prepare_outputs(share, keyset))
                remaining -= share
                if not remaining:
                    break
            if remaining:
                raise ValueError("refund exceeds reserved inputs")
            store.db.execute("INSERT INTO payout_refund_swap VALUES (?,?)", (disposition_id, encode(plan)))
    outputs = recover_swap(client, inputs, [output for _, output in plan], pinned_keys)
    by_claim = {}
    for (claim, _), proof in zip(plan, outputs, strict=True):
        by_claim.setdefault(claim, []).append(proof)
    with store.write():
        # A concurrent recovery may already have committed this exact frozen plan.
        if store.db.execute("SELECT 1 FROM payout_claim_refund WHERE disposition_id=?",
                            (funding_id,)).fetchone():
            return
        for claim, proofs in by_claim.items():
            store._index_outputs(claim, proofs)
            store.db.execute("INSERT INTO payout_claim_refund VALUES (?,?,?)",
                             (funding_id, claim, sum(p["amount"] for p in proofs)))


def collect_acquisition(store, client, claim_id, evidence_digest, inputs, keyset, pinned_keys):
    """Receive wallet-owned project tokens by swapping once into collector-owned outputs."""
    if (not isinstance(evidence_digest, str) or len(evidence_digest) != 64
            or any(c not in "0123456789abcdef" for c in evidence_digest)
            or not isinstance(inputs, list) or not 0 < len(inputs) <= 1024):
        raise ValueError("invalid acquisition handoff")
    if any(type(p["amount"]) is not int or p["amount"] <= 0 or p["id"] not in pinned_keys
           for p in inputs) or len({p["secret"] for p in inputs}) != len(inputs):
        raise ValueError("invalid acquisition proofs")
    amount = sum(p["amount"] for p in inputs)
    if amount > 1_000_000:
        raise ValueError("acquisition exceeds mint limit")
    inputs = sorted(inputs, key=lambda p: p["secret"])
    terms = {"amount":amount, "attribution":{"purpose":"acquisition","credit_pool":"herd"},
             "input_digest":hashlib.sha256(encode(inputs).encode()).hexdigest(), "evidence_digest":evidence_digest}
    def prepare_handoff():
        fee = payout_input_fee(client, [p["id"] for p in inputs])
        if fee >= amount:
            raise ValueError("handoff fee would consume the receipt")
        return prepare_outputs(amount - fee, keyset)

    material = store.prepare(claim_id, terms, prepare_handoff)
    prior = store.db.execute("SELECT proofs FROM acquired_custody WHERE claim_id=?", (claim_id,)).fetchone()
    if prior:
        return sum(proof["amount"] for proof in json.loads(prior[0]))
    proofs = recover_swap(client, inputs, material, pinned_keys)
    with store.write():
        store.db.execute("INSERT INTO acquired_custody VALUES (?,?,?) ON CONFLICT(claim_id) DO NOTHING",
                         (claim_id,evidence_digest,encode(proofs)))
        if store.db.execute("SELECT proofs FROM acquired_custody WHERE claim_id=?", (claim_id,)).fetchone() != (encode(proofs),):
            raise ValueError("acquisition handoff evidence changed")
        store._index_outputs(claim_id, proofs)
    return sum(proof["amount"] for proof in proofs)


def project_allocations(parts):
    allocations = {}
    ledger_ids = set()
    for part in parts:
        anchor = part["anchor"]
        ident = anchor["claim_id"]
        if (anchor["source"] not in ("acquisition", "project_invoice") or ident in allocations
                or type(part["ledger_id"]) is not int or part["ledger_id"] <= 0
                or part["ledger_id"] in ledger_ids):
            raise ValueError("invalid project payout allocation")
        ledger_ids.add(part["ledger_id"])
        allocations[ident] = {"consumed_sats": part["consumed_sats"],
                              "evidence_digest": anchor["evidence_digest"]}
        if anchor["source"] == "acquisition":
            allocations[ident]["source"] = "acquisition"
    return allocations


def replacement_quote(store, client, original_id, invoice_text, amount, *, verify_at_mint):
    """Called under the payout lock before any melt has been prepared."""
    invoice_digest = hashlib.sha256(invoice_text.encode()).hexdigest()
    saved = store.current_replacement_quote(original_id, invoice_digest, time.time())
    if saved is not None:
        quote_id, fee_reserve, expiry = saved
        if not verify_at_mint:
            return {"quote": quote_id, "request": invoice_text, "unit": "sat", "amount": amount,
                    "state": "UNPAID", "fee_reserve": fee_reserve, "expiry": expiry}
        status = client.get("/v1/melt/quote/bolt11/" + escape(quote_id, safe="")).raise_for_status().json()
    else:
        status = client.post("/v1/melt/quote/bolt11", json={
            "request": invoice_text, "unit": "sat",
        }).raise_for_status().json()
    validate_payout_fee_quote(status, invoice_text, amount)
    terms = (status["quote"], status["fee_reserve"], status["expiry"])
    if saved is not None and terms != saved:
        raise ValueError("mint changed a retained payout replacement quote")
    if saved is None:
        store.record_replacement_quote(original_id, invoice_digest, *terms)
    return status


def validate_payout_fee_quote(status, invoice_text, amount):
    quote_id = status.get("quote")
    if (not isinstance(quote_id, str) or not quote_id.strip() or len(quote_id) > 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in quote_id)
            or status.get("request") != invoice_text or status.get("unit") != "sat"
            or status.get("state") != "UNPAID" or type(status.get("amount")) is not int
            or status["amount"] != amount or type(status.get("fee_reserve")) is not int
            or not 0 <= status["fee_reserve"] <= 2**63 - 1 or type(status.get("expiry")) is not int
            or not time.time() < status["expiry"] <= 2**63 - 1):
        raise ValueError("invalid payout fee quote")


def execute_payout(store, client, request, keyset, pinned_keys):
    """Execute an authenticated payout worker request using its admitted grant evidence."""
    probe = {"quote_invoice", "amount_sat"}
    with_inputs = probe | {"feed_id", "gross_sat", "retained_allocations"}
    for_replacement = probe | {"original_payout_id", "fence_sha256"}
    if set(request) in (probe, with_inputs, for_replacement):
        invoice_text = request["quote_invoice"]
        invoice = bolt11.decode(invoice_text)
        amount = request["amount_sat"]
        if (type(amount) is not int or not 0 < amount <= 1_000_000 or invoice.currency != "bc"
                or invoice.amount_msat != amount * 1000 or invoice.expiry_time <= time.time()):
            raise ValueError("invalid payout fee discovery invoice")
        if set(request) == for_replacement:
            original_id = str(UUID(request["original_payout_id"]))
            with payout_lock_path(store).open("ab") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                fence, original, proofs, split_fees = store.payout_replacement_inputs(
                    original_id, request["fence_sha256"]
                )
                if amount > fence["reserved_sat"] or invoice.payment_hash == original["invoice_hash"]:
                    raise ValueError("replacement quote exceeds the reserved proofs or repeats the original invoice")
                input_fee = split_fees + payout_input_fee(client, [proof["id"] for proof in proofs])
                status = replacement_quote(store, client, original_id, invoice_text, amount,
                                           verify_at_mint=False)
        else:
            status = client.post("/v1/melt/quote/bolt11", json={
                "request": invoice_text, "unit": "sat",
            }).raise_for_status().json()
            validate_payout_fee_quote(status, invoice_text, amount)
        result = {"payment_hash": invoice.payment_hash, "amount_sat": amount,
                  "routing_reserve_sat": status["fee_reserve"], "expires_at": status["expiry"]}
        if set(request) == with_inputs:
            result["input_fee_sat"] = store.preview_payout_fee(
                request["feed_id"], request["gross_sat"], project_allocations(request["retained_allocations"]),
                keyset, payout_input_rates(client),
            )
        elif set(request) == for_replacement:
            result["input_fee_sat"] = input_fee
        return result
    if set(request) == {"reconcile_operator", "invoice"}:
        feed = str(UUID(request["reconcile_operator"]))
        if not store.db.execute(
            "SELECT 1 FROM proof_disposition WHERE id=? AND purpose='operator_transfer' "
            "AND json_extract(binding,'$.feed')=? AND json_type(binding,'$.operator')='object'",
            (feed, feed),
        ).fetchone():
            return {"state": "UNRESERVED"}
        return submit_payout(store, client, feed, request["invoice"], keyset, pinned_keys, reconcile_only=True)
    if set(request) == {"reconcile_disposition", "invoice"}:
        return submit_payout(store, client, request["reconcile_disposition"], request["invoice"],
                             keyset, pinned_keys, reconcile_only=True)
    if set(request) == {"fence_expired_disposition", "invoice"}:
        return fence_expired_payout(store, client, request["fence_expired_disposition"], request["invoice"])
    payment_fields = {"disposition_id", "feed_id", "invoice", "payment_hash", "amount_sat",
                      "maximum_fee_sat", "retained_allocations"}
    if set(request) not in (payment_fields, payment_fields | {"operator"}) or ("operator" in request and request["operator"] is None):
        raise ValueError("invalid payout request")
    invoice = bolt11.decode(request["invoice"])
    if (type(request["amount_sat"]) is not int or invoice.currency != "bc"
            or invoice.amount_msat != request["amount_sat"] * 1000
            or invoice.payment_hash != request["payment_hash"]):
        raise ValueError("recipient invoice differs from payout authorization")
    allocations = project_allocations(request["retained_allocations"])
    while True:
        try:
            store.reserve_payout(request["disposition_id"], request["feed_id"], invoice.payment_hash,
                                 request["amount_sat"], request["maximum_fee_sat"], allocations,
                                 invoice_expiry=invoice.expiry_time,
                                 invoice_digest=hashlib.sha256(request["invoice"].encode()).hexdigest(),
                                 operator=request.get("operator"))
            break
        except SplitRequired as plan:
            secret, portion = plan.splits[0]
            split_payout_proof(store, client, secret, portion, keyset, pinned_keys,
                               disposition_id=request["disposition_id"], binding=plan.binding)
    result = submit_payout(store, client, request["disposition_id"], request["invoice"], keyset, pinned_keys)
    if result["state"] == "PAID":
        return result
    return {"state": result["state"], "quote": result["quote"]}


def payout_lock_path(store):
    database = Path(store.db.execute("PRAGMA database_list").fetchone()[2])
    return database.with_suffix(".melt.lock")


def fence_expired_payout(store, client, disposition_id, invoice_text):
    """Fence an expired member payout without releasing or submitting its proofs."""
    disposition_id = str(UUID(disposition_id))
    invoice = bolt11.decode(invoice_text)
    invoice_digest = hashlib.sha256(invoice_text.encode()).hexdigest()
    with payout_lock_path(store).open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        terms, proofs, split_fees = store.unquoted_payout_inputs(
            disposition_id, invoice.payment_hash, invoice_digest
        )
        if (invoice.currency != "bc" or invoice.amount_msat != 1000 * terms["amount_sat"]
                or invoice.expiry_time > time.time()):
            raise ValueError("payout recovery requires the original expired invoice")
        inputs_sha256 = hashlib.sha256(encode(proofs).encode()).hexdigest()
        saved = store.payout_replacement_fence(disposition_id)
        if saved is not None:
            if saved["inputs_sha256"] != inputs_sha256 or saved["split_fee_sat"] != split_fees:
                raise ValueError("fenced payout inputs changed")
            return saved
        points = [b_dhke.hash_to_curve(proof["secret"].encode()).format().hex() for proof in proofs]
        if len(set(points)) != len(points):
            raise ValueError("duplicate reserved payout proof points")
        for start in range(0, len(points), 128):
            batch = points[start:start + 128]
            states = client.post("/v1/checkstate", json={"Ys": batch}).raise_for_status().json()["states"]
            if sorted(item["Y"] for item in states) != sorted(batch) or any(
                item["state"] != "UNSPENT" for item in states
            ):
                raise ValueError("exact reserved payout proofs are not all mint-confirmed unspent")
        evidence = {
            "disposition_id": disposition_id,
            "payment_hash": invoice.payment_hash,
            "invoice_digest": invoice_digest,
            "inputs_sha256": inputs_sha256,
            "reserved_sat": sum(proof["amount"] for proof in proofs),
            "split_fee_sat": split_fees,
            "observed_at": int(time.time()),
        }
        return store.record_payout_replacement_fence(disposition_id, evidence)


def submit_payout(store, client, disposition_id, invoice_text, keyset, pinned_keys, *, reconcile_only=False):
    """Serialize dispatch and recovery across processes sharing this custody journal."""
    with payout_lock_path(store).open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _submit_payout(store, client, disposition_id, invoice_text, keyset, pinned_keys, reconcile_only)


def _submit_payout(store, client, disposition_id, invoice_text, keyset, pinned_keys, reconcile_only):
    row = store.db.execute(
        "SELECT d.binding FROM proof_disposition d JOIN payout_invoice i ON i.disposition_id=d.id "
        "WHERE d.id=? AND (d.purpose='cyberherd_payout' OR "
        "(d.purpose='operator_transfer' AND json_type(d.binding,'$.operator')='object'))",
        (disposition_id,),
    ).fetchone()
    if row is None:
        if reconcile_only:
            return {"state": "UNRESERVED"}
        raise ValueError("unknown reserved payout")
    terms = json.loads(row[0])
    invoice = bolt11.decode(invoice_text)
    if "invoice_digest" in terms and terms["invoice_digest"] != hashlib.sha256(invoice_text.encode()).hexdigest():
        raise ValueError("signed payout invoice differs from reserved terms")
    if (invoice.currency != "bc" or invoice.payment_hash != terms["invoice_hash"]
            or invoice.amount_msat != 1000 * terms["amount_sat"]):
        raise ValueError("signed payout invoice differs from reserved terms")
    def paid_receipt(quote, fee, preimage):
        if (type(fee) is not int or not 0 <= fee <= terms["maximum_fee_sat"]
                or len(preimage) != 64 or hashlib.sha256(bytes.fromhex(preimage)).hexdigest() != invoice.payment_hash):
            raise ValueError("invalid journaled payout settlement")
        return {"state": "PAID", "quote": quote, "amount_sat": terms["amount_sat"],
                "fee_sat": fee, "payment_hash": invoice.payment_hash, "payment_preimage": preimage}

    saved = store.db.execute("""
        SELECT m.quote_id,r.fee_sat,r.preimage FROM payout_melt m
        JOIN payout_melt_result r USING(disposition_id) WHERE m.disposition_id=?
    """, (disposition_id,)).fetchone()
    if saved is not None:
        return paid_receipt(*saved)

    prior = store.db.execute("SELECT quote_id FROM payout_melt WHERE disposition_id=?",
                             (disposition_id,)).fetchone()
    funding_id = store.payout_funding_disposition(disposition_id)
    if prior is None:
        if reconcile_only:
            return {"state": "UNQUOTED"}
        if store.payout_replacement_fence(disposition_id) is not None:
            raise ValueError("payout invoice fenced before replacement")
        if invoice.expiry_time <= time.time():
            raise ValueError("expired payout invoice")
        if funding_id == disposition_id:
            status = client.post("/v1/melt/quote/bolt11", json={
                "request": invoice_text, "unit": "sat",
            }).raise_for_status().json()
        else:
            status = replacement_quote(store, client, funding_id, invoice_text, terms["amount_sat"],
                                       verify_at_mint=True)
        quote_id = status["quote"]
        if not isinstance(quote_id, str) or not quote_id.strip():
            raise ValueError("missing mint melt quote")
    else:
        quote_id = prior[0]
        status = client.get("/v1/melt/quote/bolt11/" + escape(quote_id, safe="")).raise_for_status().json()
    if (status["quote"] != quote_id or status["request"] != invoice_text
            or status["unit"] != "sat" or status["amount"] != terms["amount_sat"]
            or type(status["fee_reserve"]) is not int
            or not 0 <= status["fee_reserve"] <= terms["maximum_fee_sat"]):
        raise ValueError("mint melt quote differs from reserved payout")

    def generate_change():
        blanks = []
        maximum = terms["maximum_fee_sat"]
        count = max(1, (maximum - 1).bit_length()) if maximum else 0
        for _ in range(count):
            secret = secrets.token_hex(32)
            blinded, factor = b_dhke.step1_alice(secret)
            blanks.append({"amount": 0, "id": keyset, "B_": blinded.format().hex(),
                           "secret": secret, "blind": factor.secret.hex()})
        return blanks

    def verify_result(result):
        if result["quote"] != quote_id or result["state"] not in ("PAID", "PENDING"):
            raise ValueError("unexpected payout result")
        if result["state"] == "PAID":
            preimage = bytes.fromhex(result["payment_preimage"])
            if len(preimage) != 32 or hashlib.sha256(preimage).hexdigest() != invoice.payment_hash:
                raise ValueError("invalid payout preimage")
            saved = store.db.execute("""
                SELECT change_material FROM payout_melt JOIN payout_melt_submission USING(disposition_id)
                WHERE disposition_id=? AND quote_id=?
            """, (disposition_id, quote_id)).fetchone()
            if saved is None:
                raise ValueError("missing payout submission")
            blanks = json.loads(saved[0])
            promises = result.get("change") or []
            if len(promises) > len(blanks):
                raise ValueError("too many change promises")
            proofs = [unblind(item, promise, pinned_keys) for item, promise in zip(blanks, promises)]
            fee = terms["maximum_fee_sat"] - sum(p["amount"] for p in proofs)
            if fee < 0:
                raise ValueError("excess payout change")
            receipt = paid_receipt(quote_id, fee, preimage.hex())
            store.record_melt_result(disposition_id, fee, preimage.hex(), proofs)
            return receipt
        return result

    if status["state"] != "UNPAID":
        if prior != (quote_id,) or status["state"] not in ("PENDING", "PAID"):
            raise ValueError("unexpected payout quote state")
        if reconcile_only and status["state"] == "PENDING":
            return {"state": "PENDING", "quote": quote_id}
        return verify_result(status)
    if reconcile_only:
        return {"state": "UNPAID", "quote": quote_id}
    if invoice.expiry_time <= time.time() or status["expiry"] <= time.time():
        raise ValueError("expired payout quote or invoice")
    inputs = [json.loads(r[0]) for r in store.db.execute("""
        SELECT o.proof FROM collected_output o JOIN disposition_input i USING(secret)
        WHERE i.disposition_id=? ORDER BY o.secret
    """, (funding_id,))]
    split_fees, = store.db.execute("SELECT COALESCE(SUM(fee_sat),0) FROM payout_split_cost WHERE disposition_id=?", (funding_id,)).fetchone()
    if sum(p["amount"] for p in inputs) + split_fees != terms["amount_sat"] + terms["maximum_fee_sat"]:
        raise ValueError("payout inputs differ from reserved total")
    # NUT-02 charges per input, including proofs from inactive keysets.
    # The NUT-05 routing reserve is additional to those mint fees.
    input_fee = payout_input_fee(client, [p["id"] for p in inputs])
    if status["fee_reserve"] + input_fee + split_fees > terms["maximum_fee_sat"]:
        raise ValueError("mint input fees and routing reserve exceed payout allowance")
    blanks = store.prepare_melt(disposition_id, invoice.payment_hash, quote_id, generate_change)
    outputs = [{k: item[k] for k in ("amount", "id", "B_")} for item in blanks]
    if not store.begin_melt_submission(disposition_id, quote_id):
        # Only replay the identical request if every reserved input is still available.
        ys = [b_dhke.hash_to_curve(p["secret"].encode()).format().hex() for p in inputs]
        checked = client.post("/v1/checkstate", json={"Ys": ys}).raise_for_status().json()["states"]
        if sorted(item["Y"] for item in checked) != sorted(ys):
            raise ValueError("incomplete payout input status")
        if any(item["state"] != "UNSPENT" for item in checked):
            raise ValueError("unpaid payout has unavailable inputs")
    return verify_result(client.post("/v1/melt/bolt11", json={
        "quote": quote_id, "inputs": inputs, "outputs": outputs,
    }).raise_for_status().json())
