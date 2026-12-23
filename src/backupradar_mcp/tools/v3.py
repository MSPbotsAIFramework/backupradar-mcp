"""Backup Radar v3 API (ScalePad host): client health, devices, result ingest, retire."""

from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from .._json import dump_json_capped, error_envelope
from ..api_client import BackupRadarError
from ._common import NO_TOKEN

FILTER = r"^(eq|in):.+$"
FILTER_DOC = "Format 'eq:<value>' or 'in:<v1>,<v2>'."
CURSOR_HINT = (
    "To continue, repeat the call with cursor=<next_cursor>. If the page was cut for size "
    "(truncated=true), next_cursor is removed because skipped rows would be lost: repeat the same call "
    "with a smaller page_size."
)


def _s(row: dict, names: str) -> dict:
    return {k: row[k] for k in names.split() if isinstance(row.get(k), (str, int, float, bool))}


def _history(rows: Any, keys: str) -> list:
    return [_s(h, keys) for h in rows if isinstance(h, dict)] if isinstance(rows, list) else []


def _compliance(h: dict) -> dict:
    c = h.get("compliance")
    out = _s(h, "date")
    if isinstance(c, dict):
        out["compliance"] = {k: v for k, v in c.items() if type(v) is int}
    return out


def _client(c: Any, keys="name id") -> dict:
    return _s(c, keys) if isinstance(c, dict) else {}


def _health_row(row: dict) -> dict:
    return {"client": _client(row.get("client")), "history": [_compliance(h) for h in row.get("history") or [] if isinstance(h, dict)]}


def _device_row(row: dict) -> dict:
    out = _s(row, "device_id br_device_id device_name br_device_name br_job_name br_backup_classification")
    out["client"] = _client(row.get("client"), "name br_company_name id")
    out["last_result"] = _history(row.get("last_result"), "status date")
    out["history"] = _history(row.get("history"), "date sla_status")
    return out


def _page(data: Any, row_fn) -> str:
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise BackupRadarError(502, "Unexpected Backup Radar response")
    rows = [row_fn(r) for r in data["data"] if isinstance(r, dict)]
    out = {"data": rows, "total_count": data.get("total_count"), "next_cursor": data.get("next_cursor")}
    kept = rows
    while len(kept) > 1 and len(dump_json_capped({**out, "data": kept}, 10**9)) > 19_000:
        kept = kept[: max(1, len(kept) * 3 // 4)]
    if len(kept) == len(rows):
        return dump_json_capped(out, 10**9)
    return dump_json_capped(
        {
            "data": kept,
            "total_count": out["total_count"],
            "truncated": True,
            "returned": len(kept),
            "hint": f"Page cut for size. Repeat the call with page_size={len(kept)} (same cursor) to get complete pages.",
        },
        10**9,
    )


def _name(v: str) -> str:
    if not v.strip():
        raise ValueError("must not be blank")
    return v


class BackupResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    time: Annotated[AwareDatetime, Field(description="UTC date-time, e.g. 2026-07-07T13:06:00Z.")]
    status: Annotated[str, Field(pattern="^(success|warning|failure)$")]
    notes: Annotated[list[Annotated[str, Field(max_length=4000)]] | None, Field(max_length=100)] = None
    data_selected: Annotated[int | None, Field(ge=0, le=2**63 - 1, strict=True)] = None
    data_transferred: Annotated[int | None, Field(ge=0, le=2**63 - 1, strict=True)] = None


class BackupEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_name: Annotated[str, Field(min_length=1, max_length=512)]
    job_name: Annotated[str, Field(min_length=1, max_length=512)]
    client_name: Annotated[str, Field(min_length=1, max_length=256)]
    metadata: dict[str, str] | None = None

    @field_validator("device_name", "job_name", "client_name")
    @classmethod
    def _nonblank(cls, v):
        return _name(v)

    @field_validator("metadata")
    @classmethod
    def _meta(cls, v):
        if v and any(len(k) > 256 or len(x) > 1024 for k, x in v.items()):
            raise ValueError("metadata keys max 256 chars, values max 1024")
        return v

    backups: list[BackupResult] | None = None
    replications: list[BackupResult] | None = None
    verifications: list[BackupResult] | None = None
    boot_verifications: list[BackupResult] | None = None
    alerts: list[BackupResult] | None = None


GATED = (
    "backupradar_list_clients_health",
    "backupradar_get_client_health",
    "backupradar_list_backup_devices",
    "backupradar_ingest_backup_results",
    "backupradar_retire_backups",
)
RESULT_KEYS = ("backups", "replications", "verifications", "boot_verifications", "alerts")


def register(mcp, client_factory):
    def tool(read_only: bool, destructive: bool, category: str, idempotent: bool = False):
        return mcp.tool(
            annotations=ToolAnnotations(
                readOnlyHint=read_only, destructiveHint=destructive, idempotentHint=idempotent
            ),
            meta={
                "category": category,
                "tags": ["backupradar", category],
                "requiresExplicitGrant": True,
            },
        )

    async def run_get(path: str, params: dict, row_fn=None, single=False):
        client = client_factory()
        if client is None:
            return NO_TOKEN
        try:
            data = await client.get(path, params={k: v for k, v in params.items() if v is not None}, v3=True)
            if single:
                if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                    raise BackupRadarError(502, "Unexpected Backup Radar response")
                return dump_json_capped(
                    {"client": _client(data.get("client")), "data": [_compliance(h) for h in data["data"] if isinstance(h, dict)]},
                    hint="Repeat the call with a smaller history_days.",
                )
            return _page(data, row_fn)
        except BackupRadarError as e:
            return e.to_envelope()

    @tool(True, False, "backup-health", True)
    async def backupradar_list_clients_health(
        page_size: Annotated[int | None, Field(ge=1, le=200, description="Default 100.")] = None,
        history_days: Annotated[int | None, Field(ge=1, le=365)] = None,
        sort: Annotated[str | None, Field(pattern=r"^[+-]?(client\.name)(,[+-]?(client\.name))*$")] = None,
        cursor: Annotated[str | None, Field(description="next_cursor from the previous page.")] = None,
        client_name_filter: Annotated[str | None, Field(pattern=FILTER, description=FILTER_DOC)] = None,
        client_id_filter: Annotated[str | None, Field(pattern=FILTER, description=FILTER_DOC)] = None,
    ) -> str:
        """List clients with per-day backup compliance counts (Backup Radar v3). Read-only; cursor paging. [not yet tested with a live account]"""
        return await run_get(
            "/clients/health",
            {
                "page_size": page_size,
                "history_days": history_days,
                "sort": sort,
                "cursor": cursor,
                "filter[client.name]": client_name_filter,
                "filter[client.id]": client_id_filter,
            },
            _health_row,
        )

    @tool(True, False, "backup-health", True)
    async def backupradar_get_client_health(
        client_id: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$", description="ScalePad client ID.")],
        history_days: Annotated[int | None, Field(ge=1, le=365)] = None,
    ) -> str:
        """Get per-day backup compliance counts for one client (Backup Radar v3). Read-only. [not yet tested with a live account]"""
        return await run_get(f"/clients/{client_id}/health", {"history_days": history_days}, single=True)

    @tool(True, False, "backup-health", True)
    async def backupradar_list_backup_devices(
        page_size: Annotated[int | None, Field(ge=1, le=200, description="Default 100.")] = None,
        history_days: Annotated[int | None, Field(ge=1, le=365)] = None,
        sort: Annotated[str | None, Field(pattern=r"^[+-]?(device_name|device_id)$")] = None,
        cursor: Annotated[str | None, Field(description="next_cursor from the previous page.")] = None,
        device_name_filter: Annotated[str | None, Field(pattern=FILTER, description=FILTER_DOC)] = None,
        device_id_filter: Annotated[str | None, Field(pattern=FILTER, description=FILTER_DOC)] = None,
        client_id_filter: Annotated[str | None, Field(pattern=FILTER, description=FILTER_DOC)] = None,
    ) -> str:
        """List backup devices with last result and per-day SLA status (Backup Radar v3). Read-only; cursor paging. Serial numbers and MAC addresses are withheld. [not yet tested with a live account]"""
        return await run_get(
            "/clients/devices",
            {
                "page_size": page_size,
                "history_days": history_days,
                "sort": sort,
                "cursor": cursor,
                "filter[device_name]": device_name_filter,
                "filter[device_id]": device_id_filter,
                "filter[client.id]": client_id_filter,
            },
            _device_row,
        )

    @tool(False, False, "backup-ingest")
    async def backupradar_ingest_backup_results(
        entries: Annotated[list[BackupEntry], Field(min_length=1, max_length=10000, description="Backup entries; each needs device_name, job_name, client_name and at least one non-empty result list.")],
    ) -> str:
        """Submit backup results (Backup Radar v3). Writes: adds results for devices/jobs/clients to Backup Radar for async processing; unknown names are matched or created by the vendor. The whole batch is rejected if any entry is invalid. Results cannot be removed through this server. Sent once. [not yet tested with a live account]"""
        client = client_factory()
        if client is None:
            return NO_TOKEN
        total = 0
        for e in entries:
            n = sum(len(getattr(e, k) or []) for k in RESULT_KEYS)
            if n == 0:
                return error_envelope(
                    "invalid_argument",
                    f"Entry for device {e.device_name!r} has no results; give at least one of {', '.join(RESULT_KEYS)}.",
                    False,
                )
            total += n
        if total > 10000:
            return error_envelope("invalid_argument", "More than 10000 results in one request.", False)
        body = [e.model_dump(exclude_none=True, mode="json") for e in entries]
        try:
            await client.post_once("/backups", body, 202)
        except BackupRadarError as e:
            e.write = True
            return e.to_envelope()
        return dump_json_capped({"accepted": True, "entries": len(entries), "results": total, "note": "Queued for asynchronous processing."})

    @tool(False, True, "backup-retire")
    async def backupradar_retire_backups(
        reason: Annotated[str, Field(min_length=1, max_length=4000)],
        dry_run: Annotated[bool, Field(description="True lists matches without retiring anything. Use it first.")] = False,
        close_psa_tickets: Annotated[bool, Field(description="Also close the related ticket in the connected PSA.")] = False,
        job_name: Annotated[str | None, Field(min_length=1, max_length=512)] = None,
        device_name: Annotated[str | None, Field(min_length=1, max_length=512)] = None,
        client_name: Annotated[str | None, Field(min_length=1, max_length=256)] = None,
        client_id: Annotated[str | None, Field(min_length=1, max_length=255)] = None,
        device_id: Annotated[str | None, Field(min_length=1, max_length=255)] = None,
        no_result_in: Annotated[int | None, Field(ge=1, le=3650, description="Days without a result.")] = None,
    ) -> str:
        """Retire (remove from monitoring) every backup matching ALL filters (Backup Radar v3). Destructive: with dry_run=false this retires them and can also close PSA tickets; no un-retire call exists in this server. At least one filter is required. Sent once. [not yet tested with a live account]"""
        client = client_factory()
        if client is None:
            return NO_TOKEN
        filters = {
            "job_name": job_name, "device_name": device_name, "client_name": client_name,
            "client_id": client_id, "device_id": device_id, "no_result_in": no_result_in,
        }
        filters = {k: v for k, v in filters.items() if v is not None}
        if not filters:
            return error_envelope("invalid_argument", "At least one filter is required.", False)
        body = {"reason": reason, "dry_run": dry_run, "close_psa_tickets": close_psa_tickets, **filters}
        try:
            data = await client.post_once("/backups/retire", body, 200)
        except BackupRadarError as e:
            e.write = True
            return e.to_envelope()
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("data"), list)
            or not isinstance(data.get("retired_count"), int)
            or not isinstance(data.get("match_count"), int)
        ):
            return BackupRadarError(
                200, "Backup Radar answered without the expected retire result.", write=True
            ).to_envelope()
        rows = [
            _s(r, "job_name device_name br_device_name client_name br_company_name client_id device_id br_device_id last_result_received")
            for r in data["data"] if isinstance(r, dict)
        ]
        out = {k: data.get(k) for k in ("dry_run", "retired_count", "match_count") if k in data}
        shown = rows
        while len(dump_json_capped({**out, "data": shown}, 10**9)) > 19_000 and shown:
            shown = shown[: len(shown) // 2]
        out["data"] = shown
        if len(shown) < len(rows):
            out["truncated"] = True
            out["note"] = (
                f"Only {len(shown)} of {len(rows)} rows are listed to fit the size limit. "
                "The retirement itself is complete: retired_count is the real number."
            )
        return dump_json_capped(out, 10**9)
