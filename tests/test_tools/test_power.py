"""Tests for tp_get_power_model and tp_get_power_curve."""

import pytest

from test_tools._analysis_mocks import TIMEOUT, analysis_http
from tp_mcp.tools.power import tp_get_power_curve, tp_get_power_model

PARAMS_OK = {
    "data": {
        "ModeledFtp": {"friendlyName": "mFTP", "value": 253, "unit": "W", "type": "number"},
        "FunctionalReserveCapacity": {"value": 3.9, "unit": "kJ"},
        "PowerMax": {"value": 435, "unit": "W"},
        "TimeToExhaustion": {"value": 2477, "type": "time"},
    }
}
PARAMS_EMPTY = {
    "data": {
        "ModeledFtp": {"friendlyName": "mFTP", "unit": "W"},
        "FunctionalReserveCapacity": {"unit": "kJ"},
        "PowerMax": {"unit": "W"},
        "TimeToExhaustion": {"type": "time"},
    },
    "noDataReason": "No usable power data",
    "noDataCategory": "NotEnoughData",
}


class TestPowerModel:
    async def test_success(self):
        with analysis_http([(200, PARAMS_OK)]) as post:
            r = await tp_get_power_model("555")
        assert r == {
            "workout_id": 555, "mftp_w": 253, "frc_kj": 3.9, "pmax_w": 435,
            "tte_seconds": 2477, "has_data": True,
        }
        assert post.call_args.args[0].endswith("/workout-analysis/v2/analyze/power/parameters")
        assert post.call_args.kwargs["json"] == {"workoutId": 555}

    async def test_no_data(self):
        with analysis_http([(200, PARAMS_EMPTY)]):
            r = await tp_get_power_model("555")
        assert r["has_data"] is False
        assert r["mftp_w"] is None and r["frc_kj"] is None and r["pmax_w"] is None and r["tte_seconds"] is None
        assert r["no_data_reason"] == "No usable power data"
        assert r["no_data_category"] == "NotEnoughData"

    async def test_zero_value_is_data(self):
        body = {"data": {"PowerMax": {"value": 0}}}
        with analysis_http([(200, body)]):
            r = await tp_get_power_model("555")
        assert r["pmax_w"] == 0 and r["has_data"] is True

    async def test_empty_body(self):
        with analysis_http([(200, {})]):
            r = await tp_get_power_model("555")
        assert r["has_data"] is False and "no_data_reason" not in r

    async def test_non_dict_response(self):
        with analysis_http([(200, [])]):
            r = await tp_get_power_model("555")
        assert r["error_code"] == "API_ERROR"

    @pytest.mark.parametrize("status,code", [(401, "AUTH_EXPIRED"), (404, "NOT_FOUND"), (500, "API_ERROR")])
    async def test_http_errors(self, status, code):
        with analysis_http([(status, {})]):
            r = await tp_get_power_model("555")
        assert r["isError"] is True and r["error_code"] == code

    async def test_timeout(self):
        with analysis_http(side_effect=TIMEOUT):
            r = await tp_get_power_model("555")
        assert r["isError"] is True and r["error_code"] == "NETWORK_ERROR"

    @pytest.mark.parametrize("bad", ["abc", "0", "-3"])
    async def test_validation(self, bad):
        r = await tp_get_power_model(bad)
        assert r["isError"] is True and r["error_code"] == "VALIDATION_ERROR"


def _grid(durations):
    return {
        "columnMetadata": {},
        "data": [
            {
                "id": i, "Duration": d, "PeakPower": 400 - i, "ModeledPower": 410 - i,
                "PeakPowerKg": 5.5, "Title": f"Ride {d}", "Date": "2026-09-19",
            }
            for i, d in enumerate(durations)
        ],
    }


def _chart(durations, current=None):
    return {
        "metadata": {},
        "data": [
            {"time": d, "CurrentWorkout": (current(d) if current else 200 + d % 7), "DateRange": 400, "Modeled": 410}
            for d in durations
        ],
    }


FULL = list(range(1, 61)) + list(range(60, 7201, 60))[1:]


class TestPowerCurve:
    async def test_summary_exact_rows(self):
        durations = [1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 9000]
        with analysis_http([(200, _grid(durations)), (200, _chart(durations))]) as post:
            r = await tp_get_power_curve("9")
        assert r["detail"] == "summary" and r["workout_id"] == 9
        assert [x["seconds"] for x in r["rows"]] == [1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200]
        assert r["row_count"] == 12
        row = r["rows"][0]
        assert set(row) == {
            "seconds", "this_workout_w", "best_90d_w", "modeled_w", "best_90d_wkg", "best_title", "best_date",
        }
        assert row["best_90d_w"] == 400 and row["modeled_w"] == 410 and row["best_90d_wkg"] == 5.5
        assert row["best_title"] == "Ride 1" and row["best_date"] == "2026-09-19"
        assert row["this_workout_w"] == 201
        assert "chart_unavailable" not in r
        paths = [c.args[0] for c in post.call_args_list]
        assert paths[0].endswith("/analyze/power/grid") and paths[1].endswith("/analyze/power/chart")

    async def test_summary_picks_nearest_and_dedupes(self):
        durations = [1, 4, 10, 100, 1000, 5000]
        with analysis_http([(200, _grid(durations)), (200, _chart(durations))]):
            r = await tp_get_power_curve("9")
        secs = [x["seconds"] for x in r["rows"]]
        assert secs == [1, 4, 10, 100, 1000, 5000]  # actual durations, no duplicates
        assert r["row_count"] == len(secs)

    async def test_full(self):
        with analysis_http([(200, _grid(FULL)), (200, _chart(FULL))]):
            r = await tp_get_power_curve("9", detail="full")
        assert r["row_count"] == len(FULL) == len(r["rows"])
        assert [x["seconds"] for x in r["rows"]] == FULL

    async def test_chart_none_values(self):
        d = [1, 60]
        chart = _chart(d, current=lambda t: None if t == 60 else 250)
        with analysis_http([(200, _grid(d)), (200, chart)]):
            r = await tp_get_power_curve("9", detail="full")
        assert [x["this_workout_w"] for x in r["rows"]] == [250, None]
        assert "chart_unavailable" not in r

    @pytest.mark.parametrize("status", [404, 500, 401])
    async def test_chart_error_degrades(self, status):
        d = [1, 60]
        with analysis_http([(200, _grid(d)), (status, {})]):
            r = await tp_get_power_curve("9", detail="full")
        assert r["chart_unavailable"] is True
        assert all(x["this_workout_w"] is None for x in r["rows"])
        assert r["row_count"] == 2

    async def test_chart_network_error_is_not_swallowed_when_raised_as_status_only(self):
        # a timeout on the chart call degrades the same way as an HTTP error
        import httpx

        from test_tools._analysis_mocks import resp

        with analysis_http(side_effect=[resp(200, _grid([1])), httpx.ReadTimeout("t")]):
            r = await tp_get_power_curve("9", detail="full")
        assert r["chart_unavailable"] is True and r["row_count"] == 1

    async def test_empty_grid(self):
        with analysis_http([(200, {"data": []}), (200, _chart([]))]):
            r = await tp_get_power_curve("9")
        assert r["rows"] == [] and r["has_data"] is False and r["row_count"] == 0

    @pytest.mark.parametrize("status,code", [(401, "AUTH_EXPIRED"), (404, "NOT_FOUND"), (500, "API_ERROR")])
    async def test_grid_errors_are_fatal(self, status, code):
        with analysis_http([(status, {})]) as post:
            r = await tp_get_power_curve("9")
        assert r["isError"] is True and r["error_code"] == code
        assert post.call_count == 1

    async def test_grid_timeout(self):
        with analysis_http(side_effect=TIMEOUT):
            r = await tp_get_power_curve("9")
        assert r["error_code"] == "NETWORK_ERROR"

    async def test_validation(self):
        assert (await tp_get_power_curve("x"))["error_code"] == "VALIDATION_ERROR"
        r = await tp_get_power_curve("9", detail="huge")
        assert r["isError"] is True and r["error_code"] == "VALIDATION_ERROR"


class TestMalformedNestedShapes:
    """Review 2026-11-29: tests covered a non-dict body only at the top level, so a
    number / bool / list where the rows or a key should be raised out of the tool."""

    @pytest.mark.parametrize("bad", [5, True, "x", {"a": 1}])
    async def test_grid_rows_of_wrong_type_read_as_no_data(self, bad):
        with analysis_http([(200, {"data": bad}), (200, _chart([1, 5]))]):
            r = await tp_get_power_curve("9")
        assert r["rows"] == [] and r["has_data"] is False

    @pytest.mark.parametrize("bad", [5, True, "x", None, {"a": 1}])
    async def test_chart_data_not_a_list_is_flagged_unavailable(self, bad):
        with analysis_http([(200, _grid([1, 5])), (200, {"data": bad})]):
            r = await tp_get_power_curve("9")
        assert [x["seconds"] for x in r["rows"]] == [1, 5]
        assert all(x["this_workout_w"] is None for x in r["rows"])
        assert r["chart_unavailable"] is True

    @pytest.mark.parametrize("body", [{}, {"meta": 1}, [], [1], 5, "x", True])
    async def test_chart_without_data_or_not_an_object_is_flagged_unavailable(self, body):
        with analysis_http([(200, _grid([1, 5])), (200, body)]):
            r = await tp_get_power_curve("9")
        assert r["chart_unavailable"] is True
        assert all(x["this_workout_w"] is None for x in r["rows"])

    @pytest.mark.parametrize("data", [[], [1, 2], [{"time": [1], "CurrentWorkout": 9}], [None, "x"]])
    async def test_chart_data_list_is_not_flagged_even_when_empty_or_junk(self, data):
        with analysis_http([(200, _grid([1, 5])), (200, {"data": data})]):
            r = await tp_get_power_curve("9")
        assert [x["seconds"] for x in r["rows"]] == [1, 5]
        assert all(x["this_workout_w"] is None for x in r["rows"])
        assert "chart_unavailable" not in r
