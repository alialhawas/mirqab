"""Ask the reviewed database's own planner about each candidate index, with hypopg's hypothetical indexes.

A hypothetical index lives only in the memory of the database session that created it, and only a plain EXPLAIN
(without ANALYZE) in that session plans with it. An index hidden with hypopg_hide_index is likewise left out only of
plain EXPLAIN in that session; real queries still use it. Mirqab never installs or updates hypopg. Besides the review's
own EXPLAIN, the only hypopg statements it sends are the five built here, and `Source.query_hypothetical` refuses
anything else.
"""

import re

from mirqab import collect
from mirqab.analyze.params import ColumnTypes
from mirqab.analyze.plans import build_tree, estimated_loops, limit_cap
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
from mirqab.projection import FilteredScanResult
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
NOT_CHECKED = "could not check whether hypopg is installed"
TURNED_OFF = "turned off"
NOT_INSTALLED = "hypopg is not installed"

_SCHEMA = r'"(?:[^"]|"")+"'
_NUMBER = r"[1-9][0-9]{0,9}"
_SHAPES = {
    "create": re.compile(rf"SELECT pg_backend_pid\(\) AS pid, indexrelid, indexname FROM {_SCHEMA}\.hypopg_create_index"
                         rf"\(\$mirqab\$(?P<candidate>(?:(?!\$mirqab\$)[^\n])+)\$mirqab\$\)"),
    "size": re.compile(rf"SELECT pg_backend_pid\(\) AS pid, CASE WHEN pg_backend_pid\(\) = {_NUMBER} "
                       rf"THEN {_SCHEMA}\.hypopg_relation_size\({_NUMBER}\) END AS bytes"),
    "drop": re.compile(rf"SELECT pg_backend_pid\(\) AS pid, CASE WHEN pg_backend_pid\(\) = {_NUMBER} "
                       rf"THEN {_SCHEMA}\.hypopg_drop_index\({_NUMBER}\) END AS dropped"),
    "hide": re.compile(rf"SELECT pg_backend_pid\(\) AS pid, {_SCHEMA}\.hypopg_hide_index\({_NUMBER}\) AS hidden"),
    "unhide": re.compile(rf"SELECT pg_backend_pid\(\) AS pid, CASE WHEN pg_backend_pid\(\) = {_NUMBER} "
                         rf"THEN {_SCHEMA}\.hypopg_unhide_index\({_NUMBER}\) END AS unhidden"),
}
HYPOTHETICAL_NAME = re.compile(r"<\d+>")


# --- the only hypopg statements Mirqab sends ------------------------------------------------------------------


def check_statement(sql: str) -> None:
    """Accept exactly the five statements built below, with a candidate Mirqab generated; refuse anything else."""
    if m := _SHAPES["create"].fullmatch(sql):
        parse_candidate(m.group("candidate"))
        return
    if any(_SHAPES[key].fullmatch(sql) for key in ("size", "drop", "hide", "unhide")):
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


def hide_sql(schema: str, oid: int) -> str:
    return f"SELECT pg_backend_pid() AS pid, {ident(schema)}.hypopg_hide_index({_positive(oid)}) AS hidden"


def unhide_sql(schema: str, pid: int, oid: int) -> str:
    return (f"SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = {_positive(pid)} "
            f"THEN {ident(schema)}.hypopg_unhide_index({_positive(oid)}) END AS unhidden")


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


HIDE_VERSION = (1, 4, 0)
HIDE_INDEX_LIMIT = 20
INSTALL_TITLE = "Suggested: install hypopg"
UPDATE_TITLE = "Suggested: update hypopg"
SESSION_ONLY = ("Nothing is created or dropped: hypothetical indexes and hidden indexes exist only in Mirqab's own "
                "session and only for plain EXPLAIN.")
NEVER_INSTALLS = "Mirqab never installs or updates it."
DETAILS_IN_THREAD = " Details in the thread."


def version_tuple(version: str | None) -> tuple[int, ...]:
    parts = [int(n) for n in re.findall(r"\d+", version or "")[:3]]
    return tuple(parts + [0] * (3 - len(parts)))


def can_hide(version: str | None) -> bool:
    return bool(version) and version_tuple(version) >= HIDE_VERSION


def server_major(version_num: int) -> str:
    if version_num >= 100000:
        return str(version_num // 10000)
    return f"{version_num // 10000}.{version_num // 100 % 100}"


def needs_suggestion(summary: HypopgSummary | None) -> bool:
    return (summary is not None and summary.checked and summary.enabled
            and not can_hide(summary.installed_version))


def suggestion_title(summary: HypopgSummary) -> str:
    return UPDATE_TITLE if summary.installed_version else INSTALL_TITLE


def slack_suggestion(summary: HypopgSummary) -> str:
    """The one line at the end of the Slack summary."""
    if summary.installed_version:
        return (f"{UPDATE_TITLE} so the next review can check drop-candidate indexes with the production planner."
                f"{DETAILS_IN_THREAD}")
    return (f"{INSTALL_TITLE} so the next review can check candidate and drop-candidate indexes with the production "
            f"planner.{DETAILS_IN_THREAD}")


def _candidate_part(candidates: int | None) -> str:
    if candidates is None:
        return "whether it would use each candidate index"
    if not candidates:
        return ""
    return f"whether it would use the {candidates} candidate {'index' if candidates == 1 else 'indexes'} in this review"


def _drop_part(duplicates: int | None, unused: int | None) -> str:
    if duplicates is None or unused is None:
        return ("whether duplicate and unused indexes can be dropped without slowing the statements that read "
                "their tables")
    groups = [f"{n} {word}" for n, word in ((duplicates, "duplicate"), (unused, "unused")) if n]
    total = duplicates + unused
    if not groups:
        return ""
    limit = f" (the {HIDE_INDEX_LIMIT} largest in each review)" if total > HIDE_INDEX_LIMIT else ""
    noun, tables = ("index", "its table") if total == 1 else ("indexes", "their tables")
    return (f"whether the {' and '.join(groups)} {noun}{limit} can be dropped without slowing the statements that "
            f"read {tables}")


def _unlock(summary: HypopgSummary, counts: tuple[int, int, int] | None) -> str:
    candidates, duplicates, unused = counts if counts is not None else (None, None, None)
    drop = _drop_part(duplicates, unused)
    if summary.installed_version:
        lead = (f"hypopg {summary.installed_version} is installed, but hiding an index needs hypopg 1.4.0 or later. "
                "After an update, Mirqab would ask the production planner ")
        return lead + (f"{drop}." if drop else "whether duplicate and unused indexes can be dropped; this review "
                                                "has none.")
    parts = [p for p in (_candidate_part(candidates), drop) if p]
    if not parts:
        return ("Mirqab would ask the production planner whether it would use each candidate index and whether "
                "duplicate and unused indexes can be dropped; this review has neither.")
    return "Mirqab would ask the production planner " + ", and ".join(parts) + "."


def _action(summary: HypopgSummary, database: str, major: str) -> str:
    available = summary.available_version
    if summary.installed_version:
        if can_hide(available) and version_tuple(available) > version_tuple(summary.installed_version):
            return (f"An administrator runs once on {database}: `ALTER EXTENSION hypopg UPDATE;` (hypopg {available} "
                    "is available on the server).")
        return (f"The server has no newer hypopg: install the hypopg package (1.4.0 or later) for PostgreSQL {major}, "
                "then run `ALTER EXTENSION hypopg UPDATE;`.")
    if available:
        text = (f"An administrator runs once on {database}: `CREATE EXTENSION hypopg;` (hypopg {available} is "
                "available on the server). It adds functions only; it changes no table.")
        if not can_hide(available):
            text += f" hypopg {available} checks candidate indexes only; hiding an index needs 1.4.0 or later."
        return text
    return (f"hypopg is not available on this server: install the hypopg package for PostgreSQL {major} (on a "
            "managed service, check its list of supported extensions), then run `CREATE EXTENSION hypopg;`.")


def suggestion(summary: HypopgSummary, database: str, major: str,
               counts: tuple[int, int, int] | None = None) -> str:
    """What installing (or updating) hypopg would unlock and how; empty when nothing is to suggest. `counts` are this
    review's candidate, duplicate and unused indexes; None words it for any review."""
    if not needs_suggestion(summary):
        return ""
    return (f"{_unlock(summary, counts)} {SESSION_ONLY}\n\n"
            f"{_action(summary, database, major)} {NEVER_INSTALLS}")


def suggest(review: Review, info: ServerInfo) -> None:
    summary = review.hypopg
    if summary is None:
        return
    counts = (sum(1 for f in review.findings if f.candidate_index), len(review.hygiene.duplicates),
              len(review.hygiene.unused))
    summary.suggestion = suggestion(summary, review.database, server_major(info.version_num), counts)


def check_text(summary: HypopgSummary, database: str, enabled: bool) -> str:
    """The `mirqab check` row."""
    off = f"{OFF_CONFIG[0].lower()}{OFF_CONFIG[1:]}"
    if not summary.installed_version:
        if not enabled:
            return f"not installed; {off}"
        if summary.available_version:
            return (f"not installed (hypopg {summary.available_version} is available on {database}); see the "
                    "suggestion below")
        return f"not available on {database}; see the suggestion below"
    text = f"hypopg {summary.installed_version} installed (schema {summary.schema})"
    if not enabled:
        return f"{text}; {off}"
    if not can_hide(summary.installed_version):
        return (f"{text}; each candidate index is checked with the production planner; checking drop candidates "
                "needs 1.4.0 or later (see the suggestion below)")
    return f"{text}; each candidate index and drop candidate is checked with the production planner"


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
        node = next(n for n in root.walk() if n.data.get("Index Name") == name)
        rows = node.data.get("Plan Rows")
        kind = FilteredScanResult if node.data.get("Filter") else HypotheticalResult
        return kind(HYPO_WOULD_USE, cost_before=cost_before, cost_after=cost_after, index_bytes=index_bytes,
                    plan_node=_plan_node(root, name, table), plan_rows=None if rows is None else float(rows),
                    loops=estimated_loops(node), row_cap=limit_cap(node))
    if not same_session:
        return _untested(OTHER_SESSION)
    if not valid:
        return _untested("hypopg invalidated the hypothetical index while the plan was made (the table changed)")
    if any(HYPOTHETICAL_NAME.match(n) for n in names):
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
        summary = HypopgSummary(note=f"Could not check whether hypopg is installed: {exc}", checked=False)
        review.notes.append(summary.note)
        reason = NOT_CHECKED
    else:
        summary.enabled = enabled
        if not enabled:
            summary.note, reason = off_note, TURNED_OFF
        elif not summary.installed_version:
            summary.note, reason = availability_note(summary, review.database), NOT_INSTALLED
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
