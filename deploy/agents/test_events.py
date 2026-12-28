import asyncio
import json
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch
import uuid

import herd
import project_events as p
import serve_events as s
from event_contract import TYPES
import schema
import jsonschema

A, B = "a" * 64, "b" * 64
REQ = str(uuid.uuid4())


class Project(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE owners(owner, revision);
        CREATE TABLE domain_events(seq INTEGER PRIMARY KEY,owner,cycle,event_type,snapshot_json);
        CREATE TABLE interactions(owner,status,source_id,occurred_at,input_json,result_json);
        CREATE TABLE reward_plans(owner,state,request_id,plan_json);
        CREATE TABLE feed_cycles(seq,id,opened_at,target_sats,credited_sats,funded_at,confirmed_attempt);
        CREATE TABLE feed_attempts(id,status,resolved_at);
        CREATE TABLE feed_cycle_attempts(attempt_id,cycle_id);
        """)
        self.db.execute("INSERT INTO owners VALUES(?,1)", (p.OWNER,))
        self.j = p.Journal(":memory:")
        self.addCleanup(self.j.db.close)
        self.view = dict(
            roster=dict(
                cycle=1,
                revision=1,
                total_members=1,
                capacity=2,
                members=[dict(pubkey=A)],
                next_offset=None,
            ),
            targets=[],
        )
        self.sync()

    def sync(self):
        with self.j.db:
            self.j.project(self.db, p.export(self.db), self.view, 100)
        batch = self.j.batch()
        jsonschema.Draft202012Validator(schema.page).validate(
            s.replay(batch, 100, dict(limit=100))[1]
        )
        validator = jsonschema.Draft202012Validator(schema.event)
        for event in batch["events"]:
            validator.validate(event)
        return batch

    def add(self, kind, **payload):
        self.db.execute(
            "INSERT INTO domain_events VALUES(NULL,?,?,?,?)",
            (p.OWNER, self.view["roster"]["cycle"], kind, json.dumps(payload)),
        )

    def test_delayed_repost_reconnect(self):
        import evidence

        reaction = "c" * 64
        self.view["roster"].update(cycle=49, total_members=0, members=[])
        self.add("cycle_reset", cycle_start=1)
        cursor = s.replay(self.sync(), 100, dict(limit=50))[1]["cursor"]
        args = dict(after=cursor, limit=50)
        with patch.dict(evidence.observed, clear=True), patch.dict(
            evidence.notices, clear=True
        ):
            self.assertEqual(evidence.interaction(reaction)["state"], "unknown")
            self.assertEqual(s.replay(self.sync(), 100, args)[1]["events"], [])
            self.view["roster"].update(total_members=1, members=[dict(pubkey=A)])
            self.add(
                "interaction",
                interaction=dict(pubkey=A, occurred_at=2, source_id="nostr:" + reaction),
                transition=dict(decision="Joined", spots_remaining=1),
                snapshot=dict(settings=dict(max_members=2)),
            )
            batch = self.sync()
            page = s.replay(batch, 100, args)[1]
            reconnect = s.replay(batch, 100, args)[1]
            credits = {
                row["id"]
                for row in page["events"] + reconnect["events"]
                if row["type"] == "cyberherd.interaction_credited"
                and row["nostr_event_id"] == reaction
                and row["cycle_id"] == 49
                and row["pubkey"] == A
            }
            self.assertEqual(len(credits), 1)
            self.assertEqual(evidence.interaction(reaction)["state"], "unknown")
            args["after"] = page["cursor"]
            self.assertEqual(s.replay(batch, 100, args)[1]["events"], [])

    def test_membership(self):
        self.view["roster"].update(cycle=2, total_members=0, members=[])
        self.add("cycle_reset", cycle_start=10)
        self.view["targets"] = [dict(kind=1, event_id=A)]
        self.sync()
        self.view["targets"][0]["event_id"] = B
        for decision in ["Joined", {"Displaced": {"victim": B}}, "AlreadyAwarded"]:
            self.add(
                "interaction",
                interaction=dict(
                    pubkey=A, occurred_at=11, source_id="nostr:" + A, profile="SECRET"
                ),
                transition=dict(decision=decision, spots_remaining=1),
                snapshot=dict(settings=dict(max_members=2)),
            )
        batch = self.sync()
        self.assertEqual(batch, self.sync())
        self.assertEqual(
            [x["type"].split(".")[1] for x in batch["events"]],
            [
                "cycle_started",
                "seat_opened",
                "target_available",
                "member_joined",
                "interaction_credited",
                "member_displaced",
                "member_joined",
                "interaction_credited",
                "interaction_rejected",
                "target_changed",
            ],
        )
        self.assertNotIn("SECRET", json.dumps(batch))
        self.assertEqual(
            s.replay(batch, 101, dict(after=batch["epoch"] + "-0", pubkey=B, limit=10))[
                1
            ]["events"],
            [batch["events"][5]],
        )

    def test_feeding_rewards(self):
        self.db.execute(
            "INSERT INTO feed_cycles VALUES(1,?,1,100,0,NULL,NULL)",
            (str(uuid.uuid4()),),
        )
        self.sync()
        self.db.execute("UPDATE feed_cycles SET credited_sats=30")
        self.sync()
        self.db.execute("UPDATE feed_cycles SET credited_sats=100,funded_at=2")
        self.db.execute("INSERT INTO feed_attempts VALUES(?,'unknown',NULL)", (REQ,))
        self.db.execute(
            "INSERT INTO feed_cycle_attempts SELECT ?,id FROM feed_cycles", (REQ,)
        )
        self.assertEqual(
            self.sync()["snapshot"]["goals"][0]["state"], "pending_confirmation"
        )
        self.db.execute("UPDATE feed_attempts SET status='confirmed',resolved_at=3")
        self.db.execute("UPDATE feed_cycles SET confirmed_attempt=?", (REQ,))
        row = dict(pubkey=A, gross_sats=3, skip=None, recipient="SECRET")
        private = dict(
            row, pubkey=B, ecash=dict(method="private_ecash", token="SECRET")
        )
        self.db.execute(
            "INSERT INTO reward_plans VALUES(?,?,?,?)",
            (
                p.OWNER,
                "awaiting_reservation",
                REQ,
                json.dumps(dict(rows=[row, private], created_at=4, cycle=1)),
            ),
        )
        self.sync()
        self.db.execute("UPDATE reward_plans SET state='reserved'")
        for status in ["completed", "failed", "unsubmitted"]:
            self.add(
                "payout_result",
                request_id=REQ,
                breakdown=row,
                result=dict(result=dict(status=status, net_sats=2), verified_at=5),
            )
        self.add("payout_skipped", request_id=REQ, breakdown=private)
        batch = self.sync()
        self.assertNotIn("SECRET", json.dumps(batch))
        self.assertNotIn(B, json.dumps(batch))
        self.assertEqual(
            [x["type"].split(".")[1] for x in batch["events"]],
            [
                "goal_opened",
                "goal_updated",
                "funded",
                "queued",
                "pending_confirmation",
                "confirmed",
                "allocated",
                "settled",
                "failed",
                "skipped",
            ],
        )
        self.assertEqual(len({x["goal_id"] for x in batch["events"]}), 1)

    def test_restart_gap(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp, patch.object(p, "KEEP", 2):
            self.j = p.Journal(tmp + "/journal")
            self.addCleanup(self.j.db.close)
            first = self.sync()
            self.db.execute(
                "INSERT INTO interactions VALUES(?,?,?,?,?,?)",
                (
                    p.OWNER,
                    "deferred",
                    "nostr:" + A,
                    10,
                    json.dumps(dict(pubkey=A)),
                    json.dumps(dict(cycle=1)),
                ),
            )
            self.sync()
            self.db.execute("UPDATE interactions SET status='discarded'")
            batch = self.sync()
            self.assertEqual(
                batch["events"][0]["type"], "cyberherd.interaction_rejected"
            )
            self.j.db.close()
            self.j = p.Journal(tmp + "/journal")
            self.addCleanup(self.j.db.close)
            self.assertEqual(self.sync(), batch)
            self.view["targets"] = [dict(kind=1, event_id=A)]
            self.sync()
            self.view["targets"] = []
            data = self.sync()
            self.assertEqual(
                s.replay(data, 101, dict(after=first["epoch"] + "-0", limit=2))[0], 410
            )
            fresh = s.replay(data, 101, dict(limit=2))[1]
            self.assertIsNotNone(fresh["snapshot"])
            args = dict(after=data["epoch"] + "-1", limit=1)
            page = s.replay(data, 101, args)[1]
            self.assertTrue(page["more"])
            self.assertEqual(page, s.replay(data, 101, args)[1])
            self.assertEqual(
                s.replay(data, 101, dict(limit=1, after=page["cursor"]))[1]["events"],
                data["events"][-1:],
            )

    def test_atomic_rollback(self):
        original = self.sync()
        self.view["roster"].update(cycle=2)
        self.add("cycle_reset", cycle_start=15)
        self.view["targets"] = [dict(kind=1, event_id="SECRET")]
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(
            self.j.db.execute("SELECT count(*) FROM events").fetchone()[0], 0
        )
        self.view["targets"] = []
        result = self.sync()
        self.assertEqual(result["epoch"], original["epoch"])
        self.assertEqual(len(result["events"]), 2)
        self.assertEqual(self.sync(), result)

    def test_replacement_removal_and_replay_filter(self):
        self.add("operator_member", category="member_removed", activation=False)
        self.view["roster"].update(total_members=0, members=[])
        self.view["targets"] = [dict(kind=1, event_id=A)]
        self.sync()
        self.view["targets"] = [dict(kind=1, event_id=B)]
        result = self.sync()
        args = dict(
            after=result["epoch"] + "-0", limit=1, type="cyberherd.target_changed"
        )
        page = s.replay(result, 110, args)[1]
        self.assertEqual([e["nostr_event_id"] for e in page["events"]], [B])
        self.assertEqual(page["cursor"], result["epoch"] + "-3")
        self.assertEqual(
            s.replay(result, 110, dict(args, after="f" * 32 + "-0"))[0], 410
        )

    def test_contract(self):
        for query in [
            "?limit=0",
            "?limit=101",
            "?pubkey=x",
            "?type=unknown",
            "?url=x",
            "?limit=3&limit=4",
        ]:
            with self.assertRaises(ValueError):
                s.parse(s.ROOT + query, None)
        last = "a" * 32 + "-23"
        self.assertEqual(s.parse(s.STREAM + "?after=bad", last)[1]["after"], last)
        args = dict(after=last, type=TYPES[0], pubkey=A, limit=4)
        with patch.object(herd, "HTTPConnection") as http:
            resp = http.return_value.getresponse.return_value
            resp.status = 200
            resp.read.return_value = b'{"events":[]}'
            _, out = herd.rpc(
                dict(
                    jsonrpc="2.0",
                    id=1,
                    method="tools/call",
                    params=dict(name="get_agent_events", arguments=args),
                )
            )
            self.assertEqual(out["result"]["structuredContent"], dict(events=[]))
            self.assertFalse(herd.valid_args(dict(limit=True), herd.ARGS))

    def test_slow(self):
        async def run():
            writer = AsyncMock()
            writer.write = lambda data: None
            writer.drain.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                await s.send(writer, b"test")

        asyncio.run(run())
