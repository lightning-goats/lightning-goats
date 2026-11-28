CREATE TABLE payout_replacement_intents (
    id TEXT PRIMARY KEY NOT NULL,
    original_id TEXT NOT NULL REFERENCES payout_invoices(intent_id),
    round INTEGER NOT NULL CHECK(round BETWEEN 0 AND 7),
    fence_sha256 TEXT NOT NULL CHECK(length(fence_sha256)=64),
    document_json TEXT NOT NULL,
    UNIQUE(original_id,round)
) STRICT;
CREATE TABLE payout_replacement_callbacks (
    intent_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_replacement_intents(id),
    protocol TEXT NOT NULL CHECK(protocol IN ('ordinary','nip57')),
    raw_zap TEXT,
    created_at INTEGER NOT NULL CHECK(created_at>=0),
    CHECK((protocol='nip57')=(raw_zap IS NOT NULL))
) STRICT;
CREATE TABLE payout_replacement_invoices (
    intent_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_replacement_callbacks(intent_id),
    payment_hash TEXT NOT NULL UNIQUE,
    encoded TEXT NOT NULL,
    document_json TEXT NOT NULL,
    validated_at INTEGER NOT NULL CHECK(validated_at>=0)
) STRICT;
CREATE TABLE payout_replacement_decisions (
    intent_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_replacement_invoices(intent_id),
    original_id TEXT NOT NULL REFERENCES payout_invoices(intent_id),
    state TEXT NOT NULL CHECK(state IN ('fits','reprice','expired')),
    fee_sat INTEGER CHECK(fee_sat>=0),
    observed_at INTEGER NOT NULL CHECK(observed_at>=0),
    CHECK((state='expired')=(fee_sat IS NULL))
) STRICT;
CREATE TABLE payout_replacement_retirements (
    intent_id TEXT PRIMARY KEY NOT NULL REFERENCES payout_replacement_decisions(intent_id),
    observed_at INTEGER NOT NULL CHECK(observed_at>=0)
) STRICT;
CREATE VIEW payout_selected_replacements AS
 SELECT d.intent_id,d.original_id FROM payout_replacement_decisions d
 LEFT JOIN payout_replacement_retirements r USING(intent_id)
 WHERE d.state='fits' AND r.intent_id IS NULL;
CREATE TRIGGER payout_replacement_requires_selection BEFORE INSERT ON payout_replacement_retirements
WHEN NOT EXISTS(SELECT 1 FROM payout_selected_replacements WHERE intent_id=NEW.intent_id)
BEGIN SELECT RAISE(ABORT,'retirement requires the selected replacement'); END;
CREATE TRIGGER immutable_payout_replacement_retirement BEFORE UPDATE ON payout_replacement_retirements
BEGIN SELECT RAISE(ABORT,'replacement retirement is immutable'); END;
CREATE TRIGGER retained_payout_replacement_retirement BEFORE DELETE ON payout_replacement_retirements
BEGIN SELECT RAISE(ABORT,'replacement retirement is retained'); END;

CREATE VIEW payout_all_invoice_intents AS
 SELECT id,grant_id,member,document_json FROM payout_invoice_intents
 UNION ALL
 SELECT r.id,o.grant_id,o.member,r.document_json FROM payout_replacement_intents r
 JOIN payout_invoice_intents o ON o.id=r.original_id;
CREATE VIEW payout_all_callback_requests AS
 SELECT intent_id,protocol,raw_zap,created_at FROM payout_callback_requests
 UNION ALL SELECT intent_id,protocol,raw_zap,created_at FROM payout_replacement_callbacks;
CREATE VIEW payout_all_invoices AS
 SELECT intent_id,payment_hash,encoded,document_json,validated_at FROM payout_invoices
 UNION ALL SELECT intent_id,payment_hash,encoded,document_json,validated_at FROM payout_replacement_invoices;

CREATE TRIGGER payout_replacement_requires_original BEFORE INSERT ON payout_replacement_intents
WHEN EXISTS(SELECT 1 FROM payout_invoice_intents WHERE id=NEW.id)
 OR EXISTS(SELECT 1 FROM payout_fee_probe_intents WHERE id=NEW.id)
 OR EXISTS(SELECT 1 FROM payout_selected_replacements WHERE original_id=NEW.original_id)
 OR (NEW.round>0 AND NOT EXISTS (
    SELECT 1 FROM payout_replacement_intents i JOIN payout_replacement_decisions d ON d.intent_id=i.id
    WHERE i.original_id=NEW.original_id AND i.round=NEW.round-1 AND i.fence_sha256=NEW.fence_sha256))
BEGIN SELECT RAISE(ABORT,'payout replacement requires a distinct sequential invoice'); END;
CREATE TRIGGER payout_intent_excludes_replacement BEFORE INSERT ON payout_invoice_intents
WHEN EXISTS(SELECT 1 FROM payout_replacement_intents WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT,'invoice identity already used by a payout replacement'); END;
CREATE TRIGGER payout_probe_excludes_replacement BEFORE INSERT ON payout_fee_probe_intents
WHEN EXISTS(SELECT 1 FROM payout_replacement_intents WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT,'probe identity already used by a payout replacement'); END;
CREATE TRIGGER payout_replacement_preserves_callback_protocol BEFORE INSERT ON payout_replacement_callbacks
WHEN NOT EXISTS (
 SELECT 1 FROM payout_replacement_intents i JOIN payout_callback_requests c ON c.intent_id=i.original_id
 WHERE i.id=NEW.intent_id AND c.protocol=NEW.protocol)
BEGIN SELECT RAISE(ABORT,'replacement callback must keep the original protocol'); END;
CREATE TRIGGER payout_replacement_hash_conflict BEFORE INSERT ON payout_replacement_invoices
WHEN EXISTS(SELECT 1 FROM payout_invoices WHERE payment_hash=NEW.payment_hash)
 OR EXISTS(SELECT 1 FROM payout_fee_probe_invoices WHERE payment_hash=NEW.payment_hash)
BEGIN SELECT RAISE(ABORT,'replacement payment hash already retained'); END;
CREATE TRIGGER payout_invoice_hash_excludes_replacement BEFORE INSERT ON payout_invoices
WHEN EXISTS(SELECT 1 FROM payout_replacement_invoices WHERE payment_hash=NEW.payment_hash)
BEGIN SELECT RAISE(ABORT,'original payment hash already used by a payout replacement'); END;
CREATE TRIGGER payout_probe_hash_excludes_replacement BEFORE INSERT ON payout_fee_probe_invoices
WHEN EXISTS(SELECT 1 FROM payout_replacement_invoices WHERE payment_hash=NEW.payment_hash)
BEGIN SELECT RAISE(ABORT,'probe payment hash already used by a payout replacement'); END;
CREATE TRIGGER payout_replacement_decision_identity BEFORE INSERT ON payout_replacement_decisions
WHEN NOT EXISTS(SELECT 1 FROM payout_replacement_intents WHERE id=NEW.intent_id AND original_id=NEW.original_id)
 OR (NEW.state='fits' AND EXISTS(SELECT 1 FROM payout_selected_replacements WHERE original_id=NEW.original_id))
BEGIN SELECT RAISE(ABORT,'replacement decision belongs to a different original invoice'); END;

CREATE TRIGGER immutable_payout_replacement_intent BEFORE UPDATE ON payout_replacement_intents
BEGIN SELECT RAISE(ABORT,'replacement intent is immutable'); END;
CREATE TRIGGER retained_payout_replacement_intent BEFORE DELETE ON payout_replacement_intents
BEGIN SELECT RAISE(ABORT,'replacement intent is retained'); END;
CREATE TRIGGER immutable_payout_replacement_callback BEFORE UPDATE ON payout_replacement_callbacks
BEGIN SELECT RAISE(ABORT,'replacement callback is immutable'); END;
CREATE TRIGGER retained_payout_replacement_callback BEFORE DELETE ON payout_replacement_callbacks
BEGIN SELECT RAISE(ABORT,'replacement callback is retained'); END;
CREATE TRIGGER immutable_payout_replacement_invoice BEFORE UPDATE ON payout_replacement_invoices
BEGIN SELECT RAISE(ABORT,'replacement invoice is immutable'); END;
CREATE TRIGGER retained_payout_replacement_invoice BEFORE DELETE ON payout_replacement_invoices
BEGIN SELECT RAISE(ABORT,'replacement invoice is retained'); END;
CREATE TRIGGER immutable_payout_replacement_decision BEFORE UPDATE ON payout_replacement_decisions
BEGIN SELECT RAISE(ABORT,'replacement fee decision is immutable'); END;
CREATE TRIGGER retained_payout_replacement_decision BEFORE DELETE ON payout_replacement_decisions
BEGIN SELECT RAISE(ABORT,'replacement fee decision is retained'); END;
