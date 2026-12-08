"""TASK-021: Odds Lifecycle and Multi-Snapshot Domain Models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum


class LedgerCorruptError(Exception):
    """Raised when a lifecycle or settlement ledger file cannot be parsed."""


class AdapterError(Exception):
    """Raised when an external odds adapter fails or lacks required credentials."""


class LifecycleState(str, Enum):
    """Prediction lifecycle transition states."""

    PREDICTED = "PREDICTED"
    SNAPSHOT_TRACKED = "SNAPSHOT_TRACKED"
    LAST_PREMATCH_CAPTURED = "LAST_PREMATCH_CAPTURED"
    KICKOFF_PASSED = "KICKOFF_PASSED"
    SETTLED = "SETTLED"
    MISSING_PREDICTION_TIMESTAMP = "MISSING_PREDICTION_TIMESTAMP"
    INVALID_ODDS = "INVALID_ODDS"


class KickoffProximity(str, Enum):
    """Proximity to kickoff timestamp."""

    T_PLUS_72H = "T>72h"
    T_72H = "T-72h"
    T_48H = "T-48h"
    T_24H = "T-24h"
    T_12H = "T-12h"
    T_6H = "T-6h"
    T_2H = "T-2h"
    T_1H = "T-1h"
    POST_KICKOFF = "POST_KICKOFF"
    UNKNOWN = "UNKNOWN"


class MovementDirection(str, Enum):
    """Direction of bookmaker line movement."""

    SHORTENED = "SHORTENED"          # Odds dropped (probability increased)
    DRIFTED = "DRIFTED"              # Odds increased (probability decreased)
    STABLE = "STABLE"                # Movement < 1%
    SIGNIFICANT_MOVE = "SIGNIFICANT" # Absolute movement >= 5%


def parse_aware_utc(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime; raise ValueError if invalid or naive."""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Invalid empty timestamp: {ts!r}")
    dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must be timezone-aware: {ts!r}")
    return dt.astimezone(UTC)


def calculate_kickoff_proximity(kickoff_iso: str, ref_time: datetime) -> KickoffProximity:
    """Classify temporal distance to kickoff into standardized bands (fail-closed)."""
    if ref_time is None or ref_time.tzinfo is None:
        raise ValueError("ref_time must be timezone-aware")
    ko_dt = parse_aware_utc(kickoff_iso)
    ref_utc = ref_time.astimezone(UTC)
    diff_hours = (ko_dt - ref_utc).total_seconds() / 3600.0

    if diff_hours < 0:
        return KickoffProximity.POST_KICKOFF
    elif diff_hours <= 1.0:
        return KickoffProximity.T_1H
    elif diff_hours <= 2.0:
        return KickoffProximity.T_2H
    elif diff_hours <= 6.0:
        return KickoffProximity.T_6H
    elif diff_hours <= 12.0:
        return KickoffProximity.T_12H
    elif diff_hours <= 24.0:
        return KickoffProximity.T_24H
    elif diff_hours <= 48.0:
        return KickoffProximity.T_48H
    elif diff_hours <= 72.0:
        return KickoffProximity.T_72H
    else:
        return KickoffProximity.T_PLUS_72H


@dataclass
class SnapshotPoint:
    """Single point in time odds snapshot."""

    snapshot_id: str
    timestamp: str
    odds: float
    implied_probability: float
    proximity: KickoffProximity
    source: str = "LIVE"


@dataclass
class OddsMovementSummary:
    """Mathematical movement summary across a time series of snapshots."""

    initial_odds: float
    latest_odds: float
    last_prematch_odds: float
    delta_odds: float
    pct_change: float
    initial_implied_prob: float
    latest_implied_prob: float
    delta_implied_prob: float
    direction: MovementDirection
    is_significant: bool
    snapshots_count: int
    preliminary_clv_ratio: float
    devig_clv: float | None = None
    clv_label: str = "PRE_CLOSING_LINE_VALUE"


def compute_devig_clv(p_fair_bet: float, p_fair_last_prematch: float) -> float:
    """Compute probability-based Closing Line Value: p_fair_last_prematch / p_fair_bet - 1."""
    if p_fair_bet <= 0.0 or p_fair_last_prematch <= 0.0:
        raise ValueError("Fair probabilities must be positive for CLV calculation.")
    return round((p_fair_last_prematch / p_fair_bet) - 1.0, 4)


@dataclass
class SelectionLifecycleRecord:
    """Full lifecycle tracking record for an individual predicted selection."""

    lifecycle_id: str
    event_id: str
    fixture: str
    competition: str
    kickoff: str
    market: str
    selection: str
    bookmaker: str
    model_probability: float
    model_fair_odds: float
    model_ev_percent: float
    lifecycle_state: LifecycleState
    kickoff_proximity: KickoffProximity
    movement: OddsMovementSummary | None = None
    snapshots_timeline: list[SnapshotPoint] = field(default_factory=list)
    last_updated: str = ""
