#!/usr/bin/python3
"""Offline subprocess fixture. No network and no cryptographic verification.

All event signatures/credentials are synthetic; this tests process and durable
outbox contracts, not real nak/NIP-46/relay acceptance.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import parse_qs, urlparse

args = sys.argv[1:]
assert args[0] == "--config-path"
root = Path(args[1])
mode = (root / "mode").read_text().strip()
args = args[2:]
(root / "pid").write_text(str(os.getpid()))
if mode == "stall_before_stdin":
    time.sleep(30)
    sys.exit(0)
payload = json.loads(sys.stdin.read())
phase = "verify" if args[0] == "verify" else ("publish" if "--sec" in args else "sign")
with (root / "calls.jsonl").open("a") as stream:
    stream.write(json.dumps({"phase": phase, "payload": payload,
        "has_client_key": bool(os.environ.get("NOSTR_CLIENT_KEY")),
        "bunker_relays": parse_qs(urlparse(os.environ.get("NOSTR_SECRET_KEY", "")).query).get("relay", []),
        "relay_args": [arg for arg in args if arg.startswith("wss://")],
        "has_signer_uri": bool(os.environ.get("NOSTR_SECRET_KEY"))}) + "\n")
if mode == "nonzero_secret":
    sys.stderr.write(os.environ.get("NOSTR_CLIENT_KEY", "") + "\n")
    sys.exit(7)
if mode == "verify_failure" and phase == "verify":
    sys.exit(2)
if mode == "stderr_oversize":
    sys.stderr.write("e" * 20000)
if phase == "verify":
    sys.stdout.write("valid\n")
    sys.exit(0)
if phase == "publish":
    if mode == "publish_fail_once" and not (root / "failed-once").exists():
        (root / "failed-once").write_text("yes")
        sys.exit(3)
    if mode == "mutated_publish":
        payload["content"] = "different published event"
    print(json.dumps(payload))
    sys.exit(0)
if mode.startswith("protocol_"):
    bunker_relays = parse_qs(urlparse(os.environ.get("NOSTR_SECRET_KEY", "")).query).get("relay", [])
    if mode == "protocol_all_relays_fail" or (mode == "protocol_first_relay_fail" and bunker_relays == ["wss://relay-one.example"]):
        sys.stderr.write(os.environ.get("NOSTR_CLIENT_KEY", ""))
        sys.exit(7)
    if mode == "protocol_first_relay_stall" and bunker_relays == ["wss://relay-one.example"]:
        (root / "stalled-pid").write_text(str(os.getpid()))
        time.sleep(30)
    event = json.loads((root / "protocol-event.json").read_text())
    if mode == "protocol_wrong_signature":
        event["sig"] = "00" * 64
    if mode == "protocol_mutated_created":
        event["created_at"] += 1
    if mode == "protocol_malformed_secret":
        event["created_at"] = os.environ.get("NOSTR_CLIENT_KEY", "")
    print(json.dumps(event))
    sys.exit(0)
if mode == "note_first_bunker_fails":
    bunker_relays = parse_qs(urlparse(os.environ["NOSTR_SECRET_KEY"]).query).get("relay", [])
    if bunker_relays != ["wss://healthy.bunker.invalid/"]:
        sys.exit(7)
# Simulate a signer echoing the exact requested message; not a real signature.
event = dict(payload)
event.update(pubkey="ab" * 32, created_at=payload.get("created_at", 1700000000), sig="02" * 64)
if mode == "mutated_content":
    event["content"] = "wrong message"
if mode == "mutated_tags":
    event["tags"] = [["t", "wrong-tag"]]
if mode == "stdout_oversize":
    event["content"] = "x" * 70000
if mode == "malformed_secret":
    event["created_at"] = os.environ.get("NOSTR_CLIENT_KEY", "")
event["id"] = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
print(json.dumps(event))
