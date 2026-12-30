"""`mirqab compare`: check that a rewritten statement gives the same answer as the original and reads less.

On the staging trial database both statements run with the same sample values in READ ONLY transactions: once to
compare their results, then measured with EXPLAIN (ANALYZE, BUFFERS). On the reviewed database both are planned with
EXPLAIN, and, when allowed, each plain SELECT runs once with EXPLAIN (ANALYZE, BUFFERS) through
`Source.query_measured`, the only kind of statement Mirqab executes there (see `mirqab.production_run`).
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlglot
from psycopg import sql as psql
from sqlglot import exp

from mirqab import collect, fmt
from mirqab import trial as T
from mirqab.analyze.params import apply_values
from mirqab.analyze.plans import _depth_zero_keywords, build_tree, index_names, renumber_params, rewrite_as_select
from mirqab.analyze.sqltext import analyze_sql
from mirqab.config import CompareSettings, Config, redact
from mirqab.models import (
    COMPARE_IMPROVED,
    COMPARE_NOT_EQUIVALENT,
    COMPARE_NOT_IMPROVED,
    COMPARE_UNTESTED,
    PLAN_GENERIC,
    PLAN_PLACEHOLDERS,
    PLAN_SAMPLE_VALUES,
    RUN_FAILED,
    RUN_MEASURED,
    RUN_OFF,
    RUN_SKIPPED,
    TRIAL_CHEAP_LIMIT,
    AnswerSet,
    CompareStatement,
    Comparison,
    PlanOutline,
    ScanOutline,
    SideMeasurement,
)
from mirqab.production_run import MEASURED_PREFIX, approved_functions, check_production_select, unknown_functions
from mirqab.sources.base import Source, SourceError, UnsafeQueryError
from mirqab.sqllex import mask_sql, split_comments

Progress = Callable[[str], None]

COMPARABLE_KINDS = ("SELECT", "UPDATE", "DELETE")
SLOWER_FACTOR = 2.0
SLOWER_MIN_MS = 10.0
_QUERYID = re.compile(r"-?\d{1,20}")
_PARAM = re.compile(r"(?<![\w$])\$(\d+)(?!\w)")
_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][\w$]*)'
_TARGET = re.compile(rf"(?:ONLY\s+)?(?P<name>{_IDENT}(?:\s*\.\s*{_IDENT})?)(?:\s+(?:AS\s+)?(?P<alias>{_IDENT}))?",
                     re.IGNORECASE)

STATEMENT_SQL = """/* mirqab:compare_statement */
SELECT * FROM (
{statements}
) AS mirqab_statement
 WHERE queryid = '{queryid}'
 ORDER BY total_exec_time DESC"""

FINGERPRINT_SQL = """SELECT count(*) AS n, bool_and(f.zero_count) AS zero_count,
       md5(string_agg(f.h, '' ORDER BY f.h)) AS unordered,
       md5(string_agg(f.h, '' ORDER BY f.i)) AS ordered
  FROM (SELECT md5(mirqab_row::text) AS h, {zero_count} AS zero_count, row_number() OVER () AS i FROM (
{statement}
) AS mirqab_row) AS f"""

ANSWER_SQL = """/* mirqab:compare_answer */
SELECT b.zero_count, b.n AS rows_before, b.unordered AS unordered_before, b.ordered AS ordered_before,
       a.n AS rows_after, a.unordered AS unordered_after, a.ordered AS ordered_after
  FROM ({before}) AS b
 CROSS JOIN ({after}) AS a"""


class CompareError(Exception):
    """The input cannot be compared: an unknown queryid, parameters the original does not have, or a statement kind
    that cannot be compared."""


@dataclass
class _ProductionStatement:
    query: str
    calls: int
    total_ms: float
    rows: int

    @property
    def mean_ms(self) -> float | None:
        return self.total_ms / self.calls if self.calls else None

    @property
    def rows_per_call(self) -> float | None:
        return self.rows / self.calls if self.calls else None


def statement_body(sql: str) -> str:
    _, body, _ = split_comments(sql or "")
    return body.rstrip().rstrip(";").rstrip()


def parameters(sql: str) -> list[int]:
    return sorted({int(m.group(1)) for m in _PARAM.finditer(mask_sql(sql))})


def production_statement(source: Source, info, queryid: str) -> _ProductionStatement | None:
    rows = source.query(STATEMENT_SQL.format(statements=collect.statements_sql(info), queryid=queryid))
    rows = [r for r in rows if (r.get("query") or "").strip() != collect.INSUFFICIENT_PRIVILEGE]
    if not rows:
        return None
    return _ProductionStatement(str(rows[0].get("query") or ""), sum(int(r.get("calls") or 0) for r in rows),
                                sum(float(r.get("total_exec_time") or 0) for r in rows),
                                sum(int(r.get("rows") or 0) for r in rows))


def measured_form(body: str, kind: str) -> str | None:
    """The statement as a SELECT with its parameter numbers kept: an UPDATE or DELETE becomes `SELECT 1 FROM …`."""
    select = body if kind == "SELECT" else rewrite_as_select(body, renumber=False)
    if select is None:
        return None
    try:
        T._require_select(select)
    except UnsafeQueryError:
        return None
    return select


def _target(body: str, kind: str) -> tuple[str, str] | None:
    """(table text, the name its rows are referred to by) of an UPDATE or DELETE target."""
    masked = mask_sql(body, identifiers=False)
    m = re.match(r"\s*UPDATE\s+" if kind == "UPDATE" else r"\s*DELETE\s+FROM\s+", masked, re.IGNORECASE)
    if m is None:
        return None
    end = re.compile(r"\s+SET\b" if kind == "UPDATE" else r"\s+(?:USING|WHERE|RETURNING)\b|\s*$", re.IGNORECASE)
    stop = end.search(masked, m.end())
    if stop is None:
        return None
    text = body[m.end():stop.start()].strip()
    found = _TARGET.fullmatch(text)
    if found is None:
        return None
    ref = found.group("alias") or re.findall(_IDENT, found.group("name"))[-1]
    if ref.upper() in ("SET", "USING", "WHERE", "RETURNING"):
        return None
    return found.group("name"), ref


def answer_form(body: str, kind: str) -> str | None:
    """What is compared: a SELECT's rows, or the rows an UPDATE or DELETE would change (tableoid and ctid)."""
    if kind == "SELECT":
        return measured_form(body, kind)
    target = _target(body, kind)
    select = measured_form(body, kind)
    if target is None or select is None or not select.startswith("SELECT 1 FROM "):
        return None
    _, ref = target
    return f"SELECT DISTINCT {ref}.tableoid, {ref}.ctid" + select[len("SELECT 1"):]


def _section(body: str, start: str, ends: tuple[str, ...]) -> str:
    depth0 = _depth_zero_keywords(mask_sql(body))
    positions = [(p, w) for p, w in depth0]
    begin = next((p for p, w in positions if w == start), None)
    if begin is None:
        return ""
    begin += len(start)
    stop = min((p for p, w in positions if w in ends and p > begin), default=len(body))
    return " ".join(body[begin:stop].split())


def write_parts_differ(before: str, after: str, kind: str) -> str:
    """Why the written values of two UPDATEs (or the RETURNING lists of two writes) cannot be compared, or ''."""
    if kind == "UPDATE" and _section(before, "SET", ("FROM", "WHERE", "RETURNING")) != \
            _section(after, "SET", ("FROM", "WHERE", "RETURNING")):
        return "the SET lists differ, and Mirqab compares only which rows the statements change"
    if _section(before, "RETURNING", ()) != _section(after, "RETURNING", ()):
        return "the RETURNING lists differ, and Mirqab compares only which rows the statements change"
    return ""


def has_order_by(body: str) -> bool:
    """Whether the statement's own result is ordered (a top-level ORDER BY)."""
    try:
        tree = sqlglot.parse_one(_PARAM.sub(lambda m: f" :p{m.group(1)} ", body), read="postgres")
    except Exception:
        tree = None
    if tree is None:
        return bool(re.search(r"\bORDER\s+BY\b", mask_sql(body), re.IGNORECASE))
    return tree.args.get("order") is not None


# --- plans without their conditions ---------------------------------------------------------------------------


def _node_line(data: dict) -> str:
    text = data.get("Node Type", "?")
    if data.get("Index Name"):
        text += f" using {data['Index Name']}"
    if data.get("Relation Name"):
        text += f" on {data['Relation Name']}"
        if data.get("Alias") and data["Alias"] != data["Relation Name"]:
            text += f" {data['Alias']}"
    parts = []
    if data.get("Total Cost") is not None:
        parts.append(f"cost {fmt.num(float(data['Total Cost']))}")
    if data.get("Plan Rows") is not None:
        parts.append(f"estimated rows {fmt.num(float(data['Plan Rows']))}")
    if data.get("Actual Rows") is not None:
        parts.append(f"rows {fmt.num(float(data['Actual Rows']))}")
    if data.get("Actual Loops") is not None:
        parts.append(f"loops {fmt.num(float(data['Actual Loops']))}")
    blocks = float(data.get("Shared Hit Blocks") or 0) + float(data.get("Shared Read Blocks") or 0)
    if "Shared Hit Blocks" in data or "Shared Read Blocks" in data:
        parts.append(f"blocks {fmt.num(blocks)}")
    if data.get("Actual Total Time") is not None:
        parts.append(f"{fmt.ms(float(data['Actual Total Time']))}")
    return text + (f" ({', '.join(parts)})" if parts else "")


def plan_text(plan: dict) -> str:
    lines: list[str] = []

    def walk(node, depth: int) -> None:
        prefix = "  " * depth + ("-> " if depth else "")
        relationship = node.relationship
        label = f"{relationship}: " if relationship in ("SubPlan", "InitPlan") else ""
        lines.append(prefix + label + _node_line(node.data))
        for child in node.children:
            walk(child, depth + 1)

    walk(build_tree(plan), 0)
    return "\n".join(lines)


def outline(plan: dict) -> PlanOutline:
    root = build_tree(plan)
    scans = [ScanOutline(n.type, n.relation, n.data.get("Index Name")) for n in root.walk() if n.relation]
    cost = plan.get("Total Cost")
    return PlanOutline(root.type, None if cost is None else float(cost), scans,
                       list(dict.fromkeys(index_names(root))), plan_text(plan))


# --- the staging trial database ---------------------------------------------------------------------------------


def _single_count(statement: str) -> bool:
    try:
        tree = sqlglot.parse_one(_PARAM.sub(lambda m: f" :p{m.group(1)} ", statement), read="postgres")
    except Exception:
        return False
    if not isinstance(tree, exp.Select) or len(tree.expressions) != 1 or tree.args.get("group"):
        return False
    value = tree.expressions[0]
    while isinstance(value, exp.Alias | exp.Cast | exp.Paren):
        value = value.this
    return isinstance(value, exp.Count)


def _answer(db: T.TrialDatabase, before: str, after: str) -> dict:
    # A scalar count returns one row even when no underlying rows matched.
    zero = "mirqab_row::text = '(0)'" if _single_count(before) else "false"
    text = ANSWER_SQL.format(before=FINGERPRINT_SQL.format(statement=before, zero_count=zero),
                             after=FINGERPRINT_SQL.format(statement=after, zero_count="false"))
    rows = db.sample(text)
    if not rows:
        raise T.TrialError("the comparison returned no row")
    return rows[0]


def compare_answers(db: T.TrialDatabase, before: str, after: str, ordered: bool, answer_set: AnswerSet) -> None:
    """Run both (with sample values applied) in one READ ONLY statement on the trial database and compare their
    results as multisets of rows (and their order when `ordered`). Rows are compared by their text form, column by
    column in order; column names are not compared."""
    try:
        row = _answer(db, before, after)
    except T.TrialTimeout:
        answer_set.reason = (f"timed out on the trial database (statement timeout "
                             f"{db.settings.statement_timeout_ms:,} ms)")
        return
    except (T.TrialError, SourceError, UnsafeQueryError) as exc:
        condition = exc.condition if isinstance(exc, T.TrialError) else ""
        answer_set.reason = f"failed on the trial database with the sample values ({condition or 'error'})"
        return
    answer_set.rows_before, answer_set.rows_after = int(row["rows_before"] or 0), int(row["rows_after"] or 0)
    answer_set.zero_count = bool(row.get("zero_count"))
    same = answer_set.rows_before == answer_set.rows_after and row["unordered_before"] == row["unordered_after"]
    answer_set.order_checked = ordered
    if ordered and same:
        answer_set.order_matches = row["ordered_before"] == row["ordered_after"]
    if not same:
        answer_set.equivalent = False
        answer_set.reason = (f"{fmt.count(answer_set.rows_before, 'row')} from the original, "
                             f"{fmt.count(answer_set.rows_after, 'row')} from the rewritten statement"
                             if answer_set.rows_before != answer_set.rows_after else
                             f"both return {fmt.count(answer_set.rows_before, 'row')}, but not the same rows")
    elif ordered and not answer_set.order_matches:
        answer_set.equivalent = False
        answer_set.reason = "the same rows in a different order (the original has ORDER BY)"
    else:
        answer_set.equivalent = True
        answer_set.reason = ("both return no rows" if answer_set.rows_before == 0 else
                             f"the same {fmt.count(answer_set.rows_before, 'row')}"
                             + (" in the same order" if ordered else ""))


def overall_equivalence(sets: list[AnswerSet]) -> tuple[bool | None, str]:
    tested = [s for s in sets if s.equivalent is not None]
    if not tested:
        return None, sets[0].reason if sets else "no sample values"
    if any(s.equivalent is False for s in tested):
        failed = next(s for s in tested if s.equivalent is False)
        return False, f"with {failed.description}: {failed.reason}"
    if len(tested) != len(sets):
        return None, next(s.reason for s in sets if s.equivalent is None)
    if all(not s.has_matches for s in tested) and any(s.zero_count for s in tested):
        return None, "every sampled count was zero, so the comparison covered no matching rows"
    if all(s.rows_before == 0 for s in tested):
        return None, "every set of sample values returned no rows from either statement, so the results cannot be " \
                     "told apart"
    return True, (f"the same results with {fmt.plural(len(tested), 'set')} of sample values"
                  if len(tested) > 1 else f"the same results with {tested[0].description}")


def _staging_samples(db: T.TrialDatabase, before: str, after: str, types: dict,
                     rows_per_call: float | None) -> list[tuple[str, T.Samples]]:
    """The sample-value sets to compare with, from the trial database's statistics: the trial's own (most common
    values, joint where columns are compared together), then the middle histogram bounds when they differ."""
    out = []
    first = T.sample_values(db, before, types, rows_per_call)
    _fill_from(db, first, after, types, rows_per_call)
    out.append(("most_common", first))
    second = T.sample_values(db, before, types, rows_per_call, joint=False, prefer="histogram")
    _fill_from(db, second, after, types, rows_per_call, prefer="histogram")
    if not second.missing and second.values != first.values:
        out.append(("histogram", second))
    return out


def _fill_from(db, samples: T.Samples, after: str, types: dict, rows_per_call: float | None,
               prefer: str = "common") -> None:
    """Values for parameters only the rewritten statement's SELECT form uses (an UPDATE's SET parameter moved into
    its WHERE, for example)."""
    needed = [n for n in parameters(after) if n not in samples.values]
    if not needed:
        return
    extra = T.sample_values(db, after, types, rows_per_call, joint=False, prefer=prefer)
    for n in needed:
        if n in extra.values:
            samples.values[n] = extra.values[n]
            if n in samples.missing:
                samples.missing.remove(n)
        elif n not in samples.missing:
            samples.missing.append(n)
            if n in extra.missing_columns:
                samples.missing_columns[n] = extra.missing_columns[n]
    samples.missing.sort()


def _describe(kind: str, samples: T.Samples) -> str:
    if kind == "observed":
        return "a bounded sample of matching column values from staging rows"
    if kind == "histogram":
        return "the middle histogram bounds on the trial database"
    return samples.describe() or "no sample values (the statements have no parameters)"


def _side(measurement, outputs: list[dict]) -> SideMeasurement:
    return SideMeasurement(measurement.blocks, measurement.ms, measurement.runs, measurement.timed_out,
                           outline(outputs[-1]["Plan"]) if outputs else None)


def run_staging(c: Comparison, cfg: Config, source: Source, before_body: str, after_body: str, kind: str,
                rows_per_call: float | None, say: Progress) -> None:
    eq, staging = c.equivalence, c.staging
    eq.compares = "rows" if kind == "SELECT" else "target_rows"
    if not cfg.trial_configured():
        staging.reason = eq.reason = cfg.trial_refusal() or "the staging trial is not configured"
        return
    staging.host = T.describe_host(cfg.trial_dsn)
    hidden = cfg.secrets()
    try:
        db = T.open_trial(cfg.trial_dsn, cfg.trial)
    except Exception as exc:
        staging.reason = eq.reason = redact(str(exc) or type(exc).__name__, hidden)
        return
    try:
        _staging(c, db, source, before_body, after_body, kind, rows_per_call, say)
    except Exception as exc:
        staging.reason = staging.reason or redact(str(exc) or type(exc).__name__, hidden)
        if eq.equivalent is None and not eq.reason:
            eq.reason = staging.reason
    finally:
        try:
            db.close()
        except Exception:
            pass


def _staging(c: Comparison, db: T.TrialDatabase, source: Source, before_body: str, after_body: str, kind: str,
             rows_per_call: float | None, say: Progress) -> None:
    eq, staging = c.equivalence, c.staging
    check = T.compare_instances(source, db)
    if check.problem:
        staging.reason = eq.reason = check.problem
        return
    server = db.query(T.SERVER_SQL)[0]
    staging.database = str(server["database"])
    before_select, after_select = measured_form(before_body, kind), measured_form(after_body, kind)
    if before_select is None or after_select is None:
        which = "original" if before_select is None else "rewritten"
        staging.reason = eq.reason = f"the {which} {kind} cannot be turned into a read-only SELECT"
        return
    tables = analyze_sql(before_select).tables + analyze_sql(after_select).tables
    types = collect.columns(db, tables)
    sets = _staging_samples(db, before_select, after_select, types, rows_per_call)
    original = sets[0][1]
    sets = [(k, s) for k, s in sets if not s.missing]
    if not sets:
        sets = [("observed", s) for s in T.comparison_samples(db, before_select, types, original)]
        if not sets:
            staging.reason = eq.reason = fmt.missing_samples(original.missing, original.missing_columns,
                                                            original.unanalyzed)
            return
    timed_kind, timed = sets[0]
    before_answer, after_answer = answer_form(before_body, kind), answer_form(after_body, kind)
    write_note = write_parts_differ(before_body, after_body, kind) if kind != "SELECT" else ""
    if kind != "SELECT":
        c.not_tested.append(f"What the {kind} writes: Mirqab compares which rows of the target table it changes, not "
                            "the values it sets.")
        if analyze_sql(before_body).target != analyze_sql(after_body).target:
            eq.equivalent, eq.reason = False, "the rewritten statement changes a different table"
    if before_answer is None or after_answer is None:
        eq.reason = eq.reason or f"the target rows of the {kind} cannot be selected"
    elif eq.equivalent is None:
        eq.ordered = kind == "SELECT" and has_order_by(before_body)
        say("Comparing the results on the trial database…")

        def check(set_kind: str, samples: T.Samples) -> None:
            answer_set = AnswerSet(set_kind, _describe(set_kind, samples))
            compare_answers(db, apply_values(before_answer, samples.values), apply_values(after_answer, samples.values),
                            eq.ordered, answer_set)
            eq.sets.append(answer_set)

        for set_kind, samples in sets:
            check(set_kind, samples)
        if not original.missing and all(s.equivalent and not s.has_matches for s in eq.sets):
            for sample in T.comparison_samples(db, before_select, types, original):
                if any(sample.values == s.values for _, s in sets):
                    continue
                sets.append(("observed", sample))
                check("observed", sample)
        for pair, answer in zip(sets, eq.sets, strict=True):
            if answer.equivalent and answer.has_matches:
                timed_kind, timed = pair
                break
        eq.equivalent, eq.reason = overall_equivalence(eq.sets)
        if eq.equivalent and write_note:
            eq.equivalent, eq.reason = None, f"the same rows change, but {write_note}"
    if eq.equivalent is not True:
        staging.reason = eq.reason
        return
    staging.sample_values = _describe(timed_kind, timed)
    if len(sets) == 1:
        c.not_tested.append("A second set of sample values: the trial database's statistics give no other values "
                            "for these parameters.")
    runs = max(1, db.settings.runs)
    say(f"Measuring both statements on {staging.database}, {fmt.plural(runs, 'run')} each after one warm-up…")
    measured = []
    for text in (before_select, after_select):
        try:
            measurement, outputs = T.measure_plans(db, apply_values(text, timed.values), runs)
        except T.TrialError as exc:
            staging.reason = f"staging measurement failed ({exc.condition or 'error'})"
            return
        measured.append(_side(measurement, outputs))
    staging.before, staging.after = measured
    staging.runs, staging.measured = runs, True


# --- the reviewed database ----------------------------------------------------------------------------------------


class _SourceStatistics:
    """`trial.sample_values` reads pg_stats through this on the reviewed database; it never reads table rows."""

    def __init__(self, source: Source):
        self.source = source

    def render(self, statement) -> str:
        return statement if isinstance(statement, str) else statement.as_string(None)

    def query(self, statement: str | psql.Composable) -> list[dict]:
        return self.source.query(self.render(statement))

    def sample(self, statement) -> list[dict]:
        raise SourceError("Mirqab reads no table rows on the reviewed database")


def production_samples(source: Source, before_select: str, after_select: str, types: dict,
                       rows_per_call: float | None) -> T.Samples:
    stats = _SourceStatistics(source)
    samples = T.sample_values(stats, before_select, types, rows_per_call, joint=False)
    _fill_from(stats, samples, after_select, types, rows_per_call)
    return samples


def _plan_of(source: Source, text: str) -> tuple[dict | None, str]:
    result = collect._explain(source, collect.EXPLAIN_PLAIN + text)
    return result.plan, result.error


def run_production_plans(c: Comparison, source: Source, info, bodies: tuple[str, str], selects: tuple[str, str],
                         kind: str, types: dict, rows_per_call: float | None, samples: T.Samples | None) -> None:
    plans = c.production_plan
    generic = collect.uses_generic_plan(source, info)
    use_samples = not generic and samples is not None and not samples.missing
    plans.method = PLAN_GENERIC if generic else PLAN_SAMPLE_VALUES if use_samples else PLAN_PLACEHOLDERS
    found, errors = [], []
    for body, select in zip(bodies, selects, strict=True):
        if use_samples:
            plan, error = _plan_of(source, apply_values(body, samples.values))
            if plan is None and kind != "SELECT" and select is not None and collect._privilege_error(error):
                plan, error = _plan_of(source, apply_values(select, samples.values))
        else:
            result = collect.plan_statement(source, info, renumber_params(body), types, rows_per_call)
            plan, error = result.plan, result.error
        found.append(outline(plan) if plan is not None else None)
        errors.append(error)
    plans.before, plans.after = found
    if plans.before is None or plans.after is None:
        which, error = ("original", errors[0]) if plans.before is None else ("rewritten", errors[1])
        plans.reason = f"the {which} statement could not be planned on production"
        if error and not use_samples:
            plans.reason += f" ({error})"


def _measured(rows: list[dict]) -> SideMeasurement:
    output = T._explain_output(rows)
    plan = output["Plan"]
    blocks = float(plan.get("Shared Hit Blocks") or 0) + float(plan.get("Shared Read Blocks") or 0)
    return SideMeasurement(blocks, float(output.get("Execution Time") or 0.0), 1, False, outline(plan))


def production_run_reason(c: Comparison, settings: CompareSettings, kinds: tuple[str, str],
                          samples: T.Samples | None) -> str:
    """Why the statements do not run on production, or '' when they may."""
    if kinds != ("SELECT", "SELECT"):
        kind = kinds[0] if kinds[0] != "SELECT" else kinds[1]
        return f"only a plain SELECT runs on production, and this is {'an' if kind[0] in 'AEIOU' else 'a'} {kind}"
    if c.equivalence.equivalent is False:
        return "the statements do not give the same answer on staging"
    if c.staging.host and c.equivalence.equivalent is None:
        return "the staging comparison could not establish matching results"
    if c.production_mean_ms is None:
        return f"the original's production mean time is not known (queryid {c.queryid} is not in pg_stat_statements)"
    if c.production_mean_ms > settings.max_production_mean_ms:
        return (f"the original takes {fmt.ms(c.production_mean_ms)} per call on production, more than the "
                f"{fmt.ms(settings.max_production_mean_ms)} ceiling (max_production_mean_ms)")
    before, after = c.production_plan.before, c.production_plan.after
    if before is None or after is None or before.cost is None or after.cost is None:
        return "the production plans could not be read, so the rewritten statement's cost cannot be bounded"
    if after.cost > settings.max_cost_ratio * before.cost:
        return (f"the production planner estimates the rewritten statement at {fmt.num(after.cost)}, more than "
                f"{fmt.num(settings.max_cost_ratio)}× the original's {fmt.num(before.cost)} (max_cost_ratio)")
    if samples is None or samples.missing:
        missing = samples.missing if samples is not None else []
        names = fmt.and_([f"${n}" for n in missing]) if missing else "the parameters"
        return f"no sample value for {names} in production's statistics"
    return ""


def run_production(c: Comparison, source: Source, settings: CompareSettings, enabled: bool,
                   selects: tuple[str, str], kinds: tuple[str, str], samples: T.Samples | None,
                   say: Progress) -> None:
    run = c.production_run
    if not enabled:
        run.status, run.reason = RUN_OFF, "turned off"
        return
    reason = source.measured_run_refusal or production_run_reason(c, settings, kinds, samples)
    if reason:
        run.status, run.reason = RUN_SKIPPED, reason
        return
    texts = [apply_values(s, samples.values) for s in selects]
    names = list(dict.fromkeys(unknown_functions(texts[0]) + unknown_functions(texts[1])))
    approved = approved_functions(source, names)
    for label, text in zip(("original", "rewritten"), texts, strict=True):
        try:
            check_production_select(text, approved)
        except UnsafeQueryError as exc:
            run.status, run.reason = RUN_SKIPPED, f"the {label} statement: {exc}"
            return
    say("Running each statement once on production with EXPLAIN (ANALYZE, BUFFERS)…")
    measured = []
    for label, text in zip(("original", "rewritten"), texts, strict=True):
        try:
            measured.append(_measured(source.query_measured(MEASURED_PREFIX + text, approved,
                                                            settings.production_timeout_ms)))
        except UnsafeQueryError as exc:
            run.status, run.reason = RUN_SKIPPED, f"the {label} statement: {exc}"
            return
        except (SourceError, T.TrialError, ValueError) as exc:
            timed_out = "statement timeout" in str(exc).lower()
            run.status = RUN_FAILED
            run.reason = (f"the {label} statement timed out on production after "
                          f"{settings.production_timeout_ms:,} ms" if timed_out else
                          f"the {label} statement failed on production with the sample values")
            run.before = measured[0] if measured else None
            if measured and timed_out:
                run.after = SideMeasurement(runs=1, timed_out=True)
            return
    run.status, (run.before, run.after) = RUN_MEASURED, measured


# --- the verdict -----------------------------------------------------------------------------------------------


def _clearly_worse(before: float | None, after: float | None, floor: float) -> bool:
    return (before is not None and after is not None and after >= SLOWER_FACTOR * before
            and after - before >= floor)


def slower_figures(c: Comparison, settings: CompareSettings) -> list[str]:
    """The measured figures that got clearly worse, the production run first. Each is at least SLOWER_FACTOR times the
    original's, and higher by at least TRIAL_CHEAP_LIMIT blocks or SLOWER_MIN_MS ms."""
    found = []
    before, after = c.production_run.before, c.production_run.after
    if before is not None and after is not None:
        if after.timed_out:
            if _clearly_worse(before.ms, settings.production_timeout_ms, SLOWER_MIN_MS):
                found.append(f"the rewritten statement timed out on production after "
                             f"{settings.production_timeout_ms:,} ms (the original took {fmt.ms(before.ms)})")
        else:
            if _clearly_worse(before.blocks, after.blocks, TRIAL_CHEAP_LIMIT):
                found.append(f"production run blocks per call rise {fmt.num(before.blocks)} → {fmt.num(after.blocks)}")
            if _clearly_worse(before.ms, after.ms, SLOWER_MIN_MS):
                found.append(f"production run time per call rises {fmt.ms(before.ms)} → {fmt.ms(after.ms)}")
    before, after = c.staging.before, c.staging.after
    if before is not None and after is not None and _clearly_worse(before.ms, after.ms, SLOWER_MIN_MS):
        found.append(f"staging time per call rises {fmt.ms(before.ms)} → {fmt.ms(after.ms)}")
    return found


def judge(c: Comparison, settings: CompareSettings) -> tuple[str, str]:
    eq = c.equivalence
    if eq.equivalent is False:
        return COMPARE_NOT_EQUIVALENT, ("Not equivalent: the rewritten statement does not give the same answer "
                                        f"({eq.reason}).")
    if eq.equivalent is None:
        return COMPARE_UNTESTED, f"Untested: Mirqab could not show that both give the same answer ({eq.reason})."
    s = c.staging
    if not s.measured or s.before is None or s.after is None:
        return COMPARE_UNTESTED, ("Untested: not measured on the staging trial database "
                                  f"({s.reason or 'no measurement'}).")
    plans = c.production_plan
    if plans.before is None or plans.after is None or plans.before.cost is None or plans.after.cost is None:
        return COMPARE_UNTESTED, f"Untested: no production plan to compare ({plans.reason or 'not planned'})."
    b, a = s.before, s.after
    cost = f"production estimated cost {fmt.num(plans.before.cost)} → {fmt.num(plans.after.cost)}"
    cost_rises = plans.after.cost > plans.before.cost
    if a.timed_out:
        return COMPARE_NOT_IMPROVED, "Not improved: the rewritten statement timed out on staging."
    if b.timed_out:
        blocks = f"the original timed out on staging and the rewritten one reads {fmt.count(a.blocks or 0, 'block')}"
        fell = True
    else:
        before_blocks, after_blocks = b.blocks or 0.0, a.blocks or 0.0
        change = fmt.change_pct(before_blocks, after_blocks)
        blocks = (f"staging blocks per call {fmt.num(before_blocks)} → {fmt.num(after_blocks)}"
                  + (f" ({change})" if change else ""))
        cheap = before_blocks < TRIAL_CHEAP_LIMIT and after_blocks < TRIAL_CHEAP_LIMIT
        fell = (not cheap and before_blocks > 0
                and after_blocks <= before_blocks * (1 - settings.min_block_reduction_pct / 100))
        if cheap:
            blocks += "; both are under 10 blocks, so staging cannot show a difference"
    same = eq.reason[:1].upper() + eq.reason[1:]
    slower = slower_figures(c, settings)
    if fell and not cost_rises and not slower:
        return COMPARE_IMPROVED, f"Improved: {same}; {blocks}; {cost}."
    why = []
    if not fell:
        why.append(f"blocks per call must fall by at least {fmt.num(settings.min_block_reduction_pct)}%")
    if cost_rises:
        why.append("the production estimated cost rises")
    why += slower
    return COMPARE_NOT_IMPROVED, f"Not improved: {blocks}; {cost}; {fmt.and_(why)}."


# --- the whole comparison ---------------------------------------------------------------------------------------


def compare(cfg: Config, source: Source, queryid: str, after_sql: str, before_sql: str | None = None, *,
            production_analyze: bool | None = None, progress: Progress | None = None) -> Comparison:
    """Compare `after_sql` with the statement `queryid` names (or `before_sql`). Raises CompareError when the input
    cannot be compared and SourceError when the reviewed database cannot be read."""
    say = progress or (lambda message: None)
    queryid = str(queryid).strip()
    if not _QUERYID.fullmatch(queryid):
        raise CompareError(f"{queryid!r} is not a pg_stat_statements queryid (an integer)")
    after_body = statement_body(after_sql)
    if not after_body:
        raise CompareError("the rewritten statement is empty")
    info = collect.server_info(source)
    stat = production_statement(source, info, queryid) if info.has_pss else None
    if before_sql is None:
        if stat is None:
            where = "pg_stat_statements" if info.has_pss else "pg_stat_statements (the extension is not installed)"
            raise CompareError(f"queryid {queryid} is not in {where} on {info.database}; pass the original with "
                               "--before")
        before_text, origin = stat.query, "pg_stat_statements"
    else:
        before_text, origin = before_sql, "file"
    before_body = statement_body(before_text)
    if not before_body:
        raise CompareError("the original statement is empty")
    before_params, after_params = parameters(before_body), parameters(after_body)
    extra = [n for n in after_params if n not in before_params]
    if extra:
        names = fmt.and_([f"${n}" for n in extra])
        raise CompareError(f"the rewritten statement uses {names}, which the original does not have. A $n in the "
                           "rewritten statement must mean the same value as $n in the original; it may leave some "
                           "out, but not add or renumber them")
    kinds = (analyze_sql(before_body).kind, analyze_sql(after_body).kind)
    if kinds[0] not in COMPARABLE_KINDS:
        raise CompareError(f"only SELECT, UPDATE and DELETE statements can be compared; the original is {kinds[0]}")
    if kinds[1] != kinds[0]:
        raise CompareError(f"the original is {kinds[0]} and the rewritten statement {kinds[1]}; both must be the "
                           "same kind of statement")
    kind = kinds[0]
    c = Comparison(queryid=queryid, database=info.database, source_name=source.name, server_version=info.version,
                   generated_at=datetime.now(UTC),
                   before=CompareStatement(before_body, kind, origin, before_params),
                   after=CompareStatement(after_body, kind, "file", after_params),
                   production_mean_ms=stat.mean_ms if stat else None, production_calls=stat.calls if stat else None)
    if stat is None:
        c.not_tested.append(f"Production statistics of the original: queryid {queryid} is not in "
                            "pg_stat_statements.")
    rows_per_call = stat.rows_per_call if stat else None
    run_staging(c, cfg, source, before_body, after_body, kind, rows_per_call, say)
    if c.equivalence.equivalent is None:
        c.not_tested.append(f"Same answer: {c.equivalence.reason}.")
    if not c.staging.measured:
        c.not_tested.append(f"Staging measurement: {c.staging.reason or 'not measured'}.")
    selects = (measured_form(before_body, kind), measured_form(after_body, kind))
    tables = analyze_sql(before_body).tables + analyze_sql(after_body).tables
    try:
        types = collect.columns(source, tables)
        samples = production_samples(source, selects[0], selects[1], types, rows_per_call) \
            if selects[0] is not None and selects[1] is not None else None
    except SourceError:
        types, samples = {}, None
    say("Planning both statements on production…")
    run_production_plans(c, source, info, (before_body, after_body), selects, kind, types, rows_per_call, samples)
    enabled = cfg.compare.production_analyze if production_analyze is None else production_analyze
    run_production(c, source, cfg.compare, enabled, selects, kinds, samples, say)
    if c.production_run.status != RUN_MEASURED:
        c.not_tested.append(f"Production run: {c.production_run.reason}.")
    if c.production_plan.method != PLAN_GENERIC:
        c.not_tested.append("Production generic plans: this source cannot plan $n as parameters, so the production "
                            "plans use " + ("production sample values." if c.production_plan.method ==
                                            PLAN_SAMPLE_VALUES else "placeholder values."))
    c.verdict, c.sentence = judge(c, cfg.compare)
    return c
