import pytest
from mcp.server.fastmcp import FastMCP
from backupradar_mcp.tools.more import register


@pytest.mark.asyncio
async def test_exact_int64_path():
    calls = []

    class Client:
        async def get(self, path, **kwargs):
            calls.append(path)
            return {"id": 1, "backupId": 1}

    server = FastMCP("test")
    register(server, Client)

    async def invoke(value):
        content = await server.call_tool("backupradar_get_backup", {"backup_id": value})
        if isinstance(content, tuple):
            content = content[0]
        return content[0].text

    assert "invalid_argument" in await invoke("9223372036854775808")
    assert not calls
    assert "error" not in await invoke("9223372036854775807")
    assert calls[0].endswith("/9223372036854775807")
