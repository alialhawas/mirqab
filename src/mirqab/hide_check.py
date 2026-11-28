"""Ask the reviewed database's own planner whether duplicate and unused indexes can be dropped: hide each one with
hypopg_hide_index, plan the statements that use it again, and unhide it.

hypopg applies its hidden-index list only while it plans a plain EXPLAIN (without ANALYZE) in the session that hid the
index; real queries, EXPLAIN ANALYZE and every other session keep using the index. Nothing is dropped.
"""

from mirqab import collect
from mirqab import hypothetical as H
from mirqab.analyze.params import ColumnTypes
from mirqab.analyze.plans import PlanNode, build_tree
from mirqab.analyze.sqltext import analyze_sql
from mirqab.analyze.statements import statement_label, statements_reading
from mirqab.collect import to_bool
from mirqab.models import (
    HIDE_KEEP,
    HIDE_NOT_RUN,
    HIDE_NOT_USED,
    HIDE_SAFE,
    HIDE_UNTESTED,
    NOT_PLANNED,
    SEQ_SCAN,
    SLOWER,
    SWITCHES,
    UNPROVEN,
    DuplicateIndex,
    HiddenStatement,
    HideCheck,
    HypopgSummary,
    IndexInfo,
    PeriodStatement,
    PlanResult,
    Review,
    ServerInfo,
    TableInfo,
    UnusedIndex,
)
from mirqab.sources.base import Source, SourceError

STATEMENTS_PER_INDEX = 10
COST_RISE_LIMIT = 1.25
UNHIDE_ATTEMPTS = 5
LIMIT_REASON = f"only the {H.HIDE_INDEX_LIMIT} largest drop candidates are checked in each review"
LINGERING = "an index hidden for an earlier drop candidate could not be unhidden, so Mirqab stopped hiding indexes"
OTHER_SESSION = "the plan ran in another database session than the hidden index (Metabase pools its sessions)"


def not_run_reason(summary: HypopgSummary | None) -> str:
    if summary is None or not summary.checked:
        return H.NOT_CHECKED
    if not summary.enabled:
        return H.TURNED_OFF
    if not summary.installed_version:
        return H.NOT_INSTALLED
    if not H.can_hide(summary.installed_version):
        return f"hypopg {summary.installed_version} cannot hide indexes (1.4.0 or later is needed)"
    return ""


def drop_candidates(review: Review) -> list[tuple[IndexInfo, list[UnusedIndex | DuplicateIndex]]]:
    """Every duplicate and unused index once, largest first, with the hygiene entries that list it."""
    by_id: dict[int, tuple[IndexInfo, list]] = {}
    for entry in [*review.hygiene.duplicates, *review.hygiene.unused]:
        ix = entry.redundant if isinstance(entry, DuplicateIndex) else entry.index
        by_id.setdefault(ix.index_id, (ix, []))[1].append(entry)
    return sorted(by_id.values(), key=lambda pair: pair[0].bytes, reverse=True)


def _untested(reason: str) -> HideCheck:
    return HideCheck(HIDE_UNTESTED, reason=reason)


def _cost(plan: dict | None) -> float | None:
    return None if plan is None else float(plan.get("Total Cost") or 0.0)


def index_names(root: PlanNode) -> list[str]:
    return [n.data["Index Name"] for n in root.walk() if n.data.get("Index Name")]


def _seq_scans(root: PlanNode, table: str) -> int:
    return sum(1 for n in root.walk() if n.relation == table and "Seq Scan" in n.type)


def _table_node(root: PlanNode, table: str, index: str | None) -> str | None:
    for node in root.walk():
        if index and node.data.get("Index Name") == index:
            return node.type
    for node in root.walk():
        if node.relation == table and node.type != "ModifyTable":
            return node.type
    return None


def classify_statement(stmt: PeriodStatement, before: PlanResult, after: PlanResult, name: str, table: str,
                       table_indexes: set[str]) -> HiddenStatement:
    """What one statement whose plan used `name` does once `name` is hidden."""
    result = HiddenStatement(stmt.queryid, stmt.rolname, statement_label(stmt.query), NOT_PLANNED,
                             cost_before=_cost(before.plan))
    if after.plan is None:
        result.reason = f"the statement could not be planned ({after.error or 'no plan'})"
        return result
    root = build_tree(after.plan)
    names = index_names(root)
    result.cost_after = _cost(after.plan)
    if name in names:
        result.outcome, result.uses_after, result.reason = UNPROVEN, name, OTHER_SESSION
        return result
    if any(H.HYPOTHETICAL_NAME.match(n) for n in names):
        result.reason = "the plan used a hypothetical index of that database session"
        return result
    result.uses_after = next((n for n in names if n in table_indexes), None)
    result.node_after = _table_node(root, table, result.uses_after)
    if _seq_scans(root, table) > _seq_scans(build_tree(before.plan), table):
        result.outcome = SEQ_SCAN
    elif result.cost_before and result.cost_after > COST_RISE_LIMIT * result.cost_before:
        result.outcome = SLOWER
    else:
        result.outcome = SWITCHES
    return result


def verdict(results: list[HiddenStatement]) -> HideCheck:
    if any(r.outcome in (SEQ_SCAN, SLOWER) for r in results):
        return HideCheck(HIDE_KEEP, statements=results)
    unsure = [r for r in results if r.outcome in (UNPROVEN, NOT_PLANNED)]
    if not unsure:
        return HideCheck(HIDE_SAFE, statements=results)
    if len(unsure) == len(results) and all(r.outcome == UNPROVEN for r in unsure):
        return HideCheck(HIDE_UNTESTED, reason=OTHER_SESSION, statements=results)
    return HideCheck(HIDE_UNTESTED, statements=results,
                     reason=f"{len(unsure)} of {len(results)} statements that use it could not be checked: "
                            f"{unsure[0].reason}")


def _unhide(source: Source, schema: str, pid: int, oid: int) -> tuple[bool, str]:
    """Through Metabase a request can land in another pooled session; the guard keeps it from touching that
    session's hidden indexes, so it is sent again until it reaches the session that hid the index."""
    for _ in range(UNHIDE_ATTEMPTS):
        try:
            rows = source.query_hypothetical(H.unhide_sql(schema, pid, oid))
        except SourceError as exc:
            return False, str(exc)
        if rows and int(rows[0]["pid"]) == pid:
            return True, ""
    return False, ""


def check_index(source: Source, info: ServerInfo, ix: IndexInfo, table_indexes: set[str],
                readers: list[PeriodStatement], plans: dict[tuple[str, str], PlanResult],
                column_types: ColumnTypes, schema: str) -> tuple[HideCheck, str | None]:
    """The result, and when the index may still be hidden in a database session, the sentence that says so."""
    table = ix.table_name
    if not readers:
        return HideCheck(HIDE_NOT_USED, reason=f"no reviewed statement reads {table}"), None
    using, failed = [], 0
    for stmt in readers:
        key = (stmt.rolname, stmt.queryid)
        if key not in plans:
            plans[key] = collect.plan_statement(source, info, stmt.query, column_types, stmt.rows_per_call)
        plan = plans[key]
        if plan.plan is None:
            failed += 1
        elif ix.name in index_names(build_tree(plan.plan)):
            using.append((stmt, plan))
    if not using:
        if failed == len(readers):
            return _untested(f"the statements that read {table} could not be planned"), None
        reason = f"not used by the busiest statements on {table}"
        if failed:
            reason += f" ({failed} of {len(readers)} could not be planned)"
        return HideCheck(HIDE_NOT_USED, reason=reason), None
    try:
        rows = source.query_hypothetical(H.hide_sql(schema, ix.index_id))
    except SourceError as exc:
        return _untested(f"hypopg could not hide the index ({exc})"), None
    if not rows:
        return _untested("hypopg did not answer"), None
    pid = int(rows[0]["pid"])
    if not to_bool(rows[0].get("hidden")):
        return _untested("hypopg did not hide the index (it was already hidden in that database session)"), None
    results = []
    try:
        for stmt, before in using:
            after = collect.plan_statement(source, info, stmt.query, column_types, stmt.rows_per_call)
            results.append(classify_statement(stmt, before, after, ix.name, table, table_indexes))
    finally:
        unhidden, error = _unhide(source, schema, pid, ix.index_id)
    if unhidden:
        return verdict(results), None
    why = f" ({error})" if error else ""
    return verdict(results), (f"Mirqab could not unhide {ix.name} in database session {pid}{why}. Until that session "
                              "ends, a plain EXPLAIN there plans without it; real queries still use it. Mirqab "
                              "stopped hiding indexes for this review.")


def _with_columns(source: Source, info: ServerInfo, readers: list[PeriodStatement],
                  column_types: ColumnTypes) -> ColumnTypes:
    if collect.uses_generic_plan(source, info) or not readers:
        return column_types
    names = sorted({t for s in readers for t in analyze_sql(s.query).tables})
    try:
        return {**collect.columns(source, names), **column_types}
    except SourceError:
        return column_types


def run(review: Review, source: Source, info: ServerInfo, statements: list[PeriodStatement],
        tables: dict[int, TableInfo], indexes: dict[int, list[IndexInfo]], column_types: ColumnTypes) -> None:
    """Give each duplicate and unused index its hide check. Never raises for a database error."""
    entries = drop_candidates(review)
    if not entries:
        return
    if reason := not_run_reason(review.hypopg):
        for _, holders in entries:
            for holder in holders:
                holder.hide_check = HideCheck(HIDE_NOT_RUN, reason=reason)
        return
    checked = entries[:H.HIDE_INDEX_LIMIT]
    readers = {ix.index_id: statements_reading(tables[ix.table_id], statements)[:STATEMENTS_PER_INDEX]
               if ix.table_id in tables else [] for ix, _ in checked}
    column_types = _with_columns(source, info, [s for group in readers.values() for s in group], column_types)
    schema = review.hypopg.schema or "public"
    plans: dict[tuple[str, str], PlanResult] = {}
    stopped = False
    for position, (ix, holders) in enumerate(entries):
        if position >= H.HIDE_INDEX_LIMIT:
            result = _untested(LIMIT_REASON)
        elif stopped:
            result = _untested(LINGERING)
        else:
            names = {other.name for other in indexes.get(ix.table_id, []) if other.index_id != ix.index_id}
            result, lingering = check_index(source, info, ix, names, readers[ix.index_id], plans, column_types,
                                            schema)
            if lingering:
                review.notes.append(lingering)
                stopped = True
        for holder in holders:
            holder.hide_check = result
