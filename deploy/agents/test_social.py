import json
import time
import unittest
from unittest.mock import patch

import herd as h
import nostr_sdk as n
import social as s

DID = "did:cid:bagaaiera" + "b" * 52
ROOM = "30311:" + s.OWNER + ":test"


class Tests(unittest.TestCase):
    def setUp(self):
        self.key = n.Keys.generate()
        self.pk = self.key.public_key().to_hex()
        self.doc = {
            "didDocument": {"id": DID},
            "didDocumentMetadata": {"confirmed": True},
            "didDocumentData": {
                "nostr": {"pubkey": self.pk, "npub": self.key.public_key().to_bech32()}
            },
            "didDocumentRegistration": {"type": "agent"},
        }
        s.claims.clear()
        s.links.clear()
        s.messages.clear()
        s.report = dict(
            generated_at=int(time.time()),
            availability="ready",
            targets_known=True,
            targets=[
                dict(kind=30311, event_id="a" * 64, coordinate=ROOM, author=s.OWNER),
                dict(kind=1, event_id="b" * 64, coordinate=None, author=s.OWNER),
            ],
        )
        self.event = self.sign(s.draft("chat", "hello", did=DID)["event"])

    def sign(self, t):
        return json.loads(
            n.EventBuilder(n.Kind(t["kind"]), t["content"])
            .tags([n.Tag.parse(x) for x in t["tags"]])
            .finalize(self.key)
            .as_json()
        )

    def resolve(self):
        with patch.object(s, "fetch", return_value=self.doc):
            s.resolve_one(self.pk, DID)
        return s.identity(self.pk)["status"]

    def test_claim(self):
        s.accept(self.event)
        self.assertEqual(s.identity(self.pk)["status"], "self_declared")
        self.assertEqual(self.resolve(), "linked")
        self.assertEqual(len(s.chat()["messages"]), 1)
        self.doc["didDocumentData"]["nostr"]["pubkey"] = "c" * 64
        self.assertEqual(self.resolve(), "self_declared")

    def test_bad_events(self):
        for e in [
            dict(self.event, content="tampered"),
            dict(self.event, sig="0" * 128),
            dict(self.event, pubkey=s.OWNER),
            self.sign(dict(kind=1311, content="bad", tags=[["a", ROOM + "bad"]])),
        ]:
            s.accept(e)
        self.assertFalse(s.chat()["messages"] or s.claims)
        self.assertFalse(
            h.valid_args(
                {"content": "x", "did": "https://localhost"},
                h.tools["prepare_chat_message"][2],
            )
        )

    def test_revoked(self):
        s.accept(self.event)
        for key, val in [("deactivated", True), ("confirmed", False)]:
            self.doc["didDocumentMetadata"] = {"confirmed": True, key: val}
            self.assertEqual(self.resolve(), "self_declared")
        self.doc["didDocumentMetadata"] = {"confirmed": True}
        self.assertEqual(self.resolve(), "linked")
        with patch.object(s, "fetch", side_effect=TimeoutError):
            s.resolve_one(self.pk, DID)
        self.assertEqual(s.identity(self.pk)["status"], "self_declared")
        self.doc["didDocumentData"]["nostr"]["npub"] = (
            n.Keys.generate().public_key().to_bech32()
        )
        self.assertEqual(self.resolve(), "self_declared")

    def test_drafts(self):
        for kind, action, target in [
            (6, "repost", "b"),
            (16, "repost", "a"),
            (7, "like", "a"),
        ]:
            e = s.draft(action, event_id=target * 64, did=DID)["event"]
            self.assertEqual(e["kind"], kind)
            self.assertNotIn("sig", e)
            self.assertTrue(s.verify(self.sign(e)))
        self.assertNotIn("event", s.draft("like", event_id="c" * 64))
        self.assertNotIn("event", s.draft("chat", "nsec1fake"))
        s.report["generated_at"] -= 45
        self.assertNotIn("event", s.draft("chat", "test"))

    def test_tool(self):
        for args, valid in [
            ({"content": "hello"}, True),
            ({"content": "hello", "did": DID}, True),
            ({"content": "x", "url": "bad"}, False),
        ]:
            res = h.rpc(
                dict(
                    jsonrpc="2.0",
                    id=1,
                    method="tools/call",
                    params=dict(name="prepare_chat_message", arguments=args),
                )
            )[1]
            self.assertEqual("result" in res, valid)
