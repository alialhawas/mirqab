import re

import httpx

from mirqab.sources.base import Source, SourceError
from mirqab.sqllex import IDENT_CHAR, mask_sql

_BIND_MARKER = re.compile(rf"(?<![{IDENT_CHAR}])\$\d")

METABASE_MAX_ROWS = 2000

MEASURED_RUN_REFUSAL = ("Metabase cannot limit the statement's run time on the database server: "
                        "POST /api/dataset takes no per-query timeout")

ADMIN_KEY_PROBLEM = ("The Metabase API key belongs to the Administrators group. Create a key in a group that can "
                     "only run native queries on this database.")


def metabase_name(base_url: str, database_id: int) -> str:
    return f"metabase:{base_url.rstrip('/')}/db/{int(database_id)}"


class MetabaseSource(Source):
    max_rows = METABASE_MAX_ROWS
    # Metabase's JDBC driver uses the extended protocol, so the server would treat $n as a bind parameter.
    supports_generic_plan = False
    one_session = False
    measured_run_refusal = MEASURED_RUN_REFUSAL

    def __init__(self, base_url: str, api_key: str, database_id: int, *, timeout: float = 120.0,
                 transport: httpx.BaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.database_id = int(database_id)
        self.name = metabase_name(self.base_url, self.database_id)
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"x-api-key": api_key, "Content-Type": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    def _execute(self, sql: str) -> list[dict]:
        if _BIND_MARKER.search(mask_sql(sql)):
            raise SourceError("Metabase cannot run SQL that contains $n placeholders")
        self.last_truncated = False
        payload = {"database": self.database_id, "type": "native", "native": {"query": sql}}
        try:
            response = self._client.post("/api/dataset", json=payload)
        except httpx.HTTPError as exc:
            raise SourceError(f"could not reach Metabase at {self.base_url}: {type(exc).__name__}") from None
        if response.status_code in (401, 403):
            raise SourceError(f"Metabase rejected the API key (HTTP {response.status_code})")
        try:
            body = response.json()
        except ValueError:
            raise SourceError(f"Metabase returned HTTP {response.status_code} without a JSON body") from None
        if not isinstance(body, dict):
            raise SourceError(f"Metabase returned an unexpected response (HTTP {response.status_code})")
        error = body.get("error")
        if error or body.get("status") == "failed":
            raise SourceError(f"query failed: {_first_line(error) or 'unknown error'}")
        if response.status_code >= 400:
            raise SourceError(f"Metabase returned HTTP {response.status_code}")
        data = body.get("data") or {}
        self.last_truncated = bool(data.get("rows_truncated"))
        names = [c.get("name") for c in data.get("cols") or []]
        return [dict(zip(names, row, strict=False)) for row in data.get("rows") or []]

    def list_databases(self) -> list[dict]:
        try:
            response = self._client.get("/api/database")
            body = response.json()
        except (httpx.HTTPError, ValueError):
            return []
        items = body.get("data", body) if isinstance(body, dict) else body
        return [{"id": d.get("id"), "name": d.get("name"), "engine": d.get("engine")}
                for d in items or [] if isinstance(d, dict)]

    def access_problems(self) -> list[str]:
        try:
            response = self._client.get("/api/user/current")
            body = response.json()
        except (httpx.HTTPError, ValueError):
            return [f"Could not check whether the Metabase API key is an administrator: {self.base_url} "
                    "did not answer GET /api/user/current."]
        if response.status_code >= 400 or not isinstance(body, dict) or "is_superuser" not in body:
            return [f"Could not check whether the Metabase API key is an administrator: GET /api/user/current "
                    f"returned HTTP {response.status_code}."]
        return [ADMIN_KEY_PROBLEM] if body["is_superuser"] else []

    def close(self) -> None:
        self._client.close()


def _first_line(error) -> str:
    text = error if isinstance(error, str) else str(error or "")
    text = text.strip()
    return text.splitlines()[0] if text else ""
