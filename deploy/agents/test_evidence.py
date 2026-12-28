import hashlib
import json
import time
import unittest
from unittest.mock import patch

import evidence as e

K = "a" * 64
T = "b" * 64
ID = "d" * 64


def feed():
    return dict(
        state="open",
        cycle=dict(
            goal_id="c" * 24, target_sats=20, credited_sats=6, remaining_sats=14
        ),
        observed_at=e.iso(),
        queued_count=0,
        funded_count=0,
    )


def fixture(cycle=2, eligible=True):
    now = int(time.time())
    raw = dict(
        roster=dict(
            cycle=cycle,
            revision=4,
            cycle_start=now - 60,
            member_percent=10,
            total_members=1,
            capacity=1,
            minimum_sats="10",
            owner=e.OWNER,
            members=[
                dict(
                    pubkey=K,
                    amount_sats="10",
                    rank=1,
                    points="14",
                    share_percent="10",
                    awards=dict(like=True, repost=True),
                    share_eligible=eligible,
                )
            ],
        ),
        availability="ready",
        targets=[dict(kind=1, event_id=T)],
        generated_at=now,
        version=1,
    )
    import social

    e.capture(raw, social.project(raw))


class Public(unittest.TestCase):
    def setUp(self):
        for t in (e.observed, e.notices, e.rewards):
            t.clear()
        e.discovery = None
        fixture()

    def test_member(self):
        d = e.member(feed, K)
        self.assertEqual(d["challenger_minimum_sats"], 11)
        self.assertTrue(d["member"]["like"] and d["member"]["repost"])
        self.assertEqual(d["member"]["points"], "14")
        fixture(eligible=False)
        self.assertEqual(
            e.member(feed, K)["reason"], "no_valid_payout_address_on_roster"
        )
        e.latest.update(members=[], total_members=0)
        self.assertEqual(e.member(feed, K)["state"], "absent")
        self.assertIsNone(e.member(feed, K)["member"])
        fixture(3)
        self.assertEqual(e.member(feed, K)["roster"]["cycle"], 3)
        e.latest["generated_at"] -= 40
        self.assertEqual(e.member(feed, K)["state"], "stale")
        self.assertIsNone(e.member(feed, K)["roster"])

    def test_late_match_and_replay(self):
        msg = hashlib.sha256(
            ('["' + e.OWNER + '","' + K + '","nostr:' + ID + '"]').encode()
        ).hexdigest()
        evt = dict(
            source_type="cyberherd_message",
            category="repost_displaces",
            message_id=msg,
            interaction_cards=dict(member=K, roster=dict(owner=e.OWNER, cycle=1)),
        )
        e.overlay(evt)
        self.assertEqual(e.interaction(ID)["state"], "unknown")
        for _ in range(2):
            e.reaction(
                dict(kind=6, pubkey=K, created_at=int(time.time()) - 80, id=ID), T
            )
            e.overlay(evt)
        r = e.interaction(ID)
        self.assertEqual(
            (r["cycle"], r["state"], r["points_credited"]), (1, "credited", 3)
        )
        self.assertEqual(len(e.notices), 1)
        e.notices.clear()
        self.assertEqual(e.interaction(ID)["state"], "observed")
        e.overlay(
            dict(
                evt,
                category="cyber_herd_missing_payout_address",
                interaction_cards=None,
            )
        )
        r = e.interaction(ID)
        self.assertEqual(
            (r["state"], r["reason"], r["cycle"]),
            ("rejected", "missing_payout_address", None),
        )

    def test_announcements(self):
        import nostr_sdk as ns

        key = e.OWNER
        name = "nostr:" + ns.PublicKey.parse(key).to_bech32()
        for i, (category, state) in enumerate(
            [
                ("treats", "announced"),
                ("no_treats", "skipped"),
                ("delivery_failed", "failed"),
                ("unsubmitted", "skipped"),
            ]
        ):
            msg = e.FORMATS[category][0].strip().format(name=name, new_amount=61)
            detail = (
                e.FORMATS["treat_breakdown"][0]
                .strip()
                .format(
                    total_points=14,
                    zap_sats=10,
                    zap_points=10,
                    repost_points=3,
                    like_points=1,
                    share_percent="6.363636",
                )
            )
            evt = dict(
                pubkey=e.OWNER,
                kind=1,
                tags=[["p", key], ["t", "CyberHerd"]],
                content=msg + "\n\n" + detail,
                id=f"{i + 1:064x}",
                created_at=int(time.time()),
            )
            e.public_notice(dict(evt, pubkey=K))
            self.assertEqual(len(e.rewards), i)
            e.public_notice(evt)
            row = e.history(key)["items"][0]
            self.assertEqual(row["settlement_state"], state)
            self.assertIsNone(row["credited_sats"])
            self.assertEqual(row["frozen_points"], "14")
            if i == 0:
                self.assertEqual(row["announced_net_sats"], 61)
        self.assertEqual(e.history(key, cycle=1)["reason"], "cycle_not_public")
        self.assertEqual(e.history(K)["items"], [])
        self.assertEqual(e.history(key, cursor=ID)["state"], "invalid_cursor")
        e.public_notice(dict(evt, id=ID, content="pending payment, private invoice"))
        self.assertNotIn(ID, e.rewards)
        for i in range(12):
            e.public_notice(dict(evt, id=f"{i + 100:064x}"))
        page = e.history(key)
        self.assertEqual(len(page["items"]), 10)
        self.assertEqual(len(e.history(key, cursor=page["next_cursor"])["items"]), 6)

    def test_rounding(self):
        for budget, weights, expected in [
            (200, [4, 4, 4], [66, 66, 66]),
            (200, [14, 4, 4], [127, 36, 36]),
            (100, [14, 4, 4], [63, 18, 18]),
        ]:
            total = sum(weights)
            div = [divmod(10_000_000 * x, total) for x in weights]
            shares = [x for x, _ in div]
            for i in sorted(range(3), key=lambda i: -div[i][1])[
                : 10_000_000 - sum(shares)
            ]:
                shares[i] += 1
            self.assertEqual([budget * x // 10_000_000 for x in shares], expected)
        self.assertEqual(expected[0] - 2 - 10, 51)

    def test_physical_stages(self):
        key = "c" * 24
        row = e.confirmation(
            dict(threshold_sats=20, seq=5, invoice="private", feed_credit_sats=999),
            key,
            e.iso(),
        )
        self.assertNotIn("invoice", row)
        for rows, expected in [
            ([], None),
            ([dict(goal_id=key, observed_at=e.iso())], None),
            ([row], 20),
        ]:
            d = e.feeding(feed, rows, None, key)
            self.assertEqual(d["debited_sats"], expected)
            self.assertEqual(d["dispenser"], "confirmed" if rows else "unknown")
            self.assertEqual(d["consumption"], "unobserved")
            self.assertEqual(d["allocation"], "unknown")
        self.assertEqual(e.feeding(feed, [row], None, "f" * 24)["state"], "unknown")

    def test_zap_no_io(self):
        import social

        def call(n=10):
            with patch("socket.socket", side_effect=AssertionError):
                return e.zap(feed, social.RELAYS, T, n)

        self.assertIsNone(call()["event"])
        metadata = dict(
            tag="payRequest",
            allowsNostr=True,
            nostrPubkey=e.OWNER,
            callback=e.BASE + "/lnurlp/herd/callback",
            minSendable=1000,
            maxSendable=1000000000,
        )
        e.set_discovery(dict(metadata, callback="https://invalid.example"))
        self.assertIsNone(call()["event"])
        e.set_discovery(metadata)
        self.assertIsNone(call(1000001)["event"])
        self.assertEqual(call(1)["reason"], "below_entry_minimum")
        for kind in (1, 9041, 30311):
            e.latest["targets"][0].update(
                kind=kind, coordinate="30311:" + K + ":live" if kind == 30311 else None
            )
            event = call()["event"]
            self.assertEqual(set(event), {"kind", "tags", "created_at", "content"})
            self.assertEqual(event["kind"], 9734)
            tags = {k: v for k, *v in event["tags"]}
            self.assertEqual(len(tags), len(event["tags"]))
            self.assertEqual(tags["amount"], ["10000"])
            self.assertEqual(tags["p"], [e.OWNER])
            self.assertEqual(tags["relays"], social.RELAYS)
            self.assertEqual("a" in tags, kind == 30311)
        e.latest["targets"] = []
        self.assertEqual(call()["reason"], "not_current_target")

    def test_catalog_and_limits(self):
        import contracts
        import herd as h
        import jsonschema

        catalog = {item["name"]: item for item in h.catalog()}
        self.assertEqual(len(catalog), 18)
        self.assertEqual(catalog["get_agent_events"]["inputSchema"]["required"], [])
        self.assertEqual(
            catalog["get_cyberherd_rewards"]["inputSchema"]["required"], ["pubkey"]
        )
        self.assertEqual(
            catalog["prepare_zap"]["inputSchema"]["required"],
            ["event_id", "amount_sats"],
        )
        for name, schema in contracts.outputs.items():
            self.assertEqual(catalog[name]["outputSchema"], schema)
        cyber = "get_cyberherd_member_state"
        result = "get_interaction_result"
        history = "get_cyberherd_rewards"
        feeding = "get_feeding_evidence"
        zap = "prepare_zap"

        def run(name, args):
            return h.rpc(
                dict(
                    jsonrpc="2.0",
                    id=1,
                    method="tools/call",
                    params=dict(name=name, arguments=args),
                )
            )[1]

        invalid = [
            (result, dict(event_id=ID.upper())),
            (result, dict(event_id=ID, url="https://example.org")),
            (history, dict(pubkey=K, cycle=True)),
            (history, dict(pubkey=K, cursor="../")),
            (cyber, dict(pubkey="nsec1")),
            (feeding, dict(goal_id=ID)),
        ]
        for n in [True, 0, -1, 1.5, "10", 1000001]:
            invalid.append((zap, dict(event_id=T, amount_sats=n)))
        for name, args in invalid:
            self.assertEqual(run(name, args)["error"]["code"], -32602)
        with (
            patch("socket.socket", side_effect=AssertionError),
            patch.object(h, "snapshot", feed),
        ):
            for name, args in [
                (cyber, dict(pubkey=K)),
                (history, dict(pubkey=K)),
                (history, dict(pubkey=K, cycle=1)),
                (feeding, dict(goal_id="c" * 24)),
                (result, dict(event_id=ID)),
                (zap, dict(event_id=T, amount_sats=10)),
            ]:
                response = run(name, args)["result"]["structuredContent"]
                self.assertEqual(catalog[name]["outputSchema"], contracts.outputs[name])
                jsonschema.validate(response, catalog[name]["outputSchema"])
                self.assertLess(len(json.dumps(response)), 16384)
        for i in range(525):
            e.reaction(
                dict(kind=7, pubkey=K, created_at=int(time.time()), id=f"{i:064x}"), T
            )
        self.assertEqual(len(e.observed), 512)
        self.assertEqual(e.interaction("0" * 64)["state"], "unknown")

    def test_signature_and_projection(self):
        import contracts
        import jsonschema
        import nostr_sdk as n
        import social as s

        keys = n.Keys.generate()
        key = keys.public_key().to_hex()

        def sign(kind, content, tags):
            return json.loads(
                n.EventBuilder(n.Kind(kind), content)
                .tags([n.Tag.parse(x) for x in tags])
                .finalize(keys)
                .as_json()
            )

        like = sign(7, "+", [["e", T], ["p", s.OWNER]])
        with patch.object(s, "report", e.latest):
            s.accept(dict(like, sig="0" * 128))
            self.assertEqual(e.interaction(like["id"])["state"], "unknown")
            s.accept(like)
            self.assertEqual(e.interaction(like["id"])["state"], "observed")
            ack = e.observed[like["id"]]["message_id"]
            e.overlay(
                dict(
                    source_type="cyberherd_message",
                    category="kind_7_reaction",
                    message_id=ack,
                    interaction_cards=dict(
                        member=key, roster=dict(owner=e.OWNER, cycle=2)
                    ),
                )
            )
            info = e.interaction(like["id"])
            self.assertEqual(info["points_credited"], 1)
            jsonschema.validate(info, contracts.outputs["get_interaction_result"])
        content = (
            e.FORMATS["treats"][0]
            .strip()
            .format(name="nostr:" + keys.public_key().to_bech32(), new_amount=61)
        )
        notice = sign(1, content, [["t", "CyberHerd"], ["p", key]])
        s.accept(notice)
        self.assertFalse(e.history(key)["items"])
        with patch.object(s, "OWNER", key), patch.object(e, "OWNER", key):
            s.accept(dict(notice, content="tampered"))
            self.assertFalse(e.history(key)["items"])
            s.accept(notice)
            data = e.history(key)
            jsonschema.validate(data, contracts.outputs["get_cyberherd_rewards"])
            self.assertEqual(data["items"][0]["announced_net_sats"], 61)
            self.assertNotIn("nostr:npub", json.dumps(data))
            self.assertNotIn(notice["sig"], json.dumps(data))
            s.accept(sign(1, "Payment pending", [["t", "CyberHerd"], ["p", key]]))
            self.assertEqual(len(e.history(key)["items"]), 1)
        self.assertIsNone(data["items"][0]["credited_sats"])

    def test_defaults_and_boundaries(self):
        from pathlib import Path

        import contracts
        import herd
        import jsonschema
        import social
        from reward_patterns import build

        self.assertEqual(e.FORMATS, build(Path(__file__).resolve().parents[2]))
        self.assertEqual(social.OWNER, e.OWNER)
        with patch.object(
            herd,
            "history",
            [e.confirmation({"threshold_sats": 10, "seq": 2}, "c" * 24, e.iso())],
        ):
            self.assertEqual(
                set(herd.feedings()["confirmations"][0]), {"goal_id", "observed_at"}
            )
        e.latest["total_members"] = 2
        self.assertEqual(e.member(feed, ID)["state"], "unknown")
        fixture()
        e.latest["availability"] = "paused"
        self.assertIsNone(e.zap(feed, social.RELAYS, T, 10)["event"])
        e.latest["availability"] = "ready"
        e.discovery = (time.monotonic() - 190, e.iso(), 1000, 1000000000)
        self.assertIsNone(e.zap(feed, social.RELAYS, T, 10)["event"])
        e.discovery = (time.monotonic(), e.iso(), 1000, 1000000000)
        d = e.zap(feed, social.RELAYS, T, 10)
        jsonschema.validate(d, contracts.outputs["prepare_zap"])
        for field in ["invoice", "sig", "callback", "preimage", "proofs", "token"]:
            self.assertNotIn('"' + field + '"', json.dumps(d))
