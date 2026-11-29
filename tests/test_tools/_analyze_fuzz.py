"""Helpers to drive ``tp_analyze_workout`` with arbitrary (also corrupted) JSON bodies.

``run_analyze`` patches the client and the HTTP layer of the module under test by
name, so the same scenario can be replayed against another copy of the module.
"""

import copy
import importlib
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

from test_tools._analysis_mocks import mock_tp_client, resp

BAD_VALUES: list[Any] = [None, 5, True, "x", [], {}, [1], float("inf"), float("nan"), 1e300]
DELETE = object()
WID = 3553733903


def summary_body() -> dict[str, Any]:
    return {
        "startTimestamp": "2025-01-08T12:00:00",
        "data": {
            "TotalElapsedTime": {"friendlyName": "Elapsed time", "value": 3600, "unit": "h:m:s"},
            "TSS": {"friendlyName": "TSS", "value": 75.2},
            "NormalizedPower": {"friendlyName": "NP", "value": 220, "unit": "W"},
            "TotalDistance": {"friendlyName": "Distance", "value": 40.5, "unit": "km"},
        },
    }


def charts_body() -> dict[str, Any]:
    return {
        "metadata": {
            "Power": {
                "friendlyName": "Power", "unit": "watts", "minimum": 0, "maximum": 800, "average": 200,
                "zones": [{"label": "1", "min": 0, "max": 150}, {"label": "2", "min": 151, "max": 200}],
            },
            "HeartRate": {"friendlyName": "Heart Rate", "unit": "bpm", "minimum": 80, "maximum": 185, "average": 145},
        },
        "data": [
            {"time": 0, "Power": 150, "HeartRate": 120},
            {"time": 4, "Power": 200, "HeartRate": 135},
            {"time": 8, "Power": 220, "HeartRate": 145},
        ],
    }


def coarse_charts_body() -> dict[str, Any]:
    """Downsampled full-span response (span 1000 s, 11 points) — triggers the windowed refetch."""
    body = charts_body()
    body["data"] = [{"time": t, "Power": 150 + t // 100, "Distance": t * 3.0} for t in range(0, 1001, 100)]
    return body


def laps_body() -> dict[str, Any]:
    return {
        "columnMetadata": {
            "Name": {"friendlyName": "Name", "type": "string"},
            "AveragePower": {"friendlyName": "Avg power", "unit": "W", "type": "number"},
        },
        "data": [
            {
                "id": 0, "Name": "Lap 1", "TotalElapsedTime": 1200, "AveragePower": 210,
                "WorkoutStepIndex": 0, "Intensity": "Active", "LapTrigger": "Distance",
            },
            {"id": 1, "Name": "Lap 2", "TotalElapsedTime": 600, "AveragePower": 190},
        ],
        "lapDetectionState": {"powerIntervalsDetected": False},
        "lapSources": {"Device": 2},
    }


def window_rows(start: int, stop: int) -> list[dict[str, Any]]:
    return [{"time": t, "Power": 100 + t % 7, "Distance": t * 3.0} for t in range(start, stop + 1)]


def default_window(body: dict[str, Any]) -> dict[str, Any]:
    return {"data": window_rows(body["startOffsetSeconds"], body["stopOffsetSeconds"])}


class Status:
    """A non-200 answer for one endpoint."""

    def __init__(self, code: int) -> None:
        self.code = code


async def run_analyze(
    summary: Any,
    charts: Any,
    laps: Any,
    window: Callable[[dict[str, Any]], Any] | None = default_window,
    module: str = "tp_mcp.tools.analyze",
    data_dir: Any = None,
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """Run tp_analyze_workout; return ``(result_or_exception, [(url, json), ...])``."""
    mod = importlib.import_module(module)
    calls: list[tuple[str, dict[str, Any]]] = []

    async def post(url: str, headers: Any = None, json: Any = None) -> Any:
        calls.append((url, json))
        if url.endswith("/summary"):
            body: Any = summary
        elif url.endswith("/charts"):
            body = window(json) if "startOffsetSeconds" in json and window is not None else charts
        else:
            body = laps
        if isinstance(body, Status):
            return resp(body.code, {})
        return resp(200, body)

    http = AsyncMock()
    http.post.side_effect = post
    with patch(f"{module}.TPClient") as tp, patch(f"{module}.httpx.AsyncClient") as hc:
        tp.return_value.__aenter__.return_value = mock_tp_client()
        hc.return_value.__aenter__.return_value = http
        if data_dir is not None:
            with patch.object(mod, "ANALYSIS_DATA_DIR", data_dir):
                return await _call(mod, calls)
        return await _call(mod, calls)


async def _call(mod: Any, calls: list[tuple[str, dict[str, Any]]]) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    try:
        result: Any = await mod.tp_analyze_workout(str(WID))
    except Exception as exc:  # the harness reports it, the tests assert it never happens
        result = exc
    return result, calls


def _children(obj: Any) -> Iterator[Any]:
    if isinstance(obj, dict):
        yield from obj
    elif isinstance(obj, list):
        yield from range(len(obj)) if len(obj) <= 12 else (0, len(obj) - 1)


def paths(obj: Any, prefix: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    """Every path in a JSON value (all elements of lists up to 12 items, else first and last), the root included."""
    yield prefix
    for key in _children(obj):
        yield from paths(obj[key], (*prefix, key))


def mutate(obj: Any, path: tuple[Any, ...], value: Any) -> Any:
    """Copy of ``obj`` with the node at ``path`` replaced by ``value`` (or deleted)."""
    if not path:
        return None if value is DELETE else copy.deepcopy(value)
    out = copy.deepcopy(obj)
    node = out
    for key in path[:-1]:
        node = node[key]
    if value is DELETE:
        if isinstance(node, dict):
            del node[path[-1]]
        else:
            node.pop(path[-1])
    else:
        node[path[-1]] = copy.deepcopy(value)
    return out


def mutations(body: Any) -> Iterator[tuple[str, Any]]:
    for path in paths(body):
        for value in [*BAD_VALUES, DELETE]:
            label = "/".join(str(p) for p in path) or "<root>"
            yield f"{label}={'DELETE' if value is DELETE else repr(value)}", mutate(body, path, value)
