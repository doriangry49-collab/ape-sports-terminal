"""One-time P0 migration script to quarantine/strip simulated snapshot points from lifecycle_ledger.json.

Usage:
    python scripts/migrate_lifecycle_ledger_p0.py           # Dry-run (reports counts only)
    python scripts/migrate_lifecycle_ledger_p0.py --apply   # Creates dated .bak backup and strips simulated points
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def is_simulated_snapshot(pt: dict[str, Any]) -> bool:
    """Return True if a snapshot point is simulated."""
    if pt.get("source") == "SIMULATED":
        return True
    sid = str(pt.get("snapshot_id", ""))
    return sid.startswith(("snap_t24_", "snap_t2_", "sim_"))


def recompute_movement_from_live(live_pts: list[dict[str, Any]], old_mov: dict[str, Any]) -> dict[str, Any]:
    """Recompute OddsMovementSummary dict strictly from remaining live points."""
    if not live_pts:
        return old_mov

    o_first = float(live_pts[0].get("odds", 0.0))
    o_last = float(live_pts[-1].get("odds", 0.0))
    p_first = float(live_pts[0].get("implied_probability", 0.0))
    p_last = float(live_pts[-1].get("implied_probability", 0.0))

    delta_o = round(o_last - o_first, 4)
    pct_chg = round((delta_o / o_first) * 100.0, 2) if o_first > 0 else 0.0
    delta_p = round(p_last - p_first, 4)

    if abs(pct_chg) >= 5.0:
        direction = "SIGNIFICANT"
        is_sig = True
    elif delta_o < -0.01 and abs(pct_chg) >= 1.0:
        direction = "SHORTENED"
        is_sig = False
    elif delta_o > 0.01 and abs(pct_chg) >= 1.0:
        direction = "DRIFTED"
        is_sig = False
    else:
        direction = "STABLE"
        is_sig = False

    clv_ratio = round(o_first / o_last, 4) if o_last > 0 else 1.0

    return {
        "initial_odds": o_first,
        "latest_odds": o_last,
        "last_prematch_odds": o_last,
        "delta_odds": delta_o,
        "pct_change": pct_chg,
        "initial_implied_prob": p_first,
        "latest_implied_prob": p_last,
        "delta_implied_prob": delta_p,
        "direction": direction,
        "is_significant": is_sig,
        "snapshots_count": len(live_pts),
        "preliminary_clv_ratio": clv_ratio,
        "clv_label": old_mov.get("clv_label", "PRE_CLOSING_LINE_VALUE"),
    }


def migrate_ledger(ledger_path: Path, apply: bool = False) -> dict[str, int]:
    """Strip simulated snapshot points from lifecycle ledger and optionally write atomically."""
    with open(ledger_path, encoding="utf-8") as f:
        ledger: dict[str, Any] = json.load(f)

    total_records = len(ledger)
    total_points_before = 0
    removed_simulated = 0
    kept_live = 0
    records_modified = 0

    for rec in ledger.values():
        timeline = rec.get("snapshots_timeline", [])
        total_points_before += len(timeline)
        live_pts: list[dict[str, Any]] = []
        sim_count_in_rec = 0

        for pt in timeline:
            if is_simulated_snapshot(pt):
                sim_count_in_rec += 1
                removed_simulated += 1
            else:
                pt_copy = dict(pt)
                pt_copy.setdefault("source", "LIVE")
                live_pts.append(pt_copy)
                kept_live += 1

        if sim_count_in_rec > 0 or any("source" not in pt for pt in timeline):
            records_modified += 1
            rec["snapshots_timeline"] = live_pts
            rec["movement"] = recompute_movement_from_live(live_pts, rec.get("movement", {}))
            if len(live_pts) <= 1 and rec.get("lifecycle_state") == "SNAPSHOT_TRACKED":
                rec["lifecycle_state"] = "PREDICTED"

    stats = {
        "total_records": total_records,
        "total_points_before": total_points_before,
        "removed_simulated": removed_simulated,
        "kept_live": kept_live,
        "records_modified": records_modified,
    }

    if apply:
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        bak_path = ledger_path.with_name(f"{ledger_path.name}.bak.{stamp}")
        shutil.copy2(ledger_path, bak_path)

        tmp_path = ledger_path.with_name(f"{ledger_path.name}.tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(ledger, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, ledger_path)
        print(f"[+] Backup created: {bak_path}")
        print(f"[+] Migrated ledger written atomically: {ledger_path}")

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="P0 Migration: Strip simulated snapshots from lifecycle_ledger.json")
    parser.add_argument(
        "--ledger",
        default="artifacts/odds/TASK-021-movement/lifecycle_ledger.json",
        help="Path to lifecycle_ledger.json",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes (creates dated .bak backup first). Without --apply, runs dry-run.",
    )
    args = parser.parse_args()

    ledger_path = _PROJECT_ROOT / args.ledger
    if not ledger_path.exists():
        raise FileNotFoundError(f"Ledger not found: {ledger_path}")

    mode = "APPLY" if args.apply else "DRY-RUN"
    stats = migrate_ledger(ledger_path, apply=args.apply)
    print(f"[{mode}] Migration Summary:")
    for k, v in stats.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
