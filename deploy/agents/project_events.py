"""HOME only. Separate OS identities read core and CyberHerd. No HTTP listener."""

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import uuid
from http.client import HTTPConnection
from pathlib import Path

CORE = Path("/var/lib/lightning-goats/lightning-goats.db")
HERD = Path("/var/lib/cyberherd/cyberherd.db")
FEEDS = Path("/run/lg-event-feeds/latest")
PUBLIC = Path("/run/lg-event-project/latest")
STORE = Path("/var/lib/lg-event-project/journal.db")
OWNER = "669ebbcccf409ee0467a33660ae88fd17e5379e646e41d7c236ff4963f3c36b6"
KEEP = 4096


def reader(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.row_factory = sqlite3.Row
    return db


def check(ok):
    if not ok:
        raise ValueError("invalid projection")


def key(value):
    check(re.fullmatch("[0-9a-f]{64}", value))
    return value


def number(n):
    check(type(n) is int and 0 <= n < 2**53)
    return n


def label(value):
    return hashlib.sha256(uuid.UUID(value).bytes).hexdigest()[:24]


def export(db):
    rows = db.execute("""
        SELECT c.seq,c.id,c.opened_at,c.target_sats,c.credited_sats,c.funded_at,
               a.id AS attempt,a.status,a.resolved_at,
               EXISTS(SELECT 1 FROM feed_cycle_attempts f JOIN feed_attempts t
                 ON t.id=f.attempt_id WHERE f.cycle_id=c.id
                 AND t.status IN ('intent_committed','unknown')) AS pending
        FROM feed_cycles c LEFT JOIN feed_attempts a ON a.id=c.confirmed_attempt
        ORDER BY c.seq DESC LIMIT 512
    """).fetchall()
    return [
        dict(
            seq=r["seq"],
            goal_id=label(r["id"]),
            opened=r["opened_at"],
            target_sats=r["target_sats"],
            credited_sats=r["credited_sats"],
            funded=r["funded_at"],
            pending=bool(r["pending"]),
            link=label(r["attempt"]) if r["status"] == "confirmed" else None,
            confirmed=r["resolved_at"] if r["status"] == "confirmed" else None,
        )
        for r in reversed(rows)
    ]


def publish(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(data, separators=(",", ":")).encode())
        f.flush()
        os.fchmod(f.fileno(), 0o644)
    os.replace(f.name, path)


def view():
    conn = HTTPConnection("127.0.0.1", 3340, timeout=2)
    try:
        conn.request("GET", "/api/v1/cyberherd")
        resp = conn.getresponse()
        check(resp.status == 200)
        data = json.loads(resp.read(262145))
        check(
            data["version"] == 1
            and data["roster"]["owner"] == OWNER
            and abs(time.time() - data["generated_at"]) <= 15
        )
        return data
    finally:
        conn.close()


def goal(row):
    return dict(
        goal_id=row["goal_id"],
        target_sats=number(row["target_sats"]),
        credited_sats=number(row["credited_sats"]),
        state="confirmed"
        if row["confirmed"]
        else "pending_confirmation"
        if row["pending"]
        else "queued"
        if row["funded"]
        else "open",
    )


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY, data TEXT);
            CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, body TEXT);
            CREATE TRIGGER IF NOT EXISTS immutable BEFORE UPDATE ON events
            BEGIN SELECT RAISE(ABORT,'immutable event'); END;
        """)

    def emit(
        self,
        kind,
        at=None,
        pubkey=None,
        cycle=None,
        goal_id=None,
        source=None,
        **detail,
    ):
        if self.initial:
            return
        self.state["seq"] += 1
        seq = self.state["seq"]
        cursor = f"{self.state['epoch']}-{seq}"
        event = dict(
            version=1,
            id="lg:v1:" + cursor,
            cursor=cursor,
            sequence=seq,
            type=kind,
            event_time=number(at) if at is not None else None,
            observed_at=self.now,
            cycle_id=number(cycle) if cycle else None,
            goal_id=goal_id,
            pubkey=key(pubkey) if pubkey else None,
            nostr_event_id=key(source) if source else None,
            detail=detail,
        )
        self.db.execute("INSERT INTO events VALUES(?,?)", (seq, json.dumps(event)))

    def feeds(self, rows):
        old = self.state.get("feeds", {})
        current = {}
        self.links = {}
        goals = []
        for row in rows:
            item = goal(row)
            gid = item["goal_id"]
            previous = old.get(gid, {})
            if row["link"]:
                self.links[row["link"]] = gid
            if not previous:
                self.emit(
                    "feeding.goal_opened",
                    row["opened"],
                    goal_id=gid,
                    target_sats=item["target_sats"],
                )
            if row["funded"] and previous.get("state", "open") == "open":
                self.emit(
                    "feeding.funded",
                    row["funded"],
                    goal_id=gid,
                    target_sats=item["target_sats"],
                )
                # Every funded cycle enters the FIFO before a physical attempt.
                self.emit("feeding.queued", row["funded"], goal_id=gid)
            elif item["state"] == "open" and item["credited_sats"] != previous.get(
                "credited_sats", 0
            ):
                self.emit(
                    "feeding.goal_updated",
                    goal_id=gid,
                    credited_sats=item["credited_sats"],
                )
            elif (
                previous.get("state") == "pending_confirmation"
                and item["state"] == "queued"
            ):
                self.emit("feeding.queued", goal_id=gid)
            if (
                item["state"] == "pending_confirmation"
                and previous.get("state") != item["state"]
            ):
                self.emit("feeding.pending_confirmation", goal_id=gid)
            if row["confirmed"] and previous.get("state") != "confirmed":
                self.emit("feeding.confirmed", row["confirmed"], goal_id=gid)
            if not row["confirmed"]:
                goals.append(item)
            current[gid] = item
        self.state["feeds"] = current
        return goals

    def interaction(self, p, cycle):
        i = p["interaction"]
        d = p["transition"]["decision"]
        source = (
            i["source_id"].removeprefix("nostr:")
            if i["source_id"].startswith("nostr:")
            else None
        )
        displaced = isinstance(d, dict) and "Displaced" in d
        credited = displaced or d in ("Joined", "Increased", "SocialAwarded")
        if not credited and not source:
            return
        args = dict(at=i["occurred_at"], cycle=cycle, source=source)
        if displaced:
            self.emit(
                "cyberherd.member_displaced", pubkey=d["Displaced"]["victim"], **args
            )
        if displaced or d == "Joined":
            self.emit("cyberherd.member_joined", pubkey=i["pubkey"], **args)
        self.emit(
            "cyberherd.interaction_" + ("credited" if credited else "rejected"),
            pubkey=i["pubkey"],
            **args,
        )

    def advance(self, db, table, condition):
        # Pending rows can finalize in place long after later rows commit.
        last = self.state.get(table, 0)
        pending = self.state.get(table + "_pending", [])
        sql = f"""SELECT rowid,* FROM {table} WHERE owner=? AND
                  (rowid>? OR rowid IN (SELECT value FROM json_each(?))) ORDER BY rowid"""
        waiting = []
        for r in db.execute(sql, (OWNER, last, json.dumps(pending))):
            last = r["rowid"]
            if condition(r):
                waiting.append(last)
            elif not self.initial:
                yield r
        self.state[table] = last
        self.state[table + "_pending"] = waiting

    def reward_goal(self, request):
        # A fast payout may be visible before the next independent core export.
        # Retry the entire unpublished checkpoint until the confirmation arrives.
        gid = self.links.get(label(request))
        check(gid is not None)
        return gid

    def rewards(self, db):
        for r in self.advance(
            db, "reward_plans", lambda x: x["state"] == "awaiting_reservation"
        ):
            if r["state"] != "reserved":
                continue
            plan = json.loads(r["plan_json"])
            for row in plan["rows"]:
                if row["skip"] is None and row.get("ecash") is None:
                    self.emit(
                        "reward.allocated",
                        plan["created_at"],
                        row["pubkey"],
                        plan["cycle"],
                        self.reward_goal(r["request_id"]),
                        gross_sats=number(row["gross_sats"]),
                    )

    def domain(self, db, roster):
        last = self.state.get("domain", 0)
        if self.initial:
            last = db.execute(
                "SELECT coalesce(max(seq),0) FROM domain_events"
            ).fetchone()[0]
        for r in db.execute(
            "SELECT * FROM domain_events WHERE owner=? AND seq>? ORDER BY seq",
            (OWNER, last),
        ):
            last = r["seq"]
            kind, cycle = r["event_type"], r["cycle"]
            p = json.loads(r["snapshot_json"])
            if cycle > self.state["cycle"]:
                self.state["cycle"] = cycle
                self.emit("cyberherd.cycle_started", p.get("cycle_start"), cycle=cycle)
                if self.state["members"]:
                    self.emit(
                        "cyberherd.seat_opened", p.get("cycle_start"), cycle=cycle
                    )
                self.state["members"] = 0
            if kind == "interaction":
                self.interaction(p, cycle)
                self.state["members"] = (
                    p["snapshot"]["settings"]["max_members"]
                    - p["transition"]["spots_remaining"]
                )
            elif kind == "operator_member":
                if p["category"] == "member_removed":
                    self.emit("cyberherd.seat_opened", cycle=cycle)
                    self.state["members"] -= 1
                elif p["activation"]:
                    self.emit(
                        "cyberherd.member_joined", cycle=cycle, pubkey=p["member"]
                    )
                    self.state["members"] += 1
            elif kind in ("payout_result", "payout_skipped"):
                row = p["breakdown"]
                result = p.get("result", {})
                status = (
                    result["result"]["status"] if kind == "payout_result" else "skipped"
                )
                outcome = {
                    "completed": "settled",
                    "failed": "failed",
                    "unsubmitted": "skipped",
                    "skipped": "skipped",
                }.get(status)
                if outcome and row.get("ecash") is None:
                    self.emit(
                        "reward." + outcome,
                        result.get("verified_at"),
                        row["pubkey"],
                        cycle,
                        self.reward_goal(p["request_id"]),
                        gross_sats=number(row["gross_sats"]),
                        **(
                            {"net_sats": number(result["result"]["net_sats"])}
                            if outcome == "settled"
                            else {}
                        ),
                    )
        if roster["capacity"] > self.state.get("capacity", roster["capacity"]):
            self.emit("cyberherd.seat_opened", cycle=roster["cycle"])
        self.state.update(
            domain=last,
            cycle=roster["cycle"],
            members=roster["total_members"],
            capacity=roster["capacity"],
        )
        for r in self.advance(db, "interactions", lambda x: x["status"] == "deferred"):
            if r["status"] == "discarded" and r["source_id"].startswith("nostr:"):
                self.emit(
                    "cyberherd.interaction_rejected",
                    r["occurred_at"],
                    json.loads(r["input_json"])["pubkey"],
                    json.loads(r["result_json"])["cycle"],
                    source=r["source_id"][6:],
                )

    def project(self, db, rows, data, now):
        roster = data["roster"]
        check(
            db.execute(
                "SELECT revision FROM owners WHERE owner=?", (OWNER,)
            ).fetchone()[0]
            == roster["revision"]
        )
        self.now = now
        saved = self.db.execute("SELECT data FROM checkpoint").fetchone()
        self.state = json.loads(saved[0]) if saved else {}
        if (
            self.state
            and self.state["feeds"]
            and (
                not rows
                or rows[-1]["seq"] < self.state["feed_head"]
                or not any(r["goal_id"] in self.state["feeds"] for r in rows)
            )
        ):
            self.state = {}
        if self.state and (
            roster["cycle"] < self.state["cycle"]
            or db.execute("SELECT coalesce(max(seq),0) FROM domain_events").fetchone()[
                0
            ]
            < self.state["domain"]
        ):
            self.state = {}
        self.initial = not self.state
        if self.initial:
            self.state = dict(
                epoch=uuid.uuid4().hex, seq=0, since=now, cycle=roster["cycle"]
            )
            self.db.execute("DELETE FROM events")
        self.state["feed_head"] = rows[-1]["seq"] if rows else 0
        goals = self.feeds(rows)
        self.rewards(db)
        self.domain(db, roster)
        targets = None
        if data["targets"] is not None:
            targets = {
                str(number(t["kind"])): key(t["event_id"]) for t in data["targets"]
            }
            old = self.state.get("targets", {})
            for kind in sorted(old.keys() | targets.keys()):
                if old.get(kind) != targets.get(kind):
                    action = (
                        "removed"
                        if kind not in targets
                        else "changed"
                        if kind in old
                        else "available"
                    )
                    self.emit(
                        "cyberherd.target_" + action,
                        cycle=roster["cycle"],
                        source=targets.get(kind, old.get(kind)),
                        target_kind=int(kind),
                    )
            self.state["targets"] = targets
        self.state["snapshot"] = dict(
            cycle_id=number(roster["cycle"]),
            seats=number(roster["capacity"] - roster["total_members"]),
            members=[key(m["pubkey"]) for m in roster["members"]],
            truncated=roster["next_offset"] is not None,
            targets=targets,
            goals=goals,
        )
        encoded = json.dumps(self.state)
        if saved and saved[0] == encoded:
            return False
        self.db.execute("DELETE FROM events WHERE seq<=?", (self.state["seq"] - KEEP,))
        self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?)", (encoded,))
        return True

    def batch(self):
        return dict(
            epoch=self.state["epoch"],
            head=self.state["seq"],
            since=self.state["since"],
            snapshot=self.state["snapshot"],
            events=[
                json.loads(r[0])
                for r in self.db.execute("SELECT body FROM events ORDER BY seq")
            ],
        )


def main(feed):
    db = reader(CORE if feed else HERD)
    if not feed:
        journal = Journal(STORE)
    previous = None
    while True:
        try:
            if feed:
                rows = export(db)
                if rows != previous:
                    publish(FEEDS, rows)
                    previous = rows
                else:
                    FEEDS.touch()
            else:
                data = view()
                check(abs(time.time() - FEEDS.stat().st_mtime) < 8)
                rows = json.loads(FEEDS.read_bytes())
                db.execute("BEGIN")
                with journal.db:
                    changed = journal.project(db, rows, data, int(time.time()))
                db.rollback()
                if changed or previous is None:
                    publish(PUBLIC, journal.batch())
                    previous = True
                else:
                    PUBLIC.touch()
        except Exception as exc:
            db.rollback()
            previous = None
            print("Projection unavailable", type(exc).__name__, file=sys.stderr)
        time.sleep(2)


if __name__ == "__main__":
    main(sys.argv[1] == "feeds")
