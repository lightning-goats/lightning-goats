"""JSON Schema for evidence version 1. Changes are additive to the original catalog."""

from evidence import HEX, MAX

S = {"type": "string"}
N = {"type": "integer", "minimum": 0, "maximum": MAX}
B = {"type": "boolean"}
K = dict(S, pattern=HEX)
G = dict(S, pattern="^[0-9a-f]{24}$")
T = dict(S, format="date-time")


def maybe(x):
    return {"anyOf": [x, {"type": "null"}]}


def array(x, n):
    return dict(type="array", items=x, maxItems=n)


def obj(**props):
    return dict(
        type="object",
        properties=props,
        required=list(props),
        additionalProperties=False,
    )


def common(states, **fields):
    return obj(
        schema_version=dict(S, const="1.0"),
        reference=S,
        observed_at=T,
        state=dict(S, enum=states.split()),
        coverage=S,
        freshness=dict(
            S, enum=["fresh", "stale", "unavailable", "historical", "unknown"]
        ),
        sources=array(S, 10),
        **fields,
    )


cycle = obj(goal_id=G, target_sats=N, credited_sats=N, remaining_sats=N)
feed = obj(state=S, cycle=maybe(cycle), observed_at=T, queued_count=N, funded_count=N)
feed["required"] = ["state", "cycle"]
row = obj(
    pubkey=K,
    rank=N,
    amount_sats=S,
    points=S,
    share_percent=S,
    like=B,
    repost=B,
    share_eligible=B,
)
target = obj(event_id=K, kind=N, author=K, coordinate=maybe(S))
reward = obj(
    pubkey=K,
    evidence_id=K,
    published_at=T,
    observed_at=T,
    settlement_state=S,
    reason=maybe(S),
    cycle=maybe(N),
    goal_id=maybe(G),
    allocation_ref=maybe(S),
    eligible=maybe(B),
    frozen_points=maybe(S),
    share_percent=maybe(S),
    gross_sats=maybe(N),
    fee_sats=maybe(N),
    announced_net_sats=maybe(N),
    credited_sats=maybe(N),
    wallet_credit=S,
)
outputs = {
    "get_cyberherd_member_state": common(
        "active absent unknown unavailable stale",
        pubkey=K,
        roster=maybe(
            obj(
                cycle=N,
                revision=N,
                cycle_start=T,
                capacity=N,
                total_members=N,
                minimum_sats=N,
                member_percent=N,
                availability=S,
            )
        ),
        roster_observed_at=maybe(T),
        next_reset_at=maybe(T),
        member=maybe(row),
        reason=maybe(S),
        challenger_minimum_sats=maybe(N),
        targets=maybe(array(target, 3)),
        feeding=feed,
        allocation=S,
        retention=S,
        feeding_freshness=S,
        next_reset_reason=S,
        lowest_zap_sats=maybe(S),
    ),
    "get_interaction_result": common(
        "observed pending credited rejected duplicate unknown",
        event_id=K,
        author=maybe(K),
        kind=maybe(N),
        target=maybe(K),
        created_at=maybe(T),
        seen_at=maybe(T),
        cycle=maybe(N),
        points_credited=maybe(N),
        membership_outcome=maybe(S),
        reason=maybe(S),
        processing=S,
        evidence_status=S,
        acknowledgement=maybe(obj(message_id=K, observed_at=T, category=S)),
    ),
    "get_cyberherd_rewards": common(
        "observed unknown invalid_cursor",
        pubkey=K,
        cycle=maybe(N),
        items=array(reward, 10),
        next_cursor=maybe(K),
        reason=maybe(S),
        wallet_reconciliation_required=B,
        evidence_status=S,
    ),
    "get_feeding_evidence": common(
        "confirmed observed unknown",
        goal_id=G,
        connected_since=maybe(T),
        progress=maybe(cycle),
        progress_at=maybe(T),
        funding=S,
        debited_sats=maybe(N),
        eligible_real_sats=maybe(N),
        dispenser=S,
        confirmation_seen_at=maybe(T),
        overlay_seq=maybe(N),
        allocation=S,
        allocation_ref=maybe(S),
        consumption=S,
        payer_attribution=S,
        progress_state=S,
        evidence_status=S,
    ),
    "prepare_zap": common(
        "unavailable stale rejected unsigned",
        event_id=K,
        amount_sats=N,
        amount_msat=N,
        recipient=K,
        lightning_address=S,
        relays=array(S, 8),
        cycle=maybe(N),
        roster_observed_at=maybe(T),
        goal_id=maybe(G),
        goal_state=S,
        minimum_sats=maybe(N),
        minimum_msat=maybe(N),
        maximum_msat=maybe(N),
        discovery_at=maybe(T),
        event=maybe(
            obj(
                kind=dict(N, const=9734),
                created_at=N,
                tags=array(array(S, 9), 10),
                content=dict(S, const=""),
            )
        ),
        reason=maybe(S),
        limitation=S,
    ),
}
