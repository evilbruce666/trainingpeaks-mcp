"""Power-model tools backed by the Peaksware analysis API.

  * ``tp_get_power_model`` — ``POST /workout-analysis/v2/analyze/power/parameters``:
    modeled FTP (mFTP), FRC, Pmax and time-to-exhaustion for one workout.
  * ``tp_get_power_curve`` — ``POST .../power/grid`` (best 90-day power per duration
    with title/date) plus ``POST .../power/chart`` (this workout's curve), merged by
    duration.

The model is computed over the 90 days ending on the workout's date; for runs it
is built from running power.
"""

from typing import Any

from pydantic import ValidationError

from tp_mcp.tools._validation import WorkoutIdInput
from tp_mcp.tools.analyze import dict_rows, run_analysis_calls, validation_error

_PARAMETERS_PATH = "/workout-analysis/v2/analyze/power/parameters"
_GRID_PATH = "/workout-analysis/v2/analyze/power/grid"
_CHART_PATH = "/workout-analysis/v2/analyze/power/chart"

SUMMARY_DURATIONS = (1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200)
_DETAILS = ("summary", "full")


def _num(value: Any) -> Any:
    """Return ``value`` if it is a real number, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def _param_value(data: dict[str, Any], key: str) -> Any:
    meta = data.get(key)
    return meta.get("value") if isinstance(meta, dict) else None


def _bad_response(what: str) -> dict[str, Any]:
    return {"isError": True, "error_code": "API_ERROR", "message": f"Unexpected {what} response."}


async def tp_get_power_model(workout_id: str) -> dict[str, Any]:
    """Get the modeled power parameters (mFTP, FRC, Pmax, TTE) for a workout.

    Args:
        workout_id: The workout ID (from tp_get_workouts).

    Returns:
        Dict with mftp_w, frc_kj, pmax_w, tte_seconds, has_data and, when the
        service reports no data, no_data_reason / no_data_category.
    """
    try:
        wid = WorkoutIdInput(workout_id=workout_id).workout_id
    except (ValidationError, ValueError) as e:
        return validation_error(e)

    bodies, err = await run_analysis_calls(wid, [(_PARAMETERS_PATH, None, True)])
    if err or bodies is None:
        return err or {}
    body = bodies[0]
    if not isinstance(body, dict):
        return _bad_response("power model")

    data = body.get("data")
    data = data if isinstance(data, dict) else {}
    result: dict[str, Any] = {
        "workout_id": wid,
        "mftp_w": _param_value(data, "ModeledFtp"),
        "frc_kj": _param_value(data, "FunctionalReserveCapacity"),
        "pmax_w": _param_value(data, "PowerMax"),
        "tte_seconds": _param_value(data, "TimeToExhaustion"),
    }
    result["has_data"] = any(
        result[k] is not None for k in ("mftp_w", "frc_kj", "pmax_w", "tte_seconds")
    )
    if "noDataReason" in body:
        result["no_data_reason"] = body["noDataReason"]
    if "noDataCategory" in body:
        result["no_data_category"] = body["noDataCategory"]
    return result


def _nearest_row(rows: list[dict[str, Any]], target: int) -> dict[str, Any]:
    """Row whose Duration equals ``target``, else the closest one (shorter wins a tie)."""
    return min(rows, key=lambda r: (abs(r["Duration"] - target), r["Duration"]))


async def tp_get_power_curve(workout_id: str, detail: str = "summary") -> dict[str, Any]:
    """Get a workout's power curve against the athlete's best over the 90 days.

    Args:
        workout_id: The workout ID (from tp_get_workouts).
        detail: "summary" (12 key durations, 1s-2h) or "full" (every duration).

    Returns:
        Dict with rows (seconds, this_workout_w, best_90d_w, modeled_w,
        best_90d_wkg, best_title, best_date) and row_count.
    """
    try:
        wid = WorkoutIdInput(workout_id=workout_id).workout_id
    except (ValidationError, ValueError) as e:
        return validation_error(e)
    if detail not in _DETAILS:
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": f"detail: must be one of {', '.join(_DETAILS)}",
        }

    bodies, err = await run_analysis_calls(
        wid,
        [(_GRID_PATH, None, True), (_CHART_PATH, None, False)],
    )
    if err or bodies is None:
        return err or {}
    grid, chart = bodies
    if not isinstance(grid, dict):
        return _bad_response("power grid")

    grid_rows = sorted(
        (r for r in dict_rows(grid.get("data")) if _num(r.get("Duration")) is not None),
        key=lambda r: r["Duration"],
    )
    if not grid_rows:
        return {"workout_id": wid, "detail": detail, "rows": [], "row_count": 0, "has_data": False}

    # A chart whose body is not an object, or whose ``data`` is not a list, is
    # corrupt (chart_unavailable). An empty ``data`` list is a real answer — a
    # short workout with no points — and is not flagged.
    chart_ok = isinstance(chart, dict) and isinstance(chart.get("data"), list)
    chart_by_time: dict[Any, Any] = {}
    if isinstance(chart, dict) and chart_ok:
        for point in dict_rows(chart["data"]):
            at = _num(point.get("time"))
            if at is not None:
                chart_by_time[at] = _num(point.get("CurrentWorkout"))

    if detail == "full":
        selected = grid_rows
    else:
        picked: dict[Any, dict[str, Any]] = {}
        for target in SUMMARY_DURATIONS:
            row = _nearest_row(grid_rows, target)
            picked.setdefault(row["Duration"], row)
        selected = list(picked.values())

    rows = [
        {
            "seconds": r["Duration"],
            "this_workout_w": chart_by_time.get(r["Duration"]),
            "best_90d_w": r.get("PeakPower"),
            "modeled_w": r.get("ModeledPower"),
            "best_90d_wkg": r.get("PeakPowerKg"),
            "best_title": r.get("Title"),
            "best_date": r.get("Date"),
        }
        for r in selected
    ]
    result: dict[str, Any] = {"workout_id": wid, "detail": detail, "rows": rows, "row_count": len(rows)}
    if not chart_ok:
        result["chart_unavailable"] = True
    return result
