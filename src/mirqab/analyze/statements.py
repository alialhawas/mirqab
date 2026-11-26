from collections import defaultdict
from dataclasses import dataclass, field

from mirqab import fmt
from mirqab.analyze import plans as P
from mirqab.analyze.sqltext import (
    PLANNABLE_KINDS,
    WRITE_KINDS,
    analyze_sql,
    bare_name,
    extract_caller,
    first_keyword,
    is_utility,
)
from mirqab.config import ReviewSettings
from mirqab.models import (
    PLACEHOLDER_PLAN,
    Consequences,
    Finding,
    IndexInfo,
    OtherUser,
    PeriodStatement,
    PlanResult,
    RoleSummary,
    StatementRef,
    StatementStat,
    TableInfo,
)
from mirqab.sqllex import split_comments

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
        heaviest = max(items, key=lambda s: s.total_exec_time)
        out.append(RoleSummary(
            rolname=role,
            entries=len(items),
            calls=sum(s.calls for s in items),
            hours=total / 3_600_000,
            share_pct=100 * total / grand,
            low_volume_hours=sum(s.total_exec_time for s in items if s.calls < min_calls) / 3_600_000,
            heaviest_query=heaviest.query,
        ))
    out.sort(key=lambda r: r.hours, reverse=True)
    return out


def preselect_roles(roles: list[RoleSummary]) -> list[RoleSummary]:
    for r in roles:
        if is_monitoring(r):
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
SESSION_KEYWORDS = {"BEGIN", "START", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE", "SET", "RESET", "SHOW",
                    "DISCARD", "DEALLOCATE", "PREPARE", "LISTEN", "UNLISTEN"}


def is_monitoring(role: RoleSummary) -> bool:
    heaviest = (role.heaviest_query or "").lower()
    return any(marker in heaviest for marker in MONITORING_MARKERS)


def other_users(period: list[PeriodStatement], roles: list[RoleSummary], app_roles: list[str],
                reader: str) -> list[OtherUser]:
    """Load from roles that are not reviewed: it still competes with the application for the server."""
    total = sum(s.total_exec_time for s in period if s.calls > 0)
    if total <= 0:
        return []
    out = []
    for role in roles:
        if role.rolname in app_roles or role.rolname == reader or is_monitoring(role):
            continue
        stmts = [s for s in period if s.rolname == role.rolname and s.calls > 0]
        role_ms = sum(s.total_exec_time for s in stmts)
        share = 100 * role_ms / total
        if share < OTHER_USER_MIN_SHARE_PCT:
            continue
        stmts.sort(key=lambda s: s.total_exec_time, reverse=True)
        heaviest = [s for s in stmts if s.total_exec_time >= OTHER_STATEMENT_MIN_ROLE_SHARE * role_ms
                    and first_keyword(split_comments(s.query)[1]) not in SESSION_KEYWORDS]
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
    eligible = [s for s in scoped if not is_utility(s.query)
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

    def get(self, name: str | None) -> TableInfo | None:
        if not name:
            return None
        found = self.by_name.get(name) or self.by_name.get(bare_name(name)) \
            or self.by_name.get(name.lower()) or self.by_name.get(bare_name(name).lower())
        if not found:
            return None
        return next((t for t in found if t.schema == "public"), None) or max(found, key=lambda t: t.reltuples)


@dataclass
class Diagnosis:
    code: str
    explanation: str
    candidate_table: str | None = None
    candidate_index: str | None = None
    n: int = 0
    reason: str = ""


def diagnose(stmt: PeriodStatement, kind: str, plan: PlanResult | None, tables: TableIndex,
             settings: ReviewSettings, indexes: dict[str, IndexInfo] | None = None) -> Diagnosis:
    big = settings.big_table_rows
    if kind in WRITE_KINDS and stmt.mean_ms >= 100 and stmt.blocks_per_call < 200:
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
                             f"The plan runs the same lookup on {sig[0]} {n} times ({lookup}). Rewrite the "
                             "query (one join or one subquery); no index needed.", n=n,
                             reason=_fit(f"Runs the same lookup on {bare_name(sig[0])} {n} times per call.",
                                         f"Runs the same lookup {n} times per call."))
        for node in root.walk():
            if node.type != "Seq Scan" or not node.data.get("Filter"):
                continue
            info = tables.get(node.relation)
            if info is None or info.reltuples < big:
                continue
            cond = P.parse_condition(node.data["Filter"], node.data.get("Alias"), node.relation)
            cols = P.ordered_columns(cond)
            sql = P.candidate_index_sql(info.qualified, cols) if cols else None
            return Diagnosis("seq_scan_big_table",
                             f"The plan reads all of {info.qualified} (~{fmt.rows(info.reltuples)} rows) and "
                             f"keeps only rows matching {P.pretty_condition(node.data['Filter'], ph)}. An index on "
                             "the filtered columns is the likely fix.", info.qualified, sql,
                             reason=_fit(f"Scans all ~{fmt.rows(info.reltuples)} rows of {info.name}: "
                                         f"{_count(stmt.blocks_per_call, 'block')} per call.",
                                         f"Scans the whole table: {_count(stmt.blocks_per_call, 'block')} per call."))
        if stmt.blocks_per_call >= 100:
            for node in root.walk():
                if node.type not in ("Index Scan", "Index Only Scan", "Bitmap Heap Scan"):
                    continue
                filt = node.data.get("Filter")
                conds = P.index_conditions(node)
                info = tables.get(node.relation)
                if not filt or not conds or info is None or info.reltuples < big:
                    continue
                alias = node.data.get("Alias")
                idx_cond = P.parse_condition(" AND ".join(conds), alias, node.relation)
                filt_cond = P.parse_condition(filt, alias, node.relation)
                if node.type != "Bitmap Heap Scan":
                    unique = _unique_lookup(node, idx_cond, indexes)
                    if idx_cond.join_columns and (unique or (unique is None
                                                             and float(node.data.get("Plan Rows") or 0) <= 1)):
                        return Diagnosis("join_then_filter", _join_explanation(node, filt, stmt, ph),
                                         reason=f"Filters after a row-by-row join: "
                                                f"{_count(stmt.blocks_per_call, 'block')} per call for "
                                                f"{_rows(stmt.rows_per_call)}.")
                    if unique:
                        continue
                key_cols = P.ordered_columns(idx_cond)
                if filt_cond.simple and filt_cond.predicate_sql and key_cols:
                    sql = P.candidate_index_sql(info.qualified, key_cols, filt_cond.predicate_sql)
                    shape = "a partial index"
                else:
                    cols = P.ordered_columns(idx_cond, filt_cond)
                    sql = P.candidate_index_sql(info.qualified, cols) if cols else None
                    shape = "a composite index"
                used = ", ".join(P.index_names(node)) or "an index"
                found_by = " AND ".join(P.pretty_condition(c, ph) for c in conds)
                return Diagnosis("index_then_filter",
                                 f"The index {used} finds rows by {found_by}, then the filter "
                                 f"{P.pretty_condition(filt, ph)} is checked on each of them. Each call reads "
                                 f"{fmt.num(stmt.blocks_per_call)} blocks to return {_rows(stmt.rows_per_call)}. "
                                 f"{shape.capitalize()} that already applies the filter helps only if the filter "
                                 "is what removes the rows; Mirqab does not measure how many it removes. The other "
                                 "common cause is the index's column order: a column placed after a range column, "
                                 "or after a column the query does not constrain, cannot narrow the scan.",
                                 info.qualified, sql,
                                 reason=f"Index scan reads {_count(stmt.blocks_per_call, 'block')} per call to "
                                        f"return {_rows(stmt.rows_per_call)}.")
        for _limit, sort in P.limit_sorts(root):
            scans = [n for n in sort.walk() if n.type in P.SCAN_TYPES and n.relation]
            big_scan = any((t := tables.get(n.relation)) is not None and t.reltuples >= big for n in scans)
            if big_scan or float(sort.data.get("Plan Rows") or 0) >= 10_000:
                keys = ", ".join(sort.data.get("Sort Key") or [])
                return Diagnosis("sort_before_limit",
                                 f"It sorts all matching rows by {keys or 'the ORDER BY columns'} and then "
                                 "returns only the first few. An index that matches the WHERE columns followed "
                                 "by the ORDER BY columns lets it stop early.",
                                 reason=f"Sorts all matches before the limit: "
                                        f"{_count(stmt.blocks_per_call, 'block')} per call for "
                                        f"{_rows(stmt.rows_per_call)}.")
    if frequent(stmt):
        return Diagnosis("high_frequency",
                         f"Each call is cheap ({stmt.mean_ms:,.1f} ms) but it runs "
                         f"{stmt.calls_per_day:,.0f} times a day. Reduce the number of calls: cache the result, "
                         "poll less often, or batch.",
                         reason=f"Called {fmt.num(stmt.calls_per_day)} times a day at {fmt.ms(stmt.mean_ms)} each.")
    if stmt.blocks_per_call >= 1000:
        why = "no plan was available" if root is None else "no known pattern matched the plan"
        return Diagnosis("heavy_read",
                         f"It reads {stmt.blocks_per_call:,.0f} blocks per call and {why}. "
                         "Run EXPLAIN (ANALYZE, BUFFERS) on a copy with real parameter values.",
                         reason=f"Reads {_count(stmt.blocks_per_call, 'block')} per call; "
                                + ("no plan was available." if root is None else "no known pattern matched."))
    return Diagnosis("review_manually",
                     "No clear pattern in the statistics or the plan. It is listed because of its share of "
                     "database time.",
                     reason=f"No known pattern matched: {fmt.ms(stmt.mean_ms)} and "
                            f"{_count(stmt.blocks_per_call, 'block')} per call.")


def _unique_lookup(node: P.PlanNode, cond: P.Condition, indexes: dict[str, IndexInfo] | None) -> bool | None:
    """Whether the index returns at most one row per lookup; None when the index is not known."""
    ix = (indexes or {}).get(node.data.get("Index Name") or "")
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


def _join_explanation(node: P.PlanNode, filt: str, stmt: PeriodStatement, ph: bool) -> str:
    inner = node.relation
    lookup = ", ".join(P.index_names(node)) or "an index"
    outer = _outer_scan(node)
    if outer is not None:
        through = ", ".join(P.index_names(outer))
        walk = f"walks {outer.relation}" + (f" through {through}" if through else "")
        copy_on = outer.relation
    else:
        walk, copy_on = "walks the rows of another table", "that table"
    return (f"The plan {walk} and, for each row, looks up its {inner} row by {lookup}. Only then does it "
            f"apply the filter {P.pretty_condition(filt, ph)}, which is on {inner}. When few rows pass, it "
            f"keeps walking: each call reads {fmt.num(stmt.blocks_per_call)} blocks to return "
            f"{_rows(stmt.rows_per_call)}. No single-table index fixes this, because the rows are chosen on "
            f"one table and filtered on the other. Options: keep a copy of the filtered column on {copy_on} "
            f"so one index covers both, or rewrite the query to start from {inner} when the filter is "
            "selective.")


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
    if share is not None and share >= 0.5:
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
                   candidate_index=diag.candidate_index,
                   flags=flags, plan_note=plan_note)
