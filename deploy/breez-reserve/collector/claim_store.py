"""Private VPS journal for NUT-20 claims and exact-output recovery."""

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


class SplitRequired(ValueError):
    def __init__(self, selected, splits):
        super().__init__("confirmed payout requires exact change")
        self.selected = selected
        self.splits = splits


class ClaimStore:
    """The caller owns a private state directory and a connection per worker."""

    def __init__(self, directory):
        directory = Path(directory)
        if directory.stat().st_mode & 0o077:
            raise PermissionError("claim directory must be private")
        self.db = sqlite3.connect(directory / "project-claims.sqlite", isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS project_claim (
                id TEXT PRIMARY KEY,
                terms TEXT NOT NULL,
                material TEXT NOT NULL,
                invoice TEXT UNIQUE,
                payment_hash TEXT UNIQUE,
                proofs TEXT,
                CHECK ((invoice IS NULL) = (payment_hash IS NULL)),
                CHECK (proofs IS NULL OR invoice IS NOT NULL)
            )
        """)

        self.db.execute("""
            CREATE TABLE IF NOT EXISTS project_claim_poll (
                id TEXT PRIMARY KEY REFERENCES project_claim(id),
                next_attempt INTEGER NOT NULL CHECK(next_attempt >= 0)
            )
        """)

        # Tokens remain in this private journal throughout their lifetime.  A
        # separately indexed output can fund at most one pending disposition.
        with self.write():
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS collected_output (
                    secret TEXT PRIMARY KEY NOT NULL,
                    request_id TEXT NOT NULL REFERENCES project_claim(id),
                    amount_sat INTEGER NOT NULL CHECK(amount_sat > 0),
                    proof TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE INDEX IF NOT EXISTS collected_output_request ON collected_output(request_id)
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS proof_disposition (
                    id TEXT PRIMARY KEY NOT NULL,
                    purpose TEXT NOT NULL CHECK(purpose IN ('cyberherd_payout','operator_transfer')),
                    binding TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS disposition_input (
                    secret TEXT PRIMARY KEY REFERENCES collected_output(secret),
                    disposition_id TEXT NOT NULL REFERENCES proof_disposition(id)
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_invoice (
                    payment_hash TEXT PRIMARY KEY NOT NULL,
                    disposition_id TEXT UNIQUE NOT NULL REFERENCES proof_disposition(id)
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_claim_allocation (
                    disposition_id TEXT NOT NULL REFERENCES proof_disposition(id),
                    feed_id TEXT NOT NULL, claim_id TEXT NOT NULL REFERENCES project_claim(id),
                    budget_sat INTEGER NOT NULL CHECK(budget_sat>0),
                    reserved_sat INTEGER NOT NULL CHECK(reserved_sat>0 AND reserved_sat<=budget_sat),
                    PRIMARY KEY(disposition_id,claim_id)
                )
            """)
            self.db.execute("""
                CREATE INDEX IF NOT EXISTS payout_claim_feed ON payout_claim_allocation(feed_id,claim_id)
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_melt (
                    disposition_id TEXT PRIMARY KEY REFERENCES payout_invoice(disposition_id),
                    quote_id TEXT UNIQUE NOT NULL,
                    change_material TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_melt_submission (
                    disposition_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_melt(disposition_id)
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_replacement_fence (
                    disposition_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_invoice(disposition_id),
                    evidence TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS immutable_payout_replacement_fence
                BEFORE UPDATE ON payout_replacement_fence
                BEGIN SELECT RAISE(ABORT,'payout replacement evidence is immutable'); END
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS retain_payout_replacement_fence
                BEFORE DELETE ON payout_replacement_fence
                BEGIN SELECT RAISE(ABORT,'payout replacement evidence is retained'); END
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS reject_fenced_payout_melt
                BEFORE INSERT ON payout_melt
                WHEN EXISTS(SELECT 1 FROM payout_replacement_fence WHERE disposition_id=NEW.disposition_id)
                BEGIN SELECT RAISE(ABORT,'payout invoice fenced before replacement'); END
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_replacement (
                    original_id TEXT NOT NULL REFERENCES payout_replacement_fence(disposition_id),
                    replacement_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_invoice(disposition_id),
                    CHECK(original_id<>replacement_id)
                )
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS immutable_payout_replacement BEFORE UPDATE ON payout_replacement
                BEGIN SELECT RAISE(ABORT,'payout replacement binding is immutable'); END
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS retain_payout_replacement BEFORE DELETE ON payout_replacement
                BEGIN SELECT RAISE(ABORT,'payout replacement binding is retained'); END
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_replacement_retirement (
                    replacement_id TEXT PRIMARY KEY NOT NULL,
                    original_id TEXT NOT NULL REFERENCES payout_replacement_fence(disposition_id),
                    payment_hash TEXT NOT NULL UNIQUE,
                    invoice_digest TEXT NOT NULL
                ) STRICT
            """)
            for operation in ("UPDATE", "DELETE"):
                self.db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS retain_payout_replacement_retirement_{operation.lower()}
                    BEFORE {operation} ON payout_replacement_retirement
                    BEGIN SELECT RAISE(ABORT,'payout replacement retirement is retained'); END
                """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS retired_replacement_cannot_submit
                BEFORE INSERT ON payout_melt_submission
                WHEN EXISTS(SELECT 1 FROM payout_replacement_retirement WHERE replacement_id=NEW.disposition_id)
                BEGIN SELECT RAISE(ABORT,'payout replacement retired before submission'); END
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS retired_replacement_cannot_reserve
                BEFORE INSERT ON payout_invoice
                WHEN EXISTS(SELECT 1 FROM payout_replacement_retirement
                            WHERE replacement_id=NEW.disposition_id OR payment_hash=NEW.payment_hash)
                BEGIN SELECT RAISE(ABORT,'payout replacement retired before submission'); END
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS submitted_replacement_cannot_retire
                BEFORE INSERT ON payout_replacement_retirement
                WHEN EXISTS(SELECT 1 FROM payout_melt_submission WHERE disposition_id=NEW.replacement_id)
                BEGIN SELECT RAISE(ABORT,'payout replacement has a submission'); END
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_replacement_quote (
                    quote_id TEXT PRIMARY KEY NOT NULL,
                    original_id TEXT NOT NULL REFERENCES payout_replacement_fence(disposition_id),
                    invoice_digest TEXT NOT NULL CHECK(length(invoice_digest)=64),
                    fee_reserve INTEGER NOT NULL CHECK(fee_reserve>=0),
                    expires_at INTEGER NOT NULL CHECK(expires_at>0)
                ) STRICT
            """)
            self.db.execute("""
                CREATE INDEX IF NOT EXISTS payout_replacement_quote_invoice
                ON payout_replacement_quote(original_id,invoice_digest,expires_at DESC)
            """)
            for operation in ("UPDATE", "DELETE"):
                self.db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS retain_payout_replacement_quote_{operation.lower()}
                    BEFORE {operation} ON payout_replacement_quote
                    BEGIN SELECT RAISE(ABORT,'payout replacement quote is retained'); END
                """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_melt_result (
                    disposition_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_melt_submission(disposition_id),
                    fee_sat INTEGER NOT NULL CHECK(fee_sat>=0),
                    preimage TEXT NOT NULL, change_proofs TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_change_credit (
                    disposition_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_melt_result(disposition_id),
                    returned_sat INTEGER NOT NULL CHECK(returned_sat>0)
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_claim_refund (
                    disposition_id TEXT NOT NULL, claim_id TEXT NOT NULL,
                    returned_sat INTEGER NOT NULL CHECK(returned_sat>0),
                    PRIMARY KEY(disposition_id,claim_id),
                    FOREIGN KEY(disposition_id,claim_id)
                        REFERENCES payout_claim_allocation(disposition_id,claim_id)
                )
            """)
            self.db.execute("""
                INSERT INTO payout_claim_refund
                SELECT c.disposition_id,a.claim_id,c.returned_sat FROM payout_change_credit c
                JOIN payout_claim_allocation a USING(disposition_id)
                WHERE 1 ON CONFLICT(disposition_id,claim_id) DO NOTHING
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_refund_swap (
                    disposition_id TEXT PRIMARY KEY REFERENCES payout_melt_result(disposition_id),
                    material TEXT NOT NULL
                )
            """)
            # Keep member proofs out of operator export, delivery and reclaim queries.
            for role in ("operator", "member"):
                table = role + "_ecash"
                self.db.execute(f"""
                    CREATE TABLE IF NOT EXISTS {table} (
                        feed TEXT PRIMARY KEY REFERENCES proof_disposition(id),
                        material TEXT NOT NULL, amount_sat INTEGER NOT NULL CHECK(amount_sat>0),
                        fee_sat INTEGER NOT NULL CHECK(fee_sat>=0), token TEXT
                    )
                """)
                self.db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS immutable_{role}_swap BEFORE UPDATE ON {table}
                    WHEN OLD.feed != NEW.feed OR OLD.material != NEW.material
                      OR OLD.amount_sat != NEW.amount_sat OR OLD.fee_sat != NEW.fee_sat
                      OR OLD.token IS NOT NULL OR NEW.token IS NULL
                    BEGIN SELECT RAISE(ABORT, 'locked swap terms are immutable'); END
                """)
                self.db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS original_{role}_swap BEFORE INSERT ON {table}
                    WHEN EXISTS(SELECT 1 FROM {table} WHERE feed=NEW.feed)
                    BEGIN SELECT RAISE(ABORT, 'locked swap already reserved'); END
                """)
                self.db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS retain_{role}_swap BEFORE DELETE ON {table}
                    BEGIN SELECT RAISE(ABORT, 'locked swap is retained'); END
                """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS member_publications (
                    feed TEXT PRIMARY KEY REFERENCES member_ecash(feed),
                    created_at INTEGER NOT NULL DEFAULT(unixepoch()),
                    signed_event TEXT
                )
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS immutable_member_publication BEFORE UPDATE ON member_publications
                WHEN OLD.feed IS NOT NEW.feed OR OLD.created_at IS NOT NEW.created_at
                    OR OLD.signed_event IS NOT NULL OR NEW.signed_event IS NULL
                BEGIN SELECT RAISE(ABORT,'signed member publication is immutable'); END
            """)
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS retain_member_publication BEFORE DELETE ON member_publications
                BEGIN SELECT RAISE(ABORT,'member publication is retained'); END
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS proof_split (
                    secret TEXT PRIMARY KEY REFERENCES disposition_input(secret),
                    material TEXT NOT NULL,
                    complete INTEGER NOT NULL DEFAULT 0 CHECK(complete IN (0,1))
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS payout_split_cost (
                    secret TEXT PRIMARY KEY REFERENCES proof_split(secret),
                    disposition_id TEXT NOT NULL, feed_id TEXT NOT NULL,
                    claim_id TEXT NOT NULL REFERENCES project_claim(id),
                    fee_sat INTEGER NOT NULL CHECK(fee_sat>0), binding TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS acquired_custody (
                    claim_id TEXT PRIMARY KEY REFERENCES project_claim(id),
                    evidence_digest TEXT UNIQUE NOT NULL,
                    proofs TEXT NOT NULL
                )
            """)
            for ident, proofs in self.db.execute("""
                SELECT id,proofs FROM project_claim c WHERE proofs IS NOT NULL AND NOT EXISTS
                    (SELECT 1 FROM collected_output o WHERE o.request_id=c.id)
            """):
                self._index_outputs(ident, json.loads(proofs))

    def _index_outputs(self, request_id, proofs):
        if len({p["secret"] for p in proofs}) != len(proofs):
            raise ValueError("duplicate project proof")
        for proof in proofs:
            secret, amount = proof["secret"], proof["amount"]
            if type(amount) is not int or amount <= 0:
                raise ValueError("invalid project proof amount")
            self.db.execute("""
                INSERT INTO collected_output(secret, request_id, amount_sat, proof) VALUES (?,?,?,?)
                ON CONFLICT(secret) DO NOTHING
            """, (secret, request_id, amount, encode(proof)))
            row = self.db.execute("""
                SELECT request_id,proof FROM collected_output WHERE secret=?
            """, (secret,)).fetchone()
            if row != (request_id, encode(proof)):
                raise ValueError("project proof already belongs to another claim")

    def reserve_inputs(self, disposition_id, purpose, intent, secrets):
        """Reserve inputs chosen by the authorized payout or transfer planner."""
        disposition_id = str(UUID(disposition_id))
        if purpose != "operator_transfer":
            raise ValueError("payout inputs require a confirmed feed allocation")
        if not secrets or len(secrets) != len(set(secrets)):
            raise ValueError("missing or duplicate disposition inputs")
        binding = encode(intent)
        with self.write():
            previous = self.db.execute(
                "SELECT purpose,binding FROM proof_disposition WHERE id=?", (disposition_id,)
            ).fetchone()
            if previous is None:
                self.db.execute("INSERT INTO proof_disposition VALUES (?,?,?)",
                                (disposition_id, purpose, binding))
                for secret in secrets:
                    changed = self.db.execute("""
                        INSERT INTO disposition_input(secret,disposition_id)
                        SELECT secret,? FROM collected_output WHERE secret=?
                    """, (disposition_id, secret)).rowcount
                    if changed != 1:
                        raise ValueError("unknown disposition input")
            elif previous != (purpose, binding):
                raise ValueError("disposition intent changed")
            rows = self.db.execute("""
                SELECT o.secret,o.proof FROM disposition_input i JOIN collected_output o USING(secret)
                WHERE disposition_id=? ORDER BY o.secret
            """, (disposition_id,)).fetchall()
            if [r[0] for r in rows] != sorted(secrets):
                raise ValueError("disposition inputs changed")
            return [json.loads(r[1]) for r in rows]

    def payout_inputs(self, feed_id, gross, allocations, disposition_id=None):
        """Select exact inputs using the same allocation bounds for quotes and reservations."""
        left, remaining, candidates, pending = self._payout_inventory(feed_id, gross, allocations, disposition_id)
        return self._select_payout_inputs(left, remaining, candidates, pending)

    def _payout_inventory(self, feed_id, gross, allocations, disposition_id=None):
        if type(gross) is not int or gross <= 0:
            raise ValueError("invalid payout input total")
        # A lost swap response leaves both its original blinds and its fee bound
        # to the triggering payment. Restore it before selecting fresh inputs.
        pending_cost = self.db.execute("""
            SELECT c.secret FROM payout_split_cost c JOIN proof_split s USING(secret)
            WHERE c.disposition_id=? AND s.complete=0
        """, (disposition_id,)).fetchall()
        if pending_cost:
            raise SplitRequired([], [(secret, None) for secret, in pending_cost])
        costs = dict(self.db.execute("SELECT claim_id,SUM(fee_sat) FROM payout_split_cost WHERE disposition_id=? GROUP BY claim_id", (disposition_id,)))
        left = gross - sum(costs.values())
        if left <= 0:
            raise ValueError("split fees consume the payout")
        remaining = {}
        candidates = []
        for claim_id, terms in sorted(allocations.items()):
            digest, budget = terms["evidence_digest"], terms["consumed_sats"]
            if terms.get("source", "project_invoice") == "acquisition":
                row = self.db.execute("SELECT a.proofs,q.terms,a.evidence_digest FROM acquired_custody a "
                    "JOIN project_claim q ON q.id=a.claim_id WHERE a.claim_id=?", (claim_id,)).fetchone()
                verified_digest = row[2] if row else None
            else:
                row = self.db.execute("SELECT proofs,terms FROM project_claim WHERE id=?",
                                      (claim_id,)).fetchone()
                verified_digest = hashlib.sha256(row[0].encode()).hexdigest() if row and row[0] else None
            attribution = json.loads(row[1])["attribution"] if row else {}
            if (row is None or row[0] is None or verified_digest != digest
                    or (attribution.get("credit_pool") != "herd" and attribution.get("purpose") != "treasury_conversion")
                    or type(budget) is not int or budget <= 0
                    or budget > sum(p["amount"] for p in json.loads(row[0]))):
                raise ValueError("payout allocation conflicts with local custody")
            used, original = self.db.execute("""
                SELECT COALESCE(SUM(reserved_sat-COALESCE(returned_sat,0)),0),MIN(budget_sat)
                FROM payout_claim_allocation LEFT JOIN payout_claim_refund USING(disposition_id,claim_id)
                WHERE feed_id=? AND claim_id=?
            """, (feed_id, claim_id)).fetchone()
            if original is not None and original != budget:
                raise ValueError("confirmed feed allocation changed")
            split_spent, = self.db.execute("SELECT COALESCE(SUM(fee_sat),0) FROM payout_split_cost WHERE feed_id=? AND claim_id=?", (feed_id, claim_id)).fetchone()
            remaining[claim_id] = budget - used - split_spent
            candidates.extend((sats, claim_id, secret, keyset or "") for secret, sats, keyset in self.db.execute("""
                SELECT secret,amount_sat,json_extract(proof,'$.id') FROM collected_output o
                WHERE request_id=? AND (NOT EXISTS
                (SELECT 1 FROM disposition_input i WHERE i.secret=o.secret)
                OR EXISTS(SELECT 1 FROM proof_split s WHERE s.secret=o.secret AND s.complete=0
                           AND NOT EXISTS(SELECT 1 FROM payout_split_cost c WHERE c.secret=o.secret)))
                ORDER BY amount_sat DESC,secret
            """, (claim_id,)))
        pending = {secret for (secret,) in self.db.execute("SELECT secret FROM proof_split WHERE complete=0")}
        return left, remaining, candidates, pending

    @staticmethod
    def _select_payout_inputs(left, remaining, candidates, pending):
        remaining = remaining.copy()
        selected = []
        taken = {}
        # Equal-value proofs from different keysets can have different fees.
        for sats, claim_id, secret, _ in sorted(candidates, key=lambda x: (-x[0], x[1], x[3], x[2])):
            if sats <= min(remaining[claim_id], left):
                selected.append(secret)
                remaining[claim_id] -= sats
                taken[claim_id] = taken.get(claim_id, 0) + sats
                left -= sats
                if not left:
                    break
        splits = [(secret, None) for secret in selected if secret in pending]
        if left:
            used_secrets = set(selected)
            for sats, claim_id, secret, _ in sorted(candidates, key=lambda x: (x[0], x[1], x[3], x[2])):
                if secret in used_secrets:
                    continue
                portion = min(left, remaining[claim_id], sats)
                if portion:
                    splits.append((secret, portion))
                    remaining[claim_id] -= portion
                    left -= portion
                if not left:
                    break
            if left:
                raise ValueError("confirmed allocation lacks available payout inputs")
        if splits:
            raise SplitRequired(selected, splits)
        return selected, taken

    def preview_payout_fee(self, feed_id, gross, allocations, change_keyset, rates):
        """Estimate the split and melt fees using the post-split input selection."""
        self.db.execute("SAVEPOINT payout_fee_preview")
        try:
            left, remaining, candidates, pending = self._payout_inventory(feed_id, gross, allocations)
        finally:
            self.db.execute("RELEASE payout_fee_preview")
        split_fees = 0
        split_count = 0
        while True:
            try:
                selected, _ = self._select_payout_inputs(left, remaining, candidates, pending)
            except SplitRequired as plan:
                secret, portion = plan.splits[0]
                if portion is None:
                    raise ValueError("payout proof split awaiting recovery") from None
                original = next(item for item in candidates if item[2] == secret)
                sats, claim_id, _, keyset = original
                fee = (rates[keyset] + 999) // 1000
                if not 0 <= fee <= portion < sats or fee >= left:
                    raise ValueError("split portion cannot cover its mint fee") from None
                candidates.remove(original)
                for side, amount in enumerate((portion - fee, sats - portion)):
                    for bit in range(amount.bit_length()):
                        denomination = 1 << bit
                        if amount & denomination:
                            label = f"preview-{split_count}-{side}-{bit}"
                            candidates.append((denomination, claim_id, label, change_keyset))
                left -= fee
                remaining[claim_id] -= fee
                split_fees += fee
                split_count += 1
            else:
                selected_secrets = set(selected)
                melt_ppk = sum(rates[keyset] for _, _, secret, keyset in candidates if secret in selected_secrets)
                return split_fees + (melt_ppk + 999) // 1000

    def reserve_payout(self, disposition_id, feed_id, invoice_hash, amount, fee_limit, allocations, *, invoice_expiry=None, invoice_digest=None, operator=None):
        """Reserve exact project inputs against an authenticated confirmed-feed allocation."""
        disposition_id = str(UUID(disposition_id))
        feed_id = str(UUID(feed_id))
        if (not isinstance(invoice_hash, str) or len(invoice_hash) != 64
                or any(c not in "0123456789abcdef" for c in invoice_hash)
                or type(amount) is not int or not 0 < amount <= 1_000_000
                or type(fee_limit) is not int or not 0 <= fee_limit <= 1_000_000
                or not allocations):
            raise ValueError("invalid payout terms")
        terms = {"feed": feed_id, "invoice_hash": invoice_hash, "amount_sat": amount,
                 "maximum_fee_sat": fee_limit, "claims": allocations}
        purpose = "cyberherd_payout"
        if operator is not None:
            if (not isinstance(operator, dict) or set(operator) != {"plan_hash", "member_reserved_sat", "operator_sat"}
                    or not isinstance(operator["plan_hash"], str) or len(operator["plan_hash"]) != 64
                    or any(c not in "0123456789abcdef" for c in operator["plan_hash"])
                    or type(operator["member_reserved_sat"]) is not int or operator["member_reserved_sat"] < 0
                    or type(operator["operator_sat"]) is not int or amount + fee_limit > operator["operator_sat"]
                    or operator["operator_sat"] + operator["member_reserved_sat"] != sum(a["consumed_sats"] for a in allocations.values())
                    or disposition_id != feed_id or not invoice_digest):
                raise ValueError("operator transfer differs from confirmed feed allocation")
            purpose = "operator_transfer"
            terms["operator"] = operator
        legacy_binding = encode(terms)
        if invoice_digest is not None:
            terms["invoice_digest"] = invoice_digest
        binding = encode(terms)
        with self.write():
            previous = self.db.execute("SELECT purpose,binding FROM proof_disposition WHERE id=?",
                                       (disposition_id,)).fetchone()
            if previous and previous != (purpose, binding) and (operator is not None or previous != (purpose, legacy_binding)):
                raise ValueError("payout replay differs")
            if previous is None:
                if invoice_expiry is not None and invoice_expiry <= time.time():
                    raise ValueError("expired payout invoice")
                self.db.execute("INSERT INTO proof_disposition VALUES (?,?,?)", (disposition_id, purpose, binding))
                self.db.execute("INSERT INTO payout_invoice VALUES (?,?)", (invoice_hash, disposition_id))
                costs = self.db.execute("SELECT DISTINCT binding FROM payout_split_cost WHERE disposition_id=?", (disposition_id,)).fetchall()
                if any(saved != binding for saved, in costs):
                    raise ValueError("split fee already bound to different payout")
                try:
                    selected, taken = self.payout_inputs(feed_id, amount + fee_limit, allocations, disposition_id)
                except SplitRequired as plan:
                    plan.binding = binding
                    raise
                self.db.executemany("INSERT INTO disposition_input VALUES (?,?)",
                                    ((secret, disposition_id) for secret in selected))
                for claim_id, sats in taken.items():
                    self.db.execute("INSERT INTO payout_claim_allocation VALUES (?,?,?,?,?)",
                                    (disposition_id, feed_id, claim_id, allocations[claim_id]["consumed_sats"], sats))
            return [json.loads(r[0]) for r in self.db.execute("""
                SELECT o.proof FROM collected_output o JOIN disposition_input i USING(secret)
                WHERE i.disposition_id=? ORDER BY o.secret
            """, (self.payout_funding_disposition(disposition_id),))]

    def prepare_melt(self, disposition_id, payment_hash, quote_id, generate_change):
        """Bind a verified mint quote and private change blinds before submitting inputs."""
        if not isinstance(quote_id, str) or not quote_id.strip():
            raise ValueError("missing melt quote")
        with self.write():
            invoice = self.db.execute(
                "SELECT payment_hash FROM payout_invoice WHERE disposition_id=?", (disposition_id,)
            ).fetchone()
            if invoice != (payment_hash,):
                raise ValueError("melt invoice differs from reserved payout")
            previous = self.db.execute(
                "SELECT quote_id,change_material FROM payout_melt WHERE disposition_id=?",
                (disposition_id,),
            ).fetchone()
            if previous:
                if previous[0] != quote_id:
                    raise ValueError("reserved payout already bound to a different melt quote")
                return json.loads(previous[1])
            material = generate_change()
            self.db.execute("INSERT INTO payout_melt VALUES (?,?,?)",
                            (disposition_id, quote_id, encode(material)))
            return material

    def unquoted_payout_inputs(self, disposition_id, payment_hash, invoice_digest):
        """Read the exact reservation eligible for an expired-invoice fence."""
        row = self.db.execute("""
            SELECT d.binding FROM proof_disposition d JOIN payout_invoice i ON i.disposition_id=d.id
            WHERE d.id=? AND d.purpose='cyberherd_payout' AND i.payment_hash=?
              AND NOT EXISTS(SELECT 1 FROM payout_melt WHERE disposition_id=d.id)
        """, (disposition_id, payment_hash)).fetchone()
        if row is None:
            raise ValueError("only the original locally unquoted member payout can be fenced")
        terms = json.loads(row[0])
        if terms.get("invoice_digest") != invoice_digest or terms.get("invoice_hash") != payment_hash:
            raise ValueError("payout recovery invoice differs from the reservation")
        proofs = [json.loads(raw) for raw, in self.db.execute("""
            SELECT o.proof FROM collected_output o JOIN disposition_input i USING(secret)
            WHERE i.disposition_id=? ORDER BY o.secret
        """, (disposition_id,))]
        split_fees, = self.db.execute("""
            SELECT COALESCE(SUM(fee_sat),0) FROM payout_split_cost WHERE disposition_id=?
        """, (disposition_id,)).fetchone()
        reserved = sum(proof["amount"] for proof in proofs)
        if not proofs or reserved + split_fees != terms["amount_sat"] + terms["maximum_fee_sat"]:
            raise ValueError("payout recovery inputs differ from the original gross amount")
        return terms, proofs, split_fees

    def record_payout_replacement_fence(self, disposition_id, evidence):
        """Record a mint observation after rechecking the local disposition in the writer transaction."""
        with self.write():
            _, proofs, split_fees = self.unquoted_payout_inputs(
                disposition_id, evidence["payment_hash"], evidence["invoice_digest"]
            )
            if (evidence["disposition_id"] != disposition_id
                    or sum(proof["amount"] for proof in proofs) != evidence["reserved_sat"]
                    or hashlib.sha256(encode(proofs).encode()).hexdigest() != evidence["inputs_sha256"]
                    or split_fees != evidence["split_fee_sat"]):
                raise ValueError("payout recovery inputs changed during mint observation")
            self.db.execute("""
                INSERT INTO payout_replacement_fence(disposition_id,evidence) VALUES (?,?)
                ON CONFLICT(disposition_id) DO NOTHING
            """, (disposition_id, encode(evidence)))
            saved, = self.db.execute("SELECT evidence FROM payout_replacement_fence WHERE disposition_id=?",
                                     (disposition_id,)).fetchone()
            saved = json.loads(saved)
            if saved != evidence:
                raise ValueError("original payout recovery evidence changed")
            return saved

    def payout_replacement_fence(self, disposition_id):
        row = self.db.execute("SELECT evidence FROM payout_replacement_fence WHERE disposition_id=?",
                              (disposition_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def payout_funding_disposition(self, disposition_id):
        """Resolve a replacement to its original, still-reserved custody."""
        row = self.db.execute("SELECT original_id FROM payout_replacement WHERE replacement_id=?",
                              (disposition_id,)).fetchone()
        return row[0] if row else disposition_id

    def payout_replacement_inputs(self, original_id, fence_sha256):
        original_id = str(UUID(original_id))
        fence = self.payout_replacement_fence(original_id)
        if (fence is None or hashlib.sha256(encode(fence).encode()).hexdigest() != fence_sha256
                or self.payout_funding_disposition(original_id) != original_id):
            raise ValueError("replacement requires the exact original payout fence")
        terms, proofs, split_fees = self.unquoted_payout_inputs(
            original_id, fence["payment_hash"], fence["invoice_digest"]
        )
        if (hashlib.sha256(encode(proofs).encode()).hexdigest() != fence["inputs_sha256"]
                or split_fees != fence["split_fee_sat"]):
            raise ValueError("replacement inputs differ from the original payout fence")
        return fence, terms, proofs, split_fees

    def current_replacement_quote(self, original_id, invoice_digest, now):
        return self.db.execute("""
            SELECT quote_id,fee_reserve,expires_at FROM payout_replacement_quote
            WHERE original_id=? AND invoice_digest=? AND expires_at>?
            ORDER BY expires_at DESC,quote_id LIMIT 1
        """, (original_id, invoice_digest, now)).fetchone()

    def record_replacement_quote(self, original_id, invoice_digest, quote_id, fee_reserve, expiry):
        values = (original_id, invoice_digest, fee_reserve, expiry)
        with self.write():
            self.db.execute("""
                INSERT INTO payout_replacement_quote VALUES (?,?,?,?,?) ON CONFLICT(quote_id) DO NOTHING
            """, (quote_id, *values))
            if self.db.execute("""
                SELECT original_id,invoice_digest,fee_reserve,expires_at
                FROM payout_replacement_quote WHERE quote_id=?
            """, (quote_id,)).fetchone() != values:
                raise ValueError("mint changed a retained payout replacement quote")

    def bind_payout_replacement(self, original_id, replacement_id, fence_sha256, payment_hash,
                                invoice_digest, invoice_expiry, amount, fee_limit):
        """Bind one new invoice without changing the original proof and claim allocations."""
        original_id = str(UUID(original_id))
        replacement_id = str(UUID(replacement_id))
        if (original_id == replacement_id or UUID(replacement_id).int == 0
                or type(amount) is not int or amount <= 0
                or type(fee_limit) is not int or fee_limit < 0):
            raise ValueError("invalid payout replacement terms")
        for digest in (fence_sha256, payment_hash, invoice_digest):
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)):
                raise ValueError("invalid payout replacement digest")
        with self.write():
            fence, terms, _, split_fees = self.payout_replacement_inputs(original_id, fence_sha256)
            if (amount + fee_limit != fence["reserved_sat"] + split_fees
                    or fee_limit < split_fees
                    or payment_hash == fence["payment_hash"] or invoice_digest == fence["invoice_digest"]):
                raise ValueError("replacement differs from the retained payout allocation or fee budget")
            if self.db.execute("""
                SELECT 1 FROM payout_replacement_retirement WHERE replacement_id=? OR payment_hash=?
            """, (replacement_id, payment_hash)).fetchone():
                raise ValueError("payout replacement retired before submission")
            binding = encode({**terms, "invoice_hash": payment_hash, "invoice_digest": invoice_digest,
                              "amount_sat": amount, "maximum_fee_sat": fee_limit})
            previous = self.db.execute("""
                SELECT r.replacement_id,d.binding FROM payout_replacement r
                JOIN proof_disposition d ON d.id=r.replacement_id
                LEFT JOIN payout_replacement_retirement t USING(replacement_id)
                WHERE r.original_id=? AND t.replacement_id IS NULL
            """, (original_id,)).fetchone()
            if previous:
                if previous != (replacement_id, binding):
                    raise ValueError("original payout already has a different replacement")
            else:
                if invoice_expiry <= time.time():
                    raise ValueError("expired replacement payout invoice")
                self.db.execute("INSERT INTO proof_disposition VALUES (?,'cyberherd_payout',?)",
                                (replacement_id, binding))
                self.db.execute("INSERT INTO payout_invoice VALUES (?,?)", (payment_hash, replacement_id))
                self.db.execute("INSERT INTO payout_replacement VALUES (?,?)", (original_id, replacement_id))
            return {"original_id": original_id, "replacement_id": replacement_id, "payment_hash": payment_hash}

    def retire_payout_replacement(self, original_id, replacement_id, payment_hash, invoice_digest, expiry):
        """Serialize retirement with the durable submission marker, even if binding never reached custody."""
        original_id = str(UUID(original_id))
        replacement_id = str(UUID(replacement_id))
        with self.write():
            fence = self.payout_replacement_fence(original_id)
            if (fence is None or expiry > time.time() or original_id == replacement_id
                    or payment_hash == fence["payment_hash"] or invoice_digest == fence["invoice_digest"]):
                raise ValueError("retirement requires the exact expired payout replacement")
            bound = self.db.execute("""
                SELECT r.original_id,p.payment_hash,json_extract(d.binding,'$.invoice_digest')
                FROM proof_disposition d LEFT JOIN payout_replacement r ON r.replacement_id=d.id
                LEFT JOIN payout_invoice p ON p.disposition_id=d.id WHERE d.id=?
            """, (replacement_id,)).fetchone()
            terms = (original_id, payment_hash, invoice_digest)
            if bound is not None and bound != terms:
                raise ValueError("replacement retirement differs from retained terms")
            submitted = self.db.execute("SELECT 1 FROM payout_melt_submission WHERE disposition_id=?",
                                        (replacement_id,)).fetchone()
            if submitted is not None:
                return False
            self.db.execute("""
                INSERT INTO payout_replacement_retirement VALUES (?,?,?,?)
                ON CONFLICT(replacement_id) DO NOTHING
            """, (replacement_id, *terms))
            saved = self.db.execute("""
                SELECT original_id,payment_hash,invoice_digest FROM payout_replacement_retirement
                WHERE replacement_id=?
            """, (replacement_id,)).fetchone()
            if saved != terms:
                raise ValueError("replacement retirement identity changed")
            return True

    def begin_melt_submission(self, disposition_id, quote_id):
        """Only the first caller may submit. Others must reconcile the saved quote."""
        with self.write():
            bound = self.db.execute("SELECT quote_id FROM payout_melt WHERE disposition_id=?",
                                    (disposition_id,)).fetchone()
            if bound != (quote_id,):
                raise ValueError("unknown payout melt quote")
            return self.db.execute("""
                INSERT INTO payout_melt_submission(disposition_id) VALUES (?)
                ON CONFLICT(disposition_id) DO NOTHING
            """, (disposition_id,)).rowcount == 1

    def record_melt_result(self, disposition_id, fee, preimage, proofs):
        values = (fee, preimage, encode(proofs))
        with self.write():
            self.db.execute("""
                INSERT INTO payout_melt_result VALUES (?,?,?,?)
                ON CONFLICT(disposition_id) DO NOTHING
            """, (disposition_id, *values))
            saved = self.db.execute("""
                SELECT fee_sat,preimage,change_proofs FROM payout_melt_result WHERE disposition_id=?
            """, (disposition_id,)).fetchone()
            if saved != values:
                raise ValueError("settled payout result changed")
            funding_id = self.payout_funding_disposition(disposition_id)
            sources = dict(self.db.execute("""
                SELECT claim_id,reserved_sat FROM payout_claim_allocation WHERE disposition_id=?
            """, (funding_id,)))
            if not proofs:
                return
            if sum(p["amount"] for p in proofs) >= sum(sources.values()):
                raise ValueError("payout change exceeds available allocation")
            refunds = {}
            for proof in sorted(proofs, key=lambda p: (-p["amount"], p["secret"])):
                amount = proof["amount"]
                eligible = [(room, claim) for claim, room in sources.items() if room >= amount]
                if not eligible:
                    # This denomination spans claims. Preserve all proofs in the result
                    # until a swap can divide it without moving value between claims.
                    return
                _, claim = min(eligible)
                sources[claim] -= amount
                refunds.setdefault(claim, []).append(proof)
            for claim, outputs in refunds.items():
                self._index_outputs(claim, outputs)
                self.db.execute("""
                    INSERT INTO payout_claim_refund VALUES (?,?,?)
                    ON CONFLICT(disposition_id,claim_id) DO NOTHING
                """, (funding_id, claim, sum(p["amount"] for p in outputs)))

    def reserve_poll(self, now, lease_seconds):
        rows = self.reserve_polls(now, lease_seconds, 1)
        return rows[0][0] if rows else None

    def reserve_polls(self, now, lease_seconds, limit):
        """Lease due quotes and their journal bindings in one writer transaction."""
        if not 1 <= limit <= 32:
            raise ValueError("invalid claim poll limit")
        if now < 0 or lease_seconds <= 0:
            raise ValueError("invalid claim poll lease")
        with self.write():
            rows = self.db.execute("""
                SELECT c.id,c.invoice,json_extract(c.terms,'$.amount') FROM project_claim c LEFT JOIN project_claim_poll p ON p.id=c.id
                WHERE (c.invoice IS NOT NULL OR
                       (json_type(c.terms,'$.description_hash')='text' AND json_type(c.material,'$.owner')='text'))
                  AND c.proofs IS NULL
                  AND COALESCE(p.next_attempt,0)<=?
                ORDER BY COALESCE(p.next_attempt,0), c.rowid LIMIT ?
            """, (now, limit)).fetchall()
            self.db.executemany("""
                INSERT INTO project_claim_poll(id,next_attempt) VALUES (?,?)
                ON CONFLICT(id) DO UPDATE SET next_attempt=excluded.next_attempt
            """, [(row[0], now + (lease_seconds if row[1] else 300)) for row in rows])
            return rows

    def schedule_unpaid(self, request_id, now, expiry):
        """Keep checking expired invoices for a late authoritative settlement."""
        if now < expiry:
            return
        interval = 300 if now - expiry < 86400 else 3600
        self.db.execute("""
            INSERT INTO project_claim_poll(id,next_attempt) VALUES (?,?)
            ON CONFLICT(id) DO UPDATE SET next_attempt=MAX(next_attempt,excluded.next_attempt)
        """, (request_id, now + interval))

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def prepare(self, request_id, terms, generate_material):
        """Freeze ownership key, secrets and blinds before the first HTTPS request."""
        request_id = str(UUID(request_id))
        if not UUID(request_id).int:
            raise ValueError("nil request identity")
        binding = encode(terms)
        with self.write():
            row = self.db.execute(
                "SELECT terms, material FROM project_claim WHERE id=?", (request_id,)
            ).fetchone()
            if row:
                if row[0] != binding:
                    raise ValueError("project invoice intent changed")
                return json.loads(row[1])
            material = generate_material()
            self.db.execute(
                "INSERT INTO project_claim(id,terms,material) VALUES (?,?,?)",
                (request_id, binding, encode(material)),
            )
            return material

    def record_invoice(self, request_id, invoice, payment_hash):
        """Record a caller-verified BOLT11 before exposing it to the payer."""
        with self.write():
            changed = self.db.execute("""
                UPDATE project_claim SET invoice=?,payment_hash=? WHERE id=?
                AND (invoice IS NULL OR (invoice=? AND payment_hash=?))
            """, (invoice, payment_hash, request_id, invoice, payment_hash)).rowcount
            if changed != 1:
                raise ValueError("unknown or conflicting project invoice")

    def record_proofs(self, request_id, payment_hash, proofs):
        """Persist caller-verified, unblinded outputs before delivery to accounting."""
        if not proofs:
            raise ValueError("empty project claim")
        payload = encode(proofs)
        with self.write():
            changed = self.db.execute("""
                UPDATE project_claim SET proofs=? WHERE id=? AND payment_hash=?
                AND (proofs IS NULL OR proofs=?)
            """, (payload, request_id, payment_hash, payload)).rowcount
            if changed != 1:
                raise ValueError("unknown or conflicting project claim")
            self._index_outputs(request_id, proofs)
