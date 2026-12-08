"""Tests for TASK-022: Out-Of-Sample (OOS) Performance & Market Calibration Audit."""

import json

from sports_engine.oos_audit.auditor import OOSPerformanceAuditor, compute_binary_metrics
from sports_engine.oos_audit.cli import format_oos_audit_table
from sports_engine.oos_audit.domain import AuditStatus, SegmentStatus


def _real_rec(**kwargs):
    base = {
        "result_source": "PROPLINE_SCORES_API",
        "kickoff": "2026-10-01T12:00:00Z",
        "settled_at": "2026-10-01T15:00:00Z",
    }
    base.update(kwargs)
    return base


def test_compute_binary_metrics_exact_math():
    records = [
        {"status": "WON", "model_probability": 0.80, "bookmaker_odds": 1.25},  # mod p=0.8, mkt p=0.8
        {"status": "LOST", "model_probability": 0.20, "bookmaker_odds": 5.00}, # mod p=0.2, mkt p=0.2
    ]
    # For WON: (0.8 - 1)^2 = 0.04. For LOST: (0.2 - 0)^2 = 0.04. Mean Brier = 0.04
    mod_brier, mkt_brier, mod_ll, mkt_ll = compute_binary_metrics(records)
    assert mod_brier == 0.04
    assert mkt_brier == 0.04
    assert mod_ll is not None
    assert mkt_ll is not None


def test_compute_binary_metrics_ignores_push():
    records = [
        {"status": "PUSH", "model_probability": 0.50, "bookmaker_odds": 2.00},
        {"status": "WON", "model_probability": 0.70, "bookmaker_odds": 1.40},
    ]
    mod_brier, mkt_brier, _, _ = compute_binary_metrics(records)
    # Only WON record evaluated: (0.7 - 1)^2 = 0.09
    assert mod_brier == 0.09


def test_independent_events_clustering():
    # 5 distinct selections belonging to only 2 unique matches
    records = [
        _real_rec(event_id="match_1", market="correct_score", selection="1-0", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_ev_percent=5.0),
        _real_rec(event_id="match_1", market="correct_score", selection="2-0", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=3.0, model_ev_percent=5.0),
        _real_rec(event_id="match_1", market="correct_score", selection="2-1", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=4.0, model_ev_percent=5.0),
        _real_rec(event_id="match_2", market="correct_score", selection="1-0", status="WON", stake=1.0, profit=2.0, bookmaker_odds=3.0, model_ev_percent=5.0),
        _real_rec(event_id="match_2", market="correct_score", selection="0-0", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=5.0, model_ev_percent=5.0),
    ]

    auditor = OOSPerformanceAuditor(min_independent_events_threshold=5)
    report = auditor.audit(settled_records_override=records)

    overall = report.segments["All Selections"]
    assert overall.raw_selections_count == 5
    assert overall.independent_events_count == 2
    # Since 2 < threshold 5, it MUST be flagged INSUFFICIENT_SAMPLE
    assert overall.status == SegmentStatus.INSUFFICIENT_SAMPLE


def test_sample_sufficiency_threshold():
    # Create 12 unique matches
    records = [
        _real_rec(
            event_id=f"unique_match_{i}",
            status="WON" if i % 2 == 0 else "LOST",
            stake=1.0,
            profit=1.0 if i % 2 == 0 else -1.0,
            bookmaker_odds=2.0,
            model_ev_percent=2.0,
        )
        for i in range(12)
    ]

    auditor = OOSPerformanceAuditor(min_independent_events_threshold=10)
    report = auditor.audit(settled_records_override=records)

    overall = report.segments["All Selections"]
    assert overall.independent_events_count == 12
    assert overall.status == SegmentStatus.SUFFICIENT_SAMPLE


def test_no_data_segment_handling():
    # Records with odds only up to 3.0
    records = [
        _real_rec(event_id="m1", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_ev_percent=1.0)
    ]

    auditor = OOSPerformanceAuditor()
    report = auditor.audit(settled_records_override=records)

    high_odds = report.segments["Odds >= 50.0"]
    assert high_odds.status == SegmentStatus.NO_DATA
    assert high_odds.raw_selections_count == 0
    assert high_odds.model_brier_score is None


def test_awaiting_kickoff_status_when_all_pending(tmp_path):
    ledger_path = tmp_path / "ledger.json"
    data = {
        "s1": {"event_id": "e1", "status": "PENDING", "bookmaker_odds": 2.0, "model_ev_percent": 4.0},
        "s2": {"event_id": "e2", "status": "PENDING", "bookmaker_odds": 3.0, "model_ev_percent": 2.0},
    }
    ledger_path.write_text(json.dumps(data), encoding="utf-8")

    auditor = OOSPerformanceAuditor(settlement_ledger_path=ledger_path)
    report = auditor.audit()

    assert report.audit_status == AuditStatus.AWAITING_KICKOFF_AND_SETTLEMENT
    assert report.total_settled_records == 0
    assert report.total_pending_records == 2
    assert "Zero synthetic match scores generated" in report.summary_findings[1]


def test_ev_segmentation():
    records = [
        _real_rec(event_id="m1", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_ev_percent=2.0),
        _real_rec(event_id="m2", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_ev_percent=6.0),
        _real_rec(event_id="m3", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_ev_percent=12.0),
        _real_rec(event_id="m4", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_ev_percent=25.0),
    ]

    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.segments["EV > 0%"].raw_selections_count == 4
    assert report.segments["EV > 5%"].raw_selections_count == 3
    assert report.segments["EV > 10%"].raw_selections_count == 2
    assert report.segments["EV > 20%"].raw_selections_count == 1


def test_odds_bands_segmentation():
    records = [
        _real_rec(event_id="m1", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.5),
        _real_rec(event_id="m2", status="WON", stake=1.0, profit=1.0, bookmaker_odds=6.0),
        _real_rec(event_id="m3", status="WON", stake=1.0, profit=1.0, bookmaker_odds=15.0),
        _real_rec(event_id="m4", status="WON", stake=1.0, profit=1.0, bookmaker_odds=25.0),
        _real_rec(event_id="m5", status="WON", stake=1.0, profit=1.0, bookmaker_odds=60.0),
        _real_rec(event_id="m6", status="WON", stake=1.0, profit=1.0, bookmaker_odds=120.0),
    ]

    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.segments["Odds >= 2.0"].raw_selections_count == 6
    assert report.segments["Odds >= 5.0"].raw_selections_count == 5
    assert report.segments["Odds >= 10.0"].raw_selections_count == 4
    assert report.segments["Odds >= 20.0"].raw_selections_count == 3
    assert report.segments["Odds >= 50.0"].raw_selections_count == 2
    assert report.segments["Odds >= 100.0"].raw_selections_count == 1


def test_market_families_segmentation():
    records = [
        _real_rec(event_id="m1", market="1x2", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0),
        _real_rec(event_id="m2", market="totals", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0),
        _real_rec(event_id="m3", market="btts", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0),
        _real_rec(event_id="m4", market="correct_score", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0),
        _real_rec(event_id="m5", market="ht_ft", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0),
    ]

    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.segments["Market: 1X2"].raw_selections_count == 1
    assert report.segments["Market: Totals"].raw_selections_count == 1
    assert report.segments["Market: BTTS"].raw_selections_count == 1
    assert report.segments["Market: Correct Score"].raw_selections_count == 1
    assert report.segments["Market: HT/FT"].raw_selections_count == 1


def test_brier_advantage_calculation():
    # Model assigns 0.90 to WON (accurate). Market assigns 0.50 (inaccurate).
    records = [
        _real_rec(event_id="m1", status="WON", model_probability=0.90, bookmaker_odds=2.00),
    ]
    # Model Brier = (0.9 - 1)^2 = 0.01
    # Market Brier = (0.5 - 1)^2 = 0.25
    # Brier advantage = Market - Model = 0.25 - 0.01 = +0.24 (Model wins!)
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    overall = report.segments["All Selections"]
    assert overall.model_brier_score == 0.01
    assert overall.market_brier_score == 0.25
    assert overall.brier_advantage == 0.24


def test_cli_table_formatting_runs_cleanly():
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    records = [
        _real_rec(event_id="m1", market="1x2", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_ev_percent=5.0)
    ]
    report = auditor.audit(settled_records_override=records)
    table_str = format_oos_audit_table(report)
    assert "TASK-022: OUT-OF-SAMPLE (OOS) PERFORMANCE" in table_str
    assert "All Selections" in table_str


def test_model_and_movement_alignment_segmentation():
    records = [
        _real_rec(
            event_id="m1",
            market="1x2",
            selection="Arsenal",
            bookmaker="Bet365",
            status="WON",
            stake=1.0,
            profit=1.5,
            bookmaker_odds=2.5,
            model_ev_percent=10.0,
        ),
        _real_rec(
            event_id="m2",
            market="1x2",
            selection="Chelsea",
            bookmaker="Bet365",
            status="LOST",
            stake=1.0,
            profit=-1.0,
            bookmaker_odds=3.0,
            model_ev_percent=8.0,
        ),
    ]

    lifecycle = {
        "l1": {
            "event_id": "m1",
            "market": "1x2",
            "selection": "Arsenal",
            "bookmaker": "Bet365",
            "snapshots_timeline": [
                {"snapshot_id": "init_m1", "timestamp": "2026-10-01T08:00:00Z", "odds": 2.50, "source": "LIVE"},
                {"snapshot_id": "live_m1", "timestamp": "2026-10-01T11:30:00Z", "odds": 2.30, "source": "LIVE"},
            ],
            "movement": {"direction": "SHORTENED", "delta_odds": -0.20},
        },
        "l2": {
            "event_id": "m2",
            "market": "1x2",
            "selection": "Chelsea",
            "bookmaker": "Bet365",
            "snapshots_timeline": [
                {"snapshot_id": "init_m2", "timestamp": "2026-10-01T08:00:00Z", "odds": 3.00, "source": "LIVE"},
                {"snapshot_id": "live_m2", "timestamp": "2026-10-01T11:30:00Z", "odds": 3.30, "source": "LIVE"},
            ],
            "movement": {"direction": "DRIFTED", "delta_odds": 0.30},
        },
    }

    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(
        settled_records_override=records,
        lifecycle_ledger_override=lifecycle,
    )

    shortened_seg = report.segments["Model EV > 0 & Pre-Closing Shortened"]
    drifted_seg = report.segments["Model EV > 0 & Pre-Closing Drifted"]

    assert shortened_seg.raw_selections_count == 1
    assert shortened_seg.won_count == 1
    assert drifted_seg.raw_selections_count == 1
    assert drifted_seg.lost_count == 1


def test_log_loss_advantage_computation():
    records = [
        _real_rec(event_id="m1", status="WON", model_probability=0.95, bookmaker_odds=1.50),  # mkt prob = 0.6667
        _real_rec(event_id="m2", status="LOST", model_probability=0.05, bookmaker_odds=3.00), # mkt prob = 0.3333
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    overall = report.segments["All Selections"]
    assert overall.model_log_loss is not None
    assert overall.market_log_loss is not None
    # Model is far more confident on the correct outcome (0.95 vs 0.67, and 0.05 vs 0.33), so Model LL is much lower
    assert overall.model_log_loss < overall.market_log_loss
    assert overall.log_loss_advantage > 0


def test_audit_artifact_isolation(tmp_path):
    from sports_engine.oos_audit.auditor import PROJECT_ROOT

    live_artifact = PROJECT_ROOT / "artifacts" / "performance" / "TASK-022-oos-audit.json"
    mtime_before = live_artifact.stat().st_mtime if live_artifact.exists() else None

    # Without output_path, nothing is written to live artifact
    auditor_no_out = OOSPerformanceAuditor(min_independent_events_threshold=1)
    auditor_no_out.audit(
        settled_records_override=[
            {"event_id": "m1", "status": "WON", "stake": 1.0, "profit": 1.0, "bookmaker_odds": 2.0}
        ]
    )
    mtime_after = live_artifact.stat().st_mtime if live_artifact.exists() else None
    assert mtime_after == mtime_before

    # With explicit tmp_path output_path, writes only to tmp_path
    out_file = tmp_path / "custom_audit.json"
    auditor_tmp = OOSPerformanceAuditor(min_independent_events_threshold=1, output_path=out_file)
    auditor_tmp.audit(
        settled_records_override=[
            {"event_id": "m1", "status": "WON", "stake": 1.0, "profit": 1.0, "bookmaker_odds": 2.0}
        ]
    )
    assert out_file.exists()
    mtime_after_tmp = live_artifact.stat().st_mtime if live_artifact.exists() else None
    assert mtime_after_tmp == mtime_before


def test_provenance_gate_excludes_simulated_by_default():
    records = [
        {
            "event_id": "m1",
            "status": "WON",
            "stake": 1.0,
            "profit": 1.0,
            "bookmaker_odds": 2.0,
            "result_source": "SIMULATED_VERIFICATION_SAMPLE",
            "kickoff": "2026-10-10T12:00:00Z",
            "settled_at": "2026-10-03T12:00:00Z",
        }
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.total_settled_records == 0
    assert report.excluded_simulated_count == 1
    assert report.data_provenance == "SIMULATED"
    assert report.audit_status == AuditStatus.AWAITING_KICKOFF_AND_SETTLEMENT
    assert all(f.startswith("⚠ SIMULATED — NOT EVIDENCE:") for f in report.summary_findings)
    assert not any("Zero synthetic match scores generated" in f for f in report.summary_findings)


def test_provenance_gate_allows_simulated_when_enabled():
    records = [
        {
            "event_id": "m1",
            "status": "WON",
            "stake": 1.0,
            "profit": 1.0,
            "bookmaker_odds": 2.0,
            "result_source": "SIMULATED_VERIFICATION_SAMPLE",
            "kickoff": "2026-10-10T12:00:00Z",
            "settled_at": "2026-10-03T12:00:00Z",
        }
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records, allow_simulated=True)

    assert report.total_settled_records == 1
    assert report.excluded_simulated_count == 0
    assert report.data_provenance == "SIMULATED"
    assert all(f.startswith("⚠ SIMULATED — NOT EVIDENCE:") for f in report.summary_findings)


def test_provenance_gate_mixed_records():
    records = [
        _real_rec(event_id="m1", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0),
        {
            "event_id": "m2",
            "status": "LOST",
            "stake": 1.0,
            "profit": -1.0,
            "bookmaker_odds": 2.0,
            "result_source": "SIMULATED_VERIFICATION_SAMPLE",
        },
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records, allow_simulated=True)

    assert report.total_settled_records == 2
    assert report.data_provenance == "MIXED"
    assert all(f.startswith("⚠ SIMULATED — NOT EVIDENCE:") for f in report.summary_findings)


def test_invalid_settlement_timestamp_excluded():
    records = [
        _real_rec(
            event_id="m_pre",
            status="WON",
            stake=1.0,
            profit=1.0,
            bookmaker_odds=2.0,
            kickoff="2026-10-10T12:00:00Z",
            settled_at="2026-10-10T12:00:00Z",  # equal -> invalid
        ),
        _real_rec(
            event_id="m_before",
            status="LOST",
            stake=1.0,
            profit=-1.0,
            bookmaker_odds=2.0,
            kickoff="2026-10-10T12:00:00Z",
            settled_at="2026-10-09T12:00:00Z",  # before -> invalid
        ),
        _real_rec(
            event_id="m_valid",
            status="WON",
            stake=1.0,
            profit=1.0,
            bookmaker_odds=2.0,
        ),
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.total_settled_records == 1
    assert report.excluded_invalid_settlement_count == 2
    assert report.data_provenance == "REAL"


def test_simulated_movement_excluded_from_audit():
    records = [
        _real_rec(
            event_id="m1",
            market="1x2",
            selection="Arsenal",
            bookmaker="Bet365",
            status="WON",
            stake=1.0,
            profit=1.5,
            bookmaker_odds=2.5,
            model_ev_percent=10.0,
        ),
    ]
    lifecycle = {
        "l1": {
            "event_id": "m1",
            "market": "1x2",
            "selection": "Arsenal",
            "bookmaker": "Bet365",
            "snapshots_timeline": [
                {"snapshot_id": "init_m1", "timestamp": "2026-10-01T08:00:00Z", "odds": 2.50, "source": "LIVE"},
                {"snapshot_id": "snap_t24_m1", "timestamp": "2026-10-01T10:00:00Z", "odds": 2.20, "source": "SIMULATED"},
            ],
            "movement": {"direction": "SHORTENED", "delta_odds": -0.30},
        },
    }
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records, lifecycle_ledger_override=lifecycle)

    short_seg = report.segments["Model EV > 0 & Pre-Closing Shortened"]
    assert short_seg.status == SegmentStatus.NO_DATA
    assert short_seg.notes == "NO_DATA (simulated movement excluded)"


def test_corrupt_settlement_json_raises_ledger_corrupt_error(tmp_path):
    import pytest

    from sports_engine.oos_audit.domain import LedgerCorruptError

    bad_path = tmp_path / "bad_settlement.json"
    bad_path.write_text("{bad json", encoding="utf-8")
    auditor = OOSPerformanceAuditor(settlement_ledger_path=bad_path)
    with pytest.raises(LedgerCorruptError):
        auditor.audit()


def test_compute_binary_metrics_excludes_invalid_odds_and_probs():
    from sports_engine.oos_audit.auditor import compute_binary_metrics_detailed

    records = [
        {"status": "WON", "model_probability": 0.80, "bookmaker_odds": 1.25},
        {"status": "WON", "model_probability": 0.80, "bookmaker_odds": 1.00},  # invalid odds <= 1
        {"status": "LOST", "model_probability": 0.0, "bookmaker_odds": 2.00},  # invalid prob == 0
        {"status": "LOST", "model_probability": 1.0, "bookmaker_odds": 2.00},  # invalid prob == 1
    ]
    mod_brier, _, _, _, excluded = compute_binary_metrics_detailed(records)
    assert excluded == 3
    assert mod_brier == 0.04


def test_status_taxonomy_void_push_and_unknown_raises():
    import pytest

    records = [
        _real_rec(event_id="m1", status="WON", stake=10.0, profit=10.0, bookmaker_odds=2.0, model_probability=0.5),
        _real_rec(event_id="m2", status="LOST", stake=10.0, profit=-10.0, bookmaker_odds=2.0, model_probability=0.5),
        _real_rec(event_id="m3", status="PUSH", stake=10.0, profit=0.0, bookmaker_odds=2.0, model_probability=0.5),
        _real_rec(event_id="m4", status="VOID", stake=10.0, profit=0.0, bookmaker_odds=2.0, model_probability=0.5),
        _real_rec(event_id="m5", status="POSTPONED", stake=10.0, profit=0.0, bookmaker_odds=2.0, model_probability=0.5),
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.void_count == 2
    assert report.audit_status == AuditStatus.COMPLETE_SETTLEMENT
    overall = report.segments["All Selections"]
    # Win rate excludes PUSH & VOID: 1 / (1 + 1) = 50.0%
    assert overall.win_rate_percent == 50.0
    # ROI denominator excludes VOID/POSTPONED (only WON+LOST+PUSH = 30.0 staked)
    assert overall.total_staked == 30.0

    with pytest.raises(ValueError, match="UNKNOWN_STATUS"):
        auditor.audit(settled_records_override=[_real_rec(event_id="m6", status="BOGUS")])


def test_missing_event_id_excluded_and_counted():
    records = [
        _real_rec(status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0),  # missing event_id
        _real_rec(event_id="m1", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=2.0),
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.excluded_missing_event_id_count == 1
    assert report.total_settled_records == 1
    assert report.segments["All Selections"].raw_selections_count == 1


def test_min_independent_events_threshold_respected():
    records = [
        _real_rec(event_id=f"m{i}", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0)
        for i in range(12)
    ]
    auditor_strict = OOSPerformanceAuditor(min_independent_events_threshold=15)
    report_strict = auditor_strict.audit(settled_records_override=records)
    assert report_strict.segments["All Selections"].status == SegmentStatus.INSUFFICIENT_SAMPLE

    auditor_low = OOSPerformanceAuditor(min_independent_events_threshold=3)
    report_low = auditor_low.audit(settled_records_override=records[:3])
    assert report_low.segments["All Selections"].status == SegmentStatus.SUFFICIENT_SAMPLE


def test_devig_market_baseline_and_incomplete_group_exclusion():
    # Complete 1X2 group (3 outcomes) with overround, plus 1 incomplete 1X2 group (1 outcome)
    # True probs: 0.50, 0.25, 0.25; with ~5% vig -> odds: 1.90, 3.80, 3.80. When Away (0.25) wins, vigged 1/odds is worse than de-vigged.
    records = [
        _real_rec(event_id="m1", market="1x2", selection="Home", bookmaker="pinnacle", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=1.90, model_probability=0.50),
        _real_rec(event_id="m1", market="1x2", selection="Draw", bookmaker="pinnacle", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=3.80, model_probability=0.25),
        _real_rec(event_id="m1", market="1x2", selection="Away", bookmaker="pinnacle", status="WON", stake=1.0, profit=2.80, bookmaker_odds=3.80, model_probability=0.25),
        # Incomplete 1X2 group on m2 (only 1 outcome)
        _real_rec(event_id="m2", market="1x2", selection="Home", bookmaker="pinnacle", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.00, model_probability=0.50),
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.excluded_incomplete_market_group_count == 1
    overall = report.segments["All Selections"]
    assert overall.excluded_incomplete_market_group_count == 1
    assert overall.devig_market_brier_score is not None
    # On m1, de-vigged probs are exact (0.50, 0.25, 0.25) == model_probability -> devig_market_brier < raw vigged brier on m1
    m1_only = auditor.audit(settled_records_override=records[:3]).segments["All Selections"]
    assert m1_only.devig_market_brier_score < m1_only.market_brier_score


def test_selection_deduplication_policies():
    records = [
        _real_rec(event_id="m1", market="1x2", selection="Home", bookmaker="pinnacle", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.00, model_probability=0.55),
        _real_rec(event_id="m1", market="1x2", selection="Home", bookmaker="betmgm", status="WON", stake=1.0, profit=1.1, bookmaker_odds=2.10, model_probability=0.55),
        _real_rec(event_id="m1", market="1x2", selection="Home", bookmaker="bovada", status="WON", stake=1.0, profit=1.2, bookmaker_odds=2.20, model_probability=0.55),
    ]
    r_med = OOSPerformanceAuditor(min_independent_events_threshold=1, selection_dedup_policy="median_odds").audit(settled_records_override=records)
    assert r_med.segments["All Selections"].raw_selections_count == 1
    assert r_med.segments["All Selections"].total_profit == 1.10

    r_best = OOSPerformanceAuditor(min_independent_events_threshold=1, selection_dedup_policy="best_odds").audit(settled_records_override=records)
    assert r_best.segments["All Selections"].raw_selections_count == 1
    assert r_best.segments["All Selections"].total_profit == 1.20
    assert any("WINNER'S CURSE RISK" in f for f in r_best.summary_findings)

    r_pin = OOSPerformanceAuditor(min_independent_events_threshold=1, selection_dedup_policy="pinnacle_only").audit(settled_records_override=records)
    assert r_pin.segments["All Selections"].raw_selections_count == 1
    assert r_pin.segments["All Selections"].total_profit == 1.00


def test_event_cluster_weighted_metrics_and_bootstrap_ci():
    # Event 1: 4 losing bets (-4 profit on 4 stake -> -100% event ROI)
    # Event 2: 1 winning bet (+2 profit on 1 stake -> +200% event ROI)
    records = [
        _real_rec(event_id="e1", market="totals", selection=f"S{i}", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=2.0, model_probability=0.5)
        for i in range(4)
    ] + [
        _real_rec(event_id="e2", market="1x2", selection="Home", status="WON", stake=1.0, profit=2.0, bookmaker_odds=3.0, model_probability=0.4)
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)
    overall = report.segments["All Selections"]

    # Selection-weighted ROI: (-4 + 2) / 5 = -40.0%
    assert overall.realized_roi_percent == -40.0
    # Event-weighted ROI: (-100.0 + 200.0) / 2 = +50.0%
    assert overall.event_weighted_roi_percent == 50.0
    assert overall.roi_bootstrap_ci_95 is not None
    assert overall.roi_bootstrap_ci_95[0] <= overall.roi_bootstrap_ci_95[1]


def test_multiclass_log_loss_and_rps_for_1x2():
    records = [
        _real_rec(event_id="m1", market="1x2", selection="Home", bookmaker="pinnacle", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_probability=0.60),
        _real_rec(event_id="m1", market="1x2", selection="Draw", bookmaker="pinnacle", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=3.5, model_probability=0.25),
        _real_rec(event_id="m1", market="1x2", selection="Away", bookmaker="pinnacle", status="LOST", stake=1.0, profit=-1.0, bookmaker_odds=4.0, model_probability=0.15),
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)
    seg_1x2 = report.segments["Market: 1X2"]
    assert seg_1x2.multiclass_log_loss is not None
    assert seg_1x2.multiclass_rps is not None


def test_reliability_table_and_multiple_testing_guardrails():
    records = [
        _real_rec(event_id="m1", status="WON", stake=1.0, profit=1.0, bookmaker_odds=2.0, model_probability=0.60, model_ev_percent=10.0),
    ]
    auditor = OOSPerformanceAuditor(min_independent_events_threshold=1)
    report = auditor.audit(settled_records_override=records)

    assert report.segments_evaluated_count == len(report.segments)
    assert report.segments["All Selections"].statistical_label == "exploratory (no multiple-testing correction)"
    assert len(report.reliability_table) == 6
    assert "EV > 5%" in report.primary_hypothesis_result["hypothesis"]

