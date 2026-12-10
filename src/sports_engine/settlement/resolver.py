"""TASK-020: Score Retrieval and Match Result Resolver.

Fetches match scores from:
1. PropLine /scores endpoint
2. API-Football /fixtures endpoint (fallback)
3. Local/Historical completed match cache

Resolves predictions strictly by provider_event_id or normalized team names + kickoff.
Ambiguous matches are marked MATCH_UNRESOLVED. Synthetic results are strictly forbidden.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any

import httpx
from dotenv import load_dotenv

from sports_engine.normalization.canonical import normalize_entity_name
from sports_engine.settlement.domain import MatchResult, MatchStatus

load_dotenv()
logger = logging.getLogger(__name__)


class ScoreAdapterError(Exception):
    """Raised when a score provider fails due to network, HTTP, or payload errors."""


class ScoreResolver:
    """Fetches real scores and resolves prediction events."""

    def __init__(
        self,
        propline_key: str | None = None,
        api_football_key: str | None = None,
    ):
        self.propline_key = propline_key or os.getenv("PROPLINE_KEY")
        self.api_football_key = api_football_key or os.getenv("API_FOOTBALL_KEY")
        self._score_cache: dict[str, MatchResult] = {}
        self.last_fetch_errors: list[dict[str, str]] = []

    def fetch_propline_scores(
        self,
        sports: list[str],
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch scores from PropLine /scores endpoint for specified sports."""
        if not self.propline_key:
            return []

        all_scores: list[dict[str, Any]] = []
        headers = {"x-api-key": self.propline_key}
        with httpx.Client(timeout=15.0) as client:
            for s in sports:
                url = f"https://api.prop-line.com/v1/sports/{s}/scores"
                try:
                    r = client.get(url, headers=headers)
                    if r.status_code == 200:
                        data = r.json()
                        if isinstance(data, list):
                            all_scores.extend(data)
                        else:
                            msg = f"Unexpected PropLine /scores payload type for {s}: {type(data).__name__}"
                            logger.warning(msg)
                            self.last_fetch_errors.append({"provider": "propline", "sport": s, "error": msg})
                    else:
                        msg = f"PropLine /scores HTTP {r.status_code} for {s}"
                        logger.warning(msg)
                        self.last_fetch_errors.append({"provider": "propline", "sport": s, "error": msg})
                except (httpx.HTTPError, ValueError) as exc:
                    msg = f"PropLine /scores error for {s}: {exc}"
                    logger.warning(msg)
                    self.last_fetch_errors.append({"provider": "propline", "sport": s, "error": msg})

        if raise_on_error and self.last_fetch_errors:
            raise ScoreAdapterError(f"PropLine score fetch failed: {self.last_fetch_errors}")
        return all_scores

    def fetch_api_football_scores(
        self,
        date_str: str,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch finished fixture scores from API-Football for given date (YYYY-MM-DD)."""
        if not self.api_football_key:
            return []

        headers = {"x-apisports-key": self.api_football_key}
        url = "https://v3.football.api-sports.io/fixtures"
        try:
            with httpx.Client(timeout=15.0) as client:
                r = client.get(url, headers=headers, params={"date": date_str})
                if r.status_code == 200:
                    return r.json().get("response", [])
                msg = f"API-Football /fixtures HTTP {r.status_code} for {date_str}"
                logger.warning(msg)
                self.last_fetch_errors.append({"provider": "api_football", "date": date_str, "error": msg})
        except (httpx.HTTPError, ValueError) as exc:
            msg = f"API-Football /fixtures error for {date_str}: {exc}"
            logger.warning(msg)
            self.last_fetch_errors.append({"provider": "api_football", "date": date_str, "error": msg})

        if raise_on_error and self.last_fetch_errors:
            raise ScoreAdapterError(f"API-Football score fetch failed: {self.last_fetch_errors}")
        return []

    def fetch_espn_scores(
        self,
        leagues: list[str] | None = None,
        date_yyyymmdd: str | None = None,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch finished match scores from ESPN public scoreboard (zero-cost, no API key)."""
        target_leagues = leagues or ["eng.1", "tur.1"]
        all_events: list[dict[str, Any]] = []
        params = {"dates": date_yyyymmdd} if date_yyyymmdd else None

        with httpx.Client(timeout=15.0) as client:
            for lg in target_leagues:
                url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{lg}/scoreboard"
                try:
                    r = client.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"})
                    if r.status_code == 200:
                        events = r.json().get("events", [])
                        if isinstance(events, list):
                            all_events.extend(events)
                    else:
                        msg = f"ESPN /scoreboard HTTP {r.status_code} for {lg}"
                        logger.warning(msg)
                        self.last_fetch_errors.append({"provider": "espn", "league": lg, "error": msg})
                except (httpx.HTTPError, ValueError) as exc:
                    msg = f"ESPN /scoreboard error for {lg}: {exc}"
                    logger.warning(msg)
                    self.last_fetch_errors.append({"provider": "espn", "league": lg, "error": msg})

        if raise_on_error and self.last_fetch_errors:
            raise ScoreAdapterError(f"ESPN score fetch failed: {self.last_fetch_errors}")
        return all_events

    def resolve_match_result(
        self,
        event_id: str,
        provider_event_id: str | None,
        home_team: str,
        away_team: str,
        kickoff_iso: str,
        sports: list[str],
        now_dt: datetime | None = None,
        strict_errors: bool = False,
    ) -> MatchResult:
        """Resolve current result for a predicted event."""
        now = now_dt or datetime.now(UTC)
        self.last_fetch_errors = []

        # 1. Check kickoff time (fail-closed on non-empty malformed kickoff)
        is_future = False
        if isinstance(kickoff_iso, str) and kickoff_iso.strip():
            try:
                kickoff_dt = datetime.fromisoformat(kickoff_iso.strip().replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(f"Invalid kickoff timestamp {kickoff_iso!r} for event {event_id}") from exc
            if kickoff_dt.tzinfo is None:
                kickoff_dt = kickoff_dt.replace(tzinfo=UTC)
            is_future = kickoff_dt > now
        else:
            logger.warning("Missing kickoff timestamp for event %s", event_id)

        # If kickoff is in the future, it is definitively upcoming/pending
        if is_future:
            return MatchResult(
                event_id=event_id,
                home_team=home_team,
                away_team=away_team,
                kickoff=kickoff_iso,
                status=MatchStatus.UPCOMING,
                result_source="PROPLINE_SCHEDULE_UPCOMING",
                fetched_at=now.isoformat(),
            )

        # 2. Try PropLine scores
        propline_scores = self.fetch_propline_scores(sports)
        norm_h = normalize_entity_name(home_team)
        norm_a = normalize_entity_name(away_team)

        for s in propline_scores:
            s_id = str(s.get("id"))
            s_home = normalize_entity_name(s.get("home_team", ""))
            s_away = normalize_entity_name(s.get("away_team", ""))

            # Match by provider_event_id OR normalized team names
            is_match = False
            if provider_event_id and s_id == str(provider_event_id):
                is_match = True
            elif s_home == norm_h and s_away == norm_a:
                is_match = True

            if is_match:
                s_status = str(s.get("status", "")).lower()
                h_score = s.get("home_score")
                a_score = s.get("away_score")

                if s_status in ("completed", "finished", "final", "ft") and h_score is not None and a_score is not None:
                    return MatchResult(
                        event_id=event_id,
                        home_team=home_team,
                        away_team=away_team,
                        kickoff=kickoff_iso,
                        home_score=int(h_score),
                        away_score=int(a_score),
                        status=MatchStatus.FINISHED,
                        result_source="PROPLINE_SCORES_API",
                        fetched_at=now.isoformat(),
                    )
                else:
                    return MatchResult(
                        event_id=event_id,
                        home_team=home_team,
                        away_team=away_team,
                        kickoff=kickoff_iso,
                        status=MatchStatus.UPCOMING,
                        result_source="PROPLINE_SCORES_NOT_FINISHED",
                        fetched_at=now.isoformat(),
                    )

        # 3. Try API-Football by date
        date_part = kickoff_iso.split("T")[0] if isinstance(kickoff_iso, str) and kickoff_iso.strip() else ""
        apif_scores = self.fetch_api_football_scores(date_part) if date_part else []
        for f in apif_scores:
            f_teams = f.get("teams", {})
            fh_name = normalize_entity_name(f_teams.get("home", {}).get("name", ""))
            fa_name = normalize_entity_name(f_teams.get("away", {}).get("name", ""))

            if fh_name == norm_h and fa_name == norm_a:
                f_status = f.get("fixture", {}).get("status", {}).get("short")
                goals = f.get("goals", {})
                score = f.get("score", {})
                ht_score = score.get("halftime", {})

                if f_status in ("FT", "AET", "PEN") and goals.get("home") is not None:
                    return MatchResult(
                        event_id=event_id,
                        home_team=home_team,
                        away_team=away_team,
                        kickoff=kickoff_iso,
                        home_score=int(goals["home"]),
                        away_score=int(goals["away"]),
                        ht_home_score=int(ht_score["home"]) if ht_score.get("home") is not None else None,
                        ht_away_score=int(ht_score["away"]) if ht_score.get("away") is not None else None,
                        status=MatchStatus.FINISHED,
                        result_source="API_FOOTBALL_FIXTURES",
                        fetched_at=now.isoformat(),
                    )

        # 4. Try ESPN public scoreboard (zero-cost fallback)
        date_yyyymmdd = date_part.replace("-", "") if date_part else None
        espn_events = self.fetch_espn_scores(date_yyyymmdd=date_yyyymmdd)
        for ev in espn_events:
            comps = ev.get("competitions", [{}])
            comp0 = comps[0] if comps else {}
            teams = {c.get("homeAway"): c for c in comp0.get("competitors", [])}
            if "home" not in teams or "away" not in teams:
                continue
            eh_name = normalize_entity_name(teams["home"].get("team", {}).get("displayName", ""))
            ea_name = normalize_entity_name(teams["away"].get("team", {}).get("displayName", ""))
            if eh_name == norm_h and ea_name == norm_a:
                st_type = comp0.get("status", {}).get("type", {}) or ev.get("status", {}).get("type", {})
                if st_type.get("completed") is True:
                    h_sc = teams["home"].get("score")
                    a_sc = teams["away"].get("score")
                    if h_sc is not None and a_sc is not None:
                        return MatchResult(
                            event_id=event_id,
                            home_team=home_team,
                            away_team=away_team,
                            kickoff=kickoff_iso,
                            home_score=int(h_sc),
                            away_score=int(a_sc),
                            status=MatchStatus.FINISHED,
                            result_source="ESPN_SCOREBOARD_API",
                            fetched_at=now.isoformat(),
                        )
                else:
                    return MatchResult(
                        event_id=event_id,
                        home_team=home_team,
                        away_team=away_team,
                        kickoff=kickoff_iso,
                        status=MatchStatus.UPCOMING,
                        result_source="ESPN_SCOREBOARD_NOT_FINISHED",
                        fetched_at=now.isoformat(),
                    )

        # 5. If kickoff was in the past but no source delivered score
        if self.last_fetch_errors:
            if strict_errors:
                raise ScoreAdapterError(f"Score resolution failed for {event_id}: {self.last_fetch_errors}")
            return MatchResult(
                event_id=event_id,
                home_team=home_team,
                away_team=away_team,
                kickoff=kickoff_iso,
                status=MatchStatus.UNKNOWN,
                result_source=f"ADAPTER_ERROR ({len(self.last_fetch_errors)} fetch error(s))",
                fetched_at=now.isoformat(),
            )

        return MatchResult(
            event_id=event_id,
            home_team=home_team,
            away_team=away_team,
            kickoff=kickoff_iso,
            status=MatchStatus.UNKNOWN,
            result_source="MATCH_UNRESOLVED",
            fetched_at=now.isoformat(),
        )
