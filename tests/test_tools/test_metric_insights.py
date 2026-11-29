"""Tests for tp_get_metric_insights (GET /health-metrics/v1/metrics/insights)."""

import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from test_tools._analysis_mocks import TEST_ACCESS_TOKEN, TIMEOUT, mock_tp_client, resp
from tp_mcp.client.http import APIResponse
from tp_mcp.tools.metrics import tp_get_metric_insights

S, E = "2026-11-01", "2026-11-28"
EMPTY = {"metricInsightsPreferences": {"insightsSourcePreferences": []}, "metricInsights": []}


@contextmanager
def insights_http(response=None, side_effect=None, athlete_id=123456):
    """Patch TPClient / httpx.AsyncClient where tp_get_metric_insights looks them up; yield http.get."""
    http = AsyncMock()
    if side_effect is not None:
        http.get.side_effect = side_effect
    else:
        http.get.return_value = response
    with patch("tp_mcp.tools.metrics.TPClient") as tp, patch("tp_mcp.tools.metrics.httpx.AsyncClient") as hc:
        tp.return_value.__aenter__.return_value = mock_tp_client(athlete_id)
        hc.return_value.__aenter__.return_value = http
        yield http.get


class TestRequest:
    async def test_url_query_and_bearer_headers(self):
        with insights_http(resp(200, EMPTY)) as get:
            r = await tp_get_metric_insights(S, E)
        get.assert_awaited_once()
        assert get.call_args.args[0] == "https://api.peakswaresb.com/health-metrics/v1/metrics/insights"
        assert get.call_args.kwargs["params"] == {"athleteId": 123456, "startDate": S, "endDate": E}
        headers = get.call_args.kwargs["headers"]
        assert headers["Authorization"] == f"Bearer {TEST_ACCESS_TOKEN}"
        assert headers["Origin"] == "https://app.trainingpeaks.com"
        assert r == {
            "start_date": S, "end_date": E, "insights": [],
            "preferences": {"insightsSourcePreferences": []}, "has_data": False,
        }

    async def test_targets_the_coached_athlete(self):
        with insights_http(resp(200, EMPTY), athlete_id=777) as get:
            await tp_get_metric_insights(S, E)
        assert get.call_args.kwargs["params"]["athleteId"] == 777

    async def test_366_days_allowed(self):
        with insights_http(resp(200, EMPTY)):
            r = await tp_get_metric_insights("2025-01-01", "2026-01-02")
        assert "isError" not in r


class TestResponse:
    async def test_items_passed_through_as_they_came(self):
        items = [{"anything": [1, {"x": None}]}, "odd", 5]
        prefs = {"insightsSourcePreferences": [{"source": "Whoop"}]}
        with insights_http(resp(200, {"metricInsights": items, "metricInsightsPreferences": prefs})):
            r = await tp_get_metric_insights(S, E)
        assert r["insights"] == items and r["preferences"] == prefs and r["has_data"] is True

    @pytest.mark.parametrize("body", [{}, {"metricInsights": None, "metricInsightsPreferences": None}])
    async def test_missing_parts_default(self, body):
        with insights_http(resp(200, body)):
            r = await tp_get_metric_insights(S, E)
        assert r["insights"] == [] and r["preferences"] == {} and r["has_data"] is False

    @pytest.mark.parametrize("odd", [5, "x", True, {"a": 1}])
    async def test_non_empty_values_of_unexpected_type_pass_through(self, odd):
        with insights_http(resp(200, {"metricInsights": odd, "metricInsightsPreferences": odd})):
            r = await tp_get_metric_insights(S, E)
        assert r["insights"] == odd and r["preferences"] == odd and r["has_data"] is True

    @pytest.mark.parametrize("empty", [0, "", False, [], {}])
    async def test_falsy_values_read_as_empty(self, empty):
        with insights_http(resp(200, {"metricInsights": empty, "metricInsightsPreferences": empty})):
            r = await tp_get_metric_insights(S, E)
        assert r["insights"] == [] and r["preferences"] == {} and r["has_data"] is False

    @pytest.mark.parametrize("body", [[], [1], None, 5, "x", True])
    async def test_non_dict_body(self, body):
        with insights_http(resp(200, body)):
            r = await tp_get_metric_insights(S, E)
        assert r["isError"] is True and r["error_code"] == "API_ERROR"

    async def test_non_json_body(self):
        bad = resp(200, None)
        bad.json.side_effect = ValueError("not json")
        with insights_http(bad):
            r = await tp_get_metric_insights(S, E)
        assert r["isError"] is True and r["error_code"] == "API_ERROR"


class TestErrors:
    @pytest.mark.parametrize("status,code", [(401, "AUTH_EXPIRED"), (404, "NOT_FOUND"), (500, "API_ERROR")])
    async def test_status_envelopes(self, status, code):
        with insights_http(resp(status, {})):
            r = await tp_get_metric_insights(S, E)
        assert r["isError"] is True and r["error_code"] == code
        assert "Workout" not in r["message"]

    async def test_timeout(self):
        with insights_http(side_effect=TIMEOUT):
            r = await tp_get_metric_insights(S, E)
        assert r["error_code"] == "NETWORK_ERROR"

    async def test_network_error(self):
        with insights_http(side_effect=httpx.ConnectError("boom")):
            r = await tp_get_metric_insights(S, E)
        assert r["error_code"] == "NETWORK_ERROR"

    async def test_no_athlete_id(self):
        with insights_http(resp(200, EMPTY), athlete_id=None) as get:
            r = await tp_get_metric_insights(S, E)
        assert r["error_code"] == "AUTH_INVALID"
        get.assert_not_awaited()

    async def test_no_access_token(self):
        with patch("tp_mcp.tools.metrics.TPClient") as tp:
            client = mock_tp_client()
            client._ensure_access_token = AsyncMock(return_value=APIResponse(success=False, message="expired"))
            tp.return_value.__aenter__.return_value = client
            r = await tp_get_metric_insights(S, E)
        assert r["error_code"] == "AUTH_INVALID"

    @pytest.mark.parametrize(
        "start,end",
        [("bad", E), (S, "2026-13-01"), ("2026-11-28", "2026-11-01"), ("2025-01-01", "2026-01-03")],  # last: 367 days
    )
    async def test_validation(self, start, end):
        r = await tp_get_metric_insights(start, end)
        assert r["isError"] is True and r["error_code"] == "VALIDATION_ERROR"


async def test_dispatch_validation_error():
    from tp_mcp.server import call_tool, list_tools

    assert "tp_get_metric_insights" in {t.name for t in await list_tools()}
    out = json.loads((await call_tool("tp_get_metric_insights", {"start_date": "x", "end_date": E}))[0].text)
    assert out["error_code"] == "VALIDATION_ERROR"
