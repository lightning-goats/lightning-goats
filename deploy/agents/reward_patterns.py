"""Snapshot only the shipped public announcement formats, never private payout data."""

import json
from pathlib import Path


def build(root):
    catalog = {}
    for name in ("legacy", "delivery"):
        catalog.update(
            json.loads((root / "templates" / f"cyberherd-{name}.json").read_text())
        )
    return {
        key: list(catalog["cyber_herd_" + key].values())
        for key in (
            "treats",
            "no_treats",
            "delivery_failed",
            "unsubmitted",
            "treat_breakdown",
        )
    }


if __name__ == "__main__":
    p = Path(__file__).resolve()
    p.with_name("public_formats.json").write_text(
        json.dumps(build(p.parents[2]), ensure_ascii=False, indent=2) + "\n"
    )
