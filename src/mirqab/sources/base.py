import math
import re
from abc import ABC, abstractmethod

from mirqab.sqllex import IDENT_CHAR, IDENTIFIER, mask_sql, unicode_escape


class SourceError(Exception):
    pass


class UnsafeQueryError(SourceError):
    pass


ALLOWED_FIRST_KEYWORDS = {"SELECT", "WITH", "EXPLAIN", "SHOW"}

_DATA_MODIFYING = re.compile(r"(?<!\S)(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|INTO|COPY)(?!\S)", re.IGNORECASE)
_LOCKING = re.compile(r"(?<!\S)FOR\s+(NO\s+KEY\s+UPDATE|UPDATE|KEY\s+SHARE|SHARE)(?!\S)", re.IGNORECASE)
# Functions that change state even inside a read-only transaction. hypopg's functions change the session's
# hypothetical and hidden indexes; Mirqab sends only the five statements `mirqab.hypothetical` builds, via
# `Source.query_hypothetical`.
_SIDE_EFFECT_FUNCTIONS = re.compile(
    rf'(?<![{IDENT_CHAR}])"?(pg_stat_statements_reset|pg_stat_reset\w*|pg_terminate_backend|pg_cancel_backend|pg_reload_conf'
    r"|pg_rotate_logfile|pg_switch_wal|pg_create_restore_point|pg_promote|set_config|nextval|setval"
    r"|lo_\w+|dblink\w*|pg_advisory\w*|pg_notify|pg_file_write|pg_logical_emit_message"
    r'|pg_create_\w+_replication_slot|pg_drop_replication_slot|hypopg\w*)"?\s*\(',
    re.IGNORECASE,
)


def check_unicode_escape(sql: str) -> None:
    if form := unicode_escape(sql):
        raise UnsafeQueryError(f"refusing a Unicode escape ({form}): it can hide what the statement does")


def check_read_only(sql: str) -> None:
    masked = mask_sql(sql).strip()
    body = masked.rstrip().rstrip(";").rstrip()
    if not body:
        raise UnsafeQueryError("refusing to run an empty query")
    check_unicode_escape(sql)
    if ";" in body:
        raise UnsafeQueryError("refusing to run more than one statement")
    match = re.match(rf"\(*\s*([A-Za-z]+)(?![{IDENT_CHAR}])", body)
    first = match.group(1).upper() if match else ""
    if first not in ALLOWED_FIRST_KEYWORDS:
        raise UnsafeQueryError(f"refusing to run a {first or 'non-SELECT'} statement: only SELECT, WITH, "
                               "EXPLAIN and SHOW are allowed")
    if first == "EXPLAIN":
        if re.search(r"\bANALY[SZ]E\b", mask_sql(sql, identifiers=False), re.IGNORECASE):
            raise UnsafeQueryError("refusing to run EXPLAIN ANALYZE: it executes the statement")
        return
    if first in ("SELECT", "WITH"):
        # A number can touch the next word (`1INTO t`), so the words are set apart first.
        words = IDENTIFIER.sub(r" \g<0> ", body)
        if m := _DATA_MODIFYING.search(words):
            raise UnsafeQueryError(f"refusing to run a query containing {m.group(1).upper()}")
        if _LOCKING.search(words):
            raise UnsafeQueryError("refusing to run a query that locks rows (FOR UPDATE/SHARE)")
        if m := _SIDE_EFFECT_FUNCTIONS.search(mask_sql(sql, identifiers=False)):
            raise UnsafeQueryError(f"refusing to call {m.group(1)}(): it changes server state")


class Source(ABC):
    name: str = "source"
    max_rows: int | None = None
    supports_generic_plan: bool = True
    one_session: bool = True
    last_truncated: bool = False
    # Why `query_measured` refuses to run here, or "" when `_execute_measured` bounds the run on the database server.
    measured_run_refusal: str = "this source cannot limit the statement's run time on the database server"

    def query(self, sql: str) -> list[dict]:
        check_read_only(sql)
        return self._execute(sql)

    def query_hypothetical(self, sql: str) -> list[dict]:
        """Run one of the five hypopg statements `mirqab.hypothetical` builds; anything else is refused."""
        from mirqab.hypothetical import check_statement

        check_statement(sql)
        return self._execute(sql)

    def query_measured(self, sql: str, approved: frozenset[str] = frozenset(), timeout_ms: int = 10_000) -> list[dict]:
        """Run `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` of one plain SELECT that `mirqab.production_run` accepts;
        anything else is refused. The only statement Mirqab executes on the reviewed database (`mirqab compare`, and
        `mirqab run` with `[review] measure_findings` on)."""
        from mirqab.production_run import check_measured

        if self.measured_run_refusal:
            raise UnsafeQueryError(f"refusing to run EXPLAIN ANALYZE: {self.measured_run_refusal}")
        if not isinstance(timeout_ms, int | float) or not math.isfinite(timeout_ms) or int(timeout_ms) <= 0:
            raise UnsafeQueryError(f"refusing to run EXPLAIN ANALYZE: {timeout_ms!r} ms is not a time limit")
        check_measured(sql, approved)
        return self._execute_measured(sql, timeout_ms)

    def _execute_measured(self, sql: str, timeout_ms: int) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def _execute(self, sql: str) -> list[dict]: ...

    def access_problems(self) -> list[str]:
        return []

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def query_all(source: Source, sql: str, order_by: str) -> list[dict]:
    """Run `sql`, paging with LIMIT/OFFSET when the source caps its result size (possibly below `max_rows`)."""
    if not source.max_rows:
        return source.query(f"{sql}\nORDER BY {order_by}")
    page, offset, rows = source.max_rows, 0, []
    while True:
        chunk = source.query(
            f"SELECT * FROM (\n{sql}\n) AS mirqab_page ORDER BY {order_by} LIMIT {page} OFFSET {offset}"
        )
        rows.extend(chunk)
        if not chunk or (len(chunk) < page and not source.last_truncated):
            return rows
        offset += len(chunk)
