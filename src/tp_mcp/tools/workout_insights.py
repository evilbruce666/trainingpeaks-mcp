"""Per-workout insight tools backed by the Peaksware analysis API.

  * ``tp_get_workout_time_in_zones`` — ``POST /workout-analysis/v1/analyze/time-in-zones``
  * ``tp_get_workout_category`` — ``POST /workout-analysis/v1/analyze/workout-categorization``
  * ``tp_get_workout_map`` — ``POST /workout-analysis/v2/analyze/map`` (a JSON *list*)
"""

from typing import Any

from pydantic import ValidationError

from tp_mcp.tools._validation import WorkoutIdInput
from tp_mcp.tools.analyze import dict_rows, run_analysis_calls, validation_error

_TIME_IN_ZONES_PATH = "/workout-analysis/v1/analyze/time-in-zones"
_CATEGORY_PATH = "/workout-analysis/v1/analyze/workout-categorization"
_MAP_PATH = "/workout-analysis/v2/analyze/map"

_CHANNELS = {"heart_rate": "HeartRate", "power": "Power", "speed": "Speed", "pace": "Pace"}
MAX_MAP_POINTS_LIMIT = 20000


def _error(code: str, message: str) -> dict[str, Any]:
    return {"isError": True, "error_code": code, "message": message}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


async def tp_get_workout_time_in_zones(workout_id: str, channel: str) -> dict[str, Any]:
    """Get time spent in each zone for one completed workout.

    Args:
        workout_id: The workout ID (from tp_get_workouts).
        channel: heart_rate, power, speed or pace.

    Returns:
        Dict with total_seconds, threshold, unit and zones (label, minimum,
        maximum, seconds). maximum can be None (e.g. the top pace zone).
    """
    try:
        wid = WorkoutIdInput(workout_id=workout_id).workout_id
    except (ValidationError, ValueError) as e:
        return validation_error(e)
    element = _CHANNELS.get(channel.strip().lower()) if isinstance(channel, str) else None
    if element is None:
        return _error("VALIDATION_ERROR", f"channel: must be one of {', '.join(_CHANNELS)}")

    bodies, err = await run_analysis_calls(wid, [(_TIME_IN_ZONES_PATH, {"element": element}, True)])
    if err or bodies is None:
        return err or {}
    body = bodies[0]
    if not isinstance(body, dict):
        return _error("API_ERROR", "Unexpected time-in-zones response.")

    zones = [
        {
            "label": z.get("label"),
            "minimum": z.get("minimum"),
            "maximum": z.get("maximum"),
            "seconds": z.get("timeInZoneSeconds"),
        }
        for z in dict_rows(body.get("zones"))
    ]
    return {
        "workout_id": wid,
        "channel": channel.strip().lower(),
        "total_seconds": body.get("totalTimeSeconds"),
        "threshold": body.get("threshold"),
        "unit": body.get("unit"),
        "zones": zones,
    }


async def tp_get_workout_category(workout_id: str) -> dict[str, Any]:
    """Get TrainingPeaks' training-category label for one workout.

    Args:
        workout_id: The workout ID (from tp_get_workouts).

    Returns:
        Dict with categorized, primary_category, secondary_category, zone_count,
        primary_zone_index, secondary_zone_index. categorized is False (and the
        rest None) for workouts without power data.
    """
    try:
        wid = WorkoutIdInput(workout_id=workout_id).workout_id
    except (ValidationError, ValueError) as e:
        return validation_error(e)

    bodies, err = await run_analysis_calls(wid, [(_CATEGORY_PATH, None, True)])
    if err or bodies is None:
        return err or {}
    body = bodies[0]
    if not isinstance(body, dict):
        return _error("API_ERROR", "Unexpected workout-category response.")

    return {
        "workout_id": wid,
        "categorized": bool(body.get("primaryCategory")),
        "primary_category": body.get("primaryCategory"),
        "secondary_category": body.get("secondaryCategory"),
        "zone_count": body.get("zoneCount"),
        "primary_zone_index": body.get("primaryCategoryZoneIndex"),
        "secondary_zone_index": body.get("secondaryCategoryZoneIndex"),
    }


def _decimate(points: list[dict[str, Any]], max_points: int) -> list[dict[str, Any]]:
    """Evenly spaced by index, always keeping the first and last point."""
    n = len(points)
    if max_points == 0 or n <= max_points:
        return points
    step = (n - 1) / (max_points - 1)
    return [points[round(i * step)] for i in range(max_points)]


async def tp_get_workout_map(workout_id: str, max_points: int = 500) -> dict[str, Any]:
    """Get the GPS track of a workout (lat/lon/distance/time), thinned for size.

    Args:
        workout_id: The workout ID (from tp_get_workouts).
        max_points: Cap on returned points (2..20000); 0 returns every point.

    Returns:
        Dict with has_gps, point_count (all GPS points), returned, points and
        bounds (min/max lat/lon over all points). Empty track when no GPS.
    """
    try:
        wid = WorkoutIdInput(workout_id=workout_id).workout_id
    except (ValidationError, ValueError) as e:
        return validation_error(e)
    if (
        not isinstance(max_points, int)
        or isinstance(max_points, bool)
        or not (max_points == 0 or 2 <= max_points <= MAX_MAP_POINTS_LIMIT)
    ):
        return _error("VALIDATION_ERROR", f"max_points: must be 0 (no thinning) or 2..{MAX_MAP_POINTS_LIMIT}")

    bodies, err = await run_analysis_calls(wid, [(_MAP_PATH, None, True)])
    if err or bodies is None:
        return err or {}
    body = bodies[0]
    if not isinstance(body, list):
        return _error("API_ERROR", "Unexpected map response.")

    valid = [p for p in body if isinstance(p, dict) and _is_number(p.get("lat")) and _is_number(p.get("lon"))]
    if not valid:
        return {
            "workout_id": wid,
            "has_gps": False,
            "point_count": 0,
            "returned": 0,
            "points": [],
            "bounds": None,
        }

    lats = [p["lat"] for p in valid]
    lons = [p["lon"] for p in valid]
    points = [
        {"time": p.get("time"), "distance": p.get("distance"), "lat": p["lat"], "lon": p["lon"]}
        for p in _decimate(valid, max_points)
    ]
    return {
        "workout_id": wid,
        "has_gps": True,
        "point_count": len(valid),
        "returned": len(points),
        "points": points,
        "bounds": {
            "min_lat": min(lats),
            "max_lat": max(lats),
            "min_lon": min(lons),
            "max_lon": max(lons),
        },
    }
