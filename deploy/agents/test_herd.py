import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path

import herd as h


class Tests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        h.STORE = Path(folder.name) / "test.json"
        h.history = []
        self.cycle = dict(
            id=str(uuid.uuid4()),
            target_sats=1500,
            credited_sats=600,
            remaining_sats=900,
        )
        self.goal = dict(funded_count=0, queued_count=0, cycle=self.cycle)
        self.raw = dict(
            feed_goal=self.goal,
            mode="active",
            gateway_reachable=True,
            feeder_override_active=False,
            remote_feeding_enabled=True,
            unresolved_feed_attempt=None,
            private="never copy",
        )
        self.refresh()

    def refresh(self):
        h.status = time.monotonic(), h.project(self.raw)

    def test_open(self):
        self.assertEqual(h.handoff(80)["suggested_sats"], 80)
        self.assertEqual(h.handoff(1200)["suggested_sats"], 900)
        self.assertNotIn("never copy", json.dumps(h.snapshot()))
        self.assertNotIn(self.cycle["id"], json.dumps(h.snapshot()))

    def test_safety(self):
        for key, val in dict(
            gateway_reachable=False,
            mode="shadow",
            remote_feeding_enabled=None,
            unresolved_feed_attempt="pending",
            feeder_override_active=True,
        ).items():
            before = self.raw[key]
            self.raw[key] = val
            self.refresh()
            self.assertIsNone(h.handoff(20)["review_url"])
            self.raw[key] = before
        self.goal.update(funded_count=1, queued_count=1)
        self.refresh()
        self.assertEqual(h.handoff(20)["state"], "funded")
        self.goal.update(funded_count=0, queued_count=0, cycle=None)
        self.refresh()
        self.assertEqual(h.handoff(20)["state"], "waiting_for_price")

    def test_stale(self):
        h.status = time.monotonic() - 40, h.status[1]
        self.assertIsNone(h.handoff(1)["review_url"])
        self.cycle["remaining_sats"] = True
        with self.assertRaises(ValueError):
            self.refresh()

    def test_confirmation(self):
        key = h.handoff(80)["goal_id"]
        event = dict(feed_cycle_id=self.cycle["id"], message="never copy")
        for source in [
            "payment_received",
            "feeder_pulse_started",
            "processing_error",
            "feed_reconciled_not_fed",
        ]:
            h.record(dict(event, source_type=source))
            self.assertEqual(h.confirm(key)["result"], "unknown")
        for _ in range(2):
            h.record(dict(event, source_type="feeder_confirmed"))
        self.assertEqual(h.confirm(key)["result"], "confirmed")
        self.assertEqual(len(h.history), 1)
        self.assertNotIn("never copy", h.STORE.read_text())
        self.assertNotIn(self.cycle["id"], h.STORE.read_text())
        for _ in range(25):
            h.record(
                dict(feed_cycle_id=str(uuid.uuid4()), source_type="feeder_confirmed")
            )
        self.assertEqual(len(h.history), 20)
        self.assertEqual(h.confirm(key)["result"], "unknown")

    def test_tools(self):
        for args in [
            dict(max_sats=True),
            dict(max_sats=-1),
            dict(max_sats=1000001),
            dict(max_sats=5, url="x"),
            {},
        ]:
            req = dict(
                jsonrpc="2.0",
                id=1,
                method="tools/call",
                params=dict(name="prepare_feeding", arguments=args),
            )
            self.assertIn("error", h.rpc(req)[1])
        self.assertTrue(all(x["annotations"]["readOnlyHint"] for x in h.catalog()))

    def test_http(self):
        env = dict(PATH_INFO="/mcp", REQUEST_METHOD="GET", HTTP_HOST=h.HOST)
        self.assertEqual(h.dispatch(env)[0], 405)
        env.update(
            REQUEST_METHOD="POST",
            CONTENT_TYPE="application/json",
            CONTENT_LENGTH="99999",
        )
        self.assertEqual(h.dispatch(env)[0], 400)
        env.update(HTTP_ORIGIN="https://invalid.example")
        self.assertEqual(h.dispatch(env)[0], 403)
        self.assertEqual(
            h.dispatch(
                dict(
                    PATH_INFO="/api/v1/feeding/checkout",
                    REQUEST_METHOD="POST",
                    HTTP_HOST=h.HOST,
                )
            )[0],
            405,
        )
