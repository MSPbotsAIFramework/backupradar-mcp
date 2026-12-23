"""Tools shipped switched off, over HTTP as a gateway or the Context Engine calls this server."""
import httpx
import pytest
from starlette.testclient import TestClient

from backupradar_mcp.__main__ import _build_http_app
from backupradar_mcp.config import Settings
from backupradar_mcp.server import create_mcp_server
from backupradar_mcp.tools import explicit, more

OPEN = {explicit.HEADER: "1"}
BEFORE = {
    "backupradar_get_backup",
    "backupradar_get_backups",
    "backupradar_get_scheduled_backups",
    "backupradar_get_inactive_backups",
    "backupradar_get_backup_results",
}
NEW = set(more.GATED)
# class != read in the ledger or not implemented: never registered
NOT_REGISTERED = [
    *more.RESTRICTED,
    "backupradar_get_backup_secret", "backupradar_retire_backups", "backupradar_post_backups"]


@pytest.fixture
def rpc(monkeypatch):
    sent = []

    async def send(client, request, **kw):
        sent.append(request)
        return httpx.Response(200, json={"backups": 1, "statuses": ["ok"], "Results": []}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    settings = Settings()
    app = _build_http_app(create_mcp_server(settings), settings)
    with TestClient(app) as client:

        def call(method, params=None, headers=None):
            r = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers={
                    "Accept": "application/json, text/event-stream",
                    "X-BackupRadar-Api-Key": "k",
                    "X-BackupRadar-Site": "us",
                    **(headers or {}),
                },
            )
            assert r.status_code == 200, r.text
            return r.json()["result"]

        call.sent = sent
        yield call


def tools(result):
    return {t["name"]: t for t in result["tools"]}


def test_list_without_the_header_is_unchanged(rpc):
    assert set(tools(rpc("tools/list"))) == BEFORE


def test_new_tools_only_with_the_header_and_marked(rpc):
    before = tools(rpc("tools/list"))
    after = tools(rpc("tools/list", headers=OPEN))
    new = set(after) - set(before)
    assert new == NEW
    assert all(after[n]["_meta"][explicit.MARK] is True for n in new)
    assert {n: after[n] for n in before} == before
    assert set(tools(rpc("tools/list"))) == set(before)


@pytest.mark.parametrize("name", sorted(NEW))
def test_new_tool_refused_without_the_header(rpc, name):
    out = rpc("tools/call", {"name": name, "arguments": {}})
    assert out["isError"] and "Unknown tool" in out["content"][0]["text"]
    assert not rpc.sent


@pytest.mark.parametrize("name", sorted(NEW))
def test_new_tool_runs_with_the_header(rpc, name):
    out = rpc("tools/call", {"name": name, "arguments": {}}, OPEN)
    assert not out.get("isError")
    assert len(rpc.sent) == 1


@pytest.mark.parametrize("name", NOT_REGISTERED)
def test_the_header_does_not_open_writes_or_secrets(rpc, name):
    assert name not in tools(rpc("tools/list", headers=OPEN))
    assert rpc("tools/call", {"name": name, "arguments": {"confirm": True}}, OPEN)["isError"]
    assert not rpc.sent


def test_new_tool_is_marked_untested_and_read_only(rpc):
    after = tools(rpc("tools/list", headers=OPEN))
    for name in NEW:
        assert "[not yet tested with a live account]" in after[name]["description"]
        assert after[name]["annotations"]["readOnlyHint"] is True


def test_no_write_or_execute_route_exists(rpc):
    listed = set(tools(rpc("tools/list", headers=OPEN)))
    assert not {n for n in listed if any(w in n for w in ("create", "update", "delete", "execute", "post"))}
