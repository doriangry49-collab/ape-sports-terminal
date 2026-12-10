"""TASK-022: Out-Of-Sample (OOS) Performance Auditor.

Rigorous scientific performance evaluation for settled model predictions:
1. Multi-segment ROI & win rate analysis (EV bands, Odds bands, Market types, CLV movement alignment).
2. Independent event clustering (treats correlated selections in 1 match as 1 observation cluster).
3. Sample size sufficiency enforcement (INSUFFICIENT_SAMPLE for underpowered segments).
4. Model C vs Market Baseline benchmark (Brier Score, Log Loss comparison).
5. Zero synthetic results, zero continuous daemons, strict predictions immutability.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sports_engine.oos_audit.domain import (
    AuditStatus,
    ConfidenceTier,
    LedgerCorruptError,
    OOSAuditReport,
    SegmentAuditResult,
    SegmentStatus,
)
from sports_engine.oos_audit.stats import (
    compute_devig_probabilities,
    compute_event_cluster_metrics,
    compute_multiclass_metrics,
    compute_reliability_table,
    deduplicate_selections,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

ALLOWED_REAL_RESULT_SOURCES: frozenset[str] = frozenset({
    "PROPLINE_SCORES_API",
    "API_FOOTBALL_FIXTURES",
    "ESPN_SCOREBOARD_API",
})
SETTLED_OUTCOME_STATUSES: frozenset[str] = frozenset({"WON", "LOST", "PUSH"})
VOID_STATUSES: frozenset[str] = frozenset({"VOID", "POSTPONED", "CANCELLED", "ABANDONED"})
KNOWN_STATUSES: frozenset[str] = SETTLED_OUTCOME_STATUSES | VOID_STATUSES | {"PENDING"}


def _parse_aware_dt(ts: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp requiring timezone awareness."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def compute_binary_metrics_detailed(
    eval_records: list[dict[str, Any]],
    devig_prob_map: dict[int, float | None] | None = None,
) -> tuple[float | None, float | None, float | None, float | None, int]:
    """Compute Brier Score and Log Loss for Model C vs Market Implied, plus excluded invalid count.

    y = 1 if WON, y = 0 if LOST. PUSH/VOID excluded.
    Records with odds <= 1.0 or model_probability not in (0, 1) are excluded and counted.
    If devig_prob_map is provided, uses de-vigged market probability and skips records with None.
    Returns: (model_brier, market_brier, model_log_loss, market_log_loss, excluded_invalid_count)
    """
    valid_points: list[tuple[float, float, int]] = []
    excluded_invalid = 0
    for r in eval_records:
        st = r.get("status", "")
        if st == "WON":
            y = 1
        elif st == "LOST":
            y = 0
        else:
            continue

        try:
            p_mod = float(r["model_probability"]) if "model_probability" in r and r["model_probability"] is not None else float("nan")
            odds = float(r["bookmaker_odds"]) if "bookmaker_odds" in r and r["bookmaker_odds"] is not None else float("nan")
        except (TypeError, ValueError):
            excluded_invalid += 1
            continue

        if math.isnan(p_mod) or math.isnan(odds) or odds <= 1.0 or not (0.0 < p_mod < 1.0):
            excluded_invalid += 1
            continue

        if devig_prob_map is not None:
            p_mkt_devig = devig_prob_map.get(id(r))
            if p_mkt_devig is None or not (0.0 < p_mkt_devig < 1.0):
                excluded_invalid += 1
                continue
            p_mkt = p_mkt_devig
        else:
            p_mkt = 1.0 / odds

        p_mod_clamped = max(1e-5, min(1.0 - 1e-5, p_mod))
        p_mkt_clamped = max(1e-5, min(1.0 - 1e-5, p_mkt))

        valid_points.append((p_mod_clamped, p_mkt_clamped, y))

    if not valid_points:
        return None, None, None, None, excluded_invalid

    n = len(valid_points)
    mod_brier = sum((p_m - y) ** 2 for p_m, _, y in valid_points) / n
    mkt_brier = sum((p_k - y) ** 2 for _, p_k, y in valid_points) / n

    mod_ll = -sum(y * math.log(p_m) + (1 - y) * math.log(1.0 - p_m) for p_m, _, y in valid_points) / n
    mkt_ll = -sum(y * math.log(p_k) + (1 - y) * math.log(1.0 - p_k) for _, p_k, y in valid_points) / n

    return (
        round(mod_brier, 4),
        round(mkt_brier, 4),
        round(mod_ll, 4),
        round(mkt_ll, 4),
        excluded_invalid,
    )


def compute_binary_metrics(
    eval_records: list[dict[str, Any]],
) -> tuple[float | None, float | None, float | None, float | None]:
    """Compute Brier Score and Log Loss for Model C vs Market Implied."""
    mod_brier, mkt_brier, mod_ll, mkt_ll, _ = compute_binary_metrics_detailed(eval_records)
    return mod_brier, mkt_brier, mod_ll, mkt_ll


class OOSPerformanceAuditor:
    """Evaluates Out-Of-Sample prediction performance across segments."""

    def __init__(
        self,
        settlement_ledger_path: Path | None = None,
        lifecycle_ledger_path: Path | None = None,
        min_independent_events_threshold: int = 10,
        output_path: Path | None = None,
        selection_dedup_policy: str = "median_odds",
        reference_bookmaker: str = "pinnacle",
    ):
        self.settlement_ledger_path = settlement_ledger_path or (
            PROJECT_ROOT / "artifacts" / "performance" / "TASK-020-settlement-ledger.json"
        )
        self.lifecycle_ledger_path = lifecycle_ledger_path or (
            PROJECT_ROOT / "artifacts" / "odds" / "TASK-021-movement" / "lifecycle_ledger.json"
        )
        self.min_events_threshold = min_independent_events_threshold
        self.output_path = output_path
        self.selection_dedup_policy = selection_dedup_policy
        self.reference_bookmaker = reference_bookmaker

    def _load_json(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            raise LedgerCorruptError(f"Corrupt JSON file {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise LedgerCorruptError(f"Corrupt JSON file {path}: expected JSON object")
        return data

    def audit(
        self,
        settled_records_override: list[dict[str, Any]] | None = None,
        lifecycle_ledger_override: dict[str, Any] | None = None,
        allow_simulated: bool = False,
    ) -> OOSAuditReport:
        """Execute full OOS performance audit across all segments."""
        now_iso = datetime.now(UTC).isoformat()

        # Load settlement records
        if settled_records_override is not None:
            raw_settlement_data = {f"rec_{i}": r for i, r in enumerate(settled_records_override)}
        else:
            raw_settlement_data = self._load_json(self.settlement_ledger_path)

        # Load lifecycle ledger (for pre-closing movement direction)
        lifecycle_data = lifecycle_ledger_override if lifecycle_ledger_override is not None else self._load_json(self.lifecycle_ledger_path)

        all_records = list(raw_settlement_data.values())
        for r in all_records:
            st = r.get("status")
            if st not in KNOWN_STATUSES:
                raise ValueError(f"UNKNOWN_STATUS: {st!r}")

        candidate_settled = [r for r in all_records if r.get("status") in SETTLED_OUTCOME_STATUSES]
        void_records = [r for r in all_records if r.get("status") in VOID_STATUSES]
        pending_records = [r for r in all_records if r.get("status") == "PENDING"]

        settled_records: list[dict[str, Any]] = []
        excluded_simulated_count = 0
        excluded_invalid_settlement_count = 0
        excluded_missing_event_id_count = 0
        real_settled_count = 0
        simulated_settled_count = 0

        for r in candidate_settled:
            eid = r.get("event_id")
            if not isinstance(eid, str) or not eid.strip():
                excluded_missing_event_id_count += 1
                continue

            src = r.get("result_source")
            is_real_src = isinstance(src, str) and src in ALLOWED_REAL_RESULT_SOURCES

            if not is_real_src:
                if not allow_simulated:
                    excluded_simulated_count += 1
                    continue
                simulated_settled_count += 1
                settled_records.append(r)
                continue

            # Real source: enforce settled_at > kickoff (fail-closed)
            ko_dt = _parse_aware_dt(r.get("kickoff"))
            settled_dt = _parse_aware_dt(r.get("settled_at"))
            if ko_dt is None or settled_dt is None or settled_dt <= ko_dt:
                excluded_invalid_settlement_count += 1
                continue

            real_settled_count += 1
            settled_records.append(r)

        total_simulated_seen = simulated_settled_count + excluded_simulated_count
        if total_simulated_seen > 0 and real_settled_count > 0:
            data_provenance = "MIXED"
        elif total_simulated_seen > 0:
            data_provenance = "SIMULATED"
        else:
            data_provenance = "REAL"

        # Compute de-vigged market probabilities BEFORE selection deduplication so full books remain intact
        devig_prob_map, total_incomplete_groups = compute_devig_probabilities(settled_records)

        # Deduplicate selections across bookmakers per (event_id, market, selection)
        settled_records = deduplicate_selections(
            settled_records,
            policy=self.selection_dedup_policy,
            reference_bookmaker=self.reference_bookmaker,
        )

        total_records = len(all_records)
        total_settled = len(settled_records)
        total_pending = len(pending_records)
        void_count = len(void_records)

        unique_fixtures = {r.get("event_id") for r in all_records if r.get("event_id")}
        unique_settled_fixtures = {r.get("event_id") for r in settled_records if r.get("event_id")}

        # Determine overall audit status (includes void_count)
        if total_settled == 0 and void_count == 0:
            audit_status = AuditStatus.AWAITING_KICKOFF_AND_SETTLEMENT
        elif total_pending > 0:
            audit_status = AuditStatus.PARTIAL_SETTLEMENT
        else:
            audit_status = AuditStatus.COMPLETE_SETTLEMENT

        # Define segments to evaluate
        simulated_movement_excluded = False

        def has_movement_dir(rec: dict[str, Any], direction: str) -> bool:
            nonlocal simulated_movement_excluded
            # Match via (event_id, market, selection, bookmaker)
            eid = rec.get("event_id", "")
            mkt = rec.get("market", "")
            sel = rec.get("selection", "")
            bm = rec.get("bookmaker", "")
            for l_rec in lifecycle_data.values():
                if (
                    l_rec.get("event_id") == eid
                    and l_rec.get("market") == mkt
                    and l_rec.get("selection") == sel
                    and l_rec.get("bookmaker") == bm
                ):
                    timeline = l_rec.get("snapshots_timeline")
                    if not isinstance(timeline, list):
                        # Legacy/summary-only record without timeline provenance cannot be verified as LIVE
                        simulated_movement_excluded = True
                        return False

                    live_pts = [pt for pt in timeline if pt.get("source") == "LIVE"]
                    if len(live_pts) < len(timeline):
                        simulated_movement_excluded = True
                    if len(live_pts) < 2:
                        return False

                    o_first = float(live_pts[0].get("odds", 0.0))
                    o_last = float(live_pts[-1].get("odds", 0.0))
                    if o_first <= 0.0 or o_last <= 0.0:
                        return False
                    delta_o = o_last - o_first
                    pct_chg = (delta_o / o_first) * 100.0
                    if direction == "SHORTENED" and delta_o < -0.01 and abs(pct_chg) >= 1.0:
                        return True
                    if direction == "DRIFTED" and delta_o > 0.01 and abs(pct_chg) >= 1.0:
                        return True
            return False

        segment_definitions: list[tuple[str, Callable[[dict[str, Any]], bool]]] = [
            ("All Selections", lambda r: True),
            ("EV > 0%", lambda r: float(r.get("model_ev_percent", 0.0)) > 0.0),
            ("EV > 5%", lambda r: float(r.get("model_ev_percent", 0.0)) > 5.0),
            ("EV > 10%", lambda r: float(r.get("model_ev_percent", 0.0)) > 10.0),
            ("EV > 20%", lambda r: float(r.get("model_ev_percent", 0.0)) > 20.0),
            ("Odds >= 2.0", lambda r: float(r.get("bookmaker_odds", 1.0)) >= 2.0),
            ("Odds >= 5.0", lambda r: float(r.get("bookmaker_odds", 1.0)) >= 5.0),
            ("Odds >= 10.0", lambda r: float(r.get("bookmaker_odds", 1.0)) >= 10.0),
            ("Odds >= 20.0", lambda r: float(r.get("bookmaker_odds", 1.0)) >= 20.0),
            ("Odds >= 50.0", lambda r: float(r.get("bookmaker_odds", 1.0)) >= 50.0),
            ("Odds >= 100.0", lambda r: float(r.get("bookmaker_odds", 1.0)) >= 100.0),
            ("Market: 1X2", lambda r: r.get("market", "").lower() in ("1x2", "h2h")),
            ("Market: Correct Score", lambda r: "correct" in r.get("market", "").lower()),
            ("Market: Totals", lambda r: "totals" in r.get("market", "").lower()),
            ("Market: BTTS", lambda r: "btts" in r.get("market", "").lower()),
            ("Market: HT 1X2", lambda r: "halftime" in r.get("market", "").lower() or "ht 1x2" in r.get("market", "").lower()),
            ("Market: HT/FT", lambda r: "ht/ft" in r.get("market", "").lower() or "ht_ft" in r.get("market", "").lower()),
            (
                "Model EV > 0 & Pre-Closing Shortened",
                lambda r: float(r.get("model_ev_percent", 0.0)) > 0.0 and has_movement_dir(r, "SHORTENED"),
            ),
            (
                "Model EV > 0 & Pre-Closing Drifted",
                lambda r: float(r.get("model_ev_percent", 0.0)) > 0.0 and has_movement_dir(r, "DRIFTED"),
            ),
        ]

        evaluated_segments: dict[str, SegmentAuditResult] = {}

        for seg_name, predicate in segment_definitions:
            seg_records = [r for r in settled_records if predicate(r)]
            raw_n = len(seg_records)
            indep_events = len({r.get("event_id") for r in seg_records if r.get("event_id")})

            if raw_n == 0:
                is_movement_seg = "Pre-Closing" in seg_name
                no_data_note = (
                    "NO_DATA (simulated movement excluded)"
                    if (is_movement_seg and simulated_movement_excluded)
                    else "No settled selections in this segment."
                )
                evaluated_segments[seg_name] = SegmentAuditResult(
                    segment_name=seg_name,
                    status=SegmentStatus.NO_DATA,
                    notes=no_data_note,
                )
                continue

            # Determine sample sufficiency & confidence tier based on INDEPENDENT events
            if indep_events < self.min_events_threshold:
                seg_status = SegmentStatus.INSUFFICIENT_SAMPLE
                tier = ConfidenceTier.INSUFFICIENT
                note = f"Underpowered sample: {indep_events} independent events < threshold {self.min_events_threshold}."
            elif indep_events < 50:
                seg_status = SegmentStatus.SUFFICIENT_SAMPLE
                tier = ConfidenceTier.EARLY_SIGNAL
                note = "Early signal only; reporting threshold reached but insufficient for model iteration."
            elif indep_events < 100:
                seg_status = SegmentStatus.SUFFICIENT_SAMPLE
                tier = ConfidenceTier.MODERATE
                note = "Moderate sample size; initial meaningful statistical signal."
            elif indep_events < 250:
                seg_status = SegmentStatus.SUFFICIENT_SAMPLE
                tier = ConfidenceTier.SIGNIFICANT
                note = "Significant sample size; solid foundation for calibration evaluation."
            else:
                seg_status = SegmentStatus.SUFFICIENT_SAMPLE
                tier = ConfidenceTier.HIGH_ODDS_ROBUST
                note = "Robust sample size (250+ matches); fully reliable for high odds / correct score iteration."

            won = sum(1 for r in seg_records if r.get("status") == "WON")
            lost = sum(1 for r in seg_records if r.get("status") == "LOST")
            push = sum(1 for r in seg_records if r.get("status") == "PUSH")
            seg_void = sum(1 for r in void_records if predicate(r) and r.get("event_id"))
            # Exclude PUSH from win_rate denominator; VOID is already excluded from seg_records
            win_rate = round((won / (won + lost)) * 100.0, 2) if (won + lost) > 0 else 0.0

            staked = sum(float(r.get("stake", 1.0)) for r in seg_records)
            profit = sum(float(r.get("profit", 0.0)) for r in seg_records)
            roi = round((profit / staked) * 100.0, 2) if staked > 0 else 0.0
            avg_ev = round(sum(float(r.get("model_ev_percent", 0.0)) for r in seg_records) / raw_n, 2)

            mod_brier, mkt_brier, mod_ll, mkt_ll, invalid_metrics_cnt = compute_binary_metrics_detailed(seg_records)
            brier_adv = round(mkt_brier - mod_brier, 4) if (mkt_brier is not None and mod_brier is not None) else None
            ll_adv = round(mkt_ll - mod_ll, 4) if (mkt_ll is not None and mod_ll is not None) else None

            d_mod_brier, d_mkt_brier, d_mod_ll, d_mkt_ll, d_excluded = compute_binary_metrics_detailed(
                seg_records, devig_prob_map=devig_prob_map
            )
            d_brier_adv = (
                round(d_mkt_brier - d_mod_brier, 4)
                if (d_mkt_brier is not None and d_mod_brier is not None)
                else None
            )
            d_ll_adv = (
                round(d_mkt_ll - d_mod_ll, 4)
                if (d_mkt_ll is not None and d_mod_ll is not None)
                else None
            )
            cluster_stats = compute_event_cluster_metrics(seg_records)
            mc_ll, mc_rps = compute_multiclass_metrics(seg_records)

            evaluated_segments[seg_name] = SegmentAuditResult(
                segment_name=seg_name,
                status=seg_status,
                confidence_tier=tier,
                raw_selections_count=raw_n,
                independent_events_count=indep_events,
                won_count=won,
                lost_count=lost,
                push_count=push,
                void_count=seg_void,
                excluded_invalid_metrics_count=invalid_metrics_cnt,
                win_rate_percent=win_rate,
                total_staked=round(staked, 2),
                total_profit=round(profit, 2),
                realized_roi_percent=roi,
                avg_model_ev_percent=avg_ev,
                model_brier_score=mod_brier,
                market_brier_score=mkt_brier,
                brier_advantage=brier_adv,
                model_log_loss=mod_ll,
                market_log_loss=mkt_ll,
                log_loss_advantage=ll_adv,
                devig_market_brier_score=d_mkt_brier,
                devig_brier_advantage=d_brier_adv,
                devig_market_log_loss=d_mkt_ll,
                devig_log_loss_advantage=d_ll_adv,
                excluded_incomplete_market_group_count=d_excluded,
                event_weighted_roi_percent=cluster_stats["event_weighted_roi_percent"],
                event_weighted_model_brier=cluster_stats["event_weighted_model_brier"],
                event_weighted_market_brier=cluster_stats["event_weighted_market_brier"],
                event_weighted_model_log_loss=cluster_stats["event_weighted_model_log_loss"],
                event_weighted_market_log_loss=cluster_stats["event_weighted_market_log_loss"],
                roi_bootstrap_ci_95=cluster_stats["roi_bootstrap_ci_95"],
                multiclass_log_loss=mc_ll,
                multiclass_rps=mc_rps,
                statistical_label="exploratory (no multiple-testing correction)",
                notes=note,
            )

        # Generate summary findings
        findings: list[str] = []
        if self.selection_dedup_policy == "best_odds":
            findings.append(
                "⚠ WINNER'S CURSE RISK: selection_dedup_policy='best_odds' selects outlier/stale lines across bookmakers."
            )
        if excluded_simulated_count > 0:
            findings.append(
                f"PROVENANCE GATE: Excluded {excluded_simulated_count} simulated/unverified records (allow_simulated=False)."
            )
        if excluded_invalid_settlement_count > 0:
            findings.append(
                f"SETTLEMENT GATE: Excluded {excluded_invalid_settlement_count} records with settled_at <= kickoff or missing timestamps."
            )

        if audit_status == AuditStatus.AWAITING_KICKOFF_AND_SETTLEMENT:
            findings.append(
                f"STATUS: AWAITING KICKOFF & SETTLEMENT. All {total_pending} predictions across {len(unique_fixtures)} fixtures are pending real kickoff."
            )
            if excluded_simulated_count == 0 and total_simulated_seen == 0:
                findings.append("Zero synthetic match scores generated (strict anti-fabrication enforcement).")
            findings.append("Scientific audit framework is ready to compute OOS metrics immediately once scores resolve.")
        else:
            findings.append(
                f"STATUS: {audit_status.value}. {total_settled} selections settled across {len(unique_settled_fixtures)} fixtures."
            )
            overall = evaluated_segments.get("All Selections")
            if overall and overall.status == SegmentStatus.SUFFICIENT_SAMPLE:
                findings.append(
                    f"Overall Realized ROI: {overall.realized_roi_percent}% across {overall.independent_events_count} independent fixtures."
                )
                if overall.brier_advantage is not None:
                    adv_str = "OUTPERFORMING" if overall.brier_advantage > 0 else "UNDERPERFORMING"
                    findings.append(
                        f"Model vs Market Brier Delta: {overall.brier_advantage:+.4f} ({adv_str} market baseline)."
                    )
            else:
                findings.append("Sample size currently below statistical threshold for reliable overall ROI inference.")

        reliability_table = compute_reliability_table(settled_records)
        ev5_seg = evaluated_segments.get("EV > 5%")
        primary_hypothesis_result = {
            "hypothesis": "EV > 5% vs de-vigged market baseline (pre-registered single primary endpoint)",
            "status": ev5_seg.status.value if ev5_seg else "NO_DATA",
            "independent_events_count": ev5_seg.independent_events_count if ev5_seg else 0,
            "event_weighted_roi_percent": ev5_seg.event_weighted_roi_percent if ev5_seg else None,
            "roi_bootstrap_ci_95": ev5_seg.roi_bootstrap_ci_95 if ev5_seg else None,
            "devig_brier_advantage": ev5_seg.devig_brier_advantage if ev5_seg else None,
        }

        if data_provenance in ("SIMULATED", "MIXED"):
            findings = [f"⚠ SIMULATED — NOT EVIDENCE: {f}" for f in findings]

        report = OOSAuditReport(
            task_id="TASK-022",
            generated_at=now_iso,
            audit_status=audit_status,
            total_predictions_in_snapshot=total_records,
            total_settled_records=total_settled,
            total_pending_records=total_pending,
            unique_fixtures_count=len(unique_fixtures),
            unique_settled_fixtures_count=len(unique_settled_fixtures),
            min_independent_events_threshold=self.min_events_threshold,
            data_provenance=data_provenance,
            selection_dedup_policy=self.selection_dedup_policy,
            reference_bookmaker=self.reference_bookmaker,
            segments_evaluated_count=len(evaluated_segments),
            excluded_simulated_count=excluded_simulated_count,
            excluded_invalid_settlement_count=excluded_invalid_settlement_count,
            excluded_missing_event_id_count=excluded_missing_event_id_count,
            excluded_incomplete_market_group_count=total_incomplete_groups,
            void_count=void_count,
            segments=evaluated_segments,
            reliability_table=reliability_table,
            primary_hypothesis_result=primary_hypothesis_result,
            summary_findings=findings,
        )

        # Save JSON artifact only when output_path is explicitly provided
        if self.output_path is not None:
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            report_dict = asdict(report)
            with open(self.output_path, "w", encoding="utf-8") as f:
                json.dump(report_dict, f, indent=2, ensure_ascii=False)

        return report
