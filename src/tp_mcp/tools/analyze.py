"""Tool for workout analysis via the Peaksware analysis API.

TrainingPeaks retired the monolithic v1 endpoint
(``POST /workout-analysis/v1/analyze``) — confirmed dead 2026-07 (every
workout, every account, every age, 404 with an empty body from the real
backend, not the gateway — auth was never the issue). Live browser-network
tracing showed the current web app instead calls three narrower v2
endpoints per workout:

  * ``POST /workout-analysis/v2/analyze/summary`` — whole-workout totals
    (TSS/IF/NP/EF/decoupling/...).
  * ``POST /workout-analysis/v2/analyze/charts``  — per-second time-series
    plus per-channel min/max/average/zones.
  * ``POST /workout-analysis/v2/analyze/laps``    — device-recorded laps
    (WorkoutStepIndex/Intensity/LapTrigger/AveragePace/...).

All three take a body of just ``{"workoutId": <id>}`` — no
``viewingPersonId`` needed even for a coach viewing an athlete's workout
(verified live: the workout id alone is sufficient, confirmed with and
without the field for a coach-owned athlete).

The three responses are merged back into the same shape the rest of this
codebase (and any downstream consumer) already expects from
``parse_workout_analysis`` — so only this fetch layer needed to change.
``summary`` is required (its absence means the workout genuinely isn't
analyzable, mirroring the old v1 404 semantics); ``charts``/``laps`` degrade
gracefully to empty on a 404 (some entries — e.g. manually logged, no device
file — legitimately lack per-second/lap data while still having totals).
"""

import json
import logging
import math
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from tp_mcp.client import AnalysisChannel, TPClient, parse_workout_analysis
from tp_mcp.tools._validation import WorkoutIdInput, format_validation_error

logger = logging.getLogger("tp-mcp")

ANALYSIS_API_BASE = "https://api.peakswaresb.com"
ANALYSIS_TIMEOUT = 60.0
ANALYSIS_DATA_DIR = Path(tempfile.gettempdir()) / "tp-mcp" / "analysis"

_SUMMARY_PATH = "/workout-analysis/v2/analyze/summary"
_CHARTS_PATH = "/workout-analysis/v2/analyze/charts"
_LAPS_PATH = "/workout-analysis/v2/analyze/laps"

# The charts endpoint caps a full-span response at ~1000 points. For longer
# workouts that response is a shape-preserving visual downsample that is
# NOT energy-preserving: on a 90-min ride it under-reports work by ~30% and
# badly skews NP/VI computed from the saved time-series (verified live
# 2026-08-20: full-span gave 915 pts / 567 kJ vs the workout's true 807 kJ).
# Windowed requests (start/stopOffsetSeconds spans <= ~1000s) return true
# 1s-resolution data, so when the full-span response comes back coarse we
# refetch it in windows and stitch.
_CHARTS_WINDOW_SECONDS = 900
_CHARTS_MAX_WINDOWS = 48  # 12 hours; beyond that keep the downsample
_CHARTS_COARSE_DT = 1.5  # avg sample spacing (s) that flags downsampling
_CHARTS_MIN_SPAN_FOR_REFETCH = 120


def _save_analysis_json(workout_id: int, data: dict[str, Any]) -> str:
    """Save full analysis data (including time-series) to a JSON file.

    Returns:
        Absolute path to the saved file.
    """
    ANALYSIS_DATA_DIR.mkdir(parents=True, exist_ok=True)
    filepath = ANALYSIS_DATA_DIR / f"workout_{workout_id}.json"
    filepath.write_text(json.dumps(data, indent=2))
    _trim_analysis_dir(keep=filepath)
    return str(filepath)


# Full-resolution series are ~1-3 MB per workout (was ~0.3 MB downsampled), and a
# long-running server analysing a roster every day would fill the disk. Past the
# cap the oldest files go first, down to the low-water mark.
_ANALYSIS_DIR_MAX_BYTES = 1024 * 1024 * 1024
_ANALYSIS_DIR_TRIM_TO_BYTES = 768 * 1024 * 1024


def _trim_analysis_dir(keep: Path) -> None:
    try:
        files = [(f.stat().st_mtime, f.stat().st_size, f) for f in ANALYSIS_DATA_DIR.glob("workout_*.json")]
    except OSError:
        return
    total = sum(size for _, size, _ in files)
    if total <= _ANALYSIS_DIR_MAX_BYTES:
        return
    for _, size, f in sorted(files, key=lambda x: x[0]):
        if total <= _ANALYSIS_DIR_TRIM_TO_BYTES:
            break
        if f == keep:
            continue
        try:
            f.unlink()
            total -= size
        except OSError:
            logger.warning("could not remove old analysis file %s", f)


def _error_for_status(status_code: int, workout_id: str) -> dict[str, Any] | None:
    """Map a non-200 analysis-API status to our error envelope, or None for 200."""
    if status_code == 401:
        return {
            "isError": True,
            "error_code": "AUTH_EXPIRED",
            "message": "Session expired. Run 'tp-mcp auth' to re-authenticate.",
        }
    if status_code == 404:
        return {
            "isError": True,
            "error_code": "NOT_FOUND",
            "message": f"Workout {workout_id} not found for analysis.",
        }
    if status_code != 200:
        return {
            "isError": True,
            "error_code": "API_ERROR",
            "message": f"Analysis API error: {status_code}",
        }
    return None


async def _post_analysis(
    http_client: httpx.AsyncClient,
    path: str,
    headers: dict[str, str],
    workout_id: int,
    extra_body: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """POST ``{"workoutId": workout_id, **extra_body}`` to an analysis endpoint.

    Returns:
        ``(body, None)`` on success, or ``(None, error_envelope)``. The body is
        whatever JSON the endpoint returned (a dict for most endpoints, a list
        for ``/analyze/map``).
    """
    try:
        response = await http_client.post(
            f"{ANALYSIS_API_BASE}{path}",
            headers=headers,
            json={"workoutId": workout_id, **(extra_body or {})},
        )
    except httpx.TimeoutException:
        return None, {
            "isError": True,
            "error_code": "NETWORK_ERROR",
            "message": "Analysis request timed out.",
        }
    except httpx.RequestError:
        logger.exception("Network error during workout analysis (%s)", path)
        return None, {
            "isError": True,
            "error_code": "NETWORK_ERROR",
            "message": "A network error occurred.",
        }

    err = _error_for_status(response.status_code, str(workout_id))
    if err:
        return None, err

    try:
        return response.json(), None
    except Exception:
        return None, {
            "isError": True,
            "error_code": "API_ERROR",
            "message": "Failed to parse analysis response.",
        }


def _stitch_windows(windows: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Merge windowed chart rows, deduping boundary samples by time.

    ``Distance`` is accumulated, but a window that starts while the watch is
    paused returns it as 0 until the next real sample — stitched as-is, the
    series drops to 0 and jumps back by the whole distance so far, which reads
    as a GPS jump downstream. Within the stitched series it never decreases."""
    merged: list[dict[str, Any]] = []
    last_time: float | None = None
    top: float | None = None
    for rows in windows:
        for row in rows:
            raw_t = row.get("time")
            # a corrupt timestamp cannot be deduped — keep the row
            t: float | None = raw_t if _finite(raw_t) else None
            if last_time is not None and t is not None and t <= last_time:
                continue
            raw_d = row.get("Distance")
            d: float | None = raw_d if _finite(raw_d) else None
            if d is not None:
                if top is not None and d < top:
                    row = {**row, "Distance": top}
                else:
                    top = float(d)
            merged.append(row)
            if t is not None:
                last_time = t
    return merged


async def _refetch_full_resolution(
    http_client: httpx.AsyncClient,
    headers: dict[str, str],
    workout_id: int,
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Refetch chart data in windows when the full-span response is coarse.

    Returns the stitched full-resolution rows, or the original rows when they
    are already fine-grained, the span is trivial, the workout is too long,
    or any window request fails (never worse than the downsample).
    """
    times: list[float] = [r["time"] for r in rows if _finite(r.get("time"))]
    if len(times) < 2:
        return rows
    span = times[-1] - times[0]
    if span < _CHARTS_MIN_SPAN_FOR_REFETCH:
        return rows
    try:
        if span / (len(times) - 1) <= _CHARTS_COARSE_DT:
            return rows
        too_long = span / _CHARTS_WINDOW_SECONDS > _CHARTS_MAX_WINDOWS
    except OverflowError:  # int span beyond float range: not a real workout
        return rows
    if too_long:
        logger.warning(
            "workout %s: span %ss too long for windowed refetch; keeping downsample",
            workout_id,
            span,
        )
        return rows

    windows: list[list[dict[str, Any]]] = []
    start, stop = int(times[0]), int(times[-1])
    for window_start in range(start, stop + 1, _CHARTS_WINDOW_SECONDS):
        window_stop = min(window_start + _CHARTS_WINDOW_SECONDS, stop)
        try:
            response = await http_client.post(
                f"{ANALYSIS_API_BASE}{_CHARTS_PATH}",
                headers=headers,
                json={
                    "workoutId": workout_id,
                    "startOffsetSeconds": window_start,
                    "stopOffsetSeconds": window_stop,
                },
            )
        except httpx.RequestError:
            logger.warning(
                "workout %s: charts window %s-%ss errored; keeping downsample",
                workout_id,
                window_start,
                window_stop,
            )
            return rows
        if response.status_code != 200:
            logger.warning(
                "workout %s: charts window %s-%ss failed (HTTP %s); keeping downsample",
                workout_id,
                window_start,
                window_stop,
                response.status_code,
            )
            return rows
        try:
            window_body = response.json()
        except Exception:
            window_body = None
        window_data = window_body.get("data") if isinstance(window_body, dict) else None
        if not isinstance(window_body, dict) or not (window_data is None or isinstance(window_data, list)):
            logger.warning(
                "workout %s: charts window %s-%ss returned bad JSON; keeping downsample",
                workout_id,
                window_start,
                window_stop,
            )
            return rows
        windows.append(dict_rows(window_data))
    return _stitch_windows(windows)


def _finite(value: Any) -> bool:
    """True for a real, finite JSON number (bool, inf, NaN and non-numbers are not)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _stop_timestamp(start_iso: str | None, elapsed_seconds: Any) -> str | None:
    """v2's summary endpoint only gives ``startTimestamp`` — derive the stop
    from ``TotalElapsedTime`` (wall-clock elapsed, includes any pauses), to
    keep feeding the same start/stop pair the rest of the codebase expects
    (multisport-day ordering, gap detection, local-time display)."""
    if not start_iso or not isinstance(start_iso, str) or not isinstance(elapsed_seconds, (int, float)):
        return None
    try:
        start_dt = datetime.fromisoformat(start_iso)
        return (start_dt + timedelta(seconds=float(elapsed_seconds))).isoformat()
    except (ValueError, OverflowError):  # unparsable start, or inf / NaN / absurdly large elapsed
        return None


def dict_rows(value: Any) -> list[dict[str, Any]]:
    """The dict items of a JSON list, or [] when the value is not a list.

    Every analysis endpoint returns its rows as a list of objects; anything else
    (number, bool, string, null) is a malformed body and must read as «no rows»,
    not raise out of the tool (review 2026-11-29: four separate ``x or []`` loops
    each broke on a non-list)."""
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _bad_summary() -> dict[str, Any]:
    return {"isError": True, "error_code": "API_ERROR", "message": "Unexpected workout summary response."}


def _clean_channel(channel: dict[str, Any]) -> dict[str, Any]:
    """Null the fields of a chart channel that the model would reject (wrong type).

    A valid channel is returned untouched; a corrupt optional field reads as
    absent instead of failing the whole analysis."""
    try:
        AnalysisChannel.model_validate(channel)
        return channel
    except ValidationError:
        pass
    cleaned: dict[str, Any] = {}
    for key, value in channel.items():
        try:
            AnalysisChannel.model_validate({key: value})
            cleaned[key] = value
        except ValidationError:
            cleaned[key] = None
    return cleaned


def validation_error(exc: Exception) -> dict[str, Any]:
    """Build a VALIDATION_ERROR envelope from a pydantic/ValueError exception."""
    msg = format_validation_error(exc) if isinstance(exc, ValidationError) else str(exc)
    return {"isError": True, "error_code": "VALIDATION_ERROR", "message": msg}


async def _analysis_headers(client: TPClient) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    """Resolve the Bearer headers for the analysis API (different domain from the main API).

    Returns:
        ``(headers, None)`` on success, or ``(None, error_envelope)``.
    """
    athlete_id = await client.ensure_athlete_id()
    if not athlete_id:
        return None, {
            "isError": True,
            "error_code": "AUTH_INVALID",
            "message": "Could not get athlete ID. Re-authenticate.",
        }

    # Ensure we have a valid token (athlete_id may have come from cache
    # without triggering token exchange)
    token_result = await client._ensure_access_token()
    if not token_result.success:
        return None, {
            "isError": True,
            "error_code": "AUTH_INVALID",
            "message": token_result.message or "Failed to obtain access token.",
        }

    access_token = client._token_cache.access_token
    if not access_token:
        return None, {
            "isError": True,
            "error_code": "AUTH_INVALID",
            "message": "No access token available. Re-authenticate.",
        }

    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/json",
        "Origin": "https://app.trainingpeaks.com",
        "Referer": "https://app.trainingpeaks.com/",
    }, None


async def run_analysis_calls(
    workout_id: int,
    calls: list[tuple[str, dict[str, Any] | None, bool]],
) -> tuple[list[Any] | None, dict[str, Any] | None]:
    """Authenticate once, then POST each ``(path, extra_body, required)`` call in order.

    A failed *required* call (and any auth failure) aborts with its error
    envelope. A failed optional call yields ``None`` in its slot, so the tool can
    degrade instead of failing.

    Returns:
        ``(bodies, None)`` — one body per call — or ``(None, error_envelope)``.
    """
    async with TPClient() as client:
        headers, auth_err = await _analysis_headers(client)
        if headers is None:
            return None, auth_err
        bodies: list[Any] = []
        async with httpx.AsyncClient(timeout=ANALYSIS_TIMEOUT) as http_client:
            for path, extra_body, required in calls:
                body, err = await _post_analysis(http_client, path, headers, workout_id, extra_body)
                if err and required:
                    return None, err
                bodies.append(None if err else body)
    return bodies, None


async def tp_analyze_workout(workout_id: str) -> dict[str, Any]:
    """Get detailed workout analysis including metrics, zones, and lap data.

    Full time-series data is saved to a JSON file for further analysis.

    Args:
        workout_id: The workout ID (from tp_get_workouts).

    Returns:
        Dict with totals, data channels, lap data, and path to full data file.
    """
    try:
        validated = WorkoutIdInput(workout_id=workout_id)
    except (ValidationError, ValueError) as e:
        return validation_error(e)
    wid = validated.workout_id

    async with TPClient() as client:
        headers, auth_err = await _analysis_headers(client)
        if auth_err or headers is None:
            return auth_err or {}

        async with httpx.AsyncClient(timeout=ANALYSIS_TIMEOUT) as http_client:
            summary, err = await _post_analysis(http_client, _SUMMARY_PATH, headers, wid)
            if err:
                return err
            # An empty summary (null, {}, [] or no "data") was always a success with empty
            # totals — a consumer may rely on that, so it stays. Only a body of the
            # WRONG type (which used to raise) is an error.
            if not summary:
                summary = {}
            if not isinstance(summary, dict) or not isinstance(summary.get("data") or {}, dict):
                return _bad_summary()

            charts, charts_err = await _post_analysis(http_client, _CHARTS_PATH, headers, wid)
            if charts_err:
                if charts_err.get("error_code") == "NOT_FOUND":
                    logger.info("workout %s: no chart/stream data available", wid)
                    charts = None
                else:
                    return charts_err
            # charts and laps are optional: a body that is not an object reads as absent
            charts = charts if isinstance(charts, dict) else None

            charts_rows = dict_rows((charts or {}).get("data"))
            if charts_rows:
                charts_rows = await _refetch_full_resolution(
                    http_client, headers, wid, charts_rows
                )

            laps, laps_err = await _post_analysis(http_client, _LAPS_PATH, headers, wid)
            if laps_err:
                if laps_err.get("error_code") == "NOT_FOUND":
                    logger.info("workout %s: no lap data available", wid)
                    laps = None
                else:
                    return laps_err
            laps = laps if isinstance(laps, dict) else None

    summary_data = summary.get("data") or {}
    # Key totals by ``friendlyName`` (e.g. "NP", "Distance") rather than the v2
    # identifier (e.g. "NormalizedPower", "TotalDistance") to preserve the same
    # total names the old v1 endpoint returned; fall back to the identifier when
    # a channel has no friendlyName.
    totals = [
        {
            "name": meta.get("friendlyName") or name,
            "value": meta.get("value"),
            "unit": meta.get("unit"),
        }
        for name, meta in summary_data.items()
        if isinstance(meta, dict)
    ]
    start_ts = summary.get("startTimestamp")
    elapsed_meta = summary_data.get("TotalElapsedTime")
    elapsed = elapsed_meta.get("value") if isinstance(elapsed_meta, dict) else None
    stop_ts = _stop_timestamp(start_ts, elapsed)

    charts_metadata = (charts or {}).get("metadata")
    data_elements = [
        _clean_channel(
            {
                "identifier": ident,
                "name": meta.get("friendlyName"),
                "unit": meta.get("unit"),
                "min": meta.get("minimum"),
                "max": meta.get("maximum"),
                "average": meta.get("average"),
                "zones": meta.get("zones"),
            }
        )
        for ident, meta in (charts_metadata.items() if isinstance(charts_metadata, dict) else ())
        if isinstance(meta, dict)
    ]
    time_series = charts_rows if charts else []

    lap_column_meta = (laps or {}).get("columnMetadata")
    lap_columns = [
        {"identifier": ident, **meta}
        for ident, meta in (lap_column_meta.items() if isinstance(lap_column_meta, dict) else ())
        if isinstance(meta, dict)
    ]
    lap_data = dict_rows((laps or {}).get("data"))
    lap_sources = (laps or {}).get("lapSources")
    lap_detection = (laps or {}).get("lapDetectionState")

    raw_data: dict[str, Any] = {
        "workoutId": wid,
        "startTimestamp": start_ts,
        "stopTimestamp": stop_ts,
        "totals": totals,
        "dataElements": data_elements,
        "data": time_series,
        "lapData": lap_data,
        "lapColumns": lap_columns,
    }

    try:
        analysis = parse_workout_analysis(raw_data)
    except Exception:
        logger.exception("Failed to parse workout analysis")
        return {
            "isError": True,
            "error_code": "API_ERROR",
            "message": "Failed to parse workout analysis.",
        }

    # Save full raw data (including time-series) to file
    data_file = _save_analysis_json(wid, raw_data)

    # Return summary inline, point to file for full data
    totals_out = {t.name: {"value": t.value, "unit": t.unit} for t in analysis.totals}

    channels = [
        {
            k: v
            for k, v in {
                "identifier": ch.identifier,
                "name": ch.name,
                "unit": ch.unit,
                "min": ch.min,
                "max": ch.max,
                "average": ch.average,
                "zones": ch.zones,
            }.items()
            if v is not None
        }
        for ch in analysis.data_elements
    ]

    result: dict[str, Any] = {
        "workoutId": analysis.workout_id,
        "startTimestamp": analysis.start_timestamp,
        "stopTimestamp": analysis.stop_timestamp,
        "totals": totals_out,
        "dataChannels": channels,
        "lapData": analysis.lap_data,
        "lapColumns": analysis.lap_columns,
        "time_series_points": len(analysis.data),
        "data_file": data_file,
    }
    # Where the laps came from (Device / DetectedPowerInterval / ...) and which
    # detectors fired. Only present when the laps endpoint sent them.
    if lap_sources is not None:
        result["lap_sources"] = lap_sources
    if lap_detection is not None:
        result["lap_detection"] = lap_detection
    return result
