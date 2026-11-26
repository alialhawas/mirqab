import json
from datetime import UTC, datetime

from mirqab.analyze.params import ColumnTypes, substitute_params
from mirqab.analyze.plans import normalize_plan, rewrite_as_select
from mirqab.analyze.sqltext import PLANNABLE_KINDS, analyze_sql, bare_name
from mirqab.models import (
    GENERIC_PLAN,
    PLACEHOLDER_PLAN,
    ForeignKeyInfo,
    IndexInfo,
    PlanResult,
    ServerInfo,
    StatementStat,
    TableInfo,
)
from mirqab.sources.base import Source, SourceError, UnsafeQueryError, query_all
from mirqab.sqllex import split_comments

INSUFFICIENT_PRIVILEGE = "<insufficient privilege>"

VERSION_SQL = """/* mirqab:version */
SELECT current_setting('server_version_num')::int AS version_num,
       current_setting('server_version') AS version,
       current_database() AS database,
       current_user AS reader"""

SETTINGS_SQL = """/* mirqab:settings */
SELECT current_setting('track_io_timing') AS track_io_timing,
       pg_has_role(current_user, 'pg_read_all_stats', 'USAGE') AS can_read_all_stats,
       now() AS now,
       (SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()) AS db_stats_reset,
       pg_postmaster_start_time() AS postmaster_start"""

EXTENSION_SQL = """/* mirqab:extension */
SELECT n.nspname AS schema,
       e.extversion AS version,
       (SELECT json_agg(a.attname ORDER BY a.attnum)::text
          FROM pg_attribute a
         WHERE a.attrelid = to_regclass(quote_ident(n.nspname) || '.pg_stat_statements')
           AND a.attnum > 0 AND NOT a.attisdropped) AS columns,
       to_regclass(quote_ident(n.nspname) || '.pg_stat_statements_info') IS NOT NULL AS has_info
  FROM pg_extension e
  JOIN pg_namespace n ON n.oid = e.extnamespace
 WHERE e.extname = 'pg_stat_statements'"""

PSS_INFO_SQL = """/* mirqab:statements_info */
SELECT stats_reset, dealloc FROM {schema}.pg_stat_statements_info"""

STATEMENTS_SQL = """/* mirqab:statements */
SELECT r.rolname,
       s.queryid::text AS queryid,
       sum(s.calls)::bigint AS calls,
       sum(s.total_exec_time)::float8 AS total_exec_time,
       (sum(s.total_exec_time) / NULLIF(sum(s.calls), 0))::float8 AS mean_exec_time,
       sum(s.rows)::bigint AS rows,
       sum(s.shared_blks_hit)::bigint AS shared_blks_hit,
       sum(s.shared_blks_read)::bigint AS shared_blks_read,
       sum(s.{read_time_column})::float8 AS read_time,
       {stats_since} AS stats_since,
       min(s.query) AS query
  FROM {schema}.pg_stat_statements s
  JOIN pg_roles r ON r.oid = s.userid
  JOIN pg_database d ON d.oid = s.dbid
 WHERE d.datname = current_database()
 GROUP BY r.rolname, s.queryid"""

TABLES_SQL = """/* mirqab:tables */
SELECT t.relid::bigint AS relid,
       t.schemaname AS schema,
       t.relname AS name,
       c.reltuples::float8 AS reltuples,
       c.relpages::bigint AS relpages,
       c.relallvisible::bigint AS relallvisible,
       pg_relation_size(t.relid)::bigint AS table_bytes,
       pg_total_relation_size(t.relid)::bigint AS total_bytes,
       pg_indexes_size(t.relid)::bigint AS index_bytes,
       t.n_live_tup, t.n_dead_tup, t.n_tup_ins, t.n_tup_upd, t.n_tup_hot_upd, t.n_tup_del,
       t.seq_scan, t.seq_tup_read, COALESCE(t.idx_scan, 0) AS idx_scan,
       t.last_autovacuum
  FROM pg_stat_user_tables t
  JOIN pg_class c ON c.oid = t.relid"""

INDEXES_SQL = """/* mirqab:indexes */
SELECT i.indexrelid::bigint AS index_id,
       i.indrelid::bigint AS table_id,
       s.schemaname AS schema,
       s.relname AS table_name,
       s.indexrelname AS name,
       pg_get_indexdef(i.indexrelid) AS definition,
       pg_relation_size(i.indexrelid)::bigint AS bytes,
       s.idx_scan,
       {last_idx_scan} AS last_idx_scan,
       i.indisunique AS is_unique,
       i.indisprimary AS is_primary,
       i.indisvalid AS is_valid,
       EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid) AS backs_constraint,
       am.amname AS method,
       pg_get_expr(i.indpred, i.indrelid) AS predicate,
       (SELECT json_agg(COALESCE(a.attname::text, '(expression)') ORDER BY k.ord)::text
          FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
          LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
         WHERE k.ord <= i.indnkeyatts) AS columns,
       (SELECT json_agg(oc.opcname::text ORDER BY k.ord)::text
          FROM unnest(i.indclass::oid[]) WITH ORDINALITY AS k(opc, ord)
          JOIN pg_opclass oc ON oc.oid = k.opc) AS opclasses,
       (i.indexprs IS NOT NULL) AS has_expressions
  FROM pg_stat_user_indexes s
  JOIN pg_index i ON i.indexrelid = s.indexrelid
  JOIN pg_class ic ON ic.oid = i.indexrelid
  JOIN pg_am am ON am.oid = ic.relam"""

FOREIGN_KEYS_SQL = """/* mirqab:foreign_keys */
SELECT c.oid::bigint AS constraint_id,
       c.conname AS name,
       c.conrelid::bigint AS table_id,
       n.nspname AS schema,
       t.relname AS table_name,
       c.confrelid::regclass::text AS referenced_table,
       (SELECT json_agg(a.attname::text ORDER BY k.ord)::text
          FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum) AS columns
  FROM pg_constraint c
  JOIN pg_class t ON t.oid = c.conrelid
  JOIN pg_namespace n ON n.oid = t.relnamespace
 WHERE c.contype = 'f'
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND n.nspname NOT LIKE 'pg\\_toast%'"""

EXPLAIN_GENERIC = "EXPLAIN (GENERIC_PLAN, FORMAT JSON) "
EXPLAIN_PLAIN = "EXPLAIN (FORMAT JSON) "

COLUMNS_SQL = """/* mirqab:columns */
SELECT n.nspname AS schema,
       c.relname AS table_name,
       a.attnum::int AS position,
       a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS data_type
  FROM pg_attribute a
  JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE a.attnum > 0
   AND NOT a.attisdropped
   AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND c.relname IN ({names})"""


class CollectionError(Exception):
    pass


def to_dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def to_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("on", "true", "t", "yes", "1")
    return bool(value)


def to_list(value) -> list:
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return value
    return json.loads(value)


def _num(value, cast=float):
    return cast(value) if value not in (None, "") else cast(0)


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def server_info(source: Source) -> ServerInfo:
    v = source.query(VERSION_SQL)[0]
    s = source.query(SETTINGS_SQL)[0]
    info = ServerInfo(
        version_num=int(v["version_num"]), version=str(v["version"]), database=str(v["database"]),
        reader=str(v["reader"]), has_pss=False, track_io_timing=to_bool(s["track_io_timing"]),
        can_read_all_stats=to_bool(s["can_read_all_stats"]), now=to_dt(s["now"]),
        postmaster_start=to_dt(s.get("postmaster_start")),
    )
    ext = source.query(EXTENSION_SQL)
    if ext:
        row = ext[0]
        info.has_pss = True
        info.pss_schema = str(row["schema"])
        info.pss_version = str(row["version"] or "")
        info.pss_columns = to_list(row["columns"])
        info.has_pss_info = to_bool(row["has_info"])
    if info.has_pss and info.has_pss_info:
        try:
            pss = source.query(PSS_INFO_SQL.format(schema=ident(info.pss_schema)))
        except SourceError:
            pss = []
        if pss and pss[0].get("stats_reset"):
            info.stats_reset = to_dt(pss[0]["stats_reset"])
            info.stats_reset_source = "pg_stat_statements_info.stats_reset"
    if info.stats_reset is None and s.get("db_stats_reset"):
        info.stats_reset = to_dt(s["db_stats_reset"])
        info.stats_reset_source = "pg_stat_database.stats_reset"
    if info.stats_reset is None and s.get("postmaster_start"):
        info.stats_reset = to_dt(s["postmaster_start"])
        info.stats_reset_source = "server start time"
    return info


def statements_sql(info: ServerInfo) -> str:
    cols = set(info.pss_columns)
    if cols:
        read_col = "shared_blk_read_time" if "shared_blk_read_time" in cols else "blk_read_time"
        since = "min(s.stats_since)" if "stats_since" in cols else "NULL::timestamptz"
    else:
        read_col = "shared_blk_read_time" if info.version_num >= 170000 else "blk_read_time"
        since = "min(s.stats_since)" if info.version_num >= 170000 else "NULL::timestamptz"
    return STATEMENTS_SQL.format(read_time_column=read_col, stats_since=since, schema=ident(info.pss_schema))


def statements(source: Source, info: ServerInfo) -> tuple[list[StatementStat], int]:
    """Return readable statements and the number hidden by missing privileges."""
    rows = query_all(source, statements_sql(info), "rolname, queryid")
    out, hidden = [], 0
    for r in rows:
        query = r.get("query") or ""
        if r.get("queryid") in (None, "") or query.strip() == INSUFFICIENT_PRIVILEGE:
            hidden += 1
            continue
        out.append(StatementStat(
            rolname=str(r["rolname"]), queryid=str(r["queryid"]), calls=_num(r["calls"], int),
            total_exec_time=_num(r["total_exec_time"]), rows=_num(r["rows"], int),
            shared_blks_hit=_num(r["shared_blks_hit"], int), shared_blks_read=_num(r["shared_blks_read"], int),
            read_time=_num(r["read_time"]), query=query, stats_since=to_dt(r.get("stats_since")),
        ))
    return out, hidden


def tables(source: Source) -> list[TableInfo]:
    rows = query_all(source, TABLES_SQL, "relid")
    return [TableInfo(
        relid=int(r["relid"]), schema=str(r["schema"]), name=str(r["name"]),
        reltuples=max(0.0, _num(r["reltuples"])), relpages=_num(r["relpages"], int),
        relallvisible=_num(r["relallvisible"], int), table_bytes=_num(r["table_bytes"], int),
        total_bytes=_num(r["total_bytes"], int), index_bytes=_num(r["index_bytes"], int),
        n_live_tup=_num(r["n_live_tup"], int), n_dead_tup=_num(r["n_dead_tup"], int),
        n_tup_ins=_num(r["n_tup_ins"], int), n_tup_upd=_num(r["n_tup_upd"], int),
        n_tup_hot_upd=_num(r["n_tup_hot_upd"], int), n_tup_del=_num(r["n_tup_del"], int),
        seq_scan=_num(r["seq_scan"], int), seq_tup_read=_num(r["seq_tup_read"], int),
        idx_scan=_num(r["idx_scan"], int), last_autovacuum=to_dt(r.get("last_autovacuum")),
    ) for r in rows]


def indexes_sql(info: ServerInfo) -> str:
    last = "s.last_idx_scan" if info.has_last_idx_scan else "NULL::timestamptz"
    return INDEXES_SQL.format(last_idx_scan=last)


def indexes(source: Source, info: ServerInfo) -> list[IndexInfo]:
    rows = query_all(source, indexes_sql(info), "index_id")
    return [IndexInfo(
        index_id=int(r["index_id"]), table_id=int(r["table_id"]), schema=str(r["schema"]),
        table_name=str(r["table_name"]), name=str(r["name"]), definition=str(r["definition"]),
        bytes=_num(r["bytes"], int), idx_scan=_num(r["idx_scan"], int), last_idx_scan=to_dt(r.get("last_idx_scan")),
        is_unique=to_bool(r["is_unique"]), is_primary=to_bool(r["is_primary"]), is_valid=to_bool(r["is_valid"]),
        backs_constraint=to_bool(r["backs_constraint"]), method=str(r["method"]),
        predicate=r.get("predicate") or None, columns=to_list(r["columns"]), opclasses=to_list(r["opclasses"]),
        has_expressions=to_bool(r["has_expressions"]),
    ) for r in rows]


def foreign_keys(source: Source) -> list[ForeignKeyInfo]:
    rows = query_all(source, FOREIGN_KEYS_SQL, "constraint_id")
    return [ForeignKeyInfo(
        constraint_id=int(r["constraint_id"]), name=str(r["name"]), table_id=int(r["table_id"]),
        schema=str(r["schema"]), table_name=str(r["table_name"]), referenced_table=str(r["referenced_table"]),
        columns=to_list(r["columns"]),
    ) for r in rows]


def uses_generic_plan(source: Source, info: ServerInfo) -> bool:
    return source.supports_generic_plan and info.supports_generic_plan


def plan_statement(source: Source, info: ServerInfo, query: str, column_types: ColumnTypes | None = None,
                   rows_per_call: float | None = None) -> PlanResult:
    kind = analyze_sql(query).kind
    if kind not in PLANNABLE_KINDS:
        return PlanResult(error=f"{kind} statements are not planned")
    _, body, _ = split_comments(query)
    body = body.rstrip().rstrip(";")
    generic = uses_generic_plan(source, info)

    def attempt(text: str) -> PlanResult:
        if generic:
            result = _explain(source, EXPLAIN_GENERIC + text)
            result.method = GENERIC_PLAN
            return result
        sub = substitute_params(text, column_types or {}, rows_per_call)
        result = _explain(source, EXPLAIN_PLAIN + sub.sql)
        result.method = PLACEHOLDER_PLAN
        if result.error and sub.untyped:
            names = ", ".join(f"${n}" for n in sub.untyped)
            result.error = f"could not infer the type of {names} ({result.error})"
        return result

    result = attempt(body)
    if result.error and kind in ("UPDATE", "DELETE") and _privilege_error(result.error):
        rewritten = rewrite_as_select(body)
        if rewritten:
            retry = attempt(rewritten)
            if retry.plan is not None:
                retry.note = ("of the equivalent SELECT: the reader role may not plan "
                              f"{kind} directly ({result.error})")
                return retry
    return result


def _privilege_error(message: str) -> bool:
    return "permission denied" in message.lower() or "read-only" in message.lower()


def columns(source: Source, table_names: list[str]) -> ColumnTypes:
    names = sorted({bare_name(t) for t in table_names if t})
    if not names:
        return {}
    literal = ", ".join("'" + n.replace("'", "''") + "'" for n in names)
    rows = query_all(source, COLUMNS_SQL.format(names=literal), "schema, table_name, position")
    types: ColumnTypes = {}
    for r in rows:
        key = (str(r["table_name"]), str(r["column_name"]))
        if r["schema"] == "public" or key not in types:
            types[key] = str(r["data_type"])
    return types


def _explain(source: Source, body: str) -> PlanResult:
    try:
        rows = source.query(body)
    except UnsafeQueryError as exc:
        return PlanResult(error=str(exc))
    except SourceError as exc:
        return PlanResult(error=str(exc))
    if not rows:
        return PlanResult(error="EXPLAIN returned no rows")
    try:
        plan = normalize_plan(rows[0] if len(rows[0]) != 1 else next(iter(rows[0].values())))
    except (ValueError, TypeError) as exc:
        return PlanResult(error=f"could not read the plan JSON ({type(exc).__name__})")
    if plan is None:
        return PlanResult(error="could not read the plan JSON")
    return PlanResult(plan=plan)
