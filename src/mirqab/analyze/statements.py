import re
from collections import defaultdict
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from mirqab import fmt
from mirqab.analyze import plans as P
from mirqab.analyze.params import ColumnTypes, base_type, columns_of_table
from mirqab.analyze.sqltext import (
    PLANNABLE_KINDS,
    WRITE_KINDS,
    analyze_sql,
    bare_name,
    extract_caller,
    first_keyword,
)
from mirqab.config import ReviewSettings
from mirqab.models import (
    PLACEHOLDER_PLAN,
    REWRITE_REPEATED_LOOKUP,
    REWRITE_START_FROM_FILTERED_TABLE,
    CandidateScan,
    ColumnStat,
    Consequences,
    ExtendedStat,
    Finding,
    IndexInfo,
    OtherUser,
    PeriodStatement,
    PlanResult,
    RewriteCandidate,
    RoleSummary,
    StatementRef,
    StatementStat,
    StatisticsCandidate,
    TableInfo,
)
from mirqab.sqllex import IDENT_CHAR, mask_sql, split_comments

MONITORING_MARKERS = ("pg_sleep", "rds internal", "rdsadmin", "cloudsqladmin", "azure_maintenance")

HEADLINES = {
    "lock_wait": "waits on locks, not on reading data",
    "repeated_subquery": "repeats the same lookup {n} times per run",
    "seq_scan_big_table": "reads a whole big table; likely missing index",
    "index_then_filter": "reads many rows through an index to return few",
    "join_then_filter": "joins row by row, filters after the join",
    "sort_before_limit": "sorts every matching row to return a few",
    "high_frequency": "cheap per call, but called very often",
    "heavy_read": "reads many blocks per call; needs manual EXPLAIN",
    "review_manually": "no clear pattern; review manually",
}


def role_overview(statements: list[StatementStat] | list[PeriodStatement], min_calls: int) -> list[RoleSummary]:
    by_role: dict[str, list] = defaultdict(list)
    for s in statements:
        by_role[s.rolname].append(s)
    grand = sum(s.total_exec_time for s in statements) or 1.0
    out = []
    for role, items in by_role.items():
        total = sum(s.total_exec_time for s in items)
        items.sort(key=lambda s: s.total_exec_time, reverse=True)
        heaviest = items[0].query.lower()
        out.append(RoleSummary(
            rolname=role,
            entries=len(items),
            calls=sum(s.calls for s in items),
            hours=total / 3_600_000,
            share_pct=100 * total / grand,
            low_volume_hours=sum(s.total_exec_time for s in items if s.calls < min_calls) / 3_600_000,
            heaviest_query=next((s.query for s in items if is_normalized(s.query)), ""),
            monitoring=any(marker in heaviest for marker in MONITORING_MARKERS),
        ))
    out.sort(key=lambda r: r.hours, reverse=True)
    return out


def preselect_roles(roles: list[RoleSummary]) -> list[RoleSummary]:
    for r in roles:
        if r.monitoring:
            r.preselected, r.reason = False, "managed-service monitoring"
        elif r.hours > 0 and r.low_volume_hours > r.hours / 2:
            r.preselected, r.reason = False, "mostly ad-hoc queries by people or BI tools"
        elif r.calls == 0:
            r.preselected, r.reason = False, "no activity"
        else:
            r.preselected, r.reason = True, ""
    return roles


SLOW_STATEMENT_MS = 30_000
OTHER_USER_MIN_SHARE_PCT = 1.0
OTHER_STATEMENT_MIN_ROLE_SHARE = 0.01
NORMALIZED_KEYWORDS = PLANNABLE_KINDS | WRITE_KINDS | {"WITH", "VALUES", "TABLE"}
# INTO is a reserved word: elsewhere it only follows INSERT or MERGE, or is a label after AS or a dot.
_INTO = re.compile(rf"(?:(?<![{IDENT_CHAR}])(?P<other>INSERT|MERGE|AS)\s+|(?P<dot>\.)\s*)?"
                   rf"(?<![{IDENT_CHAR}])INTO(?![{IDENT_CHAR}])", re.IGNORECASE)


def is_normalized(sql: str) -> bool:
    """Whether pg_stat_statements replaces the statement's literals with $n. It does not do so reliably for utility
    statements (CREATE ROLE … PASSWORD, COPY, CALL …), so their text is never shown. SELECT … INTO
    is one of them: it runs as CREATE TABLE AS."""
    keyword = first_keyword(sql)
    if keyword in ("SELECT", "WITH") and any(not m["other"] and not m["dot"] for m in _INTO.finditer(mask_sql(sql))):
        return False
    return keyword in NORMALIZED_KEYWORDS


def other_users(period: list[PeriodStatement], roles: list[RoleSummary], app_roles: list[str],
                reader: str) -> list[OtherUser]:
    """Load from roles that are not reviewed: it still competes with the application for the server."""
    total = sum(s.total_exec_time for s in period if s.calls > 0)
    if total <= 0:
        return []
    out = []
    for role in roles:
        if role.rolname in app_roles or role.rolname == reader or role.monitoring:
            continue
        stmts = [s for s in period if s.rolname == role.rolname and s.calls > 0]
        role_ms = sum(s.total_exec_time for s in stmts)
        share = 100 * role_ms / total
        if share < OTHER_USER_MIN_SHARE_PCT:
            continue
        stmts.sort(key=lambda s: s.total_exec_time, reverse=True)
        heaviest = [s for s in stmts if s.total_exec_time >= OTHER_STATEMENT_MIN_ROLE_SHARE * role_ms
                    and is_normalized(s.query)]
        out.append(OtherUser(role.rolname, share, role_ms / 3_600_000, heaviest[:3],
                             sum(1 for s in stmts if s.mean_ms >= SLOW_STATEMENT_MS)))
    out.sort(key=lambda u: u.share_pct, reverse=True)
    return out


@dataclass
class Scope:
    statements: list[PeriodStatement]
    total_ms: float
    candidates: list[PeriodStatement]
    stopped: list[PeriodStatement] = field(default_factory=list)
    inactive: frozenset[tuple[str, str]] = frozenset()


def select_scope(period: list[PeriodStatement], settings: ReviewSettings, app_roles: list[str],
                 inactive: frozenset[tuple[str, str]] = frozenset()) -> Scope:
    roles = set(app_roles)
    in_roles = [s for s in period if s.rolname in roles and s.calls > 0 and s.total_exec_time > 0]
    total = sum(s.total_exec_time for s in in_roles)
    scoped = [s for s in in_roles if s.calls >= settings.min_calls]
    eligible = [s for s in scoped if is_normalized(s.query)
                and total > 0 and 100 * s.total_exec_time / total >= settings.min_time_share_pct]
    eligible.sort(key=lambda s: s.total_exec_time, reverse=True)
    candidates = [s for s in eligible if (s.rolname, s.queryid) not in inactive]
    stopped = [s for s in eligible if (s.rolname, s.queryid) in inactive]
    return Scope(scoped, total, candidates[: settings.max_findings], stopped, inactive)


INACTIVE_MIN_GAP_MINUTES = 30
INACTIVE_MIN_EXPECTED_CALLS = 50
FIRST_RUN_NOTE = (f"A statement that stopped running since the reset can still appear below. Run again after "
                  f"{INACTIVE_MIN_GAP_MINUTES} minutes or more and those are filtered out.")


def inactive_statements(period: list[PeriodStatement], previous: list[StatementStat],
                        gap_days: float) -> dict[tuple[str, str], float]:
    """Statements whose cumulative calls did not move since `previous`, although their average rate expects
    at least INACTIVE_MIN_EXPECTED_CALLS in the gap. Maps each key to the calls expected in the gap."""
    before = {s.key: s.calls for s in previous}
    out = {}
    for s in period:
        key = (s.rolname, s.queryid)
        if key not in before or before[key] != s.calls:
            continue
        expected = s.calls_per_day * gap_days
        if expected >= INACTIVE_MIN_EXPECTED_CALLS:
            out[key] = expected
    return out


def statement_label(query: str) -> str:
    info = analyze_sql(query)
    return extract_caller(query) or (f"{info.kind} on {', '.join(info.tables)}" if info.tables else info.kind)


class TableIndex:
    def __init__(self, tables: list[TableInfo]):
        self.by_name: dict[str, list[TableInfo]] = defaultdict(list)
        for t in tables:
            self.by_name[t.name].append(t)
            self.by_name[f"{t.schema}.{t.name}"].append(t)

    def by_name_first(self) -> dict[str, TableInfo]:
        """Each name and schema.name with its table; a name that several schemas have is left out."""
        return {name: found[0] for name, found in self.by_name.items() if len(found) == 1}

    def qualified(self, name: str) -> TableInfo | None:
        """The table whose `TableInfo.qualified` is `name`: a bare name is in public."""
        return next((t for t in self.by_name.get(name, []) if t.qualified == name), None)

    def matching(self, name: str | None) -> list[TableInfo]:
        """The tables with this name: several when it names no schema and exists in more than one."""
        if not name:
            return []
        for key in (name, name.lower()):
            if key in self.by_name:
                return self.by_name[key]
        found = self.by_name.get(bare_name(name)) or self.by_name.get(bare_name(name).lower()) or []
        return found if len(found) == 1 else []

    def get(self, name: str | None) -> TableInfo | None:
        return _only(_default(self.matching(name)))

    def scanned(self, relation: str | None, query: str) -> list[TableInfo]:
        """The tables a plan's bare relation name can mean in `query`: the schema the statement writes decides, then
        public, PostgreSQL's default search path."""
        found = self.matching(relation)
        if len(found) < 2:
            return found
        written = {t for t in analyze_sql(query).tables if bare_name(t) == relation} or {relation}
        meant: list[TableInfo] = []
        for name in written:
            named = [t for t in found if f"{t.schema}.{t.name}" == name]
            meant += _default(found) if name == relation else named or found
        return [t for t in found if t in meant]


def _default(found: list[TableInfo]) -> list[TableInfo]:
    """What a name without a schema means among the tables that have it: the one in public, if there is one."""
    return [t for t in found if t.schema == "public"] or found


IndexesByName = dict[tuple[str, str], IndexInfo]


@dataclass
class Diagnosis:
    code: str
    explanation: str
    candidate_table: str | None = None
    candidate_index: str | None = None
    n: int = 0
    reason: str = ""
    statistics: StatisticsCandidate | None = None
    option: str | None = None
    candidate_scan: CandidateScan | None = None
    rewrite: RewriteCandidate | None = None
    table: str | None = None


@dataclass
class PlannerStats:
    """The reviewed database's pg_stats for the columns the findings compare with `=`, keyed by (table, column), and
    its extended statistics on those tables. `extended` is None when they could not be read."""
    columns: dict[tuple[str, str], ColumnStat] = field(default_factory=dict)
    extended: list[ExtendedStat] | None = None

    def column(self, table: TableInfo, column: str) -> ColumnStat | None:
        stat = self.columns.get((table.name, column))
        return stat if stat is not None and stat.schema == table.schema else None


DISK_BOUND_SHARE = 0.5
UNSELECTIVE_SHARE = 0.3
SELECTIVE_SHARE = 0.01
MAX_INCLUDE = 4
NARROW_VARCHAR = 128
_WIDE_TYPES = ("text", "json", "jsonb", "bytea", "xml", "citext", "tsvector", "character varying", "bit varying")


def diagnose(stmt: PeriodStatement, kind: str, plan: PlanResult | None, tables: TableIndex,
             settings: ReviewSettings, indexes: IndexesByName | None = None,
             column_types: ColumnTypes | None = None, stats: PlannerStats | None = None) -> Diagnosis:
    """`indexes` maps (schema, index name) to the index."""
    big = settings.big_table_rows
    if kind in WRITE_KINDS and stmt.mean_ms >= 100 and stmt.blocks_per_call < 200 \
            and (stmt.disk_share or 0.0) < DISK_BOUND_SHARE:
        return Diagnosis("lock_wait",
                         f"Each call takes {stmt.mean_ms:,.0f} ms on average but reads only "
                         f"{stmt.blocks_per_call:,.0f} blocks. It spends its time waiting (locks), not reading; "
                         "an index will not help. Look for long transactions or concurrent writers "
                         "touching the same rows.",
                         reason=f"Waits on locks: {fmt.ms(stmt.mean_ms)} per call, only "
                                f"{_count(stmt.blocks_per_call, 'block')} read.")
    root = P.build_tree(plan.plan) if plan and plan.plan else None
    ph = bool(plan and plan.method == PLACEHOLDER_PLAN)
    if root is not None:
        if rep := P.repeated_lookups(root):
            n, sig = rep
            lookup = P.pretty_condition(sig[1] or sig[2], ph).replace("?", "a parameter")
            return Diagnosis("repeated_subquery",
                             f"The plan runs the same lookup on {sig[0]} {n} times ({lookup}). {REWRITE_OPTION}",
                             n=n, option=REWRITE_OPTION,
                             rewrite=RewriteCandidate(
                                 REWRITE_REPEATED_LOOKUP,
                                 f"The plan runs the same lookup on {bare_name(sig[0])} {n} times per call; one join "
                                 "or one subquery reads it once."),
                             reason=_fit(f"Runs the same lookup on {bare_name(sig[0])} {n} times per call.",
                                         f"Runs the same lookup {n} times per call."))
        for node in root.walk():
            if node.type != "Seq Scan" or not node.data.get("Filter"):
                continue
            same_name = tables.scanned(node.relation, stmt.query)
            info = _only(same_name)
            if not any(t.reltuples >= big for t in same_name):
                continue
            matching = f"keeps only rows matching {P.pretty_condition(node.data['Filter'], ph)}."
            if info is None:
                return Diagnosis("seq_scan_big_table",
                                 f"The plan reads all of {node.relation} and {matching} {_ambiguous(same_name)}",
                                 table=node.relation,
                                 reason=f"Scans the whole table: {_count(stmt.blocks_per_call, 'block')} per call.")
            types = _types_of(info, tables, column_types)
            cond = P.parse_condition(node.data["Filter"], node.data.get("Alias"), node.relation, _by_column(types))
            shape = P.candidate_shape(cond)
            sql = _candidate_sql(info, shape, stmt.query, kind, column_types if types is not None else None)
            fix = "An index on the filtered columns is the likely fix." if sql or not cond.wrapped_columns else ""
            wrapped = _wrapped_sentence(cond.wrapped_columns)
            return Diagnosis("seq_scan_big_table",
                             f"The plan reads all of {info.qualified} (~{fmt.rows(info.reltuples)} rows) and "
                             + " ".join(filter(None, (matching, fix, wrapped))), info.qualified, sql,
                             candidate_scan=_candidate_scan(node, info, shape, _by_column(types)) if sql else None,
                             table=node.relation,
                             reason=_fit(f"Scans all ~{fmt.rows(info.reltuples)} rows of {info.name}: "
                                         f"{_count(stmt.blocks_per_call, 'block')} per call.",
                                         f"Scans the whole table: {_count(stmt.blocks_per_call, 'block')} per call."))
        if stmt.blocks_per_call >= 100:
            for node in root.walk():
                if node.type not in ("Index Scan", "Index Only Scan", "Bitmap Heap Scan"):
                    continue
                filt = node.data.get("Filter")
                conds = P.index_conditions(node)
                same_name = tables.scanned(node.relation, stmt.query)
                info = _only(same_name)
                if not filt or not conds or not any(t.reltuples >= big for t in same_name):
                    continue
                alias = node.data.get("Alias")
                types = _types_of(info, tables, column_types)
                idx_cond = P.parse_condition(" AND ".join(conds), alias, node.relation, _by_column(types))
                filt_cond = P.parse_condition(filt, alias, node.relation, _by_column(types))
                used_indexes = _used_indexes(node, info, indexes)
                if node.type != "Bitmap Heap Scan":
                    unique = _unique_lookup(idx_cond, used_indexes)
                    if idx_cond.join_columns and (unique or (unique is None
                                                             and float(node.data.get("Plan Rows") or 0) <= 1)):
                        outer = _outer_scan(node)
                        statistics = _statistics(outer, stmt.query, tables, column_types, stats) \
                            if outer is not None else None
                        explanation = _join_explanation(node, filt, stmt, ph, tables, column_types, stats)
                        option = explanation.split(" Options: ", 1)[1] if " Options: " in explanation else None
                        if statistics is not None:
                            explanation += " " + _statistics_sentence(statistics)
                        return Diagnosis("join_then_filter", explanation,
                                         reason=f"Filters after a row-by-row join: "
                                                f"{_count(stmt.blocks_per_call, 'block')} per call for "
                                                f"{_rows(stmt.rows_per_call)}.", statistics=statistics,
                                         option=_capital(option) if option else None,
                                         rewrite=_start_from_filtered(node, option), table=node.relation)
                    if unique:
                        continue
                shape = P.candidate_shape(idx_cond, filt_cond, extra_terms=_used_predicates(used_indexes))
                sql = _candidate_sql(info, shape, stmt.query, kind, column_types if types is not None else None) \
                    if info is not None else None
                hidden = bool(filt_cond.wrapped_columns) and not (
                    filt_cond.value_equality_columns or filt_cond.range_columns or filt_cond.constant_columns)
                if sql and hidden and " INCLUDE (" not in sql and any(
                        ix is not None and ix.columns[:len(shape.columns)] == shape.columns for ix in used_indexes):
                    sql = None
                kind_word = "a partial index" if shape is not None and shape.predicate else "a composite index"
                used = ", ".join(P.index_names(node)) or "an index"
                found_by = " AND ".join(P.pretty_condition(c, ph) for c in conds)
                order = _order_problem(idx_cond, filt_cond, used_indexes) or (
                    "The other common cause is the index's column order: a column placed after a range column, "
                    "or after a column the query does not constrain, cannot narrow the scan.")
                explanation = (f"The index {used} finds rows by {found_by}, then the filter "
                               f"{P.pretty_condition(filt, ph)} is checked on each of them. Each call reads "
                               f"{fmt.num(stmt.blocks_per_call)} blocks to return {_rows(stmt.rows_per_call)}. "
                               + (_wrapped_sentence(filt_cond.wrapped_columns) + " That" if hidden else
                                  f"{kind_word.capitalize()} that already applies the filter")
                               + " helps only if the filter is what removes the rows; Mirqab does not measure how "
                               f"many it removes. {order}")
                if filt_cond.wrapped_columns and not hidden:
                    explanation += " " + _wrapped_sentence(filt_cond.wrapped_columns)
                if info is None:
                    explanation += " " + _ambiguous(same_name)
                if sql is not None and " INCLUDE (" in sql:
                    included = _and(_include_of(sql))
                    explanation += (f" The candidate includes {included} so the statement can be answered from the "
                                    "index alone (an index-only scan), without reading the table rows.")
                statistics = _statistics(node, stmt.query, tables, column_types, stats)
                if statistics is not None:
                    explanation += " " + _statistics_sentence(statistics)
                return Diagnosis("index_then_filter", explanation, info.qualified if info is not None else None, sql,
                                 reason=f"Index scan reads {_count(stmt.blocks_per_call, 'block')} per call to "
                                        f"return {_rows(stmt.rows_per_call)}.", statistics=statistics,
                                 candidate_scan=_candidate_scan(node, info, shape, _by_column(types)) if sql else None,
                                 table=node.relation)
        for _limit, sort in P.limit_sorts(root):
            scans = [n for n in sort.walk() if n.type in P.SCAN_TYPES and n.relation]
            big_scans = [n for n in scans if any(t.reltuples >= big for t in tables.scanned(n.relation, stmt.query))]
            if big_scans or float(sort.data.get("Plan Rows") or 0) >= 10_000:
                keys = ", ".join(sort.data.get("Sort Key") or [])
                return Diagnosis("sort_before_limit",
                                 f"It sorts all matching rows by {keys or 'the ORDER BY columns'} and then "
                                 f"returns only the first few. {SORT_OPTION}", option=SORT_OPTION,
                                 reason=f"Sorts all matches before the limit: "
                                        f"{_count(stmt.blocks_per_call, 'block')} per call for "
                                        f"{_rows(stmt.rows_per_call)}.",
                                 table=next((n.relation for n in big_scans + scans), None))
    if frequent(stmt):
        return Diagnosis("high_frequency",
                         f"Each call is cheap ({stmt.mean_ms:,.1f} ms) but it runs "
                         f"{stmt.calls_per_day:,.0f} times a day. {FEWER_CALLS_OPTION}", option=FEWER_CALLS_OPTION,
                         reason=f"Called {fmt.num(stmt.calls_per_day)} times a day at {fmt.ms(stmt.mean_ms)} each.")
    if stmt.blocks_per_call >= 1000:
        why = "no plan was available" if root is None else "no known pattern matched the plan"
        return Diagnosis("heavy_read",
                         f"It reads {stmt.blocks_per_call:,.0f} blocks per call and {why}. {MANUAL_EXPLAIN_ADVICE}",
                         reason=f"Reads {_count(stmt.blocks_per_call, 'block')} per call; "
                                + ("no plan was available." if root is None else "no known pattern matched."))
    return Diagnosis("review_manually",
                     "No clear pattern in the statistics or the plan. It is listed because of its share of "
                     "database time.",
                     reason=f"No known pattern matched: {fmt.ms(stmt.mean_ms)} and "
                            f"{_count(stmt.blocks_per_call, 'block')} per call.")


MANUAL_EXPLAIN_ADVICE = "Run EXPLAIN (ANALYZE, BUFFERS) on a copy with real parameter values."
MEASURED_HEADLINE = "reads many blocks per call; measured on production"
REWRITE_OPTION = "Rewrite the query (one join or one subquery); no index needed."
SORT_OPTION = ("An index that matches the WHERE columns followed by the ORDER BY columns lets it stop "
               "early.")
FEWER_CALLS_OPTION = "Reduce the number of calls: cache the result, poll less often, or batch."


def _ambiguous(same_name: list[TableInfo]) -> str:
    schemas = ", ".join(sorted(t.schema for t in same_name))
    return (f"The name {same_name[0].name} exists in several schemas ({schemas}) and the statement does not say which "
            "one it reads, so Mirqab names no index.")


def _wrapped_sentence(columns: list[str]) -> str:
    if not columns:
        return ""
    return (f"The filter applies a cast or a function to {_and(columns)}, which a plain index on the column cannot "
            "serve; it needs an expression index or a rewritten predicate.")


def _types_of(table: TableInfo | None, tables: TableIndex, column_types: ColumnTypes | None) -> ColumnTypes | None:
    """The types of `table`'s own columns. `column_types` holds one table per name, the one in public first, so the
    types of another schema's table of the same name are not known."""
    if table is None or not column_types or (table.schema != "public" and len(tables.matching(table.name)) > 1):
        return None
    return {(name, c): t for (name, c), t in column_types.items() if bare_name(name) == table.name}


def _by_column(types: ColumnTypes | None) -> dict[str, str]:
    return {c: t for (_, c), t in (types or {}).items()}


def _start_from_filtered(node: P.PlanNode, option: str | None) -> RewriteCandidate | None:
    """The rewrite the join_then_filter option names, when it names one (not when it suggests copying a column)."""
    if not option or "rewrite the query" not in option:
        return None
    return RewriteCandidate(REWRITE_START_FROM_FILTERED_TABLE,
                            f"Start the query from {node.relation}, where the filter is, instead of looking up one "
                            f"{node.relation} row per outer row; this helps when the filter is selective.")


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def _candidate_scan(node: P.PlanNode, table: TableInfo, shape: P.CandidateShape,
                    types: dict[str, str]) -> CandidateScan:
    """The scan the candidate would serve. A LIMIT bounds the rows read only when no filter is left on the scan."""
    equality = [c for c in shape.columns if c != shape.range_column and c not in shape.predicate_columns]
    conditions = P.index_conditions(node) + ([node.data["Filter"]] if node.data.get("Filter") else [])
    unfiltered = P.serves_all(shape, conditions, node.data.get("Alias"), node.relation, types)
    return CandidateScan(table.name, equality, shape.range_column, shape.range_two_sided, P.estimated_loops(node),
                         P.limit_cap(node) if unfiltered else None)


def _used_indexes(node: P.PlanNode, table: TableInfo | None,
                  indexes: IndexesByName | None) -> list[IndexInfo | None]:
    """The indexes of the scan, its own first (an index is in its table's schema); None for one that is not known."""
    known = (indexes or {}) if table is not None else {}
    return [known.get((table.schema if table is not None else "", name)) for name in P.index_names(node)]


def _unique_lookup(cond: P.Condition, used: list[IndexInfo | None]) -> bool | None:
    """Whether the index returns at most one row per lookup; None when the index is not known."""
    ix = used[0] if used else None
    if ix is None:
        return None
    return ((ix.is_unique or ix.is_primary) and not ix.has_expressions and bool(ix.columns)
            and all(c in cond.equality_columns for c in ix.columns))


def _outer_scan(node: P.PlanNode) -> P.PlanNode | None:
    cur = node
    while cur.parent is not None:
        parent = cur.parent
        if parent.type == "Nested Loop" and cur.relationship == "Inner":
            queue = [c for c in P.main_children(parent) if c.relationship == "Outer"]
            while queue:
                candidate = queue.pop(0)
                if candidate.type in P.SCAN_TYPES and candidate.relation:
                    return candidate
                queue.extend(P.main_children(candidate))
            return None
        cur = parent
    return None


def _join_explanation(node: P.PlanNode, filt: str, stmt: PeriodStatement, ph: bool, tables: TableIndex,
                      column_types: ColumnTypes | None, stats: PlannerStats | None) -> str:
    inner = node.relation
    lookup = ", ".join(P.index_names(node)) or "an index"
    outer = _outer_scan(node)
    if outer is not None:
        through = ", ".join(P.index_names(outer))
        walk = f"walks {outer.relation}" + (f" through {through}" if through else "")
        copy_on = outer.relation
    else:
        walk, copy_on = "walks the rows of another table", "that table"
    text = (f"The plan {walk} and, for each row, looks up its {inner} row by {lookup}. Only then does it "
            f"apply the filter {P.pretty_condition(filt, ph)}, which is on {inner}. When few rows pass, it "
            f"keeps walking: each call reads {fmt.num(stmt.blocks_per_call)} blocks to return "
            f"{_rows(stmt.rows_per_call)}. No single-table index fixes this, because the rows are chosen on "
            "one table and filtered on the other.")
    generic = (f" Options: keep a copy of the filtered column on {copy_on} so one index covers both, or rewrite "
               f"the query to start from {inner} when the filter is selective.")
    inner_info = _only(tables.scanned(inner, stmt.query))
    types = _by_column(_types_of(inner_info, tables, column_types))
    filt_cond = P.parse_condition(filt, node.data.get("Alias"), inner, types)
    broad = _unselective(filt_cond, inner_info, stats) if inner_info is not None and stats is not None else []
    if not broad:
        return text + generic
    text += " " + " ".join(broad)
    copied = _selective_outer_column(outer, inner, stmt.query, tables, column_types, stats) \
        if outer is not None else None
    if copied is None:
        return text + (f" Options: keep a copy on {inner} of the column of {copy_on} that selects the rows, so one "
                       "index covers both.")
    idx_cond = P.parse_condition(" AND ".join(P.index_conditions(node)), node.data.get("Alias"), inner, types)
    outer_eq = _equality_columns(outer, stmt.query, tables, column_types)
    own = [c for c in filt_cond.equality_columns if c not in idx_cond.join_columns]
    columns = [c for c in own if c in outer_eq] + [copied] + [c for c in own if c not in outer_eq]
    columns += [c for c in _order_by(stmt.query, inner, node.data.get("Alias"), column_types)
                if c.split(" ")[0] not in columns]
    return text + (f" Options: copy {outer.relation}.{copied} onto {inner} and index ({', '.join(columns)}), so one "
                   f"index on {inner} finds the rows without the join.")


def _unselective(cond: P.Condition, table: TableInfo, stats: PlannerStats) -> list[str]:
    out = []
    for column in cond.equality_columns:
        if column in cond.join_columns or (stat := stats.column(table, column)) is None:
            continue
        distinct = stat.distinct(table.reltuples)
        if stat.top_freq is not None and stat.top_freq >= UNSELECTIVE_SHARE:
            out.append(f"{column} does not narrow the rows: its most common value covers "
                       f"{fmt.pct(100 * stat.top_freq)} of {table.name}.")
        elif distinct and 1 / distinct >= UNSELECTIVE_SHARE:
            out.append(f"{column} does not narrow the rows: it has only {fmt.count(distinct, 'distinct value')} "
                       f"in {table.name}.")
    return out


def _only(found: list[TableInfo]) -> TableInfo | None:
    return found[0] if len(found) == 1 else None


def _equality_columns(scan: P.PlanNode, query: str, tables: TableIndex, column_types: ColumnTypes | None) -> list[str]:
    table = _only(tables.scanned(scan.relation, query))
    return equality_columns(scan, _by_column(_types_of(table, tables, column_types)))


def equality_columns(scan: P.PlanNode, types: dict[str, str] | None = None) -> list[str]:
    """The scan's own columns compared with `=` to a value, in its index condition and filter (not join columns)."""
    alias, relation = scan.data.get("Alias"), scan.relation
    conds = [P.parse_condition(c, alias, relation, types) for c in P.index_conditions(scan)]
    if scan.data.get("Filter"):
        conds.append(P.parse_condition(scan.data["Filter"], alias, relation, types))
    out: list[str] = []
    for cond in conds:
        for name in cond.equality_columns:
            if name not in cond.join_columns and name not in out:
                out.append(name)
    return out


def _selective_outer_column(outer: P.PlanNode, inner: str, query: str, tables: TableIndex,
                            column_types: ColumnTypes | None, stats: PlannerStats) -> str | None:
    info = _only(tables.scanned(outer.relation, query))
    if info is None:
        return None
    inner_columns = {c for (t, c) in (column_types or {}) if bare_name(t) == bare_name(inner)}
    best, best_distinct = None, 0.0
    for column in _equality_columns(outer, query, tables, column_types):
        if column in inner_columns or (stat := stats.column(info, column)) is None:
            continue
        distinct = stat.distinct(info.reltuples)
        if distinct and 1 / distinct < SELECTIVE_SHARE and distinct > best_distinct \
                and (stat.top_freq is None or stat.top_freq < UNSELECTIVE_SHARE):
            best, best_distinct = column, distinct
    return best


def _order_by(query: str, table: str, alias: str | None, column_types: ColumnTypes | None) -> list[str]:
    """The ORDER BY as "col [DESC]" items when every item is a plain column of `table`; otherwise empty."""
    _, body, _ = split_comments(query)
    try:
        tree = sqlglot.parse_one(re.sub(r"\$(\d+)", r" :p\1 ", body), read="postgres")
    except Exception:
        return []
    order = tree.args.get("order") if tree is not None else None
    if order is None:
        return []
    names = {n for n in (alias, table, bare_name(table)) if n}
    single = len({t for t in analyze_sql(query).tables}) == 1
    known = {c for (t, c) in (column_types or {}) if bare_name(t) == bare_name(table)}
    out = []
    for item in order.expressions:
        target = item.this if isinstance(item, exp.Ordered) else item
        if not isinstance(target, exp.Column) or not isinstance(target.this, exp.Identifier):
            return []
        name = target.this.this if target.this.quoted else target.this.this.lower()
        qualifier = target.table
        if qualifier and qualifier not in names:
            return []
        if not qualifier and not single and name not in known:
            return []
        out.append(f"{name} DESC" if isinstance(item, exp.Ordered) and item.args.get("desc") else name)
    return out


def _used_predicates(used: list[IndexInfo | None]) -> tuple[str, ...]:
    return tuple(ix.predicate for ix in used if ix is not None and ix.predicate)


def _order_problem(idx_cond: P.Condition, filt_cond: P.Condition, used: list[IndexInfo | None]) -> str:
    """The used index's column order, when a column the statement does not constrain with `=` comes before the range
    column, so the range cannot narrow the scan."""
    ix = used[0] if used else None
    if ix is None or ix.has_expressions:
        return ""
    ranged = next((c for c in idx_cond.range_columns if c in ix.columns), None)
    if ranged is None:
        return ""
    constrained = set(idx_cond.equality_columns) | set(filt_cond.equality_columns) | set(idx_cond.constant_columns) \
        | set(filt_cond.constant_columns)
    gaps = [c for c in ix.columns[:ix.columns.index(ranged)] if c not in constrained]
    if not gaps:
        return ""
    mentioned = set(idx_cond.columns) | set(filt_cond.columns)
    listed = _and(gaps)
    verb = "comes" if len(gaps) == 1 else "come"
    condition = "condition" if not mentioned.intersection(gaps) else "equality condition"
    return (f"The range on {ranged} cannot narrow the scan because {listed} {verb} before it in {ix.name}, and the "
            f"statement has no {condition} on {_or(gaps)}.")


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


def _or(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" or {items[-1]}"


def _wide(type_: str) -> bool:
    text = type_.lower().strip()
    if text.endswith("]"):
        return True
    if text.startswith("character varying"):
        limit = re.search(r"\((\d+)\)", text)
        return limit is None or int(limit.group(1)) > NARROW_VARCHAR
    return text in _WIDE_TYPES or text.startswith(("bit varying", "json", "xml"))


def _include_columns(query: str, kind: str, table: TableInfo, shape: P.CandidateShape,
                     column_types: ColumnTypes | None) -> list[str]:
    """The table's other columns the statement uses, when an index-only scan can answer it: a SELECT, at most
    MAX_INCLUDE columns, none of a wide or variable-length type, every type known."""
    if kind != "SELECT" or not column_types:
        return []
    _, body, _ = split_comments(query)
    used = columns_of_table(body, table.name, column_types)
    if not used:
        return []
    types = {c: t for (name, c), t in column_types.items() if bare_name(name) == table.name}
    rest = [c for c in used if c not in shape.columns and c not in shape.predicate_columns]
    if not rest or len(rest) > MAX_INCLUDE or any(c not in types or _wide(base_type(types[c])) for c in rest):
        return []
    return rest


def _candidate_sql(info: TableInfo, shape: P.CandidateShape | None, query: str, kind: str,
                   column_types: ColumnTypes | None) -> str | None:
    if shape is None:
        return None
    include = _include_columns(query, kind, info, shape, column_types)
    return P.candidate_index_sql(info.qualified, shape.columns, shape.predicate, include)


def _include_of(sql: str) -> list[str]:
    m = re.search(r" INCLUDE \(([^)]*)\)", sql)
    return [c.strip().strip('"') for c in m.group(1).split(",")] if m else []


def _statistics(scan: P.PlanNode, query: str, tables: TableIndex, column_types: ColumnTypes | None,
                stats: PlannerStats | None) -> StatisticsCandidate | None:
    """CREATE STATISTICS (dependencies) for the driving scan's `=` columns, when there are two or more and no
    extended statistics with dependencies or ndistinct already cover them."""
    if stats is None or stats.extended is None or not scan.relation:
        return None
    info = _only(tables.scanned(scan.relation, query))
    columns = _equality_columns(scan, query, tables, column_types)[:8]
    if info is None or len(columns) < 2:
        return None
    for ext in stats.extended:
        if ext.table == info.name and ext.schema == info.schema and set(columns) <= set(ext.columns) \
                and {"d", "f"} & set(ext.kinds):
            return None
    rows = scan.data.get("Plan Rows")
    return StatisticsCandidate(info.schema, info.name, columns, P.candidate_statistics_sql(info.schema, info.name,
                                                                                           columns),
                               None if rows is None else float(rows))


def _statistics_sentence(c: StatisticsCandidate) -> str:
    estimate = (f"The planner estimates {_rows(c.estimated_rows)} from {c.table} for {_and(c.columns)} together."
                if c.estimated_rows is not None else
                f"The planner combines the conditions on {_and(c.columns)} of {c.table} as if they were independent.")
    return (f"{estimate} It multiplies the selectivity of each column as if they were independent; when one column "
            "determines another, the real count is much higher and a plan meant for a few rows reads far more. "
            "Mirqab cannot see the real count on production; the staging trial measures it. Extended statistics "
            "with dependencies tell the planner how these columns relate.")


def frequent(stmt: PeriodStatement) -> bool:
    """Calls per day are only meaningful when the statement was observed for at least a day."""
    return stmt.days >= 1 and stmt.calls_per_day >= 50_000 and stmt.mean_ms < 50


REASON_LIMIT = 90


def _count(n: float, word: str) -> str:
    return f"{fmt.num(n)} {word}" if round(n, 2) == 1 else f"{fmt.num(n)} {word}s"


def _rows(n: float) -> str:
    return _count(n, "row")


def _fit(text: str, short: str) -> str:
    return text if len(text) <= REASON_LIMIT else short


def secondary_flags(stmt: PeriodStatement, code: str, track_io_timing: bool) -> list[str]:
    flags = []
    share = stmt.disk_share
    if share is not None and share >= DISK_BOUND_SHARE:
        flags.append(f"disk-bound: {share:.0%} of its time is reading from disk")
    if code != "high_frequency" and frequent(stmt):
        flags.append(f"called very often ({stmt.calls_per_day:,.0f} calls/day)")
    if code != "heavy_read" and stmt.blocks_per_call >= 1000:
        flags.append(f"reads {stmt.blocks_per_call:,.0f} blocks per call")
    return flags


def table_names(table: TableInfo) -> set[str]:
    return {table.name, table.qualified, f"{table.schema}.{table.name}"}


def statements_reading(table: TableInfo, statements: list[PeriodStatement]) -> list[PeriodStatement]:
    """The plannable statements that read `table` (an INSERT only when it reads it as a source), busiest first."""
    names = table_names(table)
    out = []
    for s in statements:
        info = analyze_sql(s.query)
        if info.kind not in PLANNABLE_KINDS or not names.intersection(info.tables):
            continue
        if info.kind == "INSERT" and info.target in names:
            continue
        out.append(s)
    out.sort(key=lambda s: s.total_exec_time, reverse=True)
    return out


def build_consequences(table: TableInfo, index_count: int, finding_stmt: PeriodStatement,
                       scope: Scope, all_app: list[PeriodStatement], share_of) -> Consequences:
    writers, readers = [], []
    names = table_names(table)
    for s in scope.statements:
        if s is finding_stmt or (s.rolname, s.queryid) in scope.inactive:
            continue
        info = analyze_sql(s.query)
        if not names.intersection(info.tables):
            continue
        ref = StatementRef(extract_caller(s.query) or _label(info), info.kind, s.calls_per_day, share_of(s),
                           s.calls, s.days)
        if info.kind in WRITE_KINDS and info.target in names:
            writers.append(ref)
        else:
            readers.append(ref)
    in_scope = {id(s) for s in scope.statements}
    low = sum(1 for s in all_app if id(s) not in in_scope and s.calls > 0
              and (s.rolname, s.queryid) not in scope.inactive
              and names.intersection(analyze_sql(s.query).tables))
    writers.sort(key=lambda r: r.calls_per_day, reverse=True)
    readers.sort(key=lambda r: r.calls_per_day, reverse=True)
    return Consequences(table.qualified, table.reltuples, table.total_bytes, index_count, writers, readers,
                        low, share_of(finding_stmt))


def _label(info) -> str:
    return f"{info.kind} on {', '.join(info.tables[:3])}" if info.tables else info.kind


def make_finding(rank: int, stmt: PeriodStatement, diag: Diagnosis, share_pct: float,
                 flags: list[str], plan_note: str) -> Finding:
    info = analyze_sql(stmt.query)
    headline = HEADLINES[diag.code].format(n=diag.n)
    return Finding(rank=rank, statement=stmt, kind=info.kind, tables=info.tables,
                   caller=extract_caller(stmt.query), share_pct=share_pct, diagnosis=diag.code,
                   headline=headline, explanation=diag.explanation, reason=diag.reason,
                   candidate_index=diag.candidate_index, statistics=diag.statistics,
                   flags=flags, plan_note=plan_note, option=diag.option, candidate_scan=diag.candidate_scan,
                   rewrite=diag.rewrite, diagnosed_table=diag.table)
