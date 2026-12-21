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


def register(mcp, client_factory, *, check_grant=None):
    def read(explicit=True):
        return mcp.tool(
            annotations=ToolAnnotations(
                readOnlyHint=True, destructiveHint=False, idempotentHint=True
            ),
            meta={
                "category": "backups",
                "tags": ["backupradar", "backups"],
                "requiresExplicitGrant": explicit,
            },
        )

    async def get(name, path, params, project):
        client = client_factory()
        if client is None:
            return NO_TOKEN
        if name != "backupradar_get_backup" and (
            check_grant is None or check_grant(client, name) is not True
        ):
            return BackupRadarError(403, "Explicit grant required").to_envelope()
        try:
            data = await client.get(
                path, params={k: v for k, v in params.items() if v is not None}
            )
            if not isinstance(data, dict):
                raise BackupRadarError(502, "Unexpected backup response")
            return dump_json_capped(project(data))
        except BackupRadarError as err:
            return BackupRadarError(
                err.status_code, "Backup Radar request failed"
            ).to_envelope()

    @read(False)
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
        )
