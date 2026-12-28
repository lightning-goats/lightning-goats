"""Bounded, public observations. No accounts, signing, callbacks or per-request I/O."""

import hashlib
import json
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

import nostr_sdk as ns

OWNER = "669ebbcccf409ee0467a33660ae88fd17e5379e646e41d7c236ff4963f3c36b6"
BASE = "https://lightning-goats.com"
ROSTER = BASE + "/api/v1/cyberherd"
STATUS = BASE + "/agents/v1/status"
OVERLAY = "wss://lightning-goats.com/ws/overlay?version=1"
DISCOVERY = "/.well-known/lnurlp/herd"
HEX = "^[a-f0-9]{64}$"
MAX = 9007199254740991
lock = threading.RLock()
latest = discovery = None
observed, notices, rewards = OrderedDict(), OrderedDict(), OrderedDict()


def iso(ts=None):
    return datetime.fromtimestamp(
        time.time() if ts is None else ts, timezone.utc
    ).isoformat(timespec="seconds")


def natural(n, bound=MAX):
    return type(n) is int and 0 <= n <= bound


def cache(table, key, row, size=512):
    with lock:
        table.setdefault(key, row)
        while len(table) > size:
            table.popitem(last=False)


def envelope(ref, state, coverage, sources, freshness="unknown", **data):
    return dict(
        schema_version="1.0",
        reference=ref,
        observed_at=iso(),
        state=state,
        coverage=coverage,
        freshness=freshness,
        sources=sources,
        **data,
    )


def capture(raw, mirror):
    """Keep the original roster revision together. Never retain profile fields."""
    global latest
    if not raw:
        latest = None
        return
    latest = _project(raw, mirror)


def _project(raw, mirror):
    try:
        r = raw["roster"]
        if not all(
            natural(r[k]) for k in ("cycle", "revision", "cycle_start")
        ) or not natural(r["member_percent"], 100):
            return
        if (
            r["cycle_start"] > mirror["generated_at"]
            or mirror["generated_at"] > time.time() + 5
        ):
            return
        rows = []
        for item, m in zip(r["members"], mirror["members"]):
            a = item["awards"]
            if not all(
                type(x) is bool
                for x in (a["like"], a["repost"], item["share_eligible"])
            ):
                return
            if not re.fullmatch(r"[0-9]{1,20}", m["amount_sats"]) or not all(
                re.fullmatch(r"[0-9]{1,22}(?:[.][0-9]{1,6})?", m[k])
                for k in ("points", "share_percent")
            ):
                return
            rows.append(
                dict(
                    m,
                    like=a["like"],
                    repost=a["repost"],
                    share_eligible=item["share_eligible"],
                )
            )
        if len(rows) > r["total_members"] or len({m["pubkey"] for m in rows}) != len(
            rows
        ):
            return
        return dict(
            mirror,
            members=rows,
            cycle=r["cycle"],
            revision=r["revision"],
            cycle_start=iso(r["cycle_start"]),
            member_percent=r["member_percent"],
        )
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return


def current():
    r = latest
    if not r:
        return None, "unavailable"
    if not -5 <= time.time() - r["generated_at"] <= 30:
        return None, "stale"
    return r, "fresh"


def member(snapshot, pubkey):
    r, freshness = current()
    goal = snapshot()
    m = next((x for x in r["members"] if x["pubkey"] == pubkey), None) if r else None
    full_page = bool(r and len(r["members"]) == r["total_members"])
    membership = "active" if m else "absent" if full_page else "unknown"
    entry = None
    if full_page:
        entry = r["minimum_sats"]
        if r["total_members"] == r["capacity"]:
            entry = max(entry, 1 + min(int(x["amount_sats"]) for x in r["members"]))
    if entry is not None and entry > MAX:
        entry = None
    reason = (
        "roster_" + freshness
        if r is None
        else "no_valid_payout_address_on_roster"
        if m and not m["share_eligible"]
        else "not_on_roster"
        if membership == "absent"
        else "incomplete_roster"
        if not m
        else None
    )
    meta = (
        {
            k: r[k]
            for k in (
                "cycle",
                "revision",
                "cycle_start",
                "capacity",
                "total_members",
                "minimum_sats",
                "member_percent",
                "availability",
            )
        }
        if r
        else None
    )
    return envelope(
        "member:" + pubkey,
        membership if r else freshness,
        "independently_sampled_public_roster_and_goal",
        [ROSTER, STATUS],
        freshness,
        pubkey=pubkey,
        roster=meta,
        roster_observed_at=iso(r["generated_at"]) if r else None,
        next_reset_at=None,
        member=m,
        reason=reason,
        challenger_minimum_sats=entry,
        targets=r["targets"] if r and r["targets_known"] else None,
        feeding=goal,
        allocation="provisional_only",
        retention="lowest_credited_zap_sats",
        feeding_freshness="fresh" if goal.get("observed_at") else "unavailable",
        next_reset_reason="schedule_not_public",
        lowest_zap_sats=min(
            (x["amount_sats"] for x in r["members"]), key=int, default=None
        )
        if full_page
        else None,
    )


# social.accept calls this only after signature verification and target filtering.
def reaction(e, target):
    if e["kind"] not in (6, 7, 16) or not re.fullmatch(HEX, target):
        return
    key = e["pubkey"]
    # Exact serialization used by cyberherd::conversation::identity and ingress::hash.
    raw = json.dumps([OWNER, key, "nostr:" + e["id"]], separators=(",", ":")).encode()
    cache(
        observed,
        e["id"],
        dict(
            author=key,
            kind=e["kind"],
            target=target,
            created_at=iso(e["created_at"]),
            seen_at=iso(),
            message_id=hashlib.sha256(raw).hexdigest(),
        ),
    )


CATEGORIES = {
    "kind_6_repost": ("joined", 3),
    "kind_7_reaction": ("joined", 1),
    "existing_member_repost": ("social_awarded", 3),
    "existing_member_reaction": ("social_awarded", 1),
    "repost_displaces": ("displaced_incumbent", 3),
    "kind_6_headbutt_failure": ("herd_full", 0),
    "kind_7_headbutt_failure": ("herd_full", 0),
    "cyber_herd_missing_payout_address": ("missing_payout_address", 0),
    "cyber_herd_unadmitted": ("unadmitted", 0),
}


def overlay(event):
    if (
        event.get("source_type") != "cyberherd_message"
        or event.get("type") == "event_skipped"
    ):
        return
    cat = event.get("category")
    ref = event.get("message_id")
    if (
        not isinstance(cat, str)
        or cat not in CATEGORIES
        or not isinstance(ref, str)
        or not re.fullmatch(HEX, ref)
    ):
        return
    cards = event.get("interaction_cards") or {}
    if not isinstance(cards, dict):
        return
    roster = cards.get("roster", {})
    if not isinstance(roster, dict):
        return
    if roster and roster.get("owner") != OWNER:
        return
    cycle = roster.get("cycle")
    cache(
        notices,
        ref,
        dict(
            category=cat,
            cycle=cycle if natural(cycle) else None,
            key=cards.get("member"),
            seen_at=iso(),
        ),
    )


def interaction(event_id):
    with lock:
        e = observed.get(event_id)
        receipt = notices.get(e["message_id"]) if e else None
    out = envelope(
        "nostr:" + event_id,
        "observed" if e else "unknown",
        "recent_verified_reactions_and_exact_public_overlay_matches",
        ["nostr:" + event_id] if e else [],
        "historical" if e else "unknown",
        event_id=event_id,
        author=None,
        kind=None,
        target=None,
        created_at=None,
        seen_at=None,
        cycle=None,
        points_credited=None,
        membership_outcome=None,
        reason=None,
        acknowledgement=None,
        processing="unknown",
        evidence_status="verified_signature" if e else "missing",
    )
    if not e:
        return out
    out.update({k: v for k, v in e.items() if k != "message_id"})
    if not receipt or receipt["key"] not in (None, e["author"]):
        return out
    outcome, award = CATEGORIES[receipt["category"]]
    if award and (
        (award == 1) != (e["kind"] == 7)
        or receipt["key"] != e["author"]
        or receipt["cycle"] is None
    ):
        return out
    state = "credited" if award else "rejected"
    out.update(
        state=state,
        processing=state,
        evidence_status="verified_signature_and_project_ack",
        cycle=receipt["cycle"],
        points_credited=award,
        membership_outcome=outcome if award else "not_admitted",
        reason=None if award else outcome,
        acknowledgement=dict(
            message_id=e["message_id"],
            observed_at=receipt["seen_at"],
            category=receipt["category"],
        ),
    )
    out["sources"].append(OVERLAY)
    return out


# Only exact project-signed public announcements. The public text is never
# returned or used to authorise anything. A notice is not a proof of payment.
FORMATS = json.loads(Path(__file__).with_name("public_formats.json").read_text())
REWARD_STATES = {
    "treats": ("announced", None),
    "no_treats": ("skipped", "share_too_small"),
    "delivery_failed": ("failed", "delivery_not_confirmed"),
    "unsubmitted": ("skipped", "unsubmitted"),
}


def pattern(template):
    s = re.escape(template.strip().replace("{new_amount:g}", "{new_amount}"))
    for key in (
        "new_amount",
        "total_points",
        "zap_sats",
        "like_points",
        "repost_points",
        "zap_points",
        "share_percent",
    ):
        s = s.replace(
            re.escape("{" + key + "}"), rf"(?P<{key}>[0-9]{{1,16}}(?:[.][0-9]{{1,6}})?)"
        )
    return re.compile(
        s.replace(re.escape("{name}"), r"(?P<name>nostr:npub1[a-z0-9]{58})")
    )


BASE_PATTERNS = [(k, pattern(v)) for k in REWARD_STATES for v in FORMATS[k]]
DETAILS = [pattern(v) for v in FORMATS["treat_breakdown"]]


def public_notice(event):
    if event["pubkey"] != OWNER or event["kind"] not in (1, 1311):
        return
    tags = event["tags"]
    keys = [t[1] for t in tags if len(t) > 1 and t[0] == "p"]
    if (
        len(keys) != 1
        or not re.fullmatch(HEX, keys[0])
        or ["t", "CyberHerd"] not in tags
    ):
        return
    key = keys[0]
    content = event["content"].strip()
    detail = None
    base, _, tail = content.rpartition("\n\n")
    for spec in DETAILS:
        detail = spec.fullmatch(tail)
        if detail:
            content = base
            break
    for category, spec in BASE_PATTERNS:
        hit = spec.fullmatch(content)
        if not hit:
            continue
        if hit["name"] != "nostr:" + ns.PublicKey.parse(key).to_bech32():
            return
        net = hit.groupdict().get("new_amount")
        if net is not None and (not net.isdigit() or not 0 < int(net) <= MAX):
            return
        state, reason = REWARD_STATES[category]
        cache(
            rewards,
            event["id"],
            dict(
                pubkey=key,
                evidence_id=event["id"],
                published_at=iso(event["created_at"]),
                observed_at=iso(),
                settlement_state=state,
                reason=reason,
                cycle=None,
                goal_id=None,
                allocation_ref=None,
                eligible=None,
                frozen_points=detail["total_points"] if detail else None,
                share_percent=detail["share_percent"] if detail else None,
                gross_sats=None,
                fee_sats=None,
                announced_net_sats=int(net) if net else None,
                credited_sats=None,
                wallet_credit="unknown",
            ),
            256,
        )
        return


def history(pubkey, cycle=None, cursor=None):
    with lock:
        rows = sorted(
            (x for x in rewards.values() if x["pubkey"] == pubkey),
            key=lambda x: (x["published_at"], x["evidence_id"]),
            reverse=True,
        )
    unlinked = any(x["cycle"] is None for x in rows)
    if cycle is not None:
        rows = [x for x in rows if x["cycle"] == cycle]
    invalid = False
    if cursor:
        pos = next((i for i, x in enumerate(rows) if x["evidence_id"] == cursor), None)
        invalid = pos is None
        rows = [] if invalid else rows[pos + 1 :]
    page = rows[:10]
    reason = (
        "cursor_not_in_window"
        if invalid
        else "cycle_not_public"
        if cycle is not None and unlinked
        else "no_matching_public_evidence"
        if not page
        else None
    )
    return envelope(
        "rewards:" + pubkey,
        "invalid_cursor" if invalid else "observed" if page else "unknown",
        "partial_signed_announcements_may_repeat_across_relays_or_threads",
        ["nostr:" + x["evidence_id"] for x in page],
        "historical" if page else "unknown",
        pubkey=pubkey,
        cycle=cycle,
        items=page,
        next_cursor=page[-1]["evidence_id"] if len(rows) > 10 else None,
        reason=reason,
        wallet_reconciliation_required=True,
        evidence_status="verified_project_signatures" if page else "missing",
    )


def confirmation(event, goal_id, stamp):
    # Add only public confirmation fields to the existing 20-row observation file.
    return dict(
        goal_id=goal_id,
        observed_at=stamp,
        threshold_sats=event["threshold_sats"]
        if natural(event.get("threshold_sats"))
        else None,
        seq=event["seq"] if natural(event.get("seq")) else None,
    )


def feeding(snapshot, records, connected, goal_id):
    row = next((x for x in records if x["goal_id"] == goal_id), None)
    live = snapshot()
    c = live.get("cycle")
    matching = bool(c and c["goal_id"] == goal_id)
    amount = row.get("threshold_sats") if row else None
    funding = (
        "confirmed_debit"
        if amount is not None
        else "observed_progress"
        if matching
        else "unknown"
    )
    return envelope(
        "goal:" + goal_id,
        "confirmed" if row else "observed" if matching else "unknown",
        "current_goal_and_last_20_overlay_confirmations_with_possible_gaps",
        [STATUS, BASE + "/agents/v1/feedings/" + goal_id, OVERLAY],
        "historical" if row else "fresh" if matching else "unknown",
        goal_id=goal_id,
        connected_since=connected,
        progress=c if matching else None,
        progress_at=live.get("observed_at") if matching else None,
        funding=funding,
        debited_sats=amount,
        eligible_real_sats=None,
        dispenser="confirmed" if row else "unknown",
        confirmation_seen_at=row["observed_at"] if row else None,
        overlay_seq=row.get("seq") if row else None,
        allocation="unknown",
        allocation_ref=None,
        consumption="unobserved",
        payer_attribution="unavailable",
        progress_state=live["state"]
        if matching
        else "unavailable"
        if live["state"] == "unavailable"
        else "unknown",
        evidence_status="confirmed_overlay"
        if row
        else "status_only"
        if matching
        else "missing",
    )


# Generated by the viewer's encodeLnurl(BASE + DISCOVERY). No caller-selected host.
LNURL = "lnurl1dp68gurn8ghj7mrfva58gmnfdenj6em0v968xtnrdakj7tnhv4kxctttdehhwm30d3h82unvwqhksetjvslh78d5"


def set_discovery(d):
    global discovery
    discovery = None
    low, high = d.get("minSendable"), d.get("maxSendable")
    if (
        d.get("tag") == "payRequest"
        and d.get("allowsNostr") is True
        and d.get("nostrPubkey") == OWNER
        and d.get("callback") == BASE + "/lnurlp/herd/callback"
        and natural(low)
        and natural(high)
        and 0 < low <= high
    ):
        discovery = (time.monotonic(), iso(), low, high)


def refresh_discovery(fetch):
    global discovery
    while True:
        try:
            set_discovery(fetch("lightning-goats.com", DISCOVERY))
        except Exception:
            discovery = None
        time.sleep(120)


def zap(snapshot, relays, event_id, amount_sats):
    r, freshness = current()
    g = snapshot()
    limits = discovery
    msat = amount_sats * 1000
    out = envelope(
        "zap-template:" + event_id + ":" + str(amount_sats),
        "unavailable",
        "current_project_targets_and_fixed_herd_discovery",
        [ROSTER, STATUS, BASE + DISCOVERY],
        freshness,
        event_id=event_id,
        amount_sats=amount_sats,
        amount_msat=msat,
        recipient=OWNER,
        lightning_address="herd@lightning-goats.com",
        relays=relays,
        cycle=r["cycle"] if r else None,
        roster_observed_at=iso(r["generated_at"]) if r else None,
        goal_id=(g.get("cycle") or {}).get("goal_id"),
        goal_state=g["state"],
        minimum_sats=r["minimum_sats"] if r else None,
        minimum_msat=None,
        maximum_msat=None,
        discovery_at=None,
        event=None,
        reason=None,
        limitation="local_authorization_and_invoice_verification_required_no_seat_or_reward_guarantee",
    )

    def stop(reason, state="unavailable"):
        out.update(state=state, reason=reason)
        return out

    if not r:
        return stop("roster_" + freshness, freshness)
    if r["availability"] != "ready" or not r["targets_known"]:
        return stop("targets_unavailable")
    target = next((x for x in r["targets"] if x["event_id"] == event_id), None)
    if not target:
        return stop("not_current_target", "rejected")
    if not limits or not 0 <= time.monotonic() - limits[0] <= 180:
        return stop("discovery_unavailable" if not limits else "discovery_stale")
    _, stamp, low, high = limits
    out.update(discovery_at=stamp, minimum_msat=low, maximum_msat=high)
    if not low <= msat <= high:
        return stop("outside_discovery_range", "rejected")
    tags = [
        ["relays", *relays],
        ["amount", str(msat)],
        ["lnurl", LNURL],
        ["p", OWNER],
        ["e", event_id],
        ["k", str(target["kind"])],
        ["client", "Lightning Goats Agent"],
        ["bot", "true"],
    ]
    if target["kind"] == 30311:
        coord = target["coordinate"]
        if not coord or not re.fullmatch(
            r"30311:[0-9a-f]{64}:[^\s\x00-\x1f]{1,512}", coord
        ):
            return stop("invalid_coordinate")
        tags.append(["a", coord])
    out.update(
        state="unsigned",
        event=dict(kind=9734, created_at=int(time.time()), tags=tags, content=""),
        reason="below_entry_minimum" if amount_sats < r["minimum_sats"] else None,
    )
    return out
