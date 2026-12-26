"""Publish only the five cumulative scores from the shared ledger."""

import json
import os
from pathlib import Path
import sqlite3
import tempfile

GOATS = ("cosmo", "dexter", "newton", "nova", "rowan")
LEDGER = Path("/var/lib/lightning-goats/lightning-goats.db")
OUTPUT = Path("/var/cache/lightning-goats-scores/scores.json")

# Every accepted payment already has a single durable positive receipt.
# Never join deliveries, cap adjustments, operator entries or feeding debits.
QUERY = """
SELECT address_user, SUM(delta_sats)
FROM ledger_entries
WHERE credit_pool = 'herd'
  AND entry_type IN ('HERD_RECEIPT', 'CASHU_RECEIPT')
  AND address_user IN (?, ?, ?, ?, ?)
  AND delta_sats > 0
GROUP BY address_user
"""


def totals(ledger):
    db = sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=0.25)
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("PRAGMA temp_store = MEMORY")
        scores = dict.fromkeys(GOATS, 0)
        for goat, amount in db.execute(QUERY, GOATS):
            if goat not in scores or type(amount) is not int or not 0 < amount < 2**53:
                raise ValueError("Invalid score")
            scores[goat] = amount
        return scores
    finally:
        db.close()


def publish(ledger, output):
    scores = totals(ledger)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False, mode="w") as tmp:
        path = Path(tmp.name)
        try:
            json.dump(scores, tmp, separators=(",", ":"))
            tmp.write("\n")
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o644)
            os.replace(path, output)
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    publish(LEDGER, OUTPUT)
