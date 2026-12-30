"""Staging trial: test a candidate index or statistics object on a separately configured database that is not
production.

The reviewed database is never written to. The trial database receives only one temporary index or extended
statistics object at a time, created by `TrialDatabase.create_trial_index` / `create_trial_statistics` and dropped
again by `drop_trial_index` / `drop_trial_statistics`, plus an ANALYZE of the table a statistics object is on.
"""

import json
import re
import secrets
import statistics
import threading
import time
from dataclasses import dataclass, field

import psycopg
import sqlglot
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from sqlglot import exp

from mirqab import collect, fmt, index_evidence, projection
from mirqab.analyze.indexmatch import (
    normalize_predicate,
    same_shape,
    serves_candidate_order,
    split_candidate,
    split_statistics,
)
from mirqab.analyze.indexmatch import unwrap as _unwrap
from mirqab.analyze.params import ParamUse, apply_values, equality_uses, param_uses, substitute_params
from mirqab.analyze.plans import (
    SCAN_TYPES,
    PlanNode,
    build_tree,
    index_conditions,
    index_names,
    parse_condition,
    plan_shape,
    rewrite_as_select,
)
from mirqab.analyze.sqltext import analyze_sql, bare_name, first_keyword
from mirqab.config import Config, TrialSettings, redact
from mirqab.models import (
    STATS_CONFIRMED,
    STATS_NOT_REPRODUCED,
    STATS_PLAN_UNCHANGED,
    STATS_SMALL_GAIN,
    STATS_UNTESTED,
    TRIAL_ALREADY_PRESENT,
    TRIAL_CHEAP_LIMIT,
    TRIAL_CONFIRMED,
    TRIAL_NOT_USED,
    TRIAL_SMALL_GAIN,
    TRIAL_UNTESTED,
    Dependency,
    Finding,
    Measurement,
    PlanSummary,
    Review,
    SchemaDifference,
    StatisticsTrial,
    TrialResult,
    TrialSummary,
)
from mirqab.sources.base import Source, SourceError, UnsafeQueryError, check_read_only, check_unicode_escape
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

STANDBY_POSITION_SQL = """/* mirqab:standby_position */
SELECT (pg_control_system()).system_identifier::text AS system_identifier,
       greatest((pg_control_checkpoint()).timeline_id,
                (pg_control_recovery()).min_recovery_end_timeline,
                (SELECT max(received_tli) FROM pg_stat_wal_receiver)) AS timeline,
       pg_last_wal_replay_lsn()::text AS lsn"""

TRIAL_POSITION_SQL = """/* mirqab:trial_position */
SELECT (pg_control_system()).system_identifier::text AS system_identifier,
       ('x' || substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8))::bit(32)::int AS timeline,
       pg_current_wal_lsn()::text AS lsn"""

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

JOINT_SAMPLE_SQL = """/* mirqab:trial_joint_sample */
SELECT {values}, count(*) AS n
  FROM (SELECT {columns} FROM {table} WHERE {conditions} LIMIT {limit}) s
 GROUP BY {groups}
 ORDER BY n DESC, {groups}
 LIMIT {choices}"""
JOINT_SAMPLE_ROWS = 5000

EXISTING_SQL = """/* mirqab:trial_existing */
SELECT ic.relname AS name,
       am.amname AS method,
       pg_get_expr(i.indpred, i.indrelid) AS predicate,
       (i.indexprs IS NOT NULL) AS has_expressions,
       (SELECT json_agg(a.attname::text ORDER BY k.ord)::text
          FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
          LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
         WHERE k.ord <= i.indnkeyatts) AS columns,
       (SELECT json_agg(a.attname::text ORDER BY k.ord)::text
          FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
          JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
         WHERE k.ord > i.indnkeyatts) AS include_columns,
       (SELECT bool_and(oc.opcdefault)
          FROM unnest(i.indclass::oid[]) WITH ORDINALITY AS k(opc, ord)
          JOIN pg_opclass oc ON oc.oid = k.opc
         WHERE k.ord <= i.indnkeyatts) AS default_opclasses,
       (SELECT json_agg(k.option ORDER BY k.ord)::text
          FROM unnest(i.indoption::int2[]) WITH ORDINALITY AS k(option, ord)) AS sort_options,
       pg_get_indexdef(i.indexrelid) AS definition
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

STATISTICS_LEFTOVERS_SQL = """/* mirqab:trial_statistics_leftovers */
SELECT n.nspname AS schema, s.stxname AS name
  FROM pg_statistic_ext s
  JOIN pg_namespace n ON n.oid = s.stxnamespace
 WHERE s.stxname ~ '^mirqab_trial_[0-9a-f]{8}$'"""

DEPENDENCIES_SQL = """/* mirqab:trial_dependencies */
SELECT e.dependencies::text AS dependencies,
       (SELECT json_object_agg(a.attnum::text, a.attname::text)::text
          FROM pg_attribute a
         WHERE a.attrelid = s.stxrelid AND a.attnum = ANY (s.stxkeys::int2[])) AS columns,
       (SELECT json_object_agg(st.attname::text, st.n_distinct)::text
          FROM pg_stats st
         WHERE st.schemaname = e.schemaname AND st.tablename = e.tablename
           AND st.attname = ANY (e.attnames) AND NOT st.inherited) AS n_distinct
  FROM pg_statistic_ext s
  JOIN pg_namespace n ON n.oid = s.stxnamespace
  JOIN pg_stats_ext e ON e.statistics_schemaname = n.nspname AND e.statistics_name = s.stxname
 WHERE n.nspname = {schema} AND s.stxname = {name}"""

PROGRESS_SQL = """/* mirqab:trial_progress */
SELECT phase FROM pg_stat_progress_create_index WHERE pid = {pid}"""
PROGRESS_POLL_S = 0.5

LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('mirqab_trial')) AS locked"

_Q = r'"(?:[^"]|"")+"'
_WRITE_SHAPES = (
    re.compile(rf'CREATE INDEX CONCURRENTLY "mirqab_trial_[0-9a-f]{{8}}" ON {_Q}\.{_Q} \(.+', re.DOTALL),
    re.compile(rf'DROP INDEX CONCURRENTLY IF EXISTS {_Q}\."mirqab_trial_[0-9a-f]{{8}}"'),
    re.compile(rf'CREATE STATISTICS {_Q}\."mirqab_trial_[0-9a-f]{{8}}" \(dependencies\) ON {_Q}(?:, {_Q}){{1,7}} '
               rf'FROM {_Q}\.{_Q}'),
    re.compile(rf'DROP STATISTICS IF EXISTS {_Q}\."mirqab_trial_[0-9a-f]{{8}}"'),
    re.compile(rf"ANALYZE {_Q}\.{_Q}"),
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

_NUMBER = re.compile(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_TYPE = re.compile(
    r'(?:[a-z_][a-z0-9_]*|"(?:[^"]|"")+")(?:\.(?:[a-z_][a-z0-9_]*|"(?:[^"]|"")+"))?(?: [a-z]+)*'
    r"(?:\(\d+(?:, ?\d+)?\))?(?: with(?:out)? time zone)?(?:\[\])*",
    re.IGNORECASE,
)


@dataclass
class Candidate:
    schema: str | None
    table: str
    columns: list[str]
    predicate: sql.Composable | None = None
    predicate_columns: list[str] = field(default_factory=list)
    predicate_text: str | None = None
    include: list[str] = field(default_factory=list)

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
        if self.include:
            create = sql.Composed([create, sql.SQL(" INCLUDE ({})").format(
                sql.SQL(", ").join(sql.Identifier(c) for c in self.include))])
        if self.predicate is None:
            return create
        return sql.Composed([create, sql.SQL(" WHERE "), self.predicate])


def parse_candidate(candidate_sql: str) -> Candidate:
    """Accept only the exact text `candidate_index_sql` produces; anything else is refused."""
    check_unicode_escape(candidate_sql)
    parts = split_candidate(candidate_sql)
    if parts.schema is not None and (parts.schema in _SYSTEM_SCHEMAS or parts.schema.startswith("pg_")):
        raise UnsafeQueryError(f"refusing an index on system schema {parts.schema}")
    candidate = Candidate(parts.schema, parts.table, parts.columns, include=list(parts.include))
    if parts.predicate:
        candidate.predicate, candidate.predicate_columns = _compose_predicate(parts.predicate)
        candidate.predicate_text = parts.predicate
    return candidate


def _compose_predicate(text: str) -> tuple[sql.Composable, list[str]]:
    try:
        tree = sqlglot.parse_one(text, read="postgres")
    except Exception:
        raise UnsafeQueryError("refusing a partial-index condition that cannot be parsed") from None
    columns: list[str] = []
    composed = _compose_conjunction(tree, columns)
    return composed, columns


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


def equivalent_index(rows: list[dict], candidate: Candidate) -> str | None:
    wanted = normalize_predicate(candidate.predicate_text)
    for row in rows:
        if row.get("default_opclasses") is not None and not collect.to_bool(row["default_opclasses"]):
            continue
        if not serves_candidate_order(collect.to_list(row.get("sort_options"))):
            continue
        if same_shape(str(row["method"]), collect.to_bool(row["has_expressions"]), collect.to_list(row["columns"]),
                      row.get("predicate"), candidate.columns, wanted, collect.to_list(row.get("include_columns")),
                      candidate.include):
            return str(row["name"])
    return None


# --- the trial tables' indexes against production's ------------------------------------------------------------

_INDEX_NAME = re.compile(r'^CREATE (UNIQUE )?INDEX (?:"(?:[^"]|"")+"|\S+) ON ')


def index_key(method: str, has_expressions: bool, columns: list[str], include: list[str], predicate: str | None,
              definition: str | None, sort_options: list[int] | None = None) -> tuple:
    """What makes two indexes the same, whatever their names: for a plain btree its columns, their sort order,
    included columns and normalized condition; for any other index its definition without the name."""
    if method == "btree" and not has_expressions:
        order = tuple(sort_options or []) if len(columns) > 1 and any(sort_options or []) else ()
        return ("btree", tuple(columns), order, frozenset(include), normalize_predicate(predicate))
    return ("definition", _INDEX_NAME.sub(r"CREATE \1INDEX ON ", definition or ""))


def schema_difference(db: "TrialDatabase", f: Finding) -> SchemaDifference | None:
    """The valid indexes of the statement's tables that only staging or only production has, and those of
    staging's that a staging plan of the statement used. None when production's index list is not known or the
    trial database cannot be read."""
    if f.facts is None or f.facts.indexes is None or not f.tables:
        return None
    diff = SchemaDifference(tables=list(dict.fromkeys(bare_name(t) for t in f.tables)))
    for table in diff.tables:
        production = [ix for ix in f.facts.table_indexes(table) or [] if ix.is_valid]
        try:
            staging = db.table_indexes('"' + table.replace('"', '""') + '"')
        except (TrialError, SourceError):
            return None
        production_keys = {index_key(ix.method, ix.has_expressions, ix.columns, ix.include, ix.predicate,
                                     ix.definition, ix.sort_options) for ix in production}
        staging_keys = set()
        for row in staging:
            key = index_key(str(row["method"]), collect.to_bool(row["has_expressions"]),
                            collect.to_list(row["columns"]), collect.to_list(row.get("include_columns")),
                            row.get("predicate"), row.get("definition"),
                            collect.to_list(row.get("sort_options")))
            staging_keys.add(key)
            if key not in production_keys:
                diff.staging_only.append(str(row["name"]))
        diff.production_only += [ix.name for ix in production
                                 if index_key(ix.method, ix.has_expressions, ix.columns, ix.include, ix.predicate,
                                              ix.definition, ix.sort_options) not in staging_keys]
    diff.plan_uses = sorted(n for n in db.plan_indexes if n in diff.staging_only)
    return diff


# --- a statistics candidate: rebuilt from its parsed parts -----------------------------------------------------


@dataclass
class StatisticsCandidateParts:
    schema: str
    table: str
    columns: list[str]

    @property
    def regclass_text(self) -> str:
        return ".".join('"' + p.replace('"', '""') + '"' for p in (self.schema, self.table))

    @property
    def table_text(self) -> str:
        return self.table if self.schema == "public" else f"{self.schema}.{self.table}"

    def statement(self, name: str, schema: str) -> sql.Composed:
        if not _TRIAL_NAME.fullmatch(name):
            raise UnsafeQueryError(f"refusing to create statistics named {name}")
        return sql.SQL("CREATE STATISTICS {name} (dependencies) ON {columns} FROM {table}").format(
            name=sql.Identifier(schema, name), columns=sql.SQL(", ").join(sql.Identifier(c) for c in self.columns),
            table=sql.Identifier(schema, self.table))


def parse_statistics(candidate_sql: str) -> StatisticsCandidateParts:
    """Accept only the exact text `candidate_statistics_sql` produces; anything else is refused."""
    parts = split_statistics(candidate_sql)
    if parts.schema in _SYSTEM_SCHEMAS or parts.schema.startswith("pg_"):
        raise UnsafeQueryError(f"refusing statistics on system schema {parts.schema}")
    return StatisticsCandidateParts(parts.schema, parts.table, parts.columns)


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


def _drop_index(schema: str, name: str) -> sql.Composed:
    return sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {}").format(sql.Identifier(schema, name))


def _drop_statistics(schema: str, name: str) -> sql.Composed:
    return sql.SQL("DROP STATISTICS IF EXISTS {}").format(sql.Identifier(schema, name))


class TrialDatabase:
    """A connection to the trial database that can only read, explain, and create or drop a trial index."""

    max_rows: int | None = None
    last_truncated = False

    def __init__(self, conn, settings: TrialSettings, host: str = ""):
        self._conn = conn
        self.settings = settings
        self.host = host
        self._created: dict[str, str] = {}
        self._created_statistics: dict[tuple[str, str], tuple[str, str] | None] = {}
        self._progress_dsn: str | None = None
        self._indexes: dict[str, list[dict]] = {}
        self.plan_indexes: set[str] = set()
        self.last_build_wait: float | None = None

    @classmethod
    def connect(cls, dsn: str, settings: TrialSettings, connect_timeout: int = 15) -> "TrialDatabase":
        try:
            conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row, connect_timeout=connect_timeout)
        except psycopg.Error as exc:
            raise TrialError(f"could not connect to the trial database: {_message(exc)}") from None
        db = cls(conn, settings, describe_host(dsn))
        db._progress_dsn = dsn
        try:
            db._prepare()
        except TrialError:
            db.close()
            raise
        return db

    def _prepare(self) -> None:
        self._execute("SET application_name = 'mirqab-trial'")
        self._execute("SET default_transaction_read_only = on")
        self._execute("SET standard_conforming_strings = on")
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

    def sample(self, statement: str | sql.Composable) -> list[dict]:
        """A read-only query in a READ ONLY transaction with the trial's statement timeout."""
        text = self.render(statement)
        check_read_only(text)
        return self._execute_read_only(text, self.settings.statement_timeout_ms)

    def explain(self, select_sql: str, analyze: bool = False, *, generic: bool = False) -> dict:
        _require_select(select_sql)
        if analyze:
            text = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + select_sql
            output = _explain_output(self._execute_read_only(text, self.settings.statement_timeout_ms))
        else:
            text = ("EXPLAIN (GENERIC_PLAN, FORMAT JSON) " if generic else "EXPLAIN (FORMAT JSON) ") + select_sql
            check_read_only(text)
            output = _explain_output(self._execute(text))
        self.plan_indexes.update(index_names(build_tree(output["Plan"])))
        return output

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
        self._created[name] = schema
        self.last_build_wait = None
        watch = BuildWait(self._progress_dsn, self._conn.info.backend_pid).start() \
            if self._progress_dsn and self._conn is not None else None
        try:
            self._write(statement)
        except BaseException:
            if watch is not None:
                watch.stop()
            self._drop_quietly(name)
            raise
        if watch is not None:
            self.last_build_wait = watch.stop()
        return name

    def drop_trial_index(self, name: str) -> None:
        if not _TRIAL_NAME.fullmatch(name or ""):
            raise UnsafeQueryError(f"refusing to drop {name}: not a Mirqab trial index")
        for row in self.query(sql.SQL(LOCATE_SQL).format(name=sql.Literal(name))):
            self._created[name] = str(row["schema"])
            self._write(_drop_index(str(row["schema"]), name))
        self._created.pop(name, None)

    def leftover_indexes(self) -> list[str]:
        return [str(r["name"]) for r in self.query(LEFTOVERS_SQL) if _TRIAL_NAME.fullmatch(str(r["name"]))]

    def existing_index(self, candidate: Candidate) -> str | None:
        return equivalent_index(self.table_indexes(candidate.regclass_text), candidate)

    def table_indexes(self, regclass: str) -> list[dict]:
        """The table's valid indexes on the trial database, trial indexes left out; read once per table."""
        if regclass not in self._indexes:
            self._indexes[regclass] = self.query(sql.SQL(EXISTING_SQL).format(name=sql.Literal(regclass)))
        return self._indexes[regclass]

    def index_size(self, name: str) -> int | None:
        rows = self.query(sql.SQL(INDEX_SIZE_SQL).format(name=sql.Literal(name)))
        return int(rows[0]["bytes"]) if rows else None

    def create_trial_statistics(self, candidate_sql: str) -> tuple[str, str]:
        """Create the candidate as `mirqab_trial_<8 hex>` in its table's schema and ANALYZE the table. Returns
        (schema, name)."""
        candidate = parse_statistics(candidate_sql)
        rows = self.query(sql.SQL(TABLE_SQL).format(name=sql.Literal(candidate.regclass_text)))
        if not rows or rows[0]["relkind"] not in ("r", "p"):
            raise UnsafeQueryError(f"refusing statistics on {candidate.table_text}: it is not a table here")
        schema = str(rows[0]["schema"])
        if schema in _SYSTEM_SCHEMAS or schema.startswith("pg_"):
            raise UnsafeQueryError(f"refusing statistics on system schema {schema}")
        name = TRIAL_PREFIX + secrets.token_hex(4)
        table = (schema, candidate.table)
        self._created_statistics[(schema, name)] = table
        try:
            self._write(candidate.statement(name, schema))
            self._analyze(*table)
        except BaseException:
            self._drop_statistics_quietly(schema, name)
            raise
        return schema, name

    def drop_trial_statistics(self, schema: str, name: str, table: tuple[str, str] | None = None) -> None:
        """Drop a trial statistics object; with `table`, ANALYZE that table again afterwards."""
        if not _TRIAL_NAME.fullmatch(name or ""):
            raise UnsafeQueryError(f"refusing to drop {name}: not Mirqab trial statistics")
        self._created_statistics.setdefault((schema, name), table)
        self._write(_drop_statistics(schema, name))
        self._created_statistics.pop((schema, name), None)
        if table is not None:
            self._analyze(*table)

    def leftover_statistics(self) -> list[tuple[str, str]]:
        return [(str(r["schema"]), str(r["name"])) for r in self.query(STATISTICS_LEFTOVERS_SQL)
                if _TRIAL_NAME.fullmatch(str(r["name"]))]

    def _analyze(self, schema: str, table: str) -> None:
        self._write(sql.SQL("ANALYZE {}").format(sql.Identifier(schema, table)))

    def undropped(self) -> dict[str, str]:
        """Trial objects that could not be dropped, or not yet, and the statement that removes each."""
        drops = {name: _drop_index(schema, name) for name, schema in self._created.items()}
        drops |= {name: _drop_statistics(schema, name) for schema, name in self._created_statistics}
        return {name: drop.as_string(None) + ";" for name, drop in drops.items()}

    def close(self) -> None:
        try:
            self._drop_remaining()
        except BaseException:
            self._drop_remaining()
            raise
        finally:
            if self._conn is not None:
                self._conn.close()

    def _drop_remaining(self) -> None:
        for name in list(self._created):
            self._drop_quietly(name)
        for schema, name in list(self._created_statistics):
            self._drop_statistics_quietly(schema, name)

    def _drop_statistics_quietly(self, schema: str, name: str) -> None:
        table = self._created_statistics.get((schema, name))
        try:
            self.drop_trial_statistics(schema, name, table)
        except Exception:
            pass

    def _drop_quietly(self, name: str) -> None:
        try:
            self.drop_trial_index(name)
        except Exception:
            pass

    def _write(self, statement: sql.Composable) -> None:
        text = self.render(statement)
        check_trial_write(text)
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


def check_trial_write(text: str) -> None:
    """The only statements the trial connection may send with writes allowed: a trial index or statistics object,
    created or dropped, and ANALYZE of one table."""
    if not any(shape.fullmatch(text) for shape in _WRITE_SHAPES):
        raise UnsafeQueryError("refusing to send a statement that is not a trial index or trial statistics")
    check_unicode_escape(text)


class BuildWait:
    """Polls pg_stat_progress_create_index for the backend building a trial index, from a second read-only
    connection, about every PROGRESS_POLL_S seconds. `stop` gives the seconds spent in its "waiting for …" phases, or
    None when polling could not run."""

    def __init__(self, dsn: str, pid: int, poll: float = PROGRESS_POLL_S):
        self._dsn, self._pid, self._poll = dsn, pid, poll
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.samples: list[tuple[float, str | None]] = []
        self.failed = False

    def start(self) -> "BuildWait":
        self._thread.start()
        return self

    def _run(self) -> None:
        text = PROGRESS_SQL.format(pid=int(self._pid))
        try:
            check_read_only(text)
            with psycopg.connect(self._dsn, autocommit=True, connect_timeout=5) as conn:
                conn.execute("SET application_name = 'mirqab-trial-progress'")
                conn.execute("SET default_transaction_read_only = on")
                while not self._stop.is_set():
                    row = conn.execute(text).fetchone()
                    self.samples.append((time.monotonic(), str(row[0]) if row and row[0] else None))
                    self._stop.wait(self._poll)
        except Exception:
            self.failed = True

    def stop(self) -> float | None:
        end = time.monotonic()
        self._stop.set()
        self._thread.join(timeout=10)
        samples = [s for s in self.samples if s[0] <= end]
        if self.failed or not samples:
            return None
        return waiting_seconds(samples, end)


def waiting_seconds(samples: list[tuple[float, str | None]], end: float) -> float:
    """Seconds between polls that saw a "waiting for …" phase, each counted until the next poll or `end`."""
    total = 0.0
    for (at, phase), until in zip(samples, [at for at, _ in samples[1:]] + [end], strict=True):
        if phase and phase.startswith("waiting"):
            total += max(0.0, until - at)
    return total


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
MAYBE_PRIMARY = ("the reviewed database is a standby and the trial database may be its primary; review the primary "
                 "directly, or use a trial database that is not that cluster's primary")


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
        result.problem, note = standby_check(source, db)
        if note:
            result.warnings.append(note)
    return result


def standby_check(source: Source, db: TrialDatabase) -> tuple[str, str]:
    """For a reviewed standby: (problem, note). The problem is empty only when the trial database cannot be the
    primary it replicates from: its timeline is older than the standby's, or its position is behind what the standby
    has replayed. A newer timeline proves nothing, because a failover the standby has not followed yet looks the same.
    The standby is read first: a primary's position only grows, so one read later and still behind the standby is not
    its primary."""
    try:
        standby, trial = source.query(STANDBY_POSITION_SQL)[0], db.query(TRIAL_POSITION_SQL)[0]
        system, trial_system = str(standby["system_identifier"] or ""), str(trial["system_identifier"] or "")
        if system and trial_system and system != trial_system:
            return "", ""
        if not system or not trial_system:
            return MAYBE_PRIMARY, ""
        timeline, trial_timeline = int(standby["timeline"]), int(trial["timeline"])
        lsn, trial_lsn = parse_lsn(standby["lsn"]), parse_lsn(trial["lsn"])
        if trial_timeline < timeline:
            return "", ("The reviewed database is a standby. The trial database is a copy of the same cluster on "
                        "an older timeline, so it is not that standby's primary.")
        if trial_lsn < lsn:
            return "", ("The reviewed database is a standby. The trial database is a copy of the same cluster and is "
                        "behind that standby, so it is not its primary.")
    except Exception:
        pass
    return MAYBE_PRIMARY, ""


def parse_lsn(text: str) -> int:
    high, low = str(text).split("/")
    return (int(high, 16) << 32) + int(low, 16)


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
    joint: list[tuple[str, list[str]]] = field(default_factory=list)
    joint_values: int = 0
    unjoined: list[tuple[str, list[str]]] = field(default_factory=list)
    missing_columns: dict[int, str] = field(default_factory=dict)

    def describe(self) -> str:
        if not self.sampled:
            return ""
        parts = [f"the most common combination of {_and(cols)} in sampled rows of {table}"
                 for table, cols in self.joint]
        if self.sampled > self.joint_values:
            parts.append("the most common values and histogram bounds on the trial database" if self.from_histogram
                         else "the most common values on the trial database")
        text = " and ".join(parts)
        if self.joint and not self.sampled > self.joint_values:
            text += " on the trial database"
        for table, cols in self.unjoined:
            text += f"; no sampled row of {table} has {_and(cols)} all set, so they were chosen one by one"
        return text


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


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
                  schema: str = "public", *, joint: bool = True, prefer: str = "common") -> Samples:
    """A value for each $n from `db`'s pg_stats. `joint` reads a bounded sample of rows for columns compared together
    (see `_joint_samples`); `prefer="histogram"` takes the middle histogram bound for `=` before the most common
    value."""
    uses = param_uses(select_sql, types, rows_per_call)
    tables = sorted({u.table for u in uses.values() if u is not None and u.column and u.table})
    stats = _column_stats(db, tables, schema)
    samples = Samples()
    if joint:
        _joint_samples(db, select_sql, types, stats, schema, samples)
    for n, use in uses.items():
        if n in samples.values:
            continue
        value = _sample(db, use, stats, samples, prefer)
        if value is None:
            samples.missing.append(n)
            if use is not None and use.table and use.column:
                samples.missing_columns[n] = f"{use.table}.{use.column}"
        else:
            samples.values[n] = value
    without_stats = sorted({uses[n].table for n in samples.missing if uses[n] is not None and uses[n].table}
                           - {table for table, _ in stats})
    samples.unanalyzed = _never_analyzed(db, without_stats)
    return samples


def _joint_samples(db: TrialDatabase, select_sql: str, types: dict, stats: dict, schema: str,
                   samples: Samples) -> None:
    """Values for the `=` parameters of two or more columns of one table, taken together from the most common
    combination in a bounded sample of that table's rows, so related columns get a pair that exists. Tables with
    the most such columns go first; a parameter already chosen for another table keeps its value."""
    groups: dict[str, dict[str, tuple[int, ParamUse]]] = {}
    for n, use in equality_uses(select_sql, types):
        if not use.column_type or not _TYPE.fullmatch(use.column_type):
            continue
        columns = groups.setdefault(use.table, {})
        if use.column not in columns and all(n != m for m, _ in columns.values()):
            columns[use.column] = (n, use)
    for table, columns in sorted(groups.items(), key=lambda item: -len(item[1])):
        if len(columns) < 2:
            continue
        free = [(c, n, u) for c, (n, u) in columns.items() if n not in samples.values]
        if not free:
            continue
        fixed = [(c, n, u) for c, (n, u) in columns.items() if n in samples.values]
        row = stats.get((table, next(iter(columns))))
        row_schema = str(row["schema"]) if row is not None else schema
        rows = _joint_rows(db, row_schema, table, free, fixed, samples)
        if not rows:
            samples.unjoined.append((table, list(columns)))
            continue
        found = rows[0]
        for i, (_, n, use) in enumerate(free):
            samples.values[n] = db.render(sql.SQL("CAST({} AS {})").format(sql.Literal(str(found[f"v{i}"])),
                                                                          sql.SQL(use.column_type)))
            samples.sampled += 1
            samples.joint_values += 1
        samples.joint.append((table, list(columns)))


def _joint_rows(db: TrialDatabase, schema: str, table: str, free: list, fixed: list, samples: Samples,
                choices: int = 1) -> list[dict]:
    conditions = [sql.SQL("{} IS NOT NULL").format(sql.Identifier(c)) for c, _, _ in free]
    conditions += [sql.SQL("{} = {}").format(sql.Identifier(c), sql.SQL(samples.values[n])) for c, n, _ in fixed]
    statement = sql.SQL(JOINT_SAMPLE_SQL).format(
        values=sql.SQL(", ").join(sql.SQL("s.{}::text AS {}").format(sql.Identifier(c), sql.Identifier(f"v{i}"))
                                  for i, (c, _, _) in enumerate(free)),
        columns=sql.SQL(", ").join(sql.Identifier(c) for c, _, _ in free),
        table=sql.Identifier(schema, table),
        conditions=sql.SQL(" AND ").join(conditions),
        limit=sql.Literal(JOINT_SAMPLE_ROWS), choices=sql.Literal(choices),
        groups=sql.SQL(", ").join(sql.Literal(i + 1) for i in range(len(free))))
    try:
        rows = db.sample(statement)
    except (TrialError, SourceError):
        return []
    return [r for r in rows if all(r.get(f"v{i}") is not None for i in range(len(free)))]


def comparison_samples(db: TrialDatabase, statement: str, types: dict, base: Samples) -> list[Samples]:
    """Recover sparse or empty comparisons using observed tuples from the original staging query's tables."""
    if any("." in name and not name.startswith("public.") for name in analyze_sql(statement).tables):
        return []
    groups: dict[str, dict[str, tuple[int, ParamUse]]] = {}
    assigned: set[int] = set()
    for n, use in equality_uses(statement, types):
        if n in assigned or not use.column_type or not _TYPE.fullmatch(use.column_type):
            continue
        columns = groups.setdefault(use.table, {})
        if use.column not in columns:
            columns[use.column] = (n, use)
            assigned.add(n)
    if not set(base.missing) <= assigned:
        return []
    # Bound the extra work to three staging reads and three complete inputs, with no Cartesian product.
    candidates = [dict(base.values) for _ in range(3)]
    needed = set(base.missing)
    eligible = [(t, cols) for t, cols in groups.items()
                if not needed or any(n in needed for n, _ in cols.values())]
    for table, columns in sorted(eligible, key=lambda item: -len(item[1]))[:3]:
        free = [(c, n, u) for c, (n, u) in columns.items()]
        rows = _joint_rows(db, "public", table, free, [], base, choices=3)
        if not rows and needed:
            return []
        if rows:
            for rank, values in enumerate(candidates):
                row = rows[rank % len(rows)]
                for i, (_, n, use) in enumerate(free):
                    value = sql.Literal(str(row[f"v{i}"]))
                    values[n] = db.render(sql.SQL("CAST({} AS {})").format(value, sql.SQL(use.column_type)))
    out: list[Samples] = []
    for values in candidates:
        if not needed.issubset(values) or values == base.values or any(s.values == values for s in out):
            continue
        out.append(Samples(values=values))
    return out


def _never_analyzed(db: TrialDatabase, tables: list[str]) -> list[str]:
    """Tables without any pg_stats row that are not known to be empty: ANALYZE has never run on them."""
    if not tables:
        return []
    rows = db.query(sql.SQL(RELTUPLES_SQL).format(tables=sql.SQL(", ").join(sql.Literal(t) for t in tables)))
    empty = {str(r["name"]) for r in rows if float(r["reltuples"] or 0) == 0}
    return [t for t in tables if t not in empty]


def _sample(db: TrialDatabase, use: ParamUse | None, stats: dict, samples: Samples,
            prefer: str = "common") -> str | None:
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
    if use.kind in ("equal", "any") and prefer == "histogram":
        raw = row.get("middle_bound")
        if raw is None:
            raw = row.get("common_value")
        else:
            samples.from_histogram = True
    elif use.kind in ("equal", "any"):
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
    measurement, outputs = measure_plans(db, select_sql, runs)
    used = bool(outputs) and watched is not None and watched in index_names(build_tree(outputs[-1]["Plan"]))
    return measurement, used


def measure_index(db: TrialDatabase, select_sql: str, runs: int,
                  watched: str) -> tuple[Measurement, bool, float | None, float | None]:
    """`measure`, plus the rows read through the watched index per call and its loops, from the last run."""
    measurement, outputs = measure_plans(db, select_sql, runs)
    if not outputs:
        return measurement, False, None, None
    root = build_tree(outputs[-1]["Plan"])
    node = next((n for n in root.walk() if n.data.get("Index Name") == watched), None)
    if node is None:
        return measurement, False, None, None
    rows, loops = node.data.get("Actual Rows"), node.data.get("Actual Loops")
    if rows is None:
        return measurement, True, None, None
    loops = float(loops or 1)
    removed = sum(float(node.data.get(k) or 0) for k in ("Rows Removed by Filter", "Rows Removed by Index Recheck"))
    return measurement, True, (float(rows) + removed) * loops, loops


def measure_plans(db: TrialDatabase, select_sql: str, runs: int) -> tuple[Measurement, list[dict]]:
    """Median blocks and time of `runs` EXPLAIN (ANALYZE, BUFFERS) after one warm-up, and their plans."""
    runs = max(1, runs)
    try:
        db.explain(select_sql, analyze=True)
        outputs = [db.explain(select_sql, analyze=True) for _ in range(runs)]
    except TrialTimeout:
        return Measurement(runs=runs, timed_out=True), []
    except TrialError as exc:
        raise TrialError(f"the statement failed on the trial database with the sample values "
                         f"({exc.condition or 'error'})") from None
    blocks = [_top_blocks(o["Plan"]) for o in outputs]
    times = [float(o.get("Execution Time") or 0.0) for o in outputs]
    return Measurement(statistics.median(blocks), statistics.median(times), runs), outputs


def halved(before: float, after: float) -> bool:
    cheap = before < TRIAL_CHEAP_LIMIT and after < TRIAL_CHEAP_LIMIT
    return not cheap and before > 0 and after <= before / 2


def classify(used: bool, before: Measurement | None, after: Measurement | None, cost_before: float,
             cost_after: float) -> str:
    if not used:
        return TRIAL_NOT_USED
    if before is not None:
        if after is None or after.blocks is None:
            return TRIAL_UNTESTED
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


def trial_finding(db: TrialDatabase, f: Finding, check: TrialCheck,
                  budget: index_evidence.Budget | None = None) -> TrialResult:
    f.index_evidence = None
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
    missing = list(dict.fromkeys(c for c in candidate.columns + candidate.include + candidate.predicate_columns
                                 if c not in columns))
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
    result.missing_columns = samples.missing_columns
    result.unanalyzed_tables = samples.unanalyzed
    measured_sql = apply_values(select, samples.values) if not samples.missing else None
    generic = check.version_num >= 160000
    plan_sql = select if generic else substitute_params(select, types, f.statement.rows_per_call).sql
    if existing is not None:
        result.plan_after = summarize_plan(db.explain(plan_sql, generic=generic), candidate.table, existing,
                                           rename=False)
        result.existing_used = result.plan_after.uses_trial_index
        if measured_sql is not None:
            result.measured_after, used, result.index_rows, result.index_loops = measure_index(
                db, measured_sql, db.settings.runs, existing)
            if not result.measured_after.timed_out:
                result.existing_used = used
        return result
    result.plan_before = summarize_plan(db.explain(plan_sql, generic=generic), candidate.table, None)
    if measured_sql is not None:
        result.measured_before, _ = measure(db, measured_sql, db.settings.runs)
    probe = None
    if budget is not None and not samples.missing and not samples.unanalyzed and not f.decision:
        probe = index_evidence.Probe(db, candidate, budget)
        f.index_evidence = probe.start(f, result, table["schema"], select, types, samples.values)
    name = None
    try:
        start = time.monotonic()
        name = db.create_trial_index(f.candidate_index or "")
        result.build_seconds = time.monotonic() - start
        result.build_wait_seconds = db.last_build_wait
        result.index_bytes = db.index_size(name)
        result.plan_after = summarize_plan(db.explain(plan_sql, generic=generic), candidate.table, name)
        used = result.plan_after.uses_trial_index
        if measured_sql is not None:
            result.measured_after, used, result.index_rows, result.index_loops = measure_index(
                db, measured_sql, db.settings.runs, name)
            if result.measured_after.timed_out:
                used = result.plan_after.uses_trial_index
        if probe is not None and used:
            probe.finish(name)
    finally:
        if name is not None:
            db.drop_trial_index(name)
    result.status = classify(used, result.measured_before, result.measured_after, result.plan_before.cost,
                             result.plan_after.cost)
    if result.status == TRIAL_UNTESTED:
        timed_out = result.measured_after is not None and result.measured_after.timed_out
        result.reason = ("with the index, the statement ran past the time limit" if timed_out
                         else "the statement could not be measured with the index")
    return result


def driving_node(root: PlanNode, table: str, columns: list[str], types: dict[str, str]) -> PlanNode | None:
    """The scan of `table` whose own `=` conditions cover the most of `columns` (the first such scan on a tie)."""
    best, best_score = None, -1
    for node in root.walk():
        if node.relation != table or node.type not in SCAN_TYPES:
            continue
        alias = node.data.get("Alias")
        texts = index_conditions(node) + ([node.data["Filter"]] if node.data.get("Filter") else [])
        found = {c for text in texts for c in parse_condition(text, alias, node.relation, types).equality_columns}
        score = len(found & set(columns))
        if score > best_score:
            best, best_score = node, score
    return best


def _rows_of(output: dict, table: str, columns: list[str],
             types: dict[str, str]) -> tuple[float | None, float | None]:
    """(estimated, actual) rows per loop of the driving scan in an EXPLAIN (ANALYZE) output."""
    node = driving_node(build_tree(output["Plan"]), table, columns, types)
    if node is None:
        return None, None
    estimate, actual = node.data.get("Plan Rows"), node.data.get("Actual Rows")
    return (None if estimate is None else float(estimate)), (None if actual is None else float(actual))


MISESTIMATE_FACTOR = 2.0
FEW_ROWS = 10.0


def underestimated(estimate: float | None, actual: float | None) -> bool:
    """The estimate is more than a factor of 2 below the actual rows per loop, and they are not both 10 rows or fewer.
    Dependency statistics correct underestimates; an overestimate (often a LIMIT stopping the scan early) is not the
    problem they solve."""
    if estimate is None or actual is None:
        return True
    if estimate <= FEW_ROWS and actual <= FEW_ROWS:
        return False
    return estimate * MISESTIMATE_FACTOR < actual


def classify_statistics(t: StatisticsTrial) -> str:
    before, after = t.measured_before, t.measured_after
    if not t.plan_changed:
        if not underestimated(t.estimate_before, t.actual_before):
            return STATS_NOT_REPRODUCED
        return STATS_PLAN_UNCHANGED
    if before is not None and before.timed_out and after is not None and after.blocks is not None:
        return STATS_CONFIRMED
    if before is not None and after is not None and before.blocks is not None and after.blocks is not None \
            and halved(before.blocks, after.blocks):
        return STATS_CONFIRMED
    return STATS_SMALL_GAIN


def trial_statistics(db: TrialDatabase, f: Finding, check: TrialCheck) -> StatisticsTrial:
    """Measure the statement, create the statistics candidate and ANALYZE, measure again, then always drop the
    statistics and ANALYZE once more."""
    result = StatisticsTrial(STATS_UNTESTED, database=check.database)
    try:
        candidate = parse_statistics(f.statistics.sql if f.statistics else "")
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
    missing = [c for c in candidate.columns if c not in columns]
    if missing:
        verb = "does" if len(missing) == 1 else "do"
        result.reason = (f"{'column' if len(missing) == 1 else 'columns'} {', '.join(missing)} of "
                         f"{candidate.table_text} {verb} not exist on the trial database")
        return result
    reltuples = float(table["reltuples"] or 0)
    result.trial_rows = reltuples if reltuples >= 0 else None
    if not collect.to_bool(table["owns"]):
        result.reason = f"role {check.role} does not own {candidate.table_text} on the trial database"
        return result
    if not collect.to_bool(table["schema_create"]):
        result.reason = f"role {check.role} has no CREATE privilege on schema {table['schema']} of the trial database"
        return result
    for ext in collect.extended_stats(db, [candidate.table]):
        if ext.schema == str(table["schema"]) and set(candidate.columns) <= set(ext.columns) \
                and {"d", "f"} & set(ext.kinds) and not _TRIAL_NAME.fullmatch(ext.name):
            result.reason = f"the trial database already has extended statistics {ext.name} on these columns"
            return result
    select, why = select_form(f.statement.query)
    if select is None:
        result.reason = why
        return result
    types = collect.columns(db, analyze_sql(select).tables)
    samples = sample_values(db, select, types, f.statement.rows_per_call, str(table["schema"]))
    result.sample_values = samples.describe()
    result.missing_samples = samples.missing
    result.missing_columns = samples.missing_columns
    result.unanalyzed_tables = samples.unanalyzed
    if samples.missing:
        result.reason = (f"{fmt.missing_samples(samples.missing, samples.missing_columns, samples.unanalyzed)}, so the "
                         "estimate cannot be compared with the actual rows")
        return result
    measured_sql = apply_values(select, samples.values)
    result.measured_before, before = measure_plans(db, measured_sql, db.settings.runs)
    created = None
    try:
        created = db.create_trial_statistics(f.statistics.sql)
        result.dependencies, result.staging_distinct = read_dependencies(db, *created, result.trial_rows)
        result.measured_after, after = measure_plans(db, measured_sql, db.settings.runs)
    finally:
        if created is not None:
            db.drop_trial_statistics(*created, (created[0], candidate.table))
    own_types = {c: t for (name, c), t in types.items() if name == candidate.table}
    if before:
        result.estimate_before, result.actual_before = _rows_of(before[-1], candidate.table, candidate.columns,
                                                                 own_types)
        result.plan_before = plan_shape(build_tree(before[-1]["Plan"]))
    if after:
        result.estimate_after, result.actual_after = _rows_of(after[-1], candidate.table, candidate.columns,
                                                                own_types)
        result.plan_after = plan_shape(build_tree(after[-1]["Plan"]))
    if before and after:
        result.plan_changed = result.plan_before != result.plan_after
    elif result.measured_before.timed_out != result.measured_after.timed_out:
        result.plan_changed = True
    result.status = classify_statistics(result)
    return result


_OLD_DEPENDENCY = re.compile(r'"(-?\d+(?:, -?\d+)*) => (-?\d+)": ([0-9.eE+-]+)')


def parse_dependencies(text: str | None, names: dict[str, str]) -> list[Dependency]:
    """pg_dependencies as text, in the format of PostgreSQL 12 to 18 (`{"1 => 2": 1.000000}`) or the JSON list of
    later releases (`[{"attributes": [1], "dependency": 2, "degree": 1.0}]`). Attribute numbers become column names;
    a dependency on an expression (a negative number) is left out."""
    if not text:
        return []
    found: list[tuple[list[str], str, float]] = []
    stripped = text.strip()
    if stripped.startswith("["):
        try:
            items = json.loads(stripped)
        except ValueError:
            return []
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and {"attributes", "dependency", "degree"} <= set(item):
                found.append(([str(a) for a in item["attributes"]], str(item["dependency"]), float(item["degree"])))
    else:
        for m in _OLD_DEPENDENCY.finditer(stripped):
            found.append(([a.strip() for a in m.group(1).split(",")], m.group(2), float(m.group(3))))
    out = []
    for determinants, dependent, degree in found:
        if all(a in names for a in [*determinants, dependent]):
            out.append(Dependency([names[a] for a in determinants], names[dependent], degree))
    return out


def read_dependencies(db: TrialDatabase, schema: str, name: str,
                      trial_rows: float | None) -> tuple[list[Dependency], dict[str, float]]:
    """The dependency degrees ANALYZE measured for the trial statistics object, and each column's distinct values on
    the trial database. Empty when they cannot be read; the trial goes on without them."""
    try:
        rows = db.query(sql.SQL(DEPENDENCIES_SQL).format(schema=sql.Literal(schema), name=sql.Literal(name)))
    except (TrialError, SourceError, UnsafeQueryError):
        return [], {}
    row = next((r for r in rows if r.get("dependencies")), None)
    if row is None:
        return [], {}
    names = {str(k): str(v) for k, v in json.loads(row.get("columns") or "{}").items()}
    distinct = {}
    for column, value in json.loads(row.get("n_distinct") or "{}").items():
        if value is None:
            continue
        value = float(value)
        if value < 0 and trial_rows:
            value = -value * trial_rows
        if value > 0:
            distinct[str(column)] = value
    return parse_dependencies(str(row["dependencies"]), names), distinct


def _untested(f: Finding, reason: str, database: str = "") -> None:
    if f.candidate_index and f.trial is None:
        f.trial = TrialResult(TRIAL_UNTESTED, reason=reason, database=database)
    if f.statistics is not None and f.statistics.trial is None:
        f.statistics.trial = StatisticsTrial(STATS_UNTESTED, reason=reason, database=database)


def run_trials(review: Review, cfg: Config, source: Source) -> TrialSummary:
    """Test each finding's candidate index and statistics candidate on the trial database, one at a time, then
    project each suggestion again with what the trial measured. Never raises."""
    summary = _run_trials(review, cfg, source)
    projection.apply(review)
    return summary


def _run_trials(review: Review, cfg: Config, source: Source) -> TrialSummary:
    candidates = [f for f in review.findings if f.candidate_index or f.statistics is not None]
    summary = TrialSummary(host=describe_host(cfg.trial_dsn),
                           candidates=sum(1 for f in candidates if f.candidate_index),
                           statistics=sum(1 for f in candidates if f.statistics is not None),
                           statistics_distinct=len({f.statistics.sql for f in candidates if f.statistics is not None}))
    review.trial = summary
    hidden = cfg.secrets()
    if refusal := cfg.trial_refusal():
        summary.reason = redact(refusal, hidden)
        for f in candidates:
            _untested(f, summary.reason)
        return summary
    if not candidates:
        summary.reason = "no finding has a candidate index or statistics candidate"
        return summary
    blocked = ""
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
            stale = db.leftover_statistics()
            for schema, name in stale:
                db.drop_trial_statistics(schema, name)
            if stale:
                summary.warnings.append(f"Dropped {fmt.plural(len(stale), 'trial statistics object')} left by an "
                                        "earlier run.")
            budget = index_evidence.Budget() if cfg.trial.index_evidence else None
            for f in candidates:
                if f.candidate_index:
                    db.plan_indexes = set()
                    try:
                        f.trial = trial_finding(db, f, check, budget)
                    except Exception as exc:
                        f.trial = TrialResult(TRIAL_UNTESTED, reason=redact(str(exc) or type(exc).__name__, hidden),
                                              database=check.database)
                    if f.trial.tested:
                        summary.tested += 1
                        f.trial.schema_difference = schema_difference(db, f)
                if f.statistics is not None and not db.undropped():
                    db.plan_indexes = set()
                    try:
                        f.statistics.trial = trial_statistics(db, f, check)
                    except Exception as exc:
                        f.statistics.trial = StatisticsTrial(STATS_UNTESTED, database=check.database,
                                                             reason=redact(str(exc) or type(exc).__name__, hidden))
                    if f.statistics.trial.tested:
                        summary.statistics_tested += 1
                        f.statistics.trial.schema_difference = schema_difference(db, f)
                if undropped := db.undropped():
                    blocked = (f"not tested, because {fmt.and_(list(undropped))} from an earlier trial could not be "
                               "dropped")
                    break
    except Exception as exc:
        summary.reason = redact(str(exc) or type(exc).__name__, hidden)
    finally:
        try:
            db.close()
        except Exception:
            pass
    for name, statement in db.undropped().items():
        summary.warnings.append(f"{name} could not be dropped and may still exist on the trial database. Remove it "
                                f"there with: {statement}")
    for f in candidates:
        _untested(f, summary.reason or blocked or "the trial did not run", summary.database)
    return summary
