import asyncio
from typing import Any

import httpx

from ._json import error_envelope

US_SITE = "https://api.backupradar.com"
EU_SITE = "https://api-eu.backupradar.com"

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3
_MAX_BACKOFF_SECONDS = 20.0

# One shared connection pool for the process lifetime. No credentials are
# ever stored on it — api_key is passed per-request via headers, so this is
# safe to share across tenants/requests (see server.py's contextvar-based
# credential isolation, which is what actually keeps tenants apart).
_http_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)
    return _http_client


# status_code -> (error code, retryable). status_code 0 means a network/
# connection-level failure (no response at all).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def _classify(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    return "invalid_argument", False


_V3_HOSTS = {
    US_SITE: "https://api.scalepad.com",
    EU_SITE: "https://eu.api.scalepad.com",
}

UNKNOWN_OUTCOME = (
    "The request may already have been executed. Check the current state before sending it again. "
)
NOT_EXECUTED_429 = "Rate limited: the request was not executed. Wait a moment, then send it again. "


class BackupRadarError(Exception):
    def __init__(self, status_code: int, message: str, *, write: bool = False):
        self.status_code = status_code
        self.message = message
        self.write = write
        super().__init__(f"Backup Radar API error {status_code}: {message}")

    def to_envelope(self) -> str:
        if self.write:
            return self._write_envelope()
        code, retryable = _classify(self.status_code)
        return error_envelope(code, self.message, retryable)


    def _write_envelope(self) -> str:
        sc = self.status_code
        if sc == 429:
            return error_envelope("rate_limited", NOT_EXECUTED_429 + self.message, True)
        if sc == 0 or sc >= 500 or sc < 400:
            return error_envelope("outcome_unknown", UNKNOWN_OUTCOME + self.message, False)
        code, _ = _classify(sc)
        return error_envelope(code, self.message, False)


class BackupRadarClient:
    """Async httpx client wrapping the Backup Radar v2 Backups API.

    Authentication is a static, long-lived API key sent in a header literally
    named "ApiKey" (per the vendor's own OpenAPI securityScheme) — not OAuth2.

    Reuses the module-level connection pool (see _get_http_client) across
    every call made through this instance, rather than opening a new
    connection per request.
    """

    def __init__(self, api_key: str, base_url: str = US_SITE):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "ApiKey": self._api_key,
            "Accept": "application/json",
        }

    def _v3_headers(self) -> dict[str, str]:
        return {"x-api-key": self._api_key, "Accept": "application/json"}

    def _v3_root(self) -> str:
        base = self.v3_base
        if base is None:
            raise BackupRadarError(
                400, "The v3 API is only available for the us and eu sites"
            )
        return base + "/backup-radar/v3"

    def _clean_params(self, params: dict | None) -> dict:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    @property
    def v3_base(self) -> str | None:
        """ScalePad-hosted Backup Radar v3 API root for the configured site, if known."""
        return _V3_HOSTS.get(self._base_url)

    async def get(self, path: str, params: dict | None = None, *, v3: bool = False) -> Any:
        client = _get_http_client()
        url = f"{self._v3_root()}{path}" if v3 else f"{self._base_url}{path}"
        headers = self._v3_headers() if v3 else self._headers()
        params = self._clean_params(params)

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                resp = await client.get(url, headers=headers, params=params)
            except httpx.RequestError as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(min(2**attempt, _MAX_BACKOFF_SECONDS))
                    continue
                raise BackupRadarError(0, f"{e or type(e).__name__} (url={url})") from e

            if resp.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                delay = self._retry_delay(resp, attempt)
                await asyncio.sleep(delay)
                continue

            if 300 <= resp.status_code < 400:
                raise BackupRadarError(resp.status_code, "Unexpected redirect from Backup Radar")
            self._raise_for_status(resp)
            return self._parse_body(resp)

        # Unreachable in practice (loop always returns or raises above), but
        # keeps type checkers happy and guards against future edits.
        if last_exc:
            raise BackupRadarError(0, f"{last_exc}") from last_exc
        raise BackupRadarError(0, "request failed with no response")

    async def post_once(self, path: str, body: Any, expect: int) -> Any:
        """POST to the v3 API exactly once: no retries, no redirects.

        Returns the parsed JSON body, or None for an empty 2xx. Any outcome that
        does not prove the result raises BackupRadarError(write=True).
        """
        url = f"{self._v3_root()}{path}"
        try:
            resp = await _get_http_client().post(
                url, headers=self._v3_headers(), json=body, follow_redirects=False
            )
        except httpx.RequestError as e:
            raise BackupRadarError(0, f"{type(e).__name__}", write=True) from e
        sc = resp.status_code
        if 200 <= sc < 300:
            if sc != expect:
                raise BackupRadarError(
                    sc, f"Backup Radar answered HTTP {sc}, expected {expect}.", write=True
                )
            if expect == 202 or not resp.content:
                return None
            try:
                return resp.json()
            except ValueError:
                raise BackupRadarError(
                    sc, "Backup Radar answered with a body that is not JSON.", write=True
                )
        if sc == 429 or sc >= 500 or sc < 400:
            raise BackupRadarError(sc, f"Backup Radar answered HTTP {sc}.", write=True)
        try:
            self._raise_for_status(resp)
        except BackupRadarError as e:
            raise BackupRadarError(e.status_code, e.message, write=True) from None

    def _retry_delay(self, resp: httpx.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass
        return min(2**attempt, _MAX_BACKOFF_SECONDS)

    def _parse_body(self, resp: httpx.Response) -> Any:
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return {"raw_response": resp.text}

    def _raise_for_status(self, resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            try:
                detail = resp.json()
                if isinstance(detail, dict) and isinstance(detail.get("errors"), list):
                    msg = "; ".join(
                        str(e.get("detail") or e.get("title") or e.get("code"))
                        for e in detail["errors"]
                        if isinstance(e, dict)
                    ) or str(detail)
                elif isinstance(detail, dict):
                    msg = detail.get("title") or detail.get("message") or detail.get("detail") or str(detail)
                else:
                    msg = str(detail)
            except ValueError:
                msg = resp.text
            raise BackupRadarError(
                resp.status_code, str(msg).replace(self._api_key, "***") if self._api_key else str(msg)
            )
