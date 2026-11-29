"""Tests for tp_get_report."""

from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.http import APIResponse, ErrorCode
from tp_mcp.tools.reports import tp_get_report

S, E = "2026-01-01", "2026-03-31"


async def _run(response, **kwargs):
    """Call tp_get_report with a mocked client; return (result, instance)."""
    with patch("tp_mcp.tools.reports.TPClient") as mock_client:
        inst = AsyncMock()
        inst.ensure_athlete_id = AsyncMock(return_value=42)
        inst.post = AsyncMock(return_value=response)
        inst.get = AsyncMock(return_value=response)
        mock_client.return_value.__aenter__.return_value = inst
        args = {"start_date": S, "end_date": E, **kwargs}
        result = await tp_get_report(**args)
    return result, inst


def ok(data):
    return APIResponse(success=True, data=data)


BASE = "/fitness/v1/athletes/42/reporting"


class TestRequests:
    async def test_power_profile_defaults(self):
        profiles = [{"meanMaxInterval": "MM5Seconds", "values": [1]}]
        data = {"startDate": S, "endDate": E, "powerProfilesByMeanMaxInterval": profiles}
        r, inst = await _run(ok(data), report="power_profile")
        inst.post.assert_awaited_once_with(
            f"{BASE}/powerprofile/{S}/{E}", json={"dateGrouping": 0, "workoutTypeIds": [2, 8]}
        )
        assert r == {"report": "power_profile", "start_date": S, "end_date": E, "data": data}

    async def test_power_profile_custom(self):
        _, inst = await _run(ok({}), report="power_profile", workout_type_ids=[3], grouping=2)
        assert inst.post.call_args.kwargs["json"] == {"dateGrouping": 2, "workoutTypeIds": [3]}

    @pytest.mark.parametrize("metric,code", [("heart_rate", 1), ("power", 2), ("speed", 3), ("pace", 4)])
    async def test_mean_max_bests_body(self, metric, code):
        r, inst = await _run(ok({"meanMaxes": []}), report="mean_max_bests", metric=metric)
        assert inst.post.call_args.args[0] == f"{BASE}/meanmaxbests/{S}/{E}"
        assert inst.post.call_args.kwargs["json"] == {"workoutTypeIds": [], "meanMaxBestsType": code, "tags": []}
        assert r["metric"] == metric

    async def test_mean_max_bests_drops_empty_rows(self):
        rows = [
            {"workoutId": 0, "date": None, "label": "MM1Seconds", "value": None},
            {"workoutId": 11, "date": "2026-02-01", "label": "MM12Seconds", "value": 500},
            {"workoutId": 12, "date": "2026-02-02", "label": "MM5Seconds", "value": 0},
        ]
        data = {"meanMaxes": rows, "personId": 42, "startDate": S, "endDate": E}
        r, _ = await _run(ok(data), report="mean_max_bests", metric="power", workout_type_ids=[2])
        assert [x["workoutId"] for x in r["data"]["meanMaxes"]] == [11, 12]
        assert r["data"]["personId"] == 42

    @pytest.mark.parametrize(
        "report,endpoint",
        [("time_in_zones", "timeinzones"), ("time_in_zones_by_week", "timeinzonesbyweek")],
    )
    @pytest.mark.parametrize("metric,code", [("heart_rate", 1), ("power", 2), ("speed", 3)])
    async def test_time_in_zones_body(self, report, endpoint, metric, code):
        _, inst = await _run(ok({}), report=report, metric=metric)
        assert inst.post.call_args.args[0] == f"{BASE}/{endpoint}/{S}/{E}"
        assert inst.post.call_args.kwargs["json"] == {"workoutTypeIds": [], "timeInZonesType": code}

    @pytest.mark.parametrize("metric,code", [("heart_rate", 1), ("speed", 2)])
    async def test_fitness_history_body(self, metric, code):
        weeks = [{"startDate": S, "endDate": S, "totalTSS": 1.0, "peak01": 167.0, "peak01WorkoutIds": [1]}]
        r, inst = await _run(ok(weeks), report="fitness_history", metric=metric, grouping=1, workout_type_ids=[1, 2])
        assert inst.post.call_args.args[0] == f"{BASE}/fitnesshistory/{S}/{E}"
        assert inst.post.call_args.kwargs["json"] == {"group": 1, "workoutTypeIds": [1, 2], "peakType": code}
        assert r["data"] == weeks  # passed through untouched

    async def test_fitness_summary_is_get_without_body(self):
        data = [{"distanceActual": 1.0, "distancePlanned": 2.0}]
        r, inst = await _run(ok(data), report="fitness_summary")
        inst.get.assert_awaited_once_with(f"{BASE}/fitnesssummary/{S}/{E}")
        inst.post.assert_not_awaited()
        assert r["data"] == data and "metric" not in r


class TestWorkoutSummaryAndNutrition:
    async def test_workout_summary_defaults_to_weekly_ungrouped(self):
        data = {"dateIndices": ["2026-01-05T00:00:00"], "data": [{"workoutTypeId": 2, "distanceActual": 1.5}]}
        r, inst = await _run(ok(data), report="workout_summary")
        inst.post.assert_awaited_once_with(
            f"{BASE}/workoutsummary/{S}/{E}", json={"dateGrouping": 2, "groupByWorkoutType": False}
        )
        assert r == {"report": "workout_summary", "start_date": S, "end_date": E, "data": data}  # as received

    @pytest.mark.parametrize("grouping,expected", [(0, 2), (1, 1), (2, 2)])
    async def test_workout_summary_grouping(self, grouping, expected):
        _, inst = await _run(ok({}), report="workout_summary", grouping=grouping)
        assert inst.post.call_args.kwargs["json"]["dateGrouping"] == expected

    async def test_workout_summary_group_by_sport(self):
        _, inst = await _run(ok({}), report="workout_summary", group_by_sport=True, grouping=1)
        assert inst.post.call_args.kwargs["json"] == {"dateGrouping": 1, "groupByWorkoutType": True}

    @pytest.mark.parametrize("by_sport", [False, True])
    async def test_workout_summary_type_ids_replace_group_flag(self, by_sport):
        _, inst = await _run(ok({}), report="workout_summary", workout_type_ids=[2, 3], group_by_sport=by_sport)
        assert inst.post.call_args.kwargs["json"] == {"dateGrouping": 2, "workoutTypeIds": [2, 3]}

    async def test_workout_summary_empty_type_ids_use_group_flag(self):
        _, inst = await _run(ok({}), report="workout_summary", workout_type_ids=[], group_by_sport=True)
        assert inst.post.call_args.kwargs["json"] == {"dateGrouping": 2, "groupByWorkoutType": True}

    async def test_nutrition_default_and_passthrough(self):
        rows = [{"nutritionDate": "2026-01-05T00:00:00", "groupedBy": 2, "caloriesConsumed": 2000.0}]
        r, inst = await _run(ok(rows), report="nutrition")
        inst.post.assert_awaited_once_with(f"{BASE}/nutrition/{S}/{E}", json={"dateGrouping": 2})
        assert r["data"] == rows and "metric" not in r

    @pytest.mark.parametrize("grouping", [1, 2, 3])
    async def test_nutrition_grouping(self, grouping):
        _, inst = await _run(ok([]), report="nutrition", grouping=grouping, workout_type_ids=[2], group_by_sport=True)
        assert inst.post.call_args.kwargs["json"] == {"dateGrouping": grouping}  # sport args are ignored

    @pytest.mark.parametrize(
        "report,grouping,listed",
        [("workout_summary", 3, "1 (day), 2 (week)"), ("workout_summary", 7, "1 (day), 2 (week)"),
         ("nutrition", 4, "1 (day), 2 (week), 3 (month)")],
    )
    async def test_invalid_grouping_lists_valid(self, report, grouping, listed):
        r = await tp_get_report(report, S, E, grouping=grouping)
        assert r["error_code"] == "VALIDATION_ERROR" and listed in r["message"]

    @pytest.mark.parametrize("report", ["workout_summary", "nutrition"])
    async def test_negative_grouping_lists_valid(self, report):
        r = await tp_get_report(report, S, E, grouping=-1)
        assert r["error_code"] == "VALIDATION_ERROR" and "1 (day), 2 (week)" in r["message"]

    async def test_group_by_sport_reaches_the_request_through_the_server(self):
        import json

        from tp_mcp.server import call_tool

        with patch("tp_mcp.tools.reports.TPClient") as mock_client:
            inst = AsyncMock()
            inst.ensure_athlete_id = AsyncMock(return_value=42)
            inst.post = AsyncMock(return_value=ok({"dateIndices": [], "data": []}))
            mock_client.return_value.__aenter__.return_value = inst
            out = json.loads((await call_tool("tp_get_report", {
                "report": "workout_summary", "start_date": S, "end_date": E, "group_by_sport": True}))[0].text)
        assert inst.post.call_args.kwargs["json"] == {"dateGrouping": 2, "groupByWorkoutType": True}
        assert out["data"] == {"dateIndices": [], "data": []}

    async def test_metric_not_needed(self):
        for report in ("workout_summary", "nutrition"):
            r, _ = await _run(ok([]), report=report)
            assert "isError" not in r

    async def test_other_reports_keep_their_grouping_semantics(self):
        _, inst = await _run(ok({}), report="power_profile", grouping=3)
        assert inst.post.call_args.kwargs["json"]["dateGrouping"] == 3
        _, inst = await _run(ok({}), report="fitness_history", metric="speed", grouping=0)
        assert inst.post.call_args.kwargs["json"]["group"] == 0


class TestTimeInZonesFold:
    async def test_folds_and_strips_trailing_zeros(self):
        data = {"startDate": S, "endDate": E, **{f"zone{i}Minutes": 0 for i in range(1, 11)}}
        data.update(zone1Minutes=10.5, zone2Minutes=0, zone3Minutes=30, zone10Minutes=0)
        r, _ = await _run(ok(data), report="time_in_zones", metric="power")
        assert r["data"] == {"startDate": S, "endDate": E, "zones_minutes": [10.5, 0, 30]}

    async def test_ten_zones_kept(self):
        data = {f"zone{i}Minutes": i for i in range(1, 11)}
        r, _ = await _run(ok(data), report="time_in_zones", metric="heart_rate")
        assert r["data"]["zones_minutes"] == list(range(1, 11))

    async def test_all_zero_and_missing_zones(self):
        r, _ = await _run(ok({"startDate": S, "zone2Minutes": 5}), report="time_in_zones", metric="speed")
        assert r["data"]["zones_minutes"] == [0, 5]
        r, _ = await _run(ok({"startDate": S}), report="time_in_zones", metric="speed")
        assert r["data"]["zones_minutes"] == []

    async def test_by_week_list(self):
        data = [
            {"startDate": "2026-01-01", "zone1Minutes": 1, "zone2Minutes": 2},
            {"startDate": "2026-01-08", "zone1Minutes": 0, "zone2Minutes": 0},
        ]
        r, _ = await _run(ok(data), report="time_in_zones_by_week", metric="power")
        assert r["data"] == [
            {"startDate": "2026-01-01", "zones_minutes": [1, 2]},
            {"startDate": "2026-01-08", "zones_minutes": [0, 0]},
        ]

    async def test_by_week_all_weeks_share_one_length(self):
        """Live check 2026-11-29: per-week trimming gave 5, 6 and 7 numbers for one athlete."""
        data = [
            {"startDate": "2026-01-01", "zone1Minutes": 700, "zone5Minutes": 0.03},
            {"startDate": "2026-01-08", "zone1Minutes": 500, "zone6Minutes": 0.2},
            {"startDate": "2026-01-15", "zone1Minutes": 300},
        ]
        r, _ = await _run(ok(data), report="time_in_zones_by_week", metric="heart_rate")
        assert [len(w["zones_minutes"]) for w in r["data"]] == [6, 6, 6]
        assert r["data"][2]["zones_minutes"] == [300, 0, 0, 0, 0, 0]

    async def test_empty_responses(self):
        r, _ = await _run(ok([]), report="time_in_zones_by_week", metric="power")
        assert r["data"] == []
        r, _ = await _run(ok(None), report="fitness_summary")
        assert r["data"] is None


class TestErrorsAndValidation:
    @pytest.mark.parametrize("code", [ErrorCode.AUTH_EXPIRED, ErrorCode.NOT_FOUND, ErrorCode.NETWORK_ERROR])
    async def test_client_errors_propagate(self, code):
        resp = APIResponse(success=False, error_code=code, message="boom")
        r, _ = await _run(resp, report="power_profile")
        assert r == {"isError": True, "error_code": code.value, "message": "boom"}

    async def test_no_athlete(self):
        with patch("tp_mcp.tools.reports.TPClient") as mock_client:
            inst = AsyncMock()
            inst.ensure_athlete_id = AsyncMock(return_value=None)
            mock_client.return_value.__aenter__.return_value = inst
            r = await tp_get_report("power_profile", S, E)
        assert r["error_code"] == "AUTH_INVALID"

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"report": "nope"},
            {"report": "mean_max_bests"},  # metric required
            {"report": "time_in_zones"},
            {"report": "fitness_history"},
            {"report": "time_in_zones", "metric": "pace"},
            {"report": "fitness_history", "metric": "power"},
            {"report": "mean_max_bests", "metric": "cadence"},
            {"report": "power_profile", "start_date": "bad"},
            {"report": "power_profile", "start_date": "2026-05-01", "end_date": "2026-01-01"},
            {"report": "power_profile", "start_date": "2025-01-01", "end_date": "2026-01-03"},  # 367 days
            {"report": "power_profile", "grouping": -1},
            {"report": "power_profile", "workout_type_ids": [0]},
            {"report": "power_profile", "workout_type_ids": ["x"]},
        ],
    )
    async def test_validation(self, kwargs):
        args = {"start_date": S, "end_date": E, **kwargs}
        r = await tp_get_report(**args)
        assert r["isError"] is True and r["error_code"] == "VALIDATION_ERROR"

    async def test_unknown_report_lists_valid(self):
        r = await tp_get_report("x", S, E)
        for name in ("power_profile", "mean_max_bests", "fitness_summary", "time_in_zones_by_week"):
            assert name in r["message"]

    async def test_366_days_allowed(self):
        r, _ = await _run(ok({}), report="power_profile", start_date="2025-01-01", end_date="2026-01-02")
        assert "isError" not in r


class TestServerDispatch:
    """The new tools are registered and routed (validation paths make no network calls)."""

    async def test_dispatch_validation_errors(self):
        import json

        from tp_mcp.server import call_tool

        cases = [
            ("tp_get_report", {"report": "mean_max_bests", "start_date": S, "end_date": E}),
            ("tp_get_workout_map", {"workout_id": "7", "max_points": 1}),
            ("tp_get_workout_time_in_zones", {"workout_id": "7", "channel": "x"}),
            ("tp_get_power_curve", {"workout_id": "7", "detail": "x"}),
        ]
        for name, args in cases:
            out = json.loads((await call_tool(name, args))[0].text)
            assert out["error_code"] == "VALIDATION_ERROR", name

    async def test_report_schema_advertises_new_reports_and_group_by_sport(self):
        from tp_mcp.server import call_tool, list_tools

        schema = next(t for t in await list_tools() if t.name == "tp_get_report").input_schema
        assert {"workout_summary", "nutrition"} <= set(schema["properties"]["report"]["enum"])
        assert schema["properties"]["group_by_sport"] == {"type": "boolean", "default": False}
        import json

        out = json.loads((await call_tool("tp_get_report", {
            "report": "nutrition", "start_date": S, "end_date": E, "grouping": 9}))[0].text)
        assert out["error_code"] == "VALIDATION_ERROR"
