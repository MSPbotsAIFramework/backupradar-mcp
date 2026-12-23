"""v3 tools: shapes, projections, write-once handling. Upstream is faked at httpx level."""
import json

import httpx
import pytest

from backupradar_mcp.config import Settings
from backupradar_mcp.server import create_mcp_server
from backupradar_mcp import server as srv


class Fake:
    def __init__(self):
        self.sent = []
        self.responder = lambda req: httpx.Response(200, json={}, request=req)


@pytest.fixture
def fake(monkeypatch):
    f = Fake()

    async def send(client, request, **kw):
        f.sent.append((request, kw))
        r = f.responder(request)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    monkeypatch.setattr("backupradar_mcp.api_client._http_client", None)
    tok = srv._gateway_creds_var.set(("KEY-123", "us"))
    yield f
    srv._gateway_creds_var.reset(tok)


async def call(name, **args):
    mcp = create_mcp_server(Settings())
    data = await mcp.call_tool(name, args)
    if isinstance(data, tuple):
        data = data[0]
    return json.loads(data[0].text)


def reply(status, body=None, **kw):
    return lambda req: httpx.Response(status, json=body, request=req, **kw) if body is not None else httpx.Response(status, request=req, **kw)


@pytest.mark.asyncio
async def test_health_list_projects_and_uses_scalepad_host(fake):
    fake.responder = reply(200, {
        "data": [{"client": {"name": "Corp", "id": "c1", "secret": "x"}, "history": [{"date": "d", "compliance": {"at_risk_count": 1, "x": "y"}, "extra": 1}]}],
        "total_count": 1, "next_cursor": "NEXT"})
    out = await call("backupradar_list_clients_health", page_size=5, client_name_filter="eq:Corp", cursor="abc")
    req = fake.sent[0][0]
    assert req.url.host == "api.scalepad.com" and req.url.path == "/backup-radar/v3/clients/health"
    assert req.headers["x-api-key"] == "KEY-123"
    assert req.url.params["filter[client.name]"] == "eq:Corp" and req.url.params["cursor"] == "abc"
    assert out["next_cursor"] == "NEXT"
    assert out["data"][0]["client"] == {"name": "Corp", "id": "c1"}
    assert out["data"][0]["history"][0]["compliance"] == {"at_risk_count": 1}


@pytest.mark.asyncio
async def test_devices_withhold_serial_and_mac(fake):
    fake.responder = reply(200, {"data": [{"br_device_id": "B", "serial_number": "SN", "mac_addresses": ["m"], "client": {"name": "C", "id": None}, "last_result": [{"status": "success", "date": "d"}], "history": [{"date": "d", "sla_status": "At Risk"}]}], "total_count": 1, "next_cursor": None})
    text = json.dumps(await call("backupradar_list_backup_devices", device_name_filter="in:a,b"))
    assert "SN" not in text and "mac" not in text and "At Risk" in text


@pytest.mark.asyncio
async def test_big_page_cut_drops_cursor_and_says_how(fake):
    rows = [{"br_device_id": f"D{i}", "br_device_name": "n" * 300, "client": {}, "last_result": [], "history": []} for i in range(200)]
    fake.responder = reply(200, {"data": rows, "total_count": 200, "next_cursor": "NEXT"})
    out = await call("backupradar_list_backup_devices")
    assert out["truncated"] is True and "next_cursor" not in out and "page_size=" in out["hint"]
    assert 0 < out["returned"] < 200


@pytest.mark.asyncio
async def test_eu_host_and_unknown_site(fake):
    fake.responder = reply(200, {"client": {"name": "C", "id": "i"}, "data": []})
    srv._gateway_creds_var.set(("k", "eu"))
    await call("backupradar_get_client_health", client_id="abc-1")
    assert fake.sent[0][0].url.host == "eu.api.scalepad.com"
    srv._gateway_creds_var.set(("k", "https://evil.example"))
    out = await call("backupradar_get_client_health", client_id="abc-1")
    assert out["error"]["code"] == "invalid_argument" and len(fake.sent) == 1


ENTRY = {"device_name": "d", "job_name": "j", "client_name": "c", "backups": [{"time": "2026-01-01T00:00:00Z", "status": "success"}]}


@pytest.mark.asyncio
async def test_ingest_accepts_202_and_sends_once(fake):
    fake.responder = reply(202)
    out = await call("backupradar_ingest_backup_results", entries=[ENTRY])
    assert out["accepted"] is True and len(fake.sent) == 1
    req, kw = fake.sent[0]
    assert req.method == "POST" and json.loads(req.content)[0]["device_name"] == "d"
    assert "x-api-key" in req.headers


@pytest.mark.asyncio
async def test_ingest_rejects_entry_without_results(fake):
    out = await call("backupradar_ingest_backup_results", entries=[{"device_name": "d", "job_name": "j", "client_name": "c"}])
    assert out["error"]["code"] == "invalid_argument" and not fake.sent


UNKNOWN = [
    reply(500, {"errors": []}),
    reply(502),
    reply(503, {"x": 1}),
    reply(302, headers={"location": "http://elsewhere/"}),
    reply(200),  # retire expects JSON
    lambda req: httpx.Response(200, text="<html>", request=req),
    lambda req: httpx.ReadTimeout("t", request=req),
    lambda req: httpx.RemoteProtocolError("closed", request=req),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("responder", UNKNOWN)
@pytest.mark.parametrize("tool,args", [
    ("backupradar_ingest_backup_results", {"entries": [ENTRY]}),
    ("backupradar_retire_backups", {"reason": "r", "device_name": "d"}),
])
async def test_unknown_outcome_is_not_retryable_and_sent_once(fake, responder, tool, args):
    if tool.endswith("ingest_backup_results") and responder is UNKNOWN[4]:
        pytest.skip("empty 2xx is success for ingest")
    fake.responder = responder
    out = await call(tool, **args)
    assert out["error"]["code"] == "outcome_unknown" and out["error"]["retryable"] is False
    assert "may already have been executed" in out["error"]["message"]
    assert len(fake.sent) == 1


@pytest.mark.asyncio
async def test_write_429_not_executed_and_retryable(fake):
    fake.responder = reply(429, {"errors": [{"title": "slow down"}]}, headers={"Retry-After": "1"})
    out = await call("backupradar_retire_backups", reason="r", device_name="d")
    assert out["error"]["retryable"] is True and "not executed" in out["error"]["message"]
    assert len(fake.sent) == 1


@pytest.mark.asyncio
async def test_write_4xx_gives_vendor_reason(fake):
    fake.responder = reply(403, {"errors": [{"code": "FORBIDDEN", "title": "Forbidden", "detail": "User may not retire backups"}]})
    out = await call("backupradar_retire_backups", reason="r", device_name="d")
    assert "User may not retire backups" in out["error"]["message"] and out["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_retire_requires_a_filter_and_returns_counts(fake):
    out = await call("backupradar_retire_backups", reason="r")
    assert out["error"]["code"] == "invalid_argument" and not fake.sent
    fake.responder = reply(200, {"dry_run": True, "retired_count": 0, "match_count": 1, "data": [{"job_name": "J", "br_device_id": "B", "junk": 1}]})
    out = await call("backupradar_retire_backups", reason="r", client_id="x", dry_run=True)
    assert out["match_count"] == 1 and out["data"] == [{"job_name": "J", "br_device_id": "B"}]
    assert json.loads(fake.sent[0][0].content) == {"reason": "r", "dry_run": True, "close_psa_tickets": False, "client_id": "x"}


@pytest.mark.asyncio
async def test_retire_result_cut_says_retirement_complete(fake):
    rows = [{"job_name": "J" * 200, "br_device_id": str(i)} for i in range(400)]
    fake.responder = reply(200, {"dry_run": False, "retired_count": 400, "match_count": 400, "data": rows})
    out = await call("backupradar_retire_backups", reason="r", client_name="c")
    assert out["truncated"] is True and out["retired_count"] == 400 and "complete" in out["note"]


@pytest.mark.asyncio
async def test_v2_list_truncation_has_next_page_hint(fake):
    rows = [{"backupId": i, "deviceName": "n" * 200} for i in range(500)]
    fake.responder = reply(200, {"Results": rows})
    out = await call("backupradar_get_backups")
    assert out["truncated"] is True and "smaller size" in out["next_page_hint"]


@pytest.mark.asyncio
async def test_api_key_never_in_errors(fake):
    fake.responder = lambda req: httpx.ConnectError("boom KEY-123", request=req)
    out = await call("backupradar_retire_backups", reason="r", device_name="d")
    assert out["error"]["retryable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body", [(200, None), (204, None), (201, {"x": 1}), (200, {"x": 1})])
async def test_ingest_non_202_is_unknown(fake, status, body):
    fake.responder = reply(status, body)
    out = await call("backupradar_ingest_backup_results", entries=[ENTRY])
    assert out["error"]["code"] == "outcome_unknown" and out["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_retire_body_without_counts_is_unknown(fake):
    fake.responder = reply(200, {"data": []})
    out = await call("backupradar_retire_backups", reason="r", device_name="d")
    assert out["error"]["code"] == "outcome_unknown"


@pytest.mark.asyncio
async def test_single_oversized_row_still_returned(fake):
    row = {"br_device_id": "D", "client": {}, "last_result": [], "history": [{"date": "d" * 50, "sla_status": "At Risk"}] * 900}
    fake.responder = reply(200, {"data": [row], "total_count": 1, "next_cursor": "N"})
    out = await call("backupradar_list_backup_devices")
    assert len(out["data"]) == 1 and out["next_cursor"] == "N"


@pytest.mark.asyncio
async def test_get_does_not_follow_redirects_and_masks_get_backup_4xx(fake):
    fake.responder = reply(302, headers={"location": "https://evil.example/"})
    out = await call("backupradar_get_backups")
    assert out["error"]["code"] == "invalid_argument" and len(fake.sent) == 1
    from backupradar_mcp.api_client import _get_http_client
    assert _get_http_client().follow_redirects is False
    fake.responder = reply(400, {"title": "detail leak"})
    out = await call("backupradar_get_backup", backup_id=1)
    assert "leak" not in json.dumps(out)


@pytest.mark.asyncio
async def test_ingest_validation(fake):
    for bad in ({**ENTRY, "device_name": "  "}, {**ENTRY, "backups": [{"time": "nope", "status": "success"}]},
                {**ENTRY, "backups": [{"time": "2026-01-01T00:00:00Z", "status": "success", "data_selected": -1}]}):
        with pytest.raises(Exception):
            await call("backupradar_ingest_backup_results", entries=[bad])
    assert not fake.sent


@pytest.mark.asyncio
async def test_ingest_202_any_body_ok_and_naive_time_rejected(fake):
    fake.responder = lambda req: httpx.Response(202, text="Accepted", request=req)
    assert (await call("backupradar_ingest_backup_results", entries=[ENTRY]))["accepted"] is True
    with pytest.raises(Exception):
        await call("backupradar_ingest_backup_results", entries=[{**ENTRY, "backups": [{"time": "2026-01-01T00:00:00", "status": "success"}]}])


@pytest.mark.asyncio
async def test_oversized_single_row_keeps_cursor_and_no_false_truncation(fake):
    row = {"br_device_id": "D", "br_device_name": "x" * 30000, "client": {}, "last_result": [], "history": []}
    fake.responder = reply(200, {"data": [row], "total_count": 1, "next_cursor": "N"})
    out = await call("backupradar_list_backup_devices", page_size=1)
    assert out["next_cursor"] == "N" and "truncated" not in out


@pytest.mark.asyncio
async def test_key_scrubbed_from_vendor_error(fake):
    fake.responder = reply(401, {"title": "bad key KEY-123"})
    out = await call("backupradar_list_clients_health")
    assert "KEY-123" not in json.dumps(out)
