"""Tests for tp_get_workout_time_in_zones, tp_get_workout_category, tp_get_workout_map."""

import pytest

from test_tools._analysis_mocks import TIMEOUT, analysis_http
from tp_mcp.tools.workout_insights import (
    tp_get_workout_category,
    tp_get_workout_map,
    tp_get_workout_time_in_zones,
)

TIZ = {
    "totalTimeSeconds": 5260,
    "threshold": 255,
    "unit": "W",
    "zones": [
        {"label": "Zone 1", "minimum": 128, "maximum": 179, "timeInZoneSeconds": 1151},
        {"label": "Zone 7", "minimum": 383, "timeInZoneSeconds": 0},
    ],
}


class TestTimeInZones:
    async def test_success(self):
        with analysis_http([(200, TIZ)]) as post:
            r = await tp_get_workout_time_in_zones("7", "power")
        assert r == {
            "workout_id": 7, "channel": "power", "total_seconds": 5260, "threshold": 255, "unit": "W",
            "zones": [
                {"label": "Zone 1", "minimum": 128, "maximum": 179, "seconds": 1151},
                {"label": "Zone 7", "minimum": 383, "maximum": None, "seconds": 0},
            ],
        }
        assert post.call_args.args[0].endswith("/workout-analysis/v1/analyze/time-in-zones")
        assert post.call_args.kwargs["json"] == {"workoutId": 7, "element": "Power"}

    @pytest.mark.parametrize(
        "channel,element",
        [("heart_rate", "HeartRate"), ("power", "Power"), ("speed", "Speed"), ("pace", "Pace")],
    )
    async def test_channel_mapping(self, channel, element):
        with analysis_http([(200, TIZ)]) as post:
            await tp_get_workout_time_in_zones("7", channel)
        assert post.call_args.kwargs["json"]["element"] == element

    async def test_no_zones(self):
        with analysis_http([(200, {"totalTimeSeconds": 0})]):
            r = await tp_get_workout_time_in_zones("7", "pace")
        assert r["zones"] == [] and r["total_seconds"] == 0

    @pytest.mark.parametrize("status,code", [(401, "AUTH_EXPIRED"), (404, "NOT_FOUND")])
    async def test_http_errors(self, status, code):
        with analysis_http([(status, {})]):
            r = await tp_get_workout_time_in_zones("7", "power")
        assert r["error_code"] == code

    async def test_timeout(self):
        with analysis_http(side_effect=TIMEOUT):
            r = await tp_get_workout_time_in_zones("7", "power")
        assert r["error_code"] == "NETWORK_ERROR"

    async def test_validation(self):
        for wid, ch in [("abc", "power"), ("7", "cadence"), ("7", ""), ("7", None)]:
            r = await tp_get_workout_time_in_zones(wid, ch)
            assert r["isError"] is True and r["error_code"] == "VALIDATION_ERROR"


CATEGORY = {
    "primaryCategory": "Anaerobic Capacity", "secondaryCategory": "Tempo",
    "zoneCount": 6, "primaryCategoryZoneIndex": 5, "secondaryCategoryZoneIndex": 2,
}


class TestCategory:
    async def test_success(self):
        with analysis_http([(200, CATEGORY)]) as post:
            r = await tp_get_workout_category("7")
        assert r == {
            "workout_id": 7, "categorized": True, "primary_category": "Anaerobic Capacity",
            "secondary_category": "Tempo", "zone_count": 6, "primary_zone_index": 5, "secondary_zone_index": 2,
        }
        assert post.call_args.args[0].endswith("/workout-analysis/v1/analyze/workout-categorization")
        assert post.call_args.kwargs["json"] == {"workoutId": 7}

    async def test_no_secondary(self):
        body = {k: v for k, v in CATEGORY.items() if not k.startswith("secondary") and "secondary" not in k.lower()}
        with analysis_http([(200, body)]):
            r = await tp_get_workout_category("7")
        assert r["categorized"] is True
        assert r["secondary_category"] is None and r["secondary_zone_index"] is None

    async def test_empty_object(self):
        with analysis_http([(200, {})]):
            r = await tp_get_workout_category("7")
        assert r["categorized"] is False
        assert r["primary_category"] is None and r["zone_count"] is None

    @pytest.mark.parametrize("status,code", [(401, "AUTH_EXPIRED"), (404, "NOT_FOUND")])
    async def test_http_errors(self, status, code):
        with analysis_http([(status, {})]):
            assert (await tp_get_workout_category("7"))["error_code"] == code

    async def test_timeout_and_validation(self):
        with analysis_http(side_effect=TIMEOUT):
            assert (await tp_get_workout_category("7"))["error_code"] == "NETWORK_ERROR"
        assert (await tp_get_workout_category("0"))["error_code"] == "VALIDATION_ERROR"


def _track(n):
    return [{"time": i, "distance": i * 3, "lat": 40.0 + i * 0.001, "lon": 29.0 + i * 0.002} for i in range(n)]


class TestMap:
    async def test_small_track_not_thinned(self):
        with analysis_http([(200, _track(10))]) as post:
            r = await tp_get_workout_map("7")
        assert r["has_gps"] is True and r["point_count"] == 10 and r["returned"] == 10
        assert r["points"][3] == {"time": 3, "distance": 9, "lat": 40.003, "lon": 29.006}
        assert r["bounds"] == {"min_lat": 40.0, "max_lat": 40.009, "min_lon": 29.0, "max_lon": 29.018}
        assert post.call_args.args[0].endswith("/workout-analysis/v2/analyze/map")
        assert post.call_args.kwargs["json"] == {"workoutId": 7}

    async def test_thinning_keeps_ends_and_is_even(self):
        with analysis_http([(200, _track(3001))]):
            r = await tp_get_workout_map("7", max_points=500)
        assert r["point_count"] == 3001 and r["returned"] == 500 == len(r["points"])
        times = [p["time"] for p in r["points"]]
        assert times[0] == 0 and times[-1] == 3000
        assert times == sorted(set(times))
        gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
        assert max(gaps) - min(gaps) <= 1
        # bounds come from the full track, not the thinned one
        assert r["bounds"]["max_lat"] == pytest.approx(43.0)

    async def test_max_points_two(self):
        with analysis_http([(200, _track(50))]):
            r = await tp_get_workout_map("7", max_points=2)
        assert [p["time"] for p in r["points"]] == [0, 49]

    async def test_zero_means_all(self):
        with analysis_http([(200, _track(1200))]):
            r = await tp_get_workout_map("7", max_points=0)
        assert r["returned"] == 1200

    async def test_skips_points_without_coordinates(self):
        track = [
            {"time": 0, "distance": 0, "lat": None, "lon": None},
            {"time": 1, "distance": 1, "lat": 40.0, "lon": 29.0},
            {"time": 2, "distance": 2},
            {"time": 3, "distance": 3, "lat": "40", "lon": 29.0},
            {"time": 4, "distance": 4, "lat": 41.0, "lon": 30.0},
            "junk",
        ]
        with analysis_http([(200, track)]):
            r = await tp_get_workout_map("7")
        assert r["point_count"] == 2 and [p["time"] for p in r["points"]] == [1, 4]

    async def test_no_gps(self):
        with analysis_http([(200, [])]):
            r = await tp_get_workout_map("7")
        assert r == {
            "workout_id": 7, "has_gps": False, "point_count": 0, "returned": 0, "points": [], "bounds": None,
        }

    async def test_all_points_invalid_is_no_gps(self):
        with analysis_http([(200, [{"time": 0, "lat": None, "lon": None}])]):
            r = await tp_get_workout_map("7")
        assert r["has_gps"] is False

    async def test_dict_response_is_api_error(self):
        with analysis_http([(200, {"data": []})]):
            r = await tp_get_workout_map("7")
        assert r["isError"] is True and r["error_code"] == "API_ERROR"

    @pytest.mark.parametrize("bad", [1, -1, 20001, "5", None, True])
    async def test_max_points_validation(self, bad):
        r = await tp_get_workout_map("7", max_points=bad)
        assert r["isError"] is True and r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.parametrize("ok", [0, 2, 20000])
    async def test_max_points_bounds_accepted(self, ok):
        with analysis_http([(200, _track(5))]):
            r = await tp_get_workout_map("7", max_points=ok)
        assert "isError" not in r

    @pytest.mark.parametrize("status,code", [(401, "AUTH_EXPIRED"), (404, "NOT_FOUND")])
    async def test_http_errors(self, status, code):
        with analysis_http([(status, {})]):
            assert (await tp_get_workout_map("7"))["error_code"] == code

    async def test_timeout_and_bad_id(self):
        with analysis_http(side_effect=TIMEOUT):
            assert (await tp_get_workout_map("7"))["error_code"] == "NETWORK_ERROR"
        assert (await tp_get_workout_map("zz"))["error_code"] == "VALIDATION_ERROR"


class TestMalformedZones:
    @pytest.mark.parametrize("bad", [5, True, "x", {"a": 1}, [1, "z"]])
    async def test_zones_of_wrong_type_read_as_empty(self, bad):
        with analysis_http([(200, {"totalTimeSeconds": 10, "zones": bad})]):
            r = await tp_get_workout_time_in_zones("7", "power")
        assert r["zones"] == [] and r["total_seconds"] == 10
