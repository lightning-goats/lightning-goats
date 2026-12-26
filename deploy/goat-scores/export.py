"""HOME: publish an ordered projection of settled goat receipts only."""
import os
from pathlib import Path
import sqlite3
import tempfile
import time

GOATS = ("cosmo", "dexter", "newton", "nova", "rowan")
LEDGER = Path("/var/lib/lightning-goats/lightning-goats.db")
OUTPUT = Path("/var/cache/lightning-goats-receipts/receipts.txt")
QUERY = """
SELECT address_user, delta_sats
FROM ledger_entries
WHERE credit_pool = 'herd'
  AND entry_type IN ('HERD_RECEIPT', 'CASHU_RECEIPT')
  AND address_user IN (?, ?, ?, ?, ?)
  AND delta_sats > 0
ORDER BY id
"""


def snapshot(db):
    # Fixed widths let LG1 request just the tail, including one overlap
    # record. A header at offset zero also represents an empty ledger.
    rows = [b"0".ljust(40) + b"\n"]
    for seq, (goat, sats) in enumerate(db.execute(QUERY, GOATS), 1):
        if goat not in GOATS or type(sats) is not int or not 0 < sats < 2**53:
            raise ValueError("Invalid receipt")
        rows.append(f"{seq:016d} {goat:6s} {sats:016d}\n".encode("ascii"))
    return b"".join(rows)


def publish(data, output):
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as tmp:
        path = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o644)
            os.replace(path, output)
        finally:
            path.unlink(missing_ok=True)


def reader(ledger):
    db = sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=0.25,
                         isolation_level=None)
    db.execute("PRAGMA query_only = ON")
    db.execute("PRAGMA trusted_schema = OFF")
    db.execute("PRAGMA temp_store = MEMORY")
    return db


def watch(ledger_file):
    db = reader(LEDGER)
    previous = None
    version = None
    heartbeat = 0
    while True:
        current = db.execute("PRAGMA data_version").fetchone()[0]
        now = time.monotonic()
        if version != current or now >= heartbeat:
            if not os.path.samefile(LEDGER, ledger_file):
                raise RuntimeError("Ledger replaced")
            data = snapshot(db)
            if data != previous:
                publish(data, OUTPUT)
                previous = data
                heartbeat = now + 5
            elif now >= heartbeat:
                os.utime(OUTPUT, follow_symlinks=False)
                heartbeat = now + 5
            version = current
        time.sleep(0.25)


if __name__ == "__main__":
    with LEDGER.open("rb") as ledger:
        watch(ledger.fileno())
