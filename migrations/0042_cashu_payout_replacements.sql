CREATE TABLE cashu_payout_replacements (
    reservation_id TEXT NOT NULL,
    member TEXT NOT NULL,
    disposition_id TEXT PRIMARY KEY NOT NULL,
    invoice_hash TEXT NOT NULL UNIQUE CHECK(length(invoice_hash)=64),
    document_json TEXT NOT NULL,
    fence_sha256 TEXT NOT NULL CHECK(length(fence_sha256)=64),
    created_at INTEGER NOT NULL CHECK(created_at>=0),
    FOREIGN KEY(reservation_id,member) REFERENCES cashu_payout_execution_claims(reservation_id,member)
) STRICT;

CREATE TABLE cashu_replacement_retirements (
    disposition_id TEXT PRIMARY KEY NOT NULL,
    invoice_hash TEXT NOT NULL UNIQUE CHECK(length(invoice_hash)=64),
    reservation_id TEXT NOT NULL,
    member TEXT NOT NULL,
    retired_at INTEGER NOT NULL CHECK(retired_at>=0),
    collector_fenced INTEGER NOT NULL CHECK(collector_fenced IN (0,1)),
    FOREIGN KEY(reservation_id,member) REFERENCES cashu_payout_execution_claims(reservation_id,member)
) STRICT;
CREATE INDEX cashu_replacement_member ON cashu_payout_replacements(reservation_id,member);
CREATE TRIGGER immutable_cashu_replacement_retirement BEFORE UPDATE ON cashu_replacement_retirements
BEGIN SELECT RAISE(ABORT,'replacement retirement is immutable'); END;
CREATE TRIGGER retain_cashu_replacement_retirement BEFORE DELETE ON cashu_replacement_retirements
BEGIN SELECT RAISE(ABORT,'replacement retirement is retained'); END;
CREATE TRIGGER cashu_retirement_matches_replacement_claim BEFORE INSERT ON cashu_replacement_retirements
WHEN NEW.collector_fenced != EXISTS(SELECT 1 FROM cashu_payout_replacements
 WHERE disposition_id=NEW.disposition_id AND invoice_hash=NEW.invoice_hash
 AND reservation_id=NEW.reservation_id AND member=NEW.member)
 OR EXISTS(SELECT 1 FROM cashu_payout_replacements c
 WHERE c.reservation_id=NEW.reservation_id AND c.member=NEW.member
 AND c.disposition_id<>NEW.disposition_id
 AND NOT EXISTS(SELECT 1 FROM cashu_replacement_retirements r WHERE r.disposition_id=c.disposition_id))
BEGIN SELECT RAISE(ABORT,'retirement differs from the active replacement claim'); END;
CREATE TRIGGER cashu_replacement_excludes_retired BEFORE INSERT ON cashu_payout_replacements
WHEN EXISTS(SELECT 1 FROM cashu_replacement_retirements
 WHERE disposition_id=NEW.disposition_id OR invoice_hash=NEW.invoice_hash)
BEGIN SELECT RAISE(ABORT,'replacement was retired before submission'); END;
CREATE TRIGGER cashu_one_active_replacement BEFORE INSERT ON cashu_payout_replacements
WHEN EXISTS(SELECT 1 FROM cashu_payout_replacements c
 WHERE c.reservation_id=NEW.reservation_id AND c.member=NEW.member
 AND NOT EXISTS(SELECT 1 FROM cashu_replacement_retirements r WHERE r.disposition_id=c.disposition_id))
BEGIN SELECT RAISE(ABORT,'a different Cashu replacement remains active'); END;

CREATE TRIGGER immutable_cashu_payout_replacement BEFORE UPDATE ON cashu_payout_replacements
BEGIN SELECT RAISE(ABORT,'Cashu payout replacement is immutable'); END;
CREATE TRIGGER retain_cashu_payout_replacement BEFORE DELETE ON cashu_payout_replacements
BEGIN SELECT RAISE(ABORT,'Cashu payout replacement is retained'); END;

CREATE TRIGGER cashu_replacement_identity_conflict BEFORE INSERT ON cashu_payout_replacements
WHEN EXISTS(SELECT 1 FROM cashu_payout_execution_claims WHERE disposition_id=NEW.disposition_id OR invoice_hash=NEW.invoice_hash)
 OR EXISTS(SELECT 1 FROM payout_execution_claims WHERE invoice_id=NEW.disposition_id OR invoice_hash=NEW.invoice_hash)
 OR EXISTS(SELECT 1 FROM operator_cashu_execution_claims WHERE request_id=NEW.disposition_id OR invoice_hash=NEW.invoice_hash)
 OR EXISTS(SELECT 1 FROM operator_p2pk_claims WHERE request_id=NEW.disposition_id)
BEGIN SELECT RAISE(ABORT,'Cashu replacement identity already used'); END;

CREATE TRIGGER cashu_claim_replacement_conflict BEFORE INSERT ON cashu_payout_execution_claims
WHEN EXISTS(SELECT 1 FROM cashu_payout_replacements WHERE disposition_id=NEW.disposition_id OR invoice_hash=NEW.invoice_hash)
BEGIN SELECT RAISE(ABORT,'identity already bound to Cashu replacement'); END;
CREATE TRIGGER strike_claim_replacement_conflict BEFORE INSERT ON payout_execution_claims
WHEN EXISTS(SELECT 1 FROM cashu_payout_replacements WHERE disposition_id=NEW.invoice_id OR invoice_hash=NEW.invoice_hash)
BEGIN SELECT RAISE(ABORT,'identity already bound to Cashu replacement'); END;
CREATE TRIGGER operator_invoice_replacement_conflict BEFORE INSERT ON operator_cashu_execution_claims
WHEN EXISTS(SELECT 1 FROM cashu_payout_replacements WHERE disposition_id=NEW.request_id OR invoice_hash=NEW.invoice_hash)
BEGIN SELECT RAISE(ABORT,'identity already bound to Cashu replacement'); END;
CREATE TRIGGER operator_p2pk_replacement_conflict BEFORE INSERT ON operator_p2pk_claims
WHEN EXISTS(SELECT 1 FROM cashu_payout_replacements WHERE disposition_id=NEW.request_id)
BEGIN SELECT RAISE(ABORT,'identity already bound to Cashu replacement'); END;
