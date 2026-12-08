"""TASK-022 Faz P3: Statistical Robustness, De-Vigging, Cluster Metrics, and Bootstrap CI."""

from __future__ import annotations

import math
import random
import re
from collections import defaultdict
from typing import Any

_TOTALS_LINE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)")


def extract_market_line(rec: dict[str, Any]) -> str:
    """Extract canonical market line for grouping (e.g. '2.5' for Totals)."""
    if rec.get("line") is not None:
        return str(rec["line"]).strip()
    mkt = str(rec.get("market", "")).lower()
    if "totals" in mkt:
        m = _TOTALS_LINE_RE.search(str(rec.get("selection", "")))
        if m:
            return m.group(1)
    return ""


def _canonical_market_family(market: str) -> str:
    m = market.lower().strip()
    if m in ("1x2", "h2h"):
        return "1x2"
    if "totals" in m:
        return "totals"
    if "btts" in m:
        return "btts"
    if "correct" in m:
        return "correct_score"
    return m


def _is_complete_market_group(family: str, group_records: list[dict[str, Any]]) -> bool:
    """Verify whether a (event_id, market, line, bookmaker) group forms a complete book."""
    n = len(group_records)
    if family == "1x2":
        return n == 3
    if family in ("totals", "btts"):
        return n == 2
    if family == "correct_score":
        if n < 2:
            return False
        inv_sum = sum(1.0 / float(r.get("bookmaker_odds", 0.0)) for r in group_records if float(r.get("bookmaker_odds", 0.0)) > 1.0)
        return inv_sum >= 1.0
    return False


def compute_devig_probabilities(
    records: list[dict[str, Any]],
) -> tuple[dict[int, float | None], int]:
    """Compute multiplicative de-vigged market probabilities per complete market group.

    Returns:
        (id(rec) -> p_fair_market or None if group incomplete, incomplete_group_records_count)
    """
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        eid = str(r.get("event_id", ""))
        fam = _canonical_market_family(str(r.get("market", "")))
        line = extract_market_line(r)
        bm = str(r.get("bookmaker", "")).lower()
        groups[(eid, fam, line, bm)].append(r)

    prob_map: dict[int, float | None] = {}
    incomplete_count = 0

    for (_eid, fam, _line, _bm), grp in groups.items():
        if not _is_complete_market_group(fam, grp):
            for r in grp:
                prob_map[id(r)] = None
                incomplete_count += 1
            continue

        valid_odds: list[float] = []
        all_valid = True
        for r in grp:
            try:
                o = float(r.get("bookmaker_odds", 0.0))
            except (TypeError, ValueError):
                o = 0.0
            if o <= 1.0 or math.isnan(o):
                all_valid = False
                break
            valid_odds.append(o)

        if not all_valid or not valid_odds:
            for r in grp:
                prob_map[id(r)] = None
                incomplete_count += 1
            continue

        raw_inv = [1.0 / o for o in valid_odds]
        overround = sum(raw_inv)
        if overround <= 0.0:
            for r in grp:
                prob_map[id(r)] = None
                incomplete_count += 1
            continue

        for r, inv in zip(grp, raw_inv, strict=True):
            prob_map[id(r)] = inv / overround

    return prob_map, incomplete_count


def deduplicate_selections(
    records: list[dict[str, Any]],
    policy: str = "median_odds",
    reference_bookmaker: str = "pinnacle",
) -> list[dict[str, Any]]:
    """Deduplicate records by (event_id, market, selection) according to policy.

    Policies: 'none', 'pinnacle_only', 'best_odds', 'median_odds'.
    """
    if policy == "none":
        return list(records)

    if policy == "pinnacle_only":
        ref_bm = reference_bookmaker.lower()
        return [r for r in records if str(r.get("bookmaker", "")).lower() == ref_bm]

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        key = (
            str(r.get("event_id", "")),
            str(r.get("market", "")).lower(),
            str(r.get("selection", "")),
        )
        groups[key].append(r)

    deduped: list[dict[str, Any]] = []
    for grp in groups.values():
        sorted_grp = sorted(grp, key=lambda x: float(x.get("bookmaker_odds", 0.0)))
        if policy == "best_odds":
            deduped.append(sorted_grp[-1])
        elif policy == "median_odds":
            deduped.append(sorted_grp[len(sorted_grp) // 2])
        else:
            raise ValueError(f"Unknown selection_dedup_policy: {policy!r}")

    return deduped


def compute_event_cluster_metrics(
    seg_records: list[dict[str, Any]],
    n_bootstrap: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Compute event-weighted ROI, Brier, LogLoss and event-cluster bootstrap 95% CI for ROI."""
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in seg_records:
        eid = r.get("event_id")
        if eid:
            clusters[str(eid)].append(r)

    if not clusters:
        return {
            "event_weighted_roi_percent": None,
            "event_weighted_model_brier": None,
            "event_weighted_market_brier": None,
            "event_weighted_model_log_loss": None,
            "event_weighted_market_log_loss": None,
            "roi_bootstrap_ci_95": None,
        }

    event_rois: list[float] = []
    event_mod_briers: list[float] = []
    event_mkt_briers: list[float] = []
    event_mod_lls: list[float] = []
    event_mkt_lls: list[float] = []
    cluster_totals: list[tuple[float, float]] = []

    for recs in clusters.values():
        staked = sum(float(r.get("stake", 1.0)) for r in recs)
        profit = sum(float(r.get("profit", 0.0)) for r in recs)
        if staked > 0:
            event_rois.append((profit / staked) * 100.0)
            cluster_totals.append((staked, profit))

        b_mod: list[float] = []
        b_mkt: list[float] = []
        ll_mod: list[float] = []
        ll_mkt: list[float] = []
        for r in recs:
            st = r.get("status", "")
            if st not in ("WON", "LOST"):
                continue
            y = 1 if st == "WON" else 0
            try:
                p_m = float(r["model_probability"])
                odds = float(r["bookmaker_odds"])
            except (KeyError, TypeError, ValueError):
                continue
            if odds <= 1.0 or not (0.0 < p_m < 1.0):
                continue
            p_k = max(1e-5, min(1.0 - 1e-5, 1.0 / odds))
            p_m_c = max(1e-5, min(1.0 - 1e-5, p_m))
            b_mod.append((p_m_c - y) ** 2)
            b_mkt.append((p_k - y) ** 2)
            ll_mod.append(-(y * math.log(p_m_c) + (1 - y) * math.log(1.0 - p_m_c)))
            ll_mkt.append(-(y * math.log(p_k) + (1 - y) * math.log(1.0 - p_k)))

        if b_mod:
            event_mod_briers.append(sum(b_mod) / len(b_mod))
            event_mkt_briers.append(sum(b_mkt) / len(b_mkt))
            event_mod_lls.append(sum(ll_mod) / len(ll_mod))
            event_mkt_lls.append(sum(ll_mkt) / len(ll_mkt))

    ci_95: tuple[float, float] | None = None
    if len(cluster_totals) >= 2 and n_bootstrap >= 100:
        rng = random.Random(seed)
        k = len(cluster_totals)
        boot_rois: list[float] = []
        for _ in range(n_bootstrap):
            sample = rng.choices(cluster_totals, k=k)
            tot_s = sum(s for s, _ in sample)
            tot_p = sum(p for _, p in sample)
            if tot_s > 0:
                boot_rois.append((tot_p / tot_s) * 100.0)
        if boot_rois:
            boot_rois.sort()
            lo_idx = int(0.025 * len(boot_rois))
            hi_idx = min(len(boot_rois) - 1, int(0.975 * len(boot_rois)))
            ci_95 = (round(boot_rois[lo_idx], 2), round(boot_rois[hi_idx], 2))

    return {
        "event_weighted_roi_percent": round(sum(event_rois) / len(event_rois), 2) if event_rois else None,
        "event_weighted_model_brier": round(sum(event_mod_briers) / len(event_mod_briers), 4) if event_mod_briers else None,
        "event_weighted_market_brier": round(sum(event_mkt_briers) / len(event_mkt_briers), 4) if event_mkt_briers else None,
        "event_weighted_model_log_loss": round(sum(event_mod_lls) / len(event_mod_lls), 4) if event_mod_lls else None,
        "event_weighted_market_log_loss": round(sum(event_mkt_lls) / len(event_mkt_lls), 4) if event_mkt_lls else None,
        "roi_bootstrap_ci_95": ci_95,
    }


def compute_multiclass_metrics(
    seg_records: list[dict[str, Any]],
) -> tuple[float | None, float | None]:
    """Compute market-group-level multiclass Log-Loss and Ranked Probability Score (RPS)."""
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in seg_records:
        fam = _canonical_market_family(str(r.get("market", "")))
        if fam not in ("1x2", "correct_score"):
            continue
        eid = str(r.get("event_id", ""))
        bm = str(r.get("bookmaker", "")).lower()
        groups[(eid, fam, bm)].append(r)

    ll_vals: list[float] = []
    rps_vals: list[float] = []

    for (_eid, fam, _bm), grp in groups.items():
        if not _is_complete_market_group(fam, grp):
            continue
        winners = [i for i, r in enumerate(grp) if r.get("status") == "WON"]
        if len(winners) != 1:
            continue
        if any(r.get("status") not in ("WON", "LOST") for r in grp):
            continue

        try:
            probs = [float(r["model_probability"]) for r in grp]
        except (KeyError, TypeError, ValueError):
            continue
        p_sum = sum(probs)
        if p_sum <= 0.0 or any(p <= 0.0 for p in probs):
            continue
        norm_probs = [p / p_sum for p in probs]
        win_idx = winners[0]

        p_win = max(1e-5, min(1.0 - 1e-5, norm_probs[win_idx]))
        ll_vals.append(-math.log(p_win))

        k = len(norm_probs)
        if k > 1:
            cdf_p = 0.0
            cdf_y = 0.0
            sq_sum = 0.0
            for i in range(k - 1):
                cdf_p += norm_probs[i]
                cdf_y += 1.0 if i == win_idx else 0.0
                sq_sum += (cdf_p - cdf_y) ** 2
            rps_vals.append(sq_sum / (k - 1))

    if not ll_vals:
        return None, None
    return (
        round(sum(ll_vals) / len(ll_vals), 4),
        round(sum(rps_vals) / len(rps_vals), 4) if rps_vals else None,
    )


def compute_reliability_table(
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute binned calibration reliability table across probability bands."""
    bins: list[tuple[str, float, float]] = [
        ("[0.00, 0.01)", 0.00, 0.01),
        ("[0.01, 0.05)", 0.01, 0.05),
        ("[0.05, 0.10)", 0.05, 0.10),
        ("[0.10, 0.25)", 0.10, 0.25),
        ("[0.25, 0.50)", 0.25, 0.50),
        ("[0.50, 1.00]", 0.50, 1.01),
    ]
    buckets: dict[str, list[tuple[float, int]]] = {label: [] for label, _, _ in bins}

    for r in records:
        st = r.get("status", "")
        if st not in ("WON", "LOST"):
            continue
        y = 1 if st == "WON" else 0
        try:
            p = float(r["model_probability"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (0.0 < p < 1.0):
            continue
        for label, lo, hi in bins:
            if lo <= p < hi:
                buckets[label].append((p, y))
                break

    table: list[dict[str, Any]] = []
    for label, _, _ in bins:
        pts = buckets[label]
        if not pts:
            table.append({"bin": label, "count": 0, "avg_pred_prob": None, "empirical_win_rate": None})
        else:
            n = len(pts)
            table.append({
                "bin": label,
                "count": n,
                "avg_pred_prob": round(sum(p for p, _ in pts) / n, 4),
                "empirical_win_rate": round(sum(y for _, y in pts) / n, 4),
            })
    return table
