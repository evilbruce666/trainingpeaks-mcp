"""Shared mocks for tests of tools that call the Peaksware analysis API."""

from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from tp_mcp.client.http import APIResponse

TEST_ACCESS_TOKEN = "gAAAA_test_access_token_12345"


def mock_tp_client(athlete_id=123456):
    client = AsyncMock()
    client.ensure_athlete_id = AsyncMock(return_value=athlete_id)
    client._ensure_access_token = AsyncMock(return_value=APIResponse(success=True))
    cache = MagicMock()
    cache.access_token = TEST_ACCESS_TOKEN
    client._token_cache = cache
    return client


def resp(status, body):
    m = MagicMock()
    m.status_code = status
    m.json.return_value = body
    return m


@contextmanager
def analysis_http(responses=None, side_effect=None, athlete_id=123456):
    """Patch TPClient and httpx.AsyncClient used by tp_mcp.tools.analyze.

    ``responses`` is a list of (status, body) returned by successive post() calls;
    ``side_effect`` overrides it (e.g. an httpx exception). Yields the post mock.
    """
    http = AsyncMock()
    if side_effect is not None:
        http.post.side_effect = side_effect
    else:
        http.post.side_effect = [resp(s, b) for s, b in (responses or [])]
    with patch("tp_mcp.tools.analyze.TPClient") as tp, patch("tp_mcp.tools.analyze.httpx.AsyncClient") as hc:
        tp.return_value.__aenter__.return_value = mock_tp_client(athlete_id)
        hc.return_value.__aenter__.return_value = http
        yield http.post


TIMEOUT = httpx.TimeoutException("timed out")
