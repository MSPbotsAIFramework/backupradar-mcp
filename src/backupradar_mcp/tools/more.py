"""Fixed GET routes from Backup Radar API 2.0."""

from datetime import date as Date, datetime
from mcp.types import ToolAnnotations
from pydantic import Field
from typing import Annotated

from .._json import dump_json_capped, error_envelope
from ..api_client import BackupRadarError
from ._common import NO_TOKEN


def scalar_fields(row, names):
    if not isinstance(row, dict):
        raise BackupRadarError(502, "Unexpected backup record")
    return {
        k: row[k]
        for k in names.split()
        if k in row and isinstance(row[k], (str, int, float, bool))
    }


GATED = (
    "backupradar_get_backup_overview",
    "backupradar_get_backup_filters",
    "backupradar_get_retired_backups",
)


def register(mcp, client_factory):
    def _tool(category="backups"):
        return mcp.tool(
            annotations=ToolAnnotations(
                readOnlyHint=True, destructiveHint=False, idempotentHint=True
            ),
            meta={
                "category": category,
                "tags": ["backupradar", "backups"],
                "requiresExplicitGrant": True,
            },
        )

    async def get(name, path, params, project, reveal_4xx=True):
        client = client_factory()
        if client is None:
            return NO_TOKEN
        try:
            data = await client.get(
                path, params={k: v for k, v in params.items() if v is not None}
            )
            if not isinstance(data, dict):
                raise BackupRadarError(502, "Unexpected backup response")
            return dump_json_capped(project(data))
        except BackupRadarError as err:
            if reveal_4xx and 400 <= err.status_code < 500:
                return err.to_envelope()
            return BackupRadarError(
                err.status_code, "Backup Radar request failed"
            ).to_envelope()

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=True
        ),
        meta={
            "category": "backups",
            "tags": ["backupradar", "backups"],
            "requiresExplicitGrant": False,
        },
    )
    async def backupradar_get_backup(
        backup_id: Annotated[int, Field(strict=True, ge=1, le=2**53-1)] | Annotated[str, Field(pattern="^[1-9][0-9]{0,18}$")],
        date: Date | None = None,
    ) -> str:
        """Get one backup by ID and optional date. Send IDs above 9007199254740991 as decimal strings."""
        if int(backup_id) > 2**63-1:
            return error_envelope("invalid_argument","ID exceeds signed 64-bit range",False)
        return await get(
            "backupradar_get_backup",
            f"/backups/{backup_id}",
            {"date": date.isoformat() if date else None},
            lambda row: scalar_fields(
                row,
                "backupId status daysInStatus isVerified companyName deviceName deviceType jobName methodName backupType",
            ),
            reveal_4xx=False,
        )

    @_tool()
    async def backupradar_get_backup_overview() -> str:
        """Get tenant backup and policy counts. Read-only. [not yet tested with a live account]"""

        def project(data):
            return {
                k: data[k]
                for k in (
                    "backups",
                    "office365",
                    "workstations",
                    "activePolicies",
                    "inactivePolicies",
                    "retiredPolicies",
                )
                if type(data.get(k)) is int
            }

        return await get(
            "backupradar_get_backup_overview", "/backups/overview", {}, project
        )

    @_tool()
    async def backupradar_get_backup_filters() -> str:
        """Restricted read: lists all customer company names and free-text tags in this tenant, plus filter choices. [not yet tested with a live account]"""

        def project(data):
            return {
                k: [v for v in data[k] if isinstance(v, str)]
                for k in (
                    "deviceTypes",
                    "companies",
                    "backupMethods",
                    "statuses",
                    "tags",
                    "policyTypes",
                )
                if isinstance(data.get(k), list)
            }

        return await get(
            "backupradar_get_backup_filters", "/backups/filters", {}, project
        )

    @_tool()
    async def backupradar_get_retired_backups(
        page: Annotated[int, Field(ge=1, le=2147483647)] = 1,
        size: Annotated[int, Field(ge=1, le=1000)] = 50,
        search_by_company_name: str | None = None,
        search_by_device_name: str | None = None,
        search_by_job_name: str | None = None,
        search_by_backup_method: str | None = None,
        search_by_retired_date_start: datetime | None = None,
        search_by_retired_date_end: datetime | None = None,
    ) -> str:
        """Restricted read: retired backups with company, device and job names. Email, retire message and retired-by are withheld. [not yet tested with a live account]"""
        params = {
            "Page": page,
            "Size": size,
            "SearchByCompanyName": search_by_company_name,
            "SearchByDeviceName": search_by_device_name,
            "SearchByJobName": search_by_job_name,
            "SearchByBackupMethod": search_by_backup_method,
            "SearchByRetiredDateStart": search_by_retired_date_start.isoformat()
            if search_by_retired_date_start
            else None,
            "SearchByRetiredDateEnd": search_by_retired_date_end.isoformat()
            if search_by_retired_date_end
            else None,
        }

        def project(data):
            out = scalar_fields(data, "Total Page PageSize TotalPages")
            if not isinstance(data.get("Results"), list):
                raise BackupRadarError(502, "Unexpected backup records")
            out["Results"] = [
                scalar_fields(
                    row,
                    "backupId RetiredDate lastReceived companyName deviceName jobName methodName backupType",
                )
                for row in data["Results"]
            ]
            return out

        return await get(
            "backupradar_get_retired_backups", "/backups/retired", params, project
        )
