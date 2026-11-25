"""Ask the reviewed database's own planner about each candidate index, with hypopg's hypothetical indexes.

A hypothetical index lives only in the memory of the database session that created it, and only a plain EXPLAIN
(without ANALYZE) in that session plans with it. Mirqab never installs hypopg. Besides the review's own EXPLAIN, the
only hypopg statements it sends are the three built here, and `Source.query_hypothetical` refuses anything else.
"""

import re

from mirqab import collect
from mirqab.analyze.params import ColumnTypes
from mirqab.analyze.plans import build_tree
from mirqab.collect import ident
from mirqab.models import (
    HYPO_NOT_RUN,
    HYPO_UNTESTED,
    HYPO_WOULD_NOT_USE,
    HYPO_WOULD_USE,
    UNPROVEN_SESSION,
    Finding,
    HypopgSummary,
    HypotheticalResult,
    PlanResult,
    Review,
    ServerInfo,
)
from mirqab.sources.base import Source, SourceError, UnsafeQueryError
from mirqab.trial import parse_candidate

DETECT_SQL = """/* mirqab:hypopg */
SELECT (SELECT e.extversion FROM pg_extension e WHERE e.extname = 'hypopg') AS installed_version,
       (SELECT n.nspname
          FROM pg_extension e
          JOIN pg_namespace n ON n.oid = e.extnamespace
         WHERE e.extname = 'hypopg') AS schema,
       (SELECT a.default_version FROM pg_available_extensions a WHERE a.name = 'hypopg') AS available_version"""

TAG = "$mirqab$"
DROP_ATTEMPTS = 3
OTHER_SESSION = "Metabase used different database sessions"
LINGERING = ("the hypothetical index of an earlier finding could not be dropped, so it could change this plan; "
             "Mirqab stopped asking")
OFF_CONFIG = 'Hypothetical indexes are turned off ([review] hypothetical_indexes = "off").'
OFF_RUN = "Hypothetical indexes are turned off for this run."

_SCHEMA = r'"(?:[^"]|"")+"'
_NUMBER = r"[1-9][0-9]{0,9}"
_SHAPES = {
    "create": re.compile(rf"SELECT pg_backend_pid\(\) AS pid, indexrelid, indexname FROM {_SCHEMA}\.hypopg_create_index"
                         rf"\(\$mirqab\$(?P<candidate>(?:(?!\$mirqab\$)[^\n])+)\$mirqab\$\)"),
    "size": re.compile(rf"SELECT pg_backend_pid\(\) AS pid, CASE WHEN pg_backend_pid\(\) = {_NUMBER} "
                       rf"THEN {_SCHEMA}\.hypopg_relation_size\({_NUMBER}\) END AS bytes"),
    "drop": re.compile(rf"SELECT pg_backend_pid\(\) AS pid, CASE WHEN pg_backend_pid\(\) = {_NUMBER} "
                       rf"THEN {_SCHEMA}\.hypopg_drop_index\({_NUMBER}\) END AS dropped"),
}
_HYPOTHETICAL_NAME = re.compile(r"<\d+>")


# --- the only hypopg statements Mirqab sends ------------------------------------------------------------------


def check_statement(sql: str) -> None:
    """Accept exactly the three statements built below, with a candidate Mirqab generated; refuse anything else."""
    if m := _SHAPES["create"].fullmatch(sql):
        parse_candidate(m.group("candidate"))
        return
    if _SHAPES["size"].fullmatch(sql) or _SHAPES["drop"].fullmatch(sql):
        return
    raise UnsafeQueryError("refusing a hypopg statement that Mirqab did not build")


def _positive(value: int) -> int:
    number = int(value)
    if not 0 < number < 10**10:
        raise UnsafeQueryError(f"refusing {value} as a process id or index oid")
    return number


def create_sql(schema: str, candidate_sql: str) -> str:
    parse_candidate(candidate_sql)
    if TAG in candidate_sql or "\n" in candidate_sql:
        raise UnsafeQueryError("refusing a candidate index that cannot be quoted for hypopg")
    return (f"SELECT pg_backend_pid() AS pid, indexrelid, indexname FROM {ident(schema)}.hypopg_create_index("
            f"{TAG}{candidate_sql}{TAG})")


def size_sql(schema: str, pid: int, oid: int) -> str:
    return (f"SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = {_positive(pid)} "
            f"THEN {ident(schema)}.hypopg_relation_size({_positive(oid)}) END AS bytes")


def drop_sql(schema: str, pid: int, oid: int) -> str:
    return (f"SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = {_positive(pid)} "
            f"THEN {ident(schema)}.hypopg_drop_index({_positive(oid)}) END AS dropped")


# --- detection --------------------------------------------------------------------------------------------------


def detect(source: Source) -> HypopgSummary:
    rows = source.query(DETECT_SQL)
    row = rows[0] if rows else {}
    return HypopgSummary(installed_version=row.get("installed_version") or None,
                         available_version=row.get("available_version") or None,
                         schema=row.get("schema") or None)


def availability_note(summary: HypopgSummary, database: str) -> str:
    """The sentence for a database without hypopg; empty when it is installed."""
    if summary.installed_version:
        return ""
    if summary.available_version:
        return (f"hypopg {summary.available_version} is available on {database} but not installed. Ask an "
                "administrator to run CREATE EXTENSION hypopg; Mirqab never installs it.")
    return (f"hypopg is not available on {database}; the server package must be installed by whoever runs the "
            "server.")


def check_text(summary: HypopgSummary, database: str, enabled: bool) -> str:
    """The `mirqab check` row."""
    if not summary.installed_version:
        return availability_note(summary, database)
    text = f"hypopg {summary.installed_version} installed (schema {summary.schema})"
    if not enabled:
        return f"{text}; {OFF_CONFIG[0].lower()}{OFF_CONFIG[1:]}"
    return f"{text}; each candidate index is checked with the production planner"


# --- one finding ------------------------------------------------------------------------------------------------


def _untested(reason: str) -> HypotheticalResult:
    return HypotheticalResult(HYPO_UNTESTED, reason=reason)


def _size(source: Source, schema: str, pid: int, oid: int) -> tuple[bool, int | None]:
    """(same session, bytes); bytes is None when hypopg invalidated the index or the size is unknown."""
    try:
        rows = source.query_hypothetical(size_sql(schema, pid, oid))
    except SourceError:
        return False, None
    if not rows or int(rows[0]["pid"]) != pid:
        return False, None
    value = rows[0].get("bytes")
    return True, None if value is None else int(value)


def _drop(source: Source, schema: str, pid: int, oid: int) -> tuple[bool, bool, str]:
    """(first attempt in the same session, dropped, error). Later attempts only clean up: through Metabase a
    request can land in another pooled session, and the guard in the statement keeps it from touching that
    session's hypothetical indexes."""
    same_session = None
    for _ in range(DROP_ATTEMPTS):
        try:
            rows = source.query_hypothetical(drop_sql(schema, pid, oid))
        except SourceError as exc:
            return bool(same_session), False, str(exc)
        hit = bool(rows) and int(rows[0]["pid"]) == pid
        same_session = hit if same_session is None else same_session
        if hit:
            return same_session, True, ""
    return bool(same_session), False, ""


def _plan_node(root, name: str, table: str) -> str | None:
    for node in root.walk():
        if node.data.get("Index Name") == name:
            return node.type
    for node in root.walk():
        if node.relation == table:
            return node.type
    return None


def classify(plan: PlanResult, name: str, table: str, cost_before: float | None, same_session: bool,
             index_bytes: int | None, valid: bool, one_session: bool = True) -> HypotheticalResult:
    if plan.plan is None:
        return _untested(f"the statement could not be planned ({plan.error or 'no plan'})")
    root = build_tree(plan.plan)
    names = [n.data["Index Name"] for n in root.walk() if n.data.get("Index Name")]
    cost_after = float(plan.plan.get("Total Cost") or 0.0)
    if name in names:
        return HypotheticalResult(HYPO_WOULD_USE, cost_before=cost_before, cost_after=cost_after,
                                  index_bytes=index_bytes, plan_node=_plan_node(root, name, table))
    if not same_session:
        return _untested(OTHER_SESSION)
    if not valid:
        return _untested("hypopg invalidated the hypothetical index while the plan was made (the table changed)")
    if any(_HYPOTHETICAL_NAME.match(n) for n in names):
        return _untested("the plan used another hypothetical index of that database session")
    return HypotheticalResult(HYPO_WOULD_NOT_USE, reason="" if one_session else UNPROVEN_SESSION,
                              cost_before=cost_before, cost_after=cost_after, plan_node=_plan_node(root, name, table))


def ask_planner(source: Source, info: ServerInfo, f: Finding, column_types: ColumnTypes,
                schema: str) -> tuple[HypotheticalResult, bool]:
    """Create the candidate as a hypothetical index, plan the statement, drop the index. Returns the result and
    whether the hypothetical index may still exist in another session."""
    try:
        candidate = parse_candidate(f.candidate_index or "")
        statement = create_sql(schema, f.candidate_index or "")
    except UnsafeQueryError as exc:
        return _untested(str(exc)), False
    try:
        rows = source.query_hypothetical(statement)
    except SourceError as exc:
        return _untested(f"hypopg could not create the index ({exc})"), False
    if not rows:
        return _untested("hypopg created no index"), False
    pid, oid, name = int(rows[0]["pid"]), int(rows[0]["indexrelid"]), str(rows[0]["indexname"])
    plan, sized, index_bytes = PlanResult(error="planning did not finish"), False, None
    try:
        plan = collect.plan_statement(source, info, f.statement.query, column_types, f.statement.rows_per_call)
        sized, index_bytes = _size(source, schema, pid, oid)
    finally:
        same_session, dropped, error = _drop(source, schema, pid, oid)
    result = classify(plan, name, candidate.table, f.plan_cost, same_session, index_bytes,
                      valid=not sized or index_bytes is not None, one_session=source.one_session)
    if error and result.status != HYPO_WOULD_USE:
        result = _untested(f"could not drop the hypothetical index ({error})")
    return result, not dropped


def run(review: Review, source: Source, info: ServerInfo, column_types: ColumnTypes, *, enabled: bool,
        off_note: str = OFF_CONFIG) -> HypopgSummary:
    """Ask the planner about each finding's candidate index, one at a time. Never raises for a database error."""
    candidates = [f for f in review.findings if f.candidate_index]
    try:
        summary = detect(source)
    except SourceError as exc:
        summary = HypopgSummary(note=f"Could not check whether hypopg is installed: {exc}")
        review.notes.append(summary.note)
        reason = "could not check whether hypopg is installed"
    else:
        if not enabled:
            summary.note, reason = off_note, "turned off"
        elif not summary.installed_version:
            summary.note, reason = availability_note(summary, review.database), "hypopg is not installed"
            review.notes.append(summary.note)
        else:
            reason = ""
    review.hypopg = summary
    lingering = False
    for f in candidates:
        if reason:
            f.hypothetical = HypotheticalResult(HYPO_NOT_RUN, reason=reason)
        elif lingering:
            f.hypothetical = _untested(LINGERING)
        else:
            summary.used = True
            f.hypothetical, lingering = ask_planner(source, info, f, column_types, summary.schema or "public")
    return summary
