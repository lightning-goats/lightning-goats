import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import export


class Scores(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "ledger.db"
        self.output = self.db.with_name("totals.json")
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("""CREATE TABLE ledger_entries(
            source_key TEXT UNIQUE, entry_type TEXT, credit_pool TEXT, address_user TEXT,
            delta_sats INTEGER, payment_hash TEXT DEFAULT 'private')""")

    def credit(self, key, goat, amount, kind="HERD_RECEIPT", pool="herd"):
        self.conn.execute(
            "INSERT OR IGNORE INTO ledger_entries VALUES(?,?,?,?,?, 'private')",
            (key, kind, pool, goat, amount),
        )

    def test_five_totals_are_idempotent_and_include_small_settlements(self):
        for i, name in enumerate(export.GOATS, 1):
            self.credit(name, name, i)
            self.credit(name, name, i)
        self.credit("cash", "dexter", 7, "CASHU_RECEIPT")
        self.credit("feed", "newton", -30, "FEED_DEBIT")
        self.credit("manual", "rowan", 999, "OPERATOR_CREDIT")
        self.credit("other", "cosmo", 100, pool="other")
        self.credit("collective", "herd", 500)
        self.credit("fee", "contact", 900)
        self.conn.commit()
        before = self.db.read_bytes()
        for _ in range(2):
            export.publish(self.db, self.output)
            self.assertEqual(
                json.loads(self.output.read_text()),
                dict(cosmo=1, dexter=9, newton=3, nova=4, rowan=5),
            )
        self.assertEqual(self.db.read_bytes(), before)
        self.credit("new", "nova", 18)
        self.assertEqual(export.totals(self.db)["nova"], 4)
        self.conn.commit()
        self.assertEqual(export.totals(self.db)["nova"], 22)

    def test_failure_preserves_last_snapshot_and_never_creates_db(self):
        self.credit("a", "cosmo", 21)
        self.conn.commit()
        export.publish(self.db, self.output)
        absent = self.db.with_name("missing.db")
        with self.assertRaises(sqlite3.OperationalError):
            export.publish(absent, self.output)
        self.assertFalse(absent.exists())
        with patch("os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                export.publish(self.db, self.output)
        self.assertEqual(json.loads(self.output.read_text())["cosmo"], 21)
