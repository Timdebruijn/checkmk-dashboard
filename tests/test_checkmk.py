"""
Tests for checkmk.py – unit tests that do not require a live Checkmk instance.
All HTTP calls are intercepted with a mock httpx2 transport.
"""

import importlib
import os
import sys
import pytest
import httpx2

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def anyio_backend():
    return "asyncio"


def _reload_checkmk(**env_overrides):
    """(Re-)import checkmk with the given environment variables set."""
    for key, value in env_overrides.items():
        os.environ[key] = value
    # Remove the cached module so its module-level os.getenv calls run again
    sys.modules.pop("checkmk", None)
    import checkmk as mod
    return mod


# ---------------------------------------------------------------------------
# validate_config
# ---------------------------------------------------------------------------

class TestValidateConfig:
    def test_raises_when_all_missing(self):
        mod = _reload_checkmk(CMK_URL="", CMK_USER="", CMK_SECRET="")
        with pytest.raises(RuntimeError, match="CMK_URL"):
            mod.validate_config()

    def test_raises_when_some_missing(self):
        mod = _reload_checkmk(CMK_URL="https://checkmk.example.com", CMK_USER="", CMK_SECRET="")
        with pytest.raises(RuntimeError, match="CMK_USER"):
            mod.validate_config()

    def test_no_raise_when_all_present(self):
        mod = _reload_checkmk(
            CMK_URL="https://checkmk.example.com",
            CMK_USER="automation",
            CMK_SECRET="secret",
        )
        mod.validate_config()  # should not raise


# ---------------------------------------------------------------------------
# _find_ticket
# ---------------------------------------------------------------------------

class TestFindTicket:
    @pytest.mark.parametrize("comment, expected", [
        ("INC0012345 – disk full", "INC0012345"),
        ("inc9999 problem acknowledged", "INC9999"),
        ("INC-1234", "INC-1234"),
        ("https://helpdesk.example.com/browse/INC-1234", "INC-1234"),
        ("See ticket INC-1234 for more information", "INC-1234"),
        ("Server-1 down, INC-1234", "INC-1234"),
    ])
    def test_ticket_found(self, comment, expected):
        mod = _reload_checkmk(TICKET_PATTERN="INC")
        assert mod._find_ticket(comment) == expected

    @pytest.mark.parametrize("comment", [
        "no ticket here",
        "acked since monday, waiting for vendor",
        "incorrect threshold, fixing",
        "INCIDENT 42 reported by phone",
        "XINC-1234",
        "INC-",
    ])
    def test_no_ticket(self, comment):
        mod = _reload_checkmk(TICKET_PATTERN="INC")
        assert mod._find_ticket(comment) is None

    def test_custom_pattern(self):
        mod = _reload_checkmk(TICKET_PATTERN="KT1")
        assert mod._find_ticket("https://x.atlassian.net/browse/KT1-5542") == "KT1-5542"
        assert mod._find_ticket("INC001 ignored") is None


# ---------------------------------------------------------------------------
# get_problems – mocked HTTP responses
# ---------------------------------------------------------------------------

MOCK_SERVICES = [
    # Critical, unacknowledged
    {
        "extensions": {
            "host_name": "server01",
            "description": "CPU load",
            "state": 2,
            "plugin_output": "CRIT - load 95%",
            "acknowledged": 0,
            "comments_with_extra_info": [],
            "last_state_change": "2024-01-01T00:00:00Z",
        }
    },
    # Warning, unacknowledged
    {
        "extensions": {
            "host_name": "server02",
            "description": "Disk /var",
            "state": 1,
            "plugin_output": "WARN - 85% used",
            "acknowledged": 0,
            "comments_with_extra_info": [],
            "last_state_change": "2024-01-01T01:00:00Z",
        }
    },
    # Critical but acknowledged with ticket
    {
        "extensions": {
            "host_name": "server03",
            "description": "Memory",
            "state": 2,
            "plugin_output": "CRIT - memory 99%",
            "acknowledged": 1,
            "comments_with_extra_info": [[1, "user", "INC0099 – investigating", 4, 1704067200]],
            "last_state_change": "2024-01-01T02:00:00Z",
        }
    },
    # Acknowledged but without a ticket → should fall into warning bucket
    {
        "extensions": {
            "host_name": "server04",
            "description": "Network",
            "state": 1,
            "plugin_output": "WARN - packet loss",
            "acknowledged": 1,
            "comments_with_extra_info": [[2, "user", "checking", 4, 1704070800]],
            "last_state_change": "2024-01-01T03:00:00Z",
        }
    },
    # Acknowledged; the ticket is only in a plain user comment → stays critical
    {
        "extensions": {
            "host_name": "server05",
            "description": "Backup",
            "state": 2,
            "plugin_output": "CRIT - last backup failed",
            "acknowledged": 1,
            "comments_with_extra_info": [
                [3, "user", "INC-777 planned maintenance last week", 1, 1704000000],
                [4, "user", "looking into it", 4, 1704074400],
            ],
            "last_state_change": "2024-01-01T04:00:00Z",
        }
    },
]


class MockTransport(httpx2.AsyncBaseTransport):
    """Returns a canned JSON response for any request."""

    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self._status_code = status_code

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        import json
        return httpx2.Response(
            self._status_code,
            headers={"Content-Type": "application/json"},
            content=json.dumps(self._payload).encode(),
        )


@pytest.mark.anyio
async def test_get_problems_categorises_services(monkeypatch):
    mod = _reload_checkmk(
        CMK_URL="http://mock-checkmk.example.com/site",
        CMK_USER="automation",
        CMK_SECRET="dummy",
        CMK_SITE="",
        TICKET_PATTERN="INC",
    )

    transport = MockTransport({"value": MOCK_SERVICES})
    async with httpx2.AsyncClient(transport=transport) as client:
        result = await mod.get_problems(client)

    assert {c["host"] for c in result["critical"]} == {"server01", "server05"}

    assert len(result["warning"]) == 2  # server02 + server04 (ack without ticket)
    warning_hosts = {w["host"] for w in result["warning"]}
    assert "server02" in warning_hosts
    assert "server04" in warning_hosts

    assert len(result["acknowledged"]) == 1
    assert result["acknowledged"][0]["host"] == "server03"
    assert result["acknowledged"][0]["ticket"] == "INC0099"

    # Acknowledgement comments can hold internal notes; they must not reach the browser.
    for bucket in result.values():
        for item in bucket:
            assert "ack_comment" not in item
            assert "investigating" not in str(item)


@pytest.mark.anyio
async def test_get_problems_raises_on_http_error(monkeypatch):
    mod = _reload_checkmk(
        CMK_URL="http://mock-checkmk.example.com/site",
        CMK_USER="automation",
        CMK_SECRET="dummy",
        CMK_SITE="",
    )

    transport = MockTransport({}, status_code=503)
    async with httpx2.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx2.HTTPStatusError):
            await mod.get_problems(client)
