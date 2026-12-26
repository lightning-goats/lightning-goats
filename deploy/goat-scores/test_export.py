import asyncio
from email.utils import formatdate
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import export
import scores


def reply(data, start=0, stamp=None):
    end = min(start + scores.LIMIT, len(data))
    return (f"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes {start}-{end-1}/{len(data)}\r\n"
            f"Last-Modified: {formatdate(stamp, usegmt=True)}\r\n\r\n").encode() + data[start:end]


class Scores(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.db"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE ledger_entries(
            id INTEGER PRIMARY KEY, entry_type TEXT, credit_pool TEXT, address_user TEXT,
            delta_sats INTEGER, payment_hash TEXT DEFAULT 'private')""")
        self.source = export.reader(self.path)
        self.addCleanup(self.source.close)
        self.edge = scores.ledger(self.path.with_name("scores.db"))
        self.addCleanup(self.edge.close)
        self.board = scores.Board(self.edge)

    def credit(self, goat, sats, kind="HERD_RECEIPT", pool="herd"):
        self.db.execute("INSERT INTO ledger_entries VALUES(NULL,?,?,?,?, 'private')",
                        (kind, pool, goat, sats))

    def test_all_amounts_and_only_settled_receipts(self):
        self.board.refresh(reply(export.snapshot(self.source)))
        self.db.execute("BEGIN")
        for i, name in enumerate(export.GOATS, 1):
            self.credit(name, i)
            self.credit(name, i)
        self.credit("dexter", 7, "CASHU_RECEIPT")
        self.credit("rowan", 999, "OPERATOR_CREDIT")
        self.credit("cosmo", 100, pool="other")
        self.credit("herd", 500)
        self.credit("nova", -50, "FEED_DEBIT")
        self.assertEqual(len(export.snapshot(self.source)), scores.WIDTH)
        self.db.commit()
        data = export.snapshot(self.source)
        self.assertNotIn(b"private", data)
        self.board.refresh(reply(data))
        self.board.refresh(reply(data, 11*scores.WIDTH))
        self.assertEqual(self.board.scores, dict(cosmo=2, dexter=11, newton=6, nova=8, rowan=10))
        self.assertEqual(self.edge.execute("SELECT count(*) FROM receipts").fetchone()[0], 11)
        with self.assertRaises(sqlite3.OperationalError):
            self.source.execute("DELETE FROM ledger_entries")

    def test_conflicting_or_truncated_feed_preserves_totals(self):
        self.credit("dexter", 21)
        self.board.refresh(reply(export.snapshot(self.source)))
        self.credit("nova", 1)
        self.credit("cosmo", 2)
        data = export.snapshot(self.source)
        for bad in (data[:-1], data.replace(b"dexter", b"newton"), data.replace(b"cosmo", b"other")):
            with self.assertRaises(ValueError):
                self.board.refresh(reply(bad, scores.WIDTH))
            self.assertEqual(sum(scores.totals(self.edge).values()), 21)
        self.board.refresh(reply(data, scores.WIDTH))
        self.assertEqual(sum(self.board.scores.values()), 24)

    def test_catch_up_across_restart(self):
        for _ in range(1050):
            self.credit("nova", 1)
        data = export.snapshot(self.source)
        self.assertFalse(self.board.refresh(reply(data)))
        board = scores.Board(self.edge)
        self.assertTrue(board.refresh(reply(data, 1024*scores.WIDTH)))
        self.assertEqual(board.scores["nova"], 1050)

    def test_push_on_settlement(self):
        async def run():
            self.board.refresh(reply(export.snapshot(self.source)))
            async with await asyncio.start_server(self.board.serve, "127.0.0.1", 0) as server:
                reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
                writer.write(b"GET /goat-scores.events HTTP/1.1\r\n\r\n")
                await reader.readuntil(b"\r\n\r\n")
                await reader.readuntil(b"\n\n")
                self.credit("cosmo", 1)
                self.board.refresh(reply(export.snapshot(self.source)))
                event = await asyncio.wait_for(reader.readuntil(b"\n\n"), 1)
                self.assertEqual(json.loads(event.split(b"data: ")[1])["totals"]["cosmo"], 1)
                writer.close()
                await writer.wait_closed()
        asyncio.run(run())
