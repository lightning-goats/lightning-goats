"""Shared public vocabulary and argument constraints."""

TYPES = (
    [
        "cyberherd." + s
        for s in (
            "cycle_started",
            "target_available",
            "target_changed",
            "target_removed",
            "seat_opened",
            "member_joined",
            "member_displaced",
            "interaction_credited",
            "interaction_rejected",
        )
    ]
    + [
        "feeding." + s
        for s in (
            "goal_opened",
            "goal_updated",
            "funded",
            "queued",
            "pending_confirmation",
            "confirmed",
        )
    ]
    + ["reward." + s for s in ("allocated", "settled", "skipped", "failed")]
)
ARGS = {
    "after": dict(type="string", pattern="^[0-9a-f]{32}-[0-9]{1,15}$"),
    "limit": dict(type="integer", minimum=1, maximum=100),
    "type": dict(type="string", enum=TYPES),
    "pubkey": dict(type="string", pattern="^[a-f0-9]{64}$"),
}
