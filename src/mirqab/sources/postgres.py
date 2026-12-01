from urllib.parse import quote

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from mirqab.sources.base import Source, SourceError

SESSION_SETTINGS = (
    "SET default_transaction_read_only = on",
    "SET statement_timeout = '60s'",
    "SET application_name = 'mirqab'",
)


def describe_dsn(dsn: str) -> str:
    try:
        parts = conninfo_to_dict(dsn)
    except psycopg.ProgrammingError:
        return "postgres"
    host = parts.get("host") or "localhost"
    port = parts.get("port") or "5432"
    db = parts.get("dbname") or parts.get("user") or ""
    return f"postgres://{host}:{port}/{db}"


class PostgresSource(Source):
    measured_run_refusal = ""

    def __init__(self, dsn: str, connect_timeout: int = 15):
        self.name = describe_dsn(dsn)
        try:
            self._conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row,
                                         connect_timeout=connect_timeout)
            with self._conn.cursor() as cur:
                for statement in SESSION_SETTINGS:
                    cur.execute(statement)
        except psycopg.Error as exc:
            raise SourceError(f"could not connect to PostgreSQL: {_message(exc)}") from None

    def _execute(self, sql: str) -> list[dict]:
        try:
            with self._conn.cursor() as cur:
                cur.execute(sql)
                if cur.description is None:
                    return []
                return list(cur.fetchall())
        except psycopg.Error as exc:
            raise SourceError(_message(exc)) from None

    def _execute_measured(self, sql: str, timeout_ms: int) -> list[dict]:
        try:
            with self._conn.transaction(force_rollback=True), self._conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
                cur.execute(sql)
                return list(cur.fetchall())
        except psycopg.Error as exc:
            raise SourceError(_message(exc)) from None

    def close(self) -> None:
        self._conn.close()


def _message(exc: psycopg.Error) -> str:
    diag = getattr(exc, "diag", None)
    text = ((diag.message_primary if diag is not None else None) or str(exc)).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def build_dsn(host: str, port: int, database: str, user: str, password: str) -> str:
    netloc = f"[{host}]" if ":" in host and not host.startswith("[") else host
    auth = quote(user, safe="") + (f":{quote(password, safe='')}" if password else "")
    return f"postgresql://{auth}@{netloc}:{int(port)}/{quote(database, safe='')}"
