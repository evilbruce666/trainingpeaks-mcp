"""tp_get_report - TrainingPeaks reporting endpoints (power profile, mean-max bests, ...).

All reports live under ``/fitness/v1/athletes/{athlete_id}/reporting/{name}/{start}/{end}``,
the same family as ``performancedata`` used by tp_get_fitness. Data is returned as
TrainingPeaks sends it; only time-in-zones reports and mean-max bests are lightly
reshaped (see ``_transform``).
"""

import logging
import re
from datetime import date
from typing import Any

from pydantic import BaseModel, ValidationError, field_validator, model_validator

from tp_mcp.client import TPClient
from tp_mcp.tools._validation import format_validation_error

logger = logging.getLogger("tp-mcp")

MAX_RANGE_DAYS = 366
DEFAULT_POWER_PROFILE_TYPES = [2, 8]  # bike, MTB

# report -> (endpoint name, HTTP method, metric -> API code (None = metric unused))
_REPORTS: dict[str, tuple[str, str, dict[str, int] | None]] = {
    "power_profile": ("powerprofile", "POST", None),
    "mean_max_bests": ("meanmaxbests", "POST", {"heart_rate": 1, "power": 2, "speed": 3, "pace": 4}),
    "time_in_zones": ("timeinzones", "POST", {"heart_rate": 1, "power": 2, "speed": 3}),
    "time_in_zones_by_week": ("timeinzonesbyweek", "POST", {"heart_rate": 1, "power": 2, "speed": 3}),
    "fitness_history": ("fitnesshistory", "POST", {"heart_rate": 1, "speed": 2}),
    "fitness_summary": ("fitnesssummary", "GET", None),
    "workout_summary": ("workoutsummary", "POST", None),
    "nutrition": ("nutrition", "POST", None),
}

# Reports whose ``grouping`` is a closed set (value -> label); 0/unset means DEFAULT_GROUPING.
# power_profile and fitness_history pass ``grouping`` through unchecked, as before.
_GROUPINGS: dict[str, dict[int, str]] = {
    "workout_summary": {1: "day", 2: "week"},
    "nutrition": {1: "day", 2: "week", 3: "month"},
}
DEFAULT_GROUPING = 2

_ZONE_KEY = re.compile(r"^zone(\d+)Minutes$")


class ReportInput(BaseModel):
    """Validates tp_get_report arguments."""

    report: str
    start_date: date
    end_date: date
    metric: str | None = None
    workout_type_ids: list[int] | None = None
    grouping: int = 0
    group_by_sport: bool = False

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def coerce_string(cls, v: object) -> object:
        if isinstance(v, str):
            return date.fromisoformat(v)
        return v

    @field_validator("report")
    @classmethod
    def check_report(cls, v: str) -> str:
        if v not in _REPORTS:
            raise ValueError(f"Unknown report '{v}'. Valid: {', '.join(_REPORTS)}")
        return v

    @field_validator("workout_type_ids", mode="before")
    @classmethod
    def check_type_ids(cls, v: object) -> object:
        if isinstance(v, list) and any(isinstance(i, bool) for i in v):
            raise ValueError("workout_type_ids must be integers")
        return v

    @field_validator("grouping", mode="before")
    @classmethod
    def check_grouping(cls, v: object) -> object:
        if isinstance(v, bool):
            raise ValueError("grouping must be an integer")
        return v

    @model_validator(mode="after")
    def check_all(self) -> "ReportInput":
        if self.start_date > self.end_date:
            raise ValueError("start_date must be before or equal to end_date")
        if (self.end_date - self.start_date).days > MAX_RANGE_DAYS:
            raise ValueError(f"Date range too large. Maximum {MAX_RANGE_DAYS} days.")
        allowed = _GROUPINGS.get(self.report)
        if allowed is not None and self.grouping and self.grouping not in allowed:
            options = ", ".join(f"{k} ({v})" for k, v in allowed.items())
            raise ValueError(f"grouping {self.grouping} is not supported for report '{self.report}'. Valid: {options}")
        if self.grouping < 0:
            raise ValueError("grouping must be >= 0")
        if self.workout_type_ids is not None and any(i <= 0 for i in self.workout_type_ids):
            raise ValueError("workout_type_ids must be positive integers")
        metrics = _REPORTS[self.report][2]
        if metrics is not None:
            if self.metric is None:
                raise ValueError(f"metric is required for report '{self.report}'. Valid: {', '.join(metrics)}")
            if self.metric not in metrics:
                raise ValueError(
                    f"metric '{self.metric}' is not supported for report '{self.report}'. Valid: {', '.join(metrics)}"
                )
        return self


def _build_body(p: ReportInput) -> dict[str, Any] | None:
    ids = p.workout_type_ids
    metrics = _REPORTS[p.report][2]
    code = metrics[p.metric] if metrics is not None and p.metric is not None else None
    if p.report == "power_profile":
        return {"dateGrouping": p.grouping, "workoutTypeIds": ids if ids is not None else DEFAULT_POWER_PROFILE_TYPES}
    if p.report == "mean_max_bests":
        return {"workoutTypeIds": ids or [], "meanMaxBestsType": code, "tags": []}
    if p.report in ("time_in_zones", "time_in_zones_by_week"):
        return {"workoutTypeIds": ids or [], "timeInZonesType": code}
    if p.report == "fitness_history":
        return {"group": p.grouping, "workoutTypeIds": ids or [], "peakType": code}
    if p.report == "workout_summary":
        body: dict[str, Any] = {"dateGrouping": p.grouping or DEFAULT_GROUPING}
        if ids:
            body["workoutTypeIds"] = ids
        else:
            body["groupByWorkoutType"] = p.group_by_sport
        return body
    if p.report == "nutrition":
        return {"dateGrouping": p.grouping or DEFAULT_GROUPING}
    return None  # fitness_summary: GET, no body


def _fold_zones(entry: Any, trim: bool = True) -> Any:
    """Collapse ``zoneNMinutes`` keys into ``zones_minutes`` (10 numbers, trailing zeros dropped)."""
    if not isinstance(entry, dict):
        return entry
    zones: list[float] = [0] * 10
    rest: dict[str, Any] = {}
    for key, value in entry.items():
        m = _ZONE_KEY.match(key)
        if m and 1 <= int(m.group(1)) <= 10:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                zones[int(m.group(1)) - 1] = value
        else:
            rest[key] = value
    while trim and zones and zones[-1] == 0:
        zones.pop()
    rest["zones_minutes"] = zones
    return rest


def _fold_weeks(weeks: list[Any]) -> list[Any]:
    """Fold every week, then cut all of them to ONE length — the highest zone any
    week used. Trimming each week on its own gave lists of 5, 6, 7 numbers for
    the same athlete (live check 2026-11-29), which reads as different zone sets."""
    folded = [_fold_zones(e, trim=False) for e in weeks]
    used = 0
    for e in folded:
        if isinstance(e, dict):
            zones = e["zones_minutes"]
            used = max(used, max((i + 1 for i, v in enumerate(zones) if v), default=0))
    for e in folded:
        if isinstance(e, dict):
            e["zones_minutes"] = e["zones_minutes"][:used]
    return folded


def _transform(report: str, data: Any) -> Any:
    if report == "time_in_zones":
        return _fold_zones(data)
    if report == "time_in_zones_by_week":
        return _fold_weeks(data) if isinstance(data, list) else data
    if report == "mean_max_bests" and isinstance(data, dict) and isinstance(data.get("meanMaxes"), list):
        kept = [
            r for r in data["meanMaxes"]
            if not (isinstance(r, dict) and not r.get("workoutId") and r.get("value") is None)
        ]
        return {**data, "meanMaxes": kept}
    return data


async def tp_get_report(
    report: str,
    start_date: str,
    end_date: str,
    metric: str | None = None,
    workout_type_ids: list[int] | None = None,
    grouping: int = 0,
    group_by_sport: bool = False,
) -> dict[str, Any]:
    """Get a TrainingPeaks report over a date range (max 366 days).

    Args:
        report: power_profile, mean_max_bests, time_in_zones, time_in_zones_by_week,
            fitness_history, fitness_summary, workout_summary or nutrition.
        start_date: Start date (YYYY-MM-DD).
        end_date: End date (YYYY-MM-DD).
        metric: Required for mean_max_bests (heart_rate/power/speed/pace),
            time_in_zones* (heart_rate/power/speed) and fitness_history (heart_rate/speed).
        workout_type_ids: Optional workout type IDs (see tp_get_workout_types).
        grouping: Date grouping for power_profile / fitness_history (default 0);
            workout_summary: 1 day / 2 week; nutrition: 1 day / 2 week / 3 month (default 2).
        group_by_sport: workout_summary only — one row per sport (ignored when
            workout_type_ids is given).

    Returns:
        Dict with report, start_date, end_date, metric (if given) and data.
    """
    try:
        params = ReportInput(
            report=report,
            start_date=start_date,  # type: ignore[arg-type]
            end_date=end_date,  # type: ignore[arg-type]
            metric=metric,
            workout_type_ids=workout_type_ids,
            grouping=grouping,
            group_by_sport=group_by_sport,
        )
    except (ValidationError, ValueError) as e:
        msg = format_validation_error(e) if isinstance(e, ValidationError) else str(e)
        return {"isError": True, "error_code": "VALIDATION_ERROR", "message": msg}

    name, method, _ = _REPORTS[params.report]

    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {
                "isError": True,
                "error_code": "AUTH_INVALID",
                "message": "Could not get athlete ID. Re-authenticate.",
            }

        endpoint = f"/fitness/v1/athletes/{athlete_id}/reporting/{name}/{params.start_date}/{params.end_date}"
        if method == "GET":
            response = await client.get(endpoint)
        else:
            response = await client.post(endpoint, json=_build_body(params))

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        try:
            data = _transform(params.report, response.data)
        except Exception:
            logger.exception("Failed to process %s report", params.report)
            return {"isError": True, "error_code": "API_ERROR", "message": "Failed to parse report data."}

    result: dict[str, Any] = {
        "report": params.report,
        "start_date": str(params.start_date),
        "end_date": str(params.end_date),
    }
    if params.metric is not None:
        result["metric"] = params.metric
    result["data"] = data
    return result
