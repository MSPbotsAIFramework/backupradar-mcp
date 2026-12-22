"""tools/list snapshot + error-envelope mapping tests.

No network calls: tool enumeration goes through FastMCP's in-process
list_tools(), and the error-code mapping is tested directly against
BackupRadarError, independent of any real HTTP request.
"""

import pytest

from backupradar_mcp.api_client import BackupRadarError
from backupradar_mcp.config import Settings
from backupradar_mcp.server import create_mcp_server

EXPECTED_TOOLS = {
    "backupradar_get_backup": {"backup_id"},
    "backupradar_get_backups": set(),
    "backupradar_get_scheduled_backups": set(),
    "backupradar_get_inactive_backups": set(),
    "backupradar_get_backup_results": {"backup_id"},
    # shipped switched off: in-process list_tools skips the header gate (see test_explicit.py for the wire list)
    "backupradar_get_backup_overview": set(),
    "backupradar_get_backup_filters": set(),
    "backupradar_get_retired_backups": set(),
}


@pytest.mark.asyncio
async def test_tools_list_snapshot():
    mcp = create_mcp_server(Settings())
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names == set(EXPECTED_TOOLS), f"unexpected tool set: {names}"

    by_name = {t.name: t for t in tools}
    for name, expected_required in EXPECTED_TOOLS.items():
        tool = by_name[name]
        required = set(tool.inputSchema.get("required", []))
        assert required == expected_required, f"{name}: required={required}"
        assert tool.annotations is not None and tool.annotations.readOnlyHint is True
        assert len(tool.description or "") <= 500, f"{name}: description too long"
        first_line = (tool.description or "").strip().splitlines()[0]
        assert len(first_line) <= 100, f"{name}: first line too long: {first_line!r}"
        assert "API:" not in (tool.description or ""), (
            f"{name}: description leaks API: line"
        )


@pytest.mark.asyncio
async def test_service_instructions_present_and_bounded():
    mcp = create_mcp_server(Settings())
    assert mcp.instructions
    assert len(mcp.instructions) <= 1500


@pytest.mark.parametrize(
    "status_code,expected_code,expected_retryable",
    [
        (0, "upstream_error", True),
        (400, "invalid_argument", False),
        (401, "unauthorized", False),
        (403, "unauthorized", False),
        (404, "not_found", False),
        (422, "invalid_argument", False),
        (429, "rate_limited", True),
        (500, "upstream_error", True),
        (503, "upstream_error", True),
    ],
)
def test_error_envelope_mapping(status_code, expected_code, expected_retryable):
    import json

    err = BackupRadarError(status_code, "boom")
    envelope = json.loads(err.to_envelope())
    assert envelope["error"]["code"] == expected_code
    assert envelope["error"]["retryable"] is expected_retryable
    assert envelope["error"]["message"] == "boom"


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [False, True])
async def test_new_routes(allow):
    from mcp.server.fastmcp import FastMCP
    from backupradar_mcp.tools import more

    calls = []

    class Mock:
        async def get(self, path, params):
            calls.append((path, params))
            return {
                "backupId": 42,
                "note": "hidden",
                "statuses": ["ready", {"secret": "hidden"}],
                "backups": 2,
                "Results": [{"RetiredBy": "hidden", "backupId": 42}],
            }

    client = Mock()
    server = FastMCP("test")
    more.register(
        server,
        lambda: client,
        check_grant=(lambda n: True) if allow else None,
    )
    for tool in await server.list_tools():
        assert tool.meta["requiresExplicitGrant"] == (
            tool.name != "backupradar_get_backup"
        )
        assert tool.annotations.destructiveHint is False

    async def invoke(name, **args):
        data = await server.call_tool("backupradar_get_" + name, args)
        if isinstance(data, tuple):
            data = data[0]
        return data[0].text

    detail = await invoke("backup", backup_id=42, date="2026-01-01")
    assert "42" in detail and "hidden" not in detail
    assert calls == [("/backups/42", {"date": "2026-01-01"})]
    gated = {"backupradar_get_backup_filters", "backupradar_get_backup_overview", "backupradar_get_retired_backups"}
    listed = {t.name for t in await server.list_tools()}
    if allow:
        others = [
            await invoke("backup_filters"),
            await invoke("backup_overview"),
            await invoke("retired_backups", search_by_company_name="A"),
        ]
        assert all("hidden" not in row for row in others)
        assert gated <= listed
        assert calls[1:] == [
            ("/backups/filters", {}),
            ("/backups/overview", {}),
            ("/backups/retired", {"Page": 1, "Size": 50, "SearchByCompanyName": "A"}),
        ]
        assert "ready" in others[0] and "backups" in others[1] and "42" in others[2]
    else:
        # default off: grant-gated tools are not registered without check_grant
        assert not (gated & listed)
        assert len(calls) == 1
