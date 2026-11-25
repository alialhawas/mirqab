"""Staging trial: test a candidate index on a separately configured database that is not production.

The reviewed database is never written to. The trial database receives only one temporary index at a time,
created by `TrialDatabase.create_trial_index` and dropped again by `TrialDatabase.drop_trial_index`.
"""

import json
import re
import secrets
import statistics
import time
from dataclasses import dataclass, field

import psycopg
import sqlglot
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from sqlglot import exp

from mirqab import collect, fmt
from mirqab.analyze.params import ParamUse, apply_values, param_uses, substitute_params
from mirqab.analyze.plans import build_tree, candidate_index_sql, index_names, rewrite_as_select
from mirqab.analyze.sqltext import analyze_sql, bare_name, first_keyword
from mirqab.config import Config, TrialSettings, redact
from mirqab.models import (
    TRIAL_ALREADY_PRESENT,
    TRIAL_CHEAP_LIMIT,
    TRIAL_CONFIRMED,
    TRIAL_NOT_USED,
    TRIAL_SMALL_GAIN,
    TRIAL_UNTESTED,
    Finding,
    Measurement,
    PlanSummary,
    Review,
    TrialResult,
    TrialSummary,
)
from mirqab.sources.base import Source, SourceError, UnsafeQueryError, check_read_only
from mirqab.sqllex import split_comments

TRIAL_PREFIX = "mirqab_trial_"
_TRIAL_NAME = re.compile(r"mirqab_trial_[0-9a-f]{8}")
_SYSTEM_SCHEMAS = ("pg_catalog", "information_schema")

SERVER_SQL = """/* mirqab:trial_server */
SELECT current_setting('server_version_num')::int AS version_num,
       current_setting('server_version') AS version,
       current_database() AS database,
       current_user AS role,
       pg_is_in_recovery() AS in_recovery"""

INSTANCE_SQL = """/* mirqab:instance */
SELECT current_database() AS db,
       to_char(pg_postmaster_start_time() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') AS started,
       inet_server_addr()::text AS addr,
       inet_server_port() AS port,
       pg_is_in_recovery() AS in_recovery"""

TABLES_SQL = """/* mirqab:trial_tables */
SELECT count(*)::int AS total,
       (count(*) FILTER (WHERE pg_has_role(c.relowner, 'USAGE')
                          AND has_schema_privilege(c.relnamespace, 'CREATE')))::int AS indexable
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'p')
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND n.nspname NOT LIKE 'pg\\_%'"""

TABLE_SQL = """/* mirqab:trial_table */
SELECT n.nspname AS schema,
       c.relname AS name,
       c.relkind::text AS relkind,
       c.reltuples::float8 AS reltuples,
       pg_total_relation_size(c.oid)::bigint AS total_bytes,
       pg_has_role(c.relowner, 'USAGE') AS owns,
       has_schema_privilege(c.relnamespace, 'CREATE') AS schema_create,
       (SELECT json_agg(a.attname::text ORDER BY a.attnum)::text
          FROM pg_attribute a
         WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped) AS columns
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.oid = to_regclass({name})"""

STATS_SQL = """/* mirqab:trial_stats */
SELECT s.schemaname AS schema,
       s.tablename AS table_name,
       s.attname AS column_name,
       (s.most_common_vals::text::text[])[1] AS common_value,
       h.bounds[ceil(array_length(h.bounds, 1) / 2.0)::int] AS middle_bound,
       h.bounds[greatest(1, ceil(array_length(h.bounds, 1) * 0.75)::int)] AS upper_quarter_bound,
       h.bounds[array_length(h.bounds, 1)] AS last_bound
  FROM pg_stats s
 CROSS JOIN LATERAL (SELECT s.histogram_bounds::text::text[] AS bounds) h
 WHERE s.tablename IN ({tables})
   AND s.schemaname NOT IN ('pg_catalog', 'information_schema')
 ORDER BY s.inherited"""

EXISTING_SQL = """/* mirqab:trial_existing */
SELECT ic.relname AS name,
       am.amname AS method,
       pg_get_expr(i.indpred, i.indrelid) AS predicate,
       (i.indexprs IS NOT NULL) AS has_expressions,
       (SELECT json_agg(a.attname::text ORDER BY k.ord)::text
          FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
          LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
         WHERE k.ord <= i.indnkeyatts) AS columns,
       (SELECT bool_and(oc.opcdefault)
          FROM unnest(i.indclass::oid[]) WITH ORDINALITY AS k(opc, ord)
          JOIN pg_opclass oc ON oc.oid = k.opc
         WHERE k.ord <= i.indnkeyatts) AS default_opclasses
  FROM pg_index i
  JOIN pg_class ic ON ic.oid = i.indexrelid
  JOIN pg_am am ON am.oid = ic.relam
 WHERE i.indrelid = to_regclass({name})
   AND i.indisvalid AND i.indisready AND i.indislive
   AND ic.relname !~ '^mirqab_trial_'
 ORDER BY ic.relname"""

RELTUPLES_SQL = """/* mirqab:trial_reltuples */
SELECT c.relname AS name, c.reltuples::float8 AS reltuples
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'p')
   AND c.relname IN ({tables})
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')"""

LOCATE_SQL = """/* mirqab:trial_locate */
SELECT n.nspname AS schema, c.relname AS name
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'i' AND c.relname = {name}"""

LEFTOVERS_SQL = """/* mirqab:trial_leftovers */
SELECT c.relname AS name
  FROM pg_class c
 WHERE c.relkind = 'i' AND c.relname ~ '^mirqab_trial_[0-9a-f]{8}$'"""

INDEX_SIZE_SQL = """/* mirqab:trial_index_size */
SELECT pg_relation_size(c.oid)::bigint AS bytes
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'i' AND c.relname = {name}"""

LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('mirqab_trial')) AS locked"

_WRITE_SHAPES = (
    re.compile(r'CREATE INDEX CONCURRENTLY "mirqab_trial_[0-9a-f]{8}" ON "(?:[^"]|"")+"\."(?:[^"]|"")+" \(.+',
               re.DOTALL),
    re.compile(r'DROP INDEX CONCURRENTLY IF EXISTS "(?:[^"]|"")+"\."mirqab_trial_[0-9a-f]{8}"'),
)


class TrialError(Exception):
    def __init__(self, message: str, condition: str = ""):
        super().__init__(message)
        self.condition = condition


class TrialTimeout(TrialError):
    pass


def _message(exc: psycopg.Error) -> str:
    diag = getattr(exc, "diag", None)
    text = ((diag.message_primary if diag is not None else None) or str(exc)).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def describe_host(dsn: str) -> str:
    try:
        parts = conninfo_to_dict(dsn)
    except psycopg.ProgrammingError:
        return "unknown host"
    host = parts.get("host") or parts.get("hostaddr") or "local socket"
    return f"{host}:{parts['port']}" if parts.get("port") else str(host)


# --- the only statements that write: one candidate index, rebuilt from its parsed parts -----------------

_IDENT = r'(?:"(?:[^"]|"")+"|[a-z_][a-z0-9_]*)'
_CANDIDATE = re.compile(
    rf"CREATE INDEX CONCURRENTLY (?P<name>{_IDENT}) ON (?P<table>{_IDENT}(?:\.{_IDENT})?) "
    rf"\((?P<columns>{_IDENT}(?:, {_IDENT})*)\)(?: WHERE (?P<predicate>[^\n;]+))?;"
)
_NUMBER = re.compile(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_TYPE = re.compile(
    r'(?:[a-z_][a-z0-9_]*|"(?:[^"]|"")+")(?:\.(?:[a-z_][a-z0-9_]*|"(?:[^"]|"")+"))?(?: [a-z]+)*'
    r"(?:\(\d+(?:, ?\d+)?\))?(?: with(?:out)? time zone)?(?:\[\])*",
    re.IGNORECASE,
)


def _unquote(ident: str) -> str:
    return ident[1:-1].replace('""', '"') if ident.startswith('"') else ident


@dataclass
class Candidate:
    schema: str | None
    table: str
    columns: list[str]
    predicate: sql.Composable | None = None
    predicate_columns: list[str] = field(default_factory=list)
    predicate_text: str | None = None

    @property
    def table_text(self) -> str:
        return f"{self.schema}.{self.table}" if self.schema else self.table

    @property
    def regclass_text(self) -> str:
        parts = [self.schema, self.table] if self.schema else [self.table]
        return ".".join('"' + p.replace('"', '""') + '"' for p in parts)

    def statement(self, name: str, schema: str) -> sql.Composed:
        if not _TRIAL_NAME.fullmatch(name):
            raise UnsafeQueryError(f"refusing to create an index named {name}")
        create = sql.SQL("CREATE INDEX CONCURRENTLY {name} ON {table} ({columns})").format(
            name=sql.Identifier(name), table=sql.Identifier(schema, self.table),
            columns=sql.SQL(", ").join(sql.Identifier(c) for c in self.columns))
        if self.predicate is None:
            return create
        return sql.Composed([create, sql.SQL(" WHERE "), self.predicate])


def parse_candidate(candidate_sql: str) -> Candidate:
    """Accept only the exact text `candidate_index_sql` produces; anything else is refused."""
    m = _CANDIDATE.fullmatch(candidate_sql or "")
    if not m:
        raise UnsafeQueryError("refusing a statement that is not a Mirqab candidate index")
    parts = [_unquote(p) for p in re.findall(_IDENT, m.group("table"))]
    columns = [_unquote(c) for c in re.findall(_IDENT, m.group("columns"))]
    predicate = m.group("predicate")
    if candidate_index_sql(".".join(parts), columns, predicate) != candidate_sql:
        raise UnsafeQueryError("refusing a candidate index whose text Mirqab did not produce")
    schema = parts[0] if len(parts) == 2 else None
    if schema is not None and (schema in _SYSTEM_SCHEMAS or schema.startswith("pg_")):
        raise UnsafeQueryError(f"refusing an index on system schema {schema}")
    candidate = Candidate(schema, parts[-1], columns)
    if predicate:
        candidate.predicate, candidate.predicate_columns = _compose_predicate(predicate)
        candidate.predicate_text = predicate
    return candidate


def _compose_predicate(text: str) -> tuple[sql.Composable, list[str]]:
    try:
        tree = sqlglot.parse_one(text, read="postgres")
    except Exception:
        raise UnsafeQueryError("refusing a partial-index condition that cannot be parsed") from None
    columns: list[str] = []
    composed = _compose_conjunction(tree, columns)
    return composed, columns


def _unwrap(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _refuse(node: exp.Expression) -> UnsafeQueryError:
    return UnsafeQueryError(f"refusing a partial-index condition with {type(node).__name__}")


def _compose_conjunction(node: exp.Expression, columns: list[str]) -> sql.Composable:
    node = _unwrap(node)
    if isinstance(node, exp.And):
        return sql.SQL("{} AND {}").format(_compose_conjunction(node.left, columns),
                                           _compose_conjunction(node.right, columns))
    return _compose_term(node, columns)


def _compose_column(node: exp.Expression, columns: list[str]) -> sql.Composable | None:
    node = _unwrap(node)
    if not isinstance(node, exp.Column) or node.table or not isinstance(node.this, exp.Identifier):
        return None
    ident = node.this
    name = ident.this if ident.quoted else ident.this.lower()
    if name not in columns:
        columns.append(name)
    return sql.Identifier(name)


def _compose_constant(node: exp.Expression) -> sql.Composable:
    node = _unwrap(node)
    if isinstance(node, exp.Cast):
        type_ = node.to.sql(dialect="postgres")
        if not _TYPE.fullmatch(type_):
            raise _refuse(node)
        return sql.SQL("CAST({} AS {})").format(_compose_constant(node.this), sql.SQL(type_))
    if isinstance(node, exp.Neg):
        return sql.SQL("-{}").format(_compose_constant(node.this))
    if isinstance(node, exp.Boolean):
        return sql.SQL("TRUE" if node.this else "FALSE")
    if isinstance(node, exp.Null):
        return sql.SQL("NULL")
    if isinstance(node, exp.Literal):
        if node.is_string:
            return sql.Literal(node.this)
        if _NUMBER.fullmatch(node.this):
            return sql.SQL(node.this)
    raise _refuse(node)


def _compose_term(node: exp.Expression, columns: list[str]) -> sql.Composable:
    node = _unwrap(node)
    if (column := _compose_column(node, columns)) is not None:
        return column
    if isinstance(node, exp.Not):
        inner = _unwrap(node.this)
        if (column := _compose_column(inner, columns)) is not None:
            return sql.SQL("NOT {}").format(column)
        if isinstance(inner, exp.Is):
            return sql.SQL("NOT ({})").format(_compose_term(inner, columns))
        raise _refuse(node)
    if isinstance(node, exp.Is):
        column = _compose_column(node.this, columns)
        target = _unwrap(node.expression)
        if column is None or not isinstance(target, (exp.Null, exp.Boolean)):
            raise _refuse(node)
        return sql.SQL("{} IS {}").format(column, _compose_constant(target))
    if isinstance(node, (exp.EQ, exp.NEQ)):
        op = sql.SQL(" = " if isinstance(node, exp.EQ) else " <> ")
        left = _compose_column(node.left, columns)
        if left is not None:
            return sql.Composed([left, op, _compose_constant(node.right)])
        right = _compose_column(node.right, columns)
        if right is not None:
            return sql.Composed([_compose_constant(node.left), op, right])
    raise _refuse(node)


# --- an equivalent index that already exists on the trial database ---------------------------------------


def _conjunct_terms(node: exp.Expression) -> list[exp.Expression]:
    node = _unwrap(node)
    if isinstance(node, exp.And):
        return _conjunct_terms(node.left) + _conjunct_terms(node.right)
    return [node]


def _canonical(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.Paren) and not isinstance(node.this, exp.Connector):
        return node.this
    if isinstance(node, exp.Cast):
        return node.this
    if isinstance(node, exp.Identifier):
        return exp.Identifier(this=node.this if node.quoted else node.this.lower(), quoted=True)
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return exp.Literal.string("-" + node.this.this)
    if isinstance(node, exp.Literal):
        return exp.Literal.string(node.this)
    return node


def _canonical_term(node: exp.Expression) -> str:
    tree = node.copy()
    text = tree.sql(dialect="postgres")
    for _ in range(10):
        tree = tree.transform(_canonical)
        new = tree.sql(dialect="postgres")
        if new == text:
            break
        text = new
    return text


def normalize_predicate(text: str | None) -> str | None:
    """A partial-index condition in one canonical spelling: no redundant parentheses or casts, every identifier
    quoted, constants as strings, AND terms sorted. None when the text cannot be parsed."""
    if text is None or not text.strip():
        return ""
    try:
        tree = sqlglot.parse_one(text, read="postgres")
    except Exception:
        return None
    return " AND ".join(sorted(_canonical_term(t) for t in _conjunct_terms(tree)))


def equivalent_index(rows: list[dict], candidate: Candidate) -> str | None:
    wanted = normalize_predicate(candidate.predicate_text)
    for row in rows:
        if str(row["method"]) != "btree" or collect.to_bool(row["has_expressions"]):
            continue
        if row.get("default_opclasses") is not None and not collect.to_bool(row["default_opclasses"]):
            continue
        if collect.to_list(row["columns"]) != candidate.columns:
            continue
        existing = normalize_predicate(row.get("predicate"))
        if existing is not None and existing == wanted:
            return str(row["name"])
    return None


# --- the trial connection ---------------------------------------------------------------------------------


def _require_select(text: str) -> None:
    check_read_only(text)
    if first_keyword(text) not in ("SELECT", "WITH"):
        raise UnsafeQueryError("refusing to explain a statement that is not a SELECT")


def _explain_output(rows: list[dict]) -> dict:
    if not rows:
        raise TrialError("EXPLAIN returned no rows")
    row = rows[0]
    value = row["QUERY PLAN"] if "QUERY PLAN" in row else next(iter(row.values()))
    if isinstance(value, (bytes, bytearray)):
        value = value.decode()
    if isinstance(value, str):
        value = json.loads(value)
    if isinstance(value, list):
        value = value[0] if value else None
    if not isinstance(value, dict) or "Plan" not in value:
        raise TrialError("could not read the plan JSON")
    return value


class TrialDatabase:
    """A connection to the trial database that can only read, explain, and create or drop a trial index."""

    max_rows: int | None = None
    last_truncated = False

    def __init__(self, conn, settings: TrialSettings, host: str = ""):
        self._conn = conn
        self.settings = settings
        self.host = host
        self._created: set[str] = set()

    @classmethod
    def connect(cls, dsn: str, settings: TrialSettings, connect_timeout: int = 15) -> "TrialDatabase":
        try:
            conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row, connect_timeout=connect_timeout)
        except psycopg.Error as exc:
            raise TrialError(f"could not connect to the trial database: {_message(exc)}") from None
        db = cls(conn, settings, describe_host(dsn))
        try:
            db._prepare()
        except TrialError:
            db.close()
            raise
        return db

    def _prepare(self) -> None:
        self._execute("SET application_name = 'mirqab-trial'")
        self._execute("SET default_transaction_read_only = on")
        self._set_timeout(self.settings.statement_timeout_ms)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def render(self, statement: str | sql.Composable) -> str:
        return statement if isinstance(statement, str) else statement.as_string(self._conn)

    def query(self, statement: str | sql.Composable) -> list[dict]:
        text = self.render(statement)
        check_read_only(text)
        return self._execute(text)

    def explain(self, select_sql: str, analyze: bool = False, *, generic: bool = False) -> dict:
        _require_select(select_sql)
        if analyze:
            text = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + select_sql
            return _explain_output(self._execute_read_only(text, self.settings.statement_timeout_ms))
        text = ("EXPLAIN (GENERIC_PLAN, FORMAT JSON) " if generic else "EXPLAIN (FORMAT JSON) ") + select_sql
        check_read_only(text)
        return _explain_output(self._execute(text))

    def lock(self) -> bool:
        rows = self._execute(LOCK_SQL)
        return bool(rows and collect.to_bool(rows[0]["locked"]))

    def create_trial_index(self, candidate_sql: str) -> str:
        candidate = parse_candidate(candidate_sql)
        rows = self.query(sql.SQL(TABLE_SQL).format(name=sql.Literal(candidate.regclass_text)))
        if not rows or rows[0]["relkind"] not in ("r", "p"):
            raise UnsafeQueryError(f"refusing to index {candidate.table_text}: it is not a table here")
        schema = str(rows[0]["schema"])
        if schema in _SYSTEM_SCHEMAS or schema.startswith("pg_"):
            raise UnsafeQueryError(f"refusing an index on system schema {schema}")
        name = TRIAL_PREFIX + secrets.token_hex(4)
        statement = candidate.statement(name, schema)
        self._created.add(name)
        try:
            self._write(statement)
        except BaseException:
            self._drop_quietly(name)
            raise
        return name

    def drop_trial_index(self, name: str) -> None:
        if not _TRIAL_NAME.fullmatch(name or ""):
            raise UnsafeQueryError(f"refusing to drop {name}: not a Mirqab trial index")
        for row in self.query(sql.SQL(LOCATE_SQL).format(name=sql.Literal(name))):
            self._write(sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {}").format(
                sql.Identifier(str(row["schema"]), name)))
        self._created.discard(name)

    def leftover_indexes(self) -> list[str]:
        return [str(r["name"]) for r in self.query(LEFTOVERS_SQL) if _TRIAL_NAME.fullmatch(str(r["name"]))]

    def existing_index(self, candidate: Candidate) -> str | None:
        rows = self.query(sql.SQL(EXISTING_SQL).format(name=sql.Literal(candidate.regclass_text)))
        return equivalent_index(rows, candidate)

    def index_size(self, name: str) -> int | None:
        rows = self.query(sql.SQL(INDEX_SIZE_SQL).format(name=sql.Literal(name)))
        return int(rows[0]["bytes"]) if rows else None

    def close(self) -> None:
        for name in list(self._created):
            self._drop_quietly(name)
        if self._conn is not None:
            self._conn.close()

    def _drop_quietly(self, name: str) -> None:
        try:
            self.drop_trial_index(name)
        except Exception:
            pass

    def _write(self, statement: sql.Composable) -> None:
        text = self.render(statement)
        if not any(shape.fullmatch(text) for shape in _WRITE_SHAPES):
            raise UnsafeQueryError("refusing to send a statement that is not a trial index")
        self._execute("SET default_transaction_read_only = off")
        try:
            self._set_timeout(self.settings.build_timeout_s * 1000)
            self._execute(text)
        finally:
            try:
                self._set_timeout(self.settings.statement_timeout_ms)
                self._execute("SET default_transaction_read_only = on")
            except TrialError:
                self._conn.close()
                raise

    def _set_timeout(self, ms: int) -> None:
        self._execute(self.render(sql.SQL("SET statement_timeout = {}").format(sql.Literal(int(ms)))))

    def _execute(self, text: str) -> list[dict]:
        try:
            with self._conn.cursor() as cur:
                cur.execute(text)
                return list(cur.fetchall()) if cur.description is not None else []
        except psycopg.errors.QueryCanceled as exc:
            raise TrialTimeout(_message(exc), type(exc).__name__) from None
        except psycopg.Error as exc:
            raise TrialError(_message(exc), type(exc).__name__) from None

    def _execute_read_only(self, text: str, timeout_ms: int) -> list[dict]:
        try:
            with self._conn.transaction(force_rollback=True), self._conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(self.render(sql.SQL("SET LOCAL statement_timeout = {}").format(
                    sql.Literal(int(timeout_ms)))))
                cur.execute(text)
                return list(cur.fetchall())
        except psycopg.errors.QueryCanceled as exc:
            raise TrialTimeout(_message(exc), type(exc).__name__) from None
        except psycopg.Error as exc:
            raise TrialError(_message(exc), type(exc).__name__) from None


def open_trial(dsn: str, settings: TrialSettings) -> TrialDatabase:
    return TrialDatabase.connect(dsn, settings)


# --- checks: set-up, `check`, and before every trial session ----------------------------------------------


def same_instance(reviewed: dict, trial: dict) -> bool:
    """Same database on the same running server. Address and port are not required to match: one server can be
    reached through several addresses, and a matching start time (to the microsecond) already identifies it."""
    started = str(reviewed.get("started") or "")
    return bool(started) and started == str(trial.get("started") or "") \
        and str(reviewed.get("db") or "") == str(trial.get("db") or "")


def same_server(reviewed: dict, trial: dict) -> bool:
    def matches(key: str) -> bool:
        a, b = reviewed.get(key), trial.get(key)
        return a in (None, "") or b in (None, "") or str(a) == str(b)

    started = str(reviewed.get("started") or "")
    return bool(started) and started == str(trial.get("started") or "") and matches("addr") and matches("port")


SAME_DATABASE = "the trial database is the database being reviewed"


@dataclass
class Comparison:
    problem: str = ""
    shared_server: bool = False
    warnings: list[str] = field(default_factory=list)


def compare_instances(source: Source, db: TrialDatabase) -> Comparison:
    try:
        reviewed = source.query(INSTANCE_SQL)
    except SourceError as exc:
        return Comparison(f"could not compare it with the reviewed database ({exc})")
    trial = db.query(INSTANCE_SQL)
    if not reviewed or not trial:
        return Comparison("could not compare it with the reviewed database")
    a, b = reviewed[0], trial[0]
    if same_instance(a, b):
        return Comparison(SAME_DATABASE)
    result = Comparison(shared_server=same_server(a, b))
    if result.shared_server:
        result.warnings.append(f"The trial database runs on the same PostgreSQL server as the reviewed database "
                               f"(database {a.get('db')}); building a trial index there uses that server's disk "
                               "and CPU.")
    if collect.to_bool(a.get("in_recovery")):
        result.warnings.append("The reviewed database is a standby, so Mirqab cannot tell whether the trial "
                               "database is its primary. Make sure it is not.")
    return result


@dataclass
class TrialCheck:
    host: str = ""
    database: str = ""
    role: str = ""
    version: str = ""
    version_num: int = 0
    tables: int = 0
    indexable: int = 0
    rows: list[tuple[str, str]] = field(default_factory=list)
    problem: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problem


def inspect(db: TrialDatabase, source: Source) -> TrialCheck:
    check = TrialCheck(host=db.host)
    server = db.query(SERVER_SQL)[0]
    check.database, check.role = str(server["database"]), str(server["role"])
    check.version, check.version_num = str(server["version"]), int(server["version_num"])
    check.rows.append(("Connection", f"database {check.database} at {check.host} as {check.role} "
                                     f"(PostgreSQL {check.version})"))
    if collect.to_bool(server["in_recovery"]):
        check.problem = "the trial database is a standby (read-only replica); an index cannot be created there"
        check.rows.append(("Primary", f"no: {check.problem}"))
        return check
    check.rows.append(("Primary", "yes (not a standby)"))
    comparison = compare_instances(source, db)
    check.warnings = comparison.warnings
    if comparison.problem:
        check.problem = comparison.problem
        check.rows.append(("Separate from the reviewed database", f"no: {comparison.problem}"))
        return check
    check.rows.append(("Separate from the reviewed database",
                       "yes, but a different database on the same server" if comparison.shared_server
                       else "yes, a different PostgreSQL server"))
    counts = db.query(TABLES_SQL)[0]
    check.tables, check.indexable = int(counts["total"] or 0), int(counts["indexable"] or 0)
    tables = f"{check.tables:,} user {'table' if check.tables == 1 else 'tables'}"
    if not check.indexable:
        check.problem = (f"role {check.role} can index none of the {tables}; creating an index "
                         "needs the table's owner (or a member of the owner role) with CREATE on its schema")
        check.rows.append(("Tables it can index", f"none: {check.problem}"))
        return check
    check.rows.append(("Tables it can index", f"{check.indexable:,} of {tables}"))
    return check


# --- one trial per finding ------------------------------------------------------------------------------


def select_form(query: str) -> tuple[str | None, str]:
    _, body, _ = split_comments(query)
    body = body.rstrip().rstrip(";").rstrip()
    kind = analyze_sql(body).kind
    if kind == "SELECT":
        select = body
    elif kind in ("UPDATE", "DELETE"):
        select = rewrite_as_select(body)
        if select is None:
            return None, f"the {kind} cannot be turned into a SELECT"
    else:
        return None, f"a {kind} statement cannot be turned into a SELECT"
    try:
        _require_select(select)
    except UnsafeQueryError as exc:
        return None, f"the statement cannot run as a read-only SELECT ({exc})"
    return select, ""


@dataclass
class Samples:
    values: dict[int, str] = field(default_factory=dict)
    missing: list[int] = field(default_factory=list)
    from_histogram: bool = False
    sampled: int = 0
    unanalyzed: list[str] = field(default_factory=list)

    def describe(self) -> str:
        if not self.sampled:
            return ""
        if self.from_histogram:
            return "the most common values and histogram bounds on the trial database"
        return "the most common values on the trial database"


def _column_stats(db: TrialDatabase, tables: list[str], schema: str) -> dict[tuple[str, str], dict]:
    if not tables:
        return {}
    rows = db.query(sql.SQL(STATS_SQL).format(tables=sql.SQL(", ").join(sql.Literal(t) for t in tables)))
    stats: dict[tuple[str, str], dict] = {}
    for row in sorted(rows, key=lambda r: (r["schema"] != schema, r["schema"] != "public")):
        key = (str(row["table_name"]), str(row["column_name"]))
        if key not in stats or all(stats[key].get(k) is None for k in ("common_value", "middle_bound")):
            stats[key] = row
    return stats


def sample_values(db: TrialDatabase, select_sql: str, types: dict, rows_per_call: float | None,
                  schema: str = "public") -> Samples:
    uses = param_uses(select_sql, types, rows_per_call)
    tables = sorted({u.table for u in uses.values() if u is not None and u.column and u.table})
    stats = _column_stats(db, tables, schema)
    samples = Samples()
    for n, use in uses.items():
        value = _sample(db, use, stats, samples)
        if value is None:
            samples.missing.append(n)
        else:
            samples.values[n] = value
    without_stats = sorted({uses[n].table for n in samples.missing if uses[n] is not None and uses[n].table}
                           - {table for table, _ in stats})
    samples.unanalyzed = _never_analyzed(db, without_stats)
    return samples


def _never_analyzed(db: TrialDatabase, tables: list[str]) -> list[str]:
    """Tables without any pg_stats row that are not known to be empty: ANALYZE has never run on them."""
    if not tables:
        return []
    rows = db.query(sql.SQL(RELTUPLES_SQL).format(tables=sql.SQL(", ").join(sql.Literal(t) for t in tables)))
    empty = {str(r["name"]) for r in rows if float(r["reltuples"] or 0) == 0}
    return [t for t in tables if t not in empty]


def _sample(db: TrialDatabase, use: ParamUse | None, stats: dict, samples: Samples) -> str | None:
    if use is None:
        return None
    if use.kind == "fixed":
        return use.fixed
    if use.kind not in ("equal", "any", "lower", "upper") or not use.column_type:
        return None
    if not _TYPE.fullmatch(use.column_type):
        return None
    row = stats.get((use.table, use.column))
    if row is None:
        return None
    if use.kind in ("equal", "any"):
        raw = row.get("common_value")
        if raw is None and (raw := row.get("middle_bound")) is not None:
            samples.from_histogram = True
    else:
        raw = row.get("upper_quarter_bound" if use.kind == "lower" else "last_bound")
        samples.from_histogram = samples.from_histogram or raw is not None
    if raw is None:
        return None
    literal = sql.SQL("CAST({} AS {})").format(sql.Literal(str(raw)), sql.SQL(use.column_type))
    if use.kind == "any":
        literal = sql.SQL("ARRAY[{}]").format(literal)
    samples.sampled += 1
    return db.render(literal)


def summarize_plan(output: dict, table: str, watched: str | None, *, rename: bool = True) -> PlanSummary:
    plan = output["Plan"]
    root = build_tree(plan)
    node_text, index = f"no scan of {table}", None
    for node in root.walk():
        if node.relation == table and node.type not in ("Bitmap Index Scan",):
            names = index_names(node)
            node_text, index = node.type, (names[0] if names else None)
            break
    uses = watched is not None and watched in index_names(root)
    if rename and index is not None and index == watched:
        index = "the trial index"
    return PlanSummary(node_text, index, float(plan.get("Total Cost") or 0.0), uses)


def _top_blocks(plan: dict) -> float:
    return float(plan.get("Shared Hit Blocks") or 0) + float(plan.get("Shared Read Blocks") or 0)


def measure(db: TrialDatabase, select_sql: str, runs: int, watched: str | None = None) -> tuple[Measurement, bool]:
    runs = max(1, runs)
    try:
        db.explain(select_sql, analyze=True)
        outputs = [db.explain(select_sql, analyze=True) for _ in range(runs)]
    except TrialTimeout:
        return Measurement(runs=runs, timed_out=True), False
    except TrialError as exc:
        raise TrialError(f"the statement failed on the trial database with the sample values "
                         f"({exc.condition or 'error'})") from None
    blocks = [_top_blocks(o["Plan"]) for o in outputs]
    times = [float(o.get("Execution Time") or 0.0) for o in outputs]
    used = watched is not None and watched in index_names(build_tree(outputs[-1]["Plan"]))
    return Measurement(statistics.median(blocks), statistics.median(times), runs), used


def halved(before: float, after: float) -> bool:
    cheap = before < TRIAL_CHEAP_LIMIT and after < TRIAL_CHEAP_LIMIT
    return not cheap and before > 0 and after <= before / 2


def classify(used: bool, before: Measurement | None, after: Measurement | None, cost_before: float,
             cost_after: float) -> str:
    if not used:
        return TRIAL_NOT_USED
    if before is not None and after is not None and after.blocks is not None:
        if before.timed_out:
            return TRIAL_CONFIRMED
        if before.blocks is not None:
            return TRIAL_CONFIRMED if halved(before.blocks, after.blocks) else TRIAL_SMALL_GAIN
    return TRIAL_CONFIRMED if halved(cost_before, cost_after) else TRIAL_SMALL_GAIN


def production_rows(f: Finding, table: str) -> float | None:
    if f.consequences is not None and bare_name(f.consequences.table) == table:
        return f.consequences.reltuples
    for fact in f.table_facts:
        if bare_name(fact.name) == table:
            return fact.reltuples
    return None


def trial_finding(db: TrialDatabase, f: Finding, check: TrialCheck) -> TrialResult:
    result = TrialResult(TRIAL_UNTESTED, database=check.database)
    try:
        candidate = parse_candidate(f.candidate_index or "")
    except UnsafeQueryError as exc:
        result.reason = str(exc)
        return result
    result.production_rows = production_rows(f, candidate.table)
    rows = db.query(sql.SQL(TABLE_SQL).format(name=sql.Literal(candidate.regclass_text)))
    if not rows or rows[0]["relkind"] not in ("r", "p"):
        result.reason = f"table {candidate.table_text} does not exist on the trial database"
        return result
    table = rows[0]
    columns = collect.to_list(table["columns"])
    missing = list(dict.fromkeys(c for c in candidate.columns + candidate.predicate_columns if c not in columns))
    if missing:
        verb = "does" if len(missing) == 1 else "do"
        result.reason = (f"{'column' if len(missing) == 1 else 'columns'} {', '.join(missing)} of "
                         f"{candidate.table_text} {verb} not exist on the trial database")
        return result
    reltuples = float(table["reltuples"] or 0)
    result.trial_rows = reltuples if reltuples >= 0 else None
    existing = db.existing_index(candidate)
    if existing is None:
        if not collect.to_bool(table["owns"]):
            result.reason = f"role {check.role} does not own {candidate.table_text} on the trial database"
            return result
        if not collect.to_bool(table["schema_create"]):
            result.reason = (f"role {check.role} has no CREATE privilege on schema {table['schema']} of the trial "
                             "database")
            return result
    else:
        result.status, result.existing_index = TRIAL_ALREADY_PRESENT, existing
    select, why = select_form(f.statement.query)
    if select is None:
        result.reason = why
        return result
    types = collect.columns(db, analyze_sql(select).tables)
    samples = sample_values(db, select, types, f.statement.rows_per_call, str(table["schema"]))
    result.sample_values = samples.describe()
    result.missing_samples = samples.missing
    result.unanalyzed_tables = samples.unanalyzed
    measured_sql = apply_values(select, samples.values) if not samples.missing else None
    generic = check.version_num >= 160000
    plan_sql = select if generic else substitute_params(select, types, f.statement.rows_per_call).sql
    if existing is not None:
        result.plan_after = summarize_plan(db.explain(plan_sql, generic=generic), candidate.table, existing,
                                           rename=False)
        result.existing_used = result.plan_after.uses_trial_index
        if measured_sql is not None:
            result.measured_after, used = measure(db, measured_sql, db.settings.runs, existing)
            if not result.measured_after.timed_out:
                result.existing_used = used
        return result
    result.plan_before = summarize_plan(db.explain(plan_sql, generic=generic), candidate.table, None)
    if measured_sql is not None:
        result.measured_before, _ = measure(db, measured_sql, db.settings.runs)
    name = None
    try:
        start = time.monotonic()
        name = db.create_trial_index(f.candidate_index or "")
        result.build_seconds = time.monotonic() - start
        result.index_bytes = db.index_size(name)
        result.plan_after = summarize_plan(db.explain(plan_sql, generic=generic), candidate.table, name)
        used = result.plan_after.uses_trial_index
        if measured_sql is not None:
            result.measured_after, used = measure(db, measured_sql, db.settings.runs, name)
            if result.measured_after.timed_out:
                used = result.plan_after.uses_trial_index
    finally:
        if name is not None:
            db.drop_trial_index(name)
    result.status = classify(used, result.measured_before, result.measured_after, result.plan_before.cost,
                             result.plan_after.cost)
    return result


def _untested(f: Finding, reason: str, database: str = "") -> None:
    if f.trial is None:
        f.trial = TrialResult(TRIAL_UNTESTED, reason=reason, database=database)


def run_trials(review: Review, cfg: Config, source: Source) -> TrialSummary:
    """Test each finding's candidate index on the trial database, one at a time. Never raises."""
    candidates = [f for f in review.findings if f.candidate_index]
    summary = TrialSummary(host=describe_host(cfg.trial_dsn), candidates=len(candidates))
    review.trial = summary
    if not candidates:
        summary.reason = "no finding has a candidate index"
        return summary
    hidden = cfg.secrets()
    try:
        db = open_trial(cfg.trial_dsn, cfg.trial)
    except Exception as exc:
        summary.reason = redact(str(exc) or type(exc).__name__, hidden)
        for f in candidates:
            _untested(f, summary.reason)
        return summary
    try:
        check = inspect(db, source)
        summary.database, summary.role, summary.warnings = check.database, check.role, list(check.warnings)
        if check.problem:
            summary.reason = check.problem
        elif not db.lock():
            summary.reason = "another Mirqab trial is running on this database"
        else:
            leftovers = db.leftover_indexes()
            for name in leftovers:
                db.drop_trial_index(name)
            if leftovers:
                summary.warnings.append(f"Dropped {fmt.plural(len(leftovers), 'trial index', 'trial indexes')} "
                                        "left by an earlier run.")
            for f in candidates:
                try:
                    f.trial = trial_finding(db, f, check)
                except Exception as exc:
                    f.trial = TrialResult(TRIAL_UNTESTED, reason=redact(str(exc) or type(exc).__name__, hidden),
                                          database=check.database)
                if f.trial.tested:
                    summary.tested += 1
    except Exception as exc:
        summary.reason = redact(str(exc) or type(exc).__name__, hidden)
    finally:
        try:
            db.close()
        except Exception:
            pass
    for f in candidates:
        _untested(f, summary.reason or "the trial did not run", summary.database)
    return summary
