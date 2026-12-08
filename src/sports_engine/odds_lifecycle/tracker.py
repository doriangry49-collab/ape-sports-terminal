"""TASK-021: Multi-Snapshot Odds Tracker & Prediction Lifecycle Engine.

Tracks the full temporal lifecycle of predictions:
1. Captures and links multiple pre-match odds snapshots across time.
2. Computes line movements (delta, pct_change, SHORTENED, DRIFTED, STABLE).
3. Evaluates preliminary Closing Line Value (CLV ratio: initial_odds / last_prematch_odds).
4. Strictly distinguishes LAST_PREMATCH_SNAPSHOT from official closing odds (no synthetic claims).
5. Maintains idempotent lifecycle ledger and generates performance-ready metadata.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from sports_engine.adapters.propline_adapter import normalize_propline_event
from sports_engine.adapters.schema import NormalizedOddsRecord
from sports_engine.odds_lifecycle.domain import (
    AdapterError,
    KickoffProximity,
    LedgerCorruptError,
    LifecycleState,
    MovementDirection,
    OddsMovementSummary,
    SelectionLifecycleRecord,
    SnapshotPoint,
    calculate_kickoff_proximity,
    compute_devig_clv,
    parse_aware_utc,
)
from sports_engine.storage.historical_odds_archive import (
    HistoricalOddsArchive,
    HistoricalOddsRecord,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def make_lifecycle_id(event_id: str, market: str, selection: str, bookmaker: str) -> str:
    """Generate deterministic ID for a specific selection lifecycle."""
    raw = f"{event_id}|{market}|{selection}|{bookmaker}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


class OddsLifecycleTracker:
    """Manages multi-snapshot odds tracking and prediction lifecycles."""

    def __init__(
        self,
        predictions_path: Path | None = None,
        movement_dir: Path | None = None,
        propline_key: str | None = None,
    ):
        self.predictions_path = predictions_path or (
            PROJECT_ROOT / "artifacts" / "predictions" / "TASK-019" / "predictions.json"
        )
        self.movement_dir = movement_dir or (PROJECT_ROOT / "artifacts" / "odds" / "TASK-021-movement")
        self.movement_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir = self.movement_dir / "snapshots"
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.movement_dir / "lifecycle_ledger.json"
        self.propline_key = propline_key or os.getenv("PROPLINE_KEY")
        self.ledger: dict[str, dict[str, Any]] = self._load_ledger()
        self.archive = HistoricalOddsArchive(PROJECT_ROOT / "artifacts" / "odds" / "historical")

    def _load_ledger(self) -> dict[str, dict[str, Any]]:
        if not self.ledger_path.exists():
            return {}
        try:
            with open(self.ledger_path, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            raise LedgerCorruptError(f"Corrupt lifecycle ledger {self.ledger_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise LedgerCorruptError(f"Corrupt lifecycle ledger {self.ledger_path}: expected JSON object")
        return data

    def _save_ledger(self) -> None:
        if self.ledger_path.exists():
            bak_path = self.ledger_path.with_suffix(self.ledger_path.suffix + ".bak")
            shutil.copy2(self.ledger_path, bak_path)
        tmp_path = self.ledger_path.with_suffix(self.ledger_path.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self.ledger, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, self.ledger_path)

    def capture_live_odds_for_predicted_events(
        self,
        predicted_fixtures: list[dict[str, Any]],
        captured_at: datetime,
        max_fixtures: int | None = 10,
    ) -> tuple[list[NormalizedOddsRecord], dict[str, int]]:
        """Fetch fresh live odds specifically for active predicted fixtures."""
        if not self.propline_key:
            raise AdapterError("PROPLINE_KEY is missing; cannot capture live odds.")

        fresh_records: list[NormalizedOddsRecord] = []
        headers = {"x-api-key": self.propline_key}
        target_fixtures = predicted_fixtures[:max_fixtures] if max_fixtures is not None else predicted_fixtures
        capture_report: dict[str, int] = {
            "requested": 0,
            "ok": 0,
            "http_errors": 0,
            "exceptions": 0,
            "skipped_non_numeric": 0,
            "skipped_unknown_league": 0,
            "total_fixtures": len(predicted_fixtures),
            "truncated_to": len(target_fixtures),
        }

        with httpx.Client(timeout=15.0) as client:
            for p in target_fixtures:
                eid = p.get("event_id", "")
                comp = p.get("competition", "")
                if "Premier" in comp:
                    sport_key = "soccer_epl"
                elif "Süper" in comp or "Super Lig" in comp:
                    sport_key = "soccer_turkey_super_lig"
                else:
                    capture_report["skipped_unknown_league"] += 1
                    continue

                h_team = p.get("home_team", "")
                a_team = p.get("away_team", "")
                commence = p.get("kickoff")

                # Extract raw numeric source ID if available in event_id
                source_id = eid.split("_")[-1] if "_" in eid else eid
                if not source_id.isdigit():
                    capture_report["skipped_non_numeric"] += 1
                    continue

                capture_report["requested"] += 1
                try:
                    r = client.get(
                        f"https://api.prop-line.com/v1/sports/{sport_key}/events/{source_id}/odds",
                        headers=headers,
                        params={"markets": "h2h,totals,correct_score", "regions": "eu,us"},
                    )
                    if r.status_code == 200:
                        d_odds = r.json()
                        d_odds["id"] = source_id
                        d_odds["home_team"] = h_team
                        d_odds["away_team"] = a_team
                        d_odds["commence_time"] = commence
                        norm_res = normalize_propline_event(
                            d_odds, sport_key, comp, "International", captured_at
                        )
                        fresh_records.extend(norm_res.accepted)
                        capture_report["ok"] += 1
                    else:
                        capture_report["http_errors"] += 1
                except Exception:
                    capture_report["exceptions"] += 1

        return fresh_records, capture_report

    def track_lifecycle(
        self,
        fresh_odds_records: list[NormalizedOddsRecord] | None = None,
        simulated_time_series: dict[str, list[dict[str, Any]]] | None = None,
        now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        """Execute lifecycle tracking across active predictions."""
        now = now_dt or datetime.now(UTC)
        now_iso = now.isoformat()
        snapshot_id = f"snapshot_{now.strftime('%Y%m%d_%H%M%S')}"

        if not self.predictions_path.exists():
            raise FileNotFoundError(f"Prediction file not found: {self.predictions_path}")

        with open(self.predictions_path, encoding="utf-8") as f:
            pred_payload = json.load(f)

        predictions_list = pred_payload.get("predictions", [])

        # Index fresh odds if available: (event_id, market, selection, bookmaker) -> odds
        fresh_odds_index: dict[tuple[str, str, str, str], float] = {}
        if fresh_odds_records:
            for r in fresh_odds_records:
                fresh_odds_index[(r.event_id, r.market, r.selection, r.bookmaker)] = r.odds_decimal
        matched_fresh_keys: set[tuple[str, str, str, str]] = set()
        invalid_odds_count = 0

        updated_records: list[SelectionLifecycleRecord] = []
        hist_records_to_archive: list[HistoricalOddsRecord] = []

        for p in predictions_list:
            eid = p.get("event_id", "")
            fixture = p.get("fixture", "")
            comp = p.get("competition", "")
            kickoff = p.get("kickoff", "")
            selections = p.get("selections", [])

            for sel in selections:
                mkt = sel.get("market", "")
                sel_name = sel.get("selection", "")
                bm = sel.get("bookmaker", "")
                raw_odds = sel.get("bookmaker_odds")
                try:
                    init_odds = float(raw_odds) if raw_odds is not None else float("nan")
                except (TypeError, ValueError):
                    init_odds = float("nan")

                m_prob = float(sel.get("model_probability", 0.0))
                m_fair = float(sel.get("model_fair_odds", 0.0))
                m_ev = float(sel.get("expected_value_percent", 0.0))

                lid = make_lifecycle_id(eid, mkt, sel_name, bm)
                existing = self.ledger.get(lid)

                current_prox = calculate_kickoff_proximity(kickoff, now)

                if math.isnan(init_odds) or math.isinf(init_odds) or init_odds <= 1.0:
                    invalid_odds_count += 1
                    rec = SelectionLifecycleRecord(
                        lifecycle_id=lid,
                        event_id=eid,
                        fixture=fixture,
                        competition=comp,
                        kickoff=kickoff,
                        market=mkt,
                        selection=sel_name,
                        bookmaker=bm,
                        model_probability=m_prob,
                        model_fair_odds=m_fair,
                        model_ev_percent=m_ev,
                        lifecycle_state=LifecycleState.INVALID_ODDS,
                        kickoff_proximity=current_prox,
                        movement=None,
                        snapshots_timeline=[],
                        last_updated=now_iso,
                    )
                    updated_records.append(rec)
                    self.ledger[lid] = asdict(rec)
                    continue

                # Initialize or retrieve timeline
                timeline: list[SnapshotPoint] = []
                missing_pred_ts = False
                if existing and "snapshots_timeline" in existing and existing["snapshots_timeline"]:
                    for pt in existing["snapshots_timeline"]:
                        timeline.append(
                            SnapshotPoint(
                                snapshot_id=pt["snapshot_id"],
                                timestamp=pt["timestamp"],
                                odds=float(pt["odds"]),
                                implied_probability=float(pt["implied_probability"]),
                                proximity=KickoffProximity(pt["proximity"]),
                                source=pt.get("source", "LIVE"),
                            )
                        )
                else:
                    # Initial prediction snapshot point: require explicit prediction_timestamp (fail-closed)
                    init_ts = sel.get("prediction_timestamp")
                    if not isinstance(init_ts, str) or not init_ts.strip():
                        missing_pred_ts = True
                    else:
                        init_prox = calculate_kickoff_proximity(kickoff, parse_aware_utc(init_ts))
                        timeline.append(
                            SnapshotPoint(
                                snapshot_id=f"init_{eid[:12]}",
                                timestamp=init_ts,
                                odds=init_odds,
                                implied_probability=round(1.0 / init_odds, 4),
                                proximity=init_prox,
                                source="LIVE",
                            )
                        )

                if missing_pred_ts:
                    rec = SelectionLifecycleRecord(
                        lifecycle_id=lid,
                        event_id=eid,
                        fixture=fixture,
                        competition=comp,
                        kickoff=kickoff,
                        market=mkt,
                        selection=sel_name,
                        bookmaker=bm,
                        model_probability=m_prob,
                        model_fair_odds=m_fair,
                        model_ev_percent=m_ev,
                        lifecycle_state=LifecycleState.MISSING_PREDICTION_TIMESTAMP,
                        kickoff_proximity=current_prox,
                        movement=None,
                        snapshots_timeline=[],
                        last_updated=now_iso,
                    )
                    updated_records.append(rec)
                    self.ledger[lid] = asdict(rec)
                    continue

                # Check if simulated time series provided
                sim_points = simulated_time_series.get(lid, []) if simulated_time_series else []
                for sp in sim_points:
                    s_ts = sp["timestamp"]
                    s_odds = float(sp["odds"])
                    s_prox = calculate_kickoff_proximity(kickoff, parse_aware_utc(s_ts))
                    timeline.append(
                        SnapshotPoint(
                            snapshot_id=sp.get("snapshot_id", f"sim_{s_ts[:19]}"),
                            timestamp=s_ts,
                            odds=s_odds,
                            implied_probability=round(1.0 / s_odds, 4) if s_odds > 0 else 0.0,
                            proximity=s_prox,
                            source=sp.get("source", "SIMULATED"),
                        )
                    )

                # Check if fresh live odds captured
                fresh_key = (eid, mkt, sel_name, bm)
                fresh_odds = fresh_odds_index.get(fresh_key)
                if fresh_odds and fresh_odds > 1.0:
                    matched_fresh_keys.add(fresh_key)
                    f_prox = calculate_kickoff_proximity(kickoff, now)
                    timeline.append(
                        SnapshotPoint(
                            snapshot_id=snapshot_id,
                            timestamp=now_iso,
                            odds=fresh_odds,
                            implied_probability=round(1.0 / fresh_odds, 4),
                            proximity=f_prox,
                            source="LIVE",
                        )
                    )

                # Deduplicate snapshots by (snapshot_id, source) and (timestamp, odds, source)
                deduped_timeline: list[SnapshotPoint] = []
                seen_id_keys: set[tuple[str, str]] = set()
                seen_val_keys: set[tuple[str, float, str]] = set()
                for pt in timeline:
                    id_key = (pt.snapshot_id, pt.source)
                    val_key = (pt.timestamp, pt.odds, pt.source)
                    if pt.snapshot_id and id_key in seen_id_keys:
                        continue
                    if val_key in seen_val_keys:
                        continue
                    if pt.snapshot_id:
                        seen_id_keys.add(id_key)
                    seen_val_keys.add(val_key)
                    deduped_timeline.append(pt)
                timeline = deduped_timeline

                # Sort timeline chronologically using tz-aware UTC datetimes
                timeline.sort(key=lambda x: parse_aware_utc(x.timestamp))

                # Compute line movement strictly from prematch snapshots
                prematch = [
                    pt
                    for pt in timeline
                    if pt.proximity not in (KickoffProximity.POST_KICKOFF, KickoffProximity.UNKNOWN)
                ]

                if not prematch:
                    movement = None
                    state = (
                        LifecycleState.KICKOFF_PASSED
                        if current_prox == KickoffProximity.POST_KICKOFF
                        else LifecycleState.PREDICTED
                    )
                else:
                    o_first = prematch[0].odds
                    o_last_prematch = prematch[-1].odds
                    p_first = prematch[0].implied_probability
                    p_last_prematch = prematch[-1].implied_probability

                    delta_o = round(o_last_prematch - o_first, 4)
                    pct_chg = round((delta_o / o_first) * 100.0, 2) if o_first > 0 else 0.0
                    delta_p = round(p_last_prematch - p_first, 4)

                    if abs(pct_chg) >= 5.0:
                        direction = MovementDirection.SIGNIFICANT_MOVE
                        is_sig = True
                    elif delta_o < -0.01 and abs(pct_chg) >= 1.0:
                        direction = MovementDirection.SHORTENED
                        is_sig = False
                    elif delta_o > 0.01 and abs(pct_chg) >= 1.0:
                        direction = MovementDirection.DRIFTED
                        is_sig = False
                    else:
                        direction = MovementDirection.STABLE
                        is_sig = False

                    # Preliminary CLV ratio (O_first / O_last_prematch) and probability-based CLV (p_last / p_first - 1)
                    clv_ratio = round(o_first / o_last_prematch, 4) if o_last_prematch > 0 else 1.0
                    p_fair_bet = float(sel.get("fair_prob_bet") or p_first)
                    p_fair_last = float(sel.get("fair_prob_last_prematch") or p_last_prematch)
                    devig_clv = compute_devig_clv(p_fair_bet, p_fair_last) if (p_fair_bet > 0 and p_fair_last > 0) else None

                    # Determine lifecycle state
                    if current_prox == KickoffProximity.POST_KICKOFF:
                        state = LifecycleState.KICKOFF_PASSED
                    elif current_prox in (KickoffProximity.T_1H, KickoffProximity.T_2H):
                        state = LifecycleState.LAST_PREMATCH_CAPTURED
                    elif len(prematch) > 1:
                        state = LifecycleState.SNAPSHOT_TRACKED
                    else:
                        state = LifecycleState.PREDICTED

                    movement = OddsMovementSummary(
                        initial_odds=o_first,
                        latest_odds=o_last_prematch,
                        last_prematch_odds=o_last_prematch,
                        delta_odds=delta_o,
                        pct_change=pct_chg,
                        initial_implied_prob=p_first,
                        latest_implied_prob=p_last_prematch,
                        delta_implied_prob=delta_p,
                        direction=direction,
                        is_significant=is_sig,
                        snapshots_count=len(prematch),
                        preliminary_clv_ratio=clv_ratio,
                        devig_clv=devig_clv,
                        clv_label="PRE_CLOSING_LINE_VALUE",
                    )

                rec = SelectionLifecycleRecord(
                    lifecycle_id=lid,
                    event_id=eid,
                    fixture=fixture,
                    competition=comp,
                    kickoff=kickoff,
                    market=mkt,
                    selection=sel_name,
                    bookmaker=bm,
                    model_probability=m_prob,
                    model_fair_odds=m_fair,
                    model_ev_percent=m_ev,
                    lifecycle_state=state,
                    kickoff_proximity=current_prox,
                    movement=movement,
                    snapshots_timeline=timeline,
                    last_updated=now_iso,
                )

                updated_records.append(rec)
                self.ledger[lid] = asdict(rec)

        # Save updated ledger
        self._save_ledger()

        # Compute aggregate movement statistics
        total_tracked = len(updated_records)
        with_mov = [r for r in updated_records if r.movement is not None]
        shortened = sum(
            1
            for r in with_mov
            if r.movement.direction in (MovementDirection.SHORTENED, MovementDirection.SIGNIFICANT_MOVE)
            and r.movement.delta_odds < 0
        )
        drifted = sum(
            1
            for r in with_mov
            if r.movement.direction in (MovementDirection.DRIFTED, MovementDirection.SIGNIFICANT_MOVE)
            and r.movement.delta_odds > 0
        )
        stable = sum(1 for r in with_mov if r.movement.direction == MovementDirection.STABLE)
        sig_moves = sum(1 for r in with_mov if r.movement.is_significant)

        # Value candidates CLV beat rate (do positive EV picks beat closing line?)
        val_picks = [r for r in with_mov if r.model_ev_percent > 0]
        val_clv_beat = sum(1 for r in val_picks if r.movement.preliminary_clv_ratio > 1.0)
        val_clv_beat_pct = round((val_clv_beat / len(val_picks)) * 100.0, 2) if val_picks else 0.0

        fresh_matched = len(matched_fresh_keys)
        fresh_unmatched = len(fresh_odds_index) - fresh_matched
        warnings: list[str] = []
        if fresh_unmatched > 0:
            warnings.append(
                f"FRESH_ODDS_UNMATCHED: {fresh_unmatched} fresh odds records did not match any predicted selection."
            )

        payload = {
            "task_id": "TASK-021",
            "run_id": f"movement_{now.strftime('%Y%m%d_%H%M%S')}",
            "generated_at": now_iso,
            "predictions_source": str(self.predictions_path),
            "warnings": warnings,
            "summary": {
                "total_selections_tracked": total_tracked,
                "invalid_odds_excluded": invalid_odds_count,
                "fresh_odds_matched": fresh_matched,
                "fresh_odds_unmatched": fresh_unmatched,
                "multi_snapshot_selections": sum(1 for r in with_mov if r.movement.snapshots_count > 1),
                "shortened_count": shortened,
                "drifted_count": drifted,
                "stable_count": stable,
                "significant_moves_count": sig_moves,
                "value_candidates_tracked": len(val_picks),
                "value_candidates_beat_closing_market": val_clv_beat,
                "value_clv_beat_rate_percent": val_clv_beat_pct,
                "clv_standard_note": "CLV ratio = initial_odds / last_prematch_odds. Strict rule: never claim last prematch snapshot is official confirmed closing odds.",
            },
            "top_shortened_selections": [
                asdict(r) for r in sorted(with_mov, key=lambda x: x.movement.pct_change)[:15]
            ],
            "top_drifted_selections": [
                asdict(r) for r in sorted(with_mov, key=lambda x: x.movement.pct_change, reverse=True)[:15]
            ],
            "sample_lifecycle_records": [asdict(r) for r in updated_records[:30]],
        }

        # Save movement snapshot & JSON artifact
        json_out = self.movement_dir / "TASK-021-lifecycle.json"
        with open(json_out, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)

        return payload
