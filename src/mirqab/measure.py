"""Measured runs of a review's findings (`[review] measure_findings`).

For each selected finding, in rank order and at most once per review, Mirqab runs `EXPLAIN (ANALYZE, BUFFERS, FORMAT
JSON)` of its plain SELECT once on the reviewed database through `Source.query_measured`: the guard of
`mirqab.production_run`, a READ ONLY transaction with `SET LOCAL statement_timeout`, rolled back. Parameter values come
from the reviewed database's pg_stats (never from table rows), as for `mirqab compare`. Nothing else is executed. A
skip, timeout or error is recorded on the finding and never stops the review or the other findings.
"""

from mirqab import fmt
from mirqab import trial as T
from mirqab.analyze import measured as M
from mirqab.analyze.params import apply_values
from mirqab.analyze.plans import build_tree
from mirqab.analyze.statements import MANUAL_EXPLAIN_ADVICE, MEASURED_HEADLINE
from mirqab.compare import measured_form, production_samples, statement_body
from mirqab.config import MEASURE_ALL, MEASURE_OFF, MEASURE_UNEXPLAINED, ReviewSettings
from mirqab.models import (
    PLACEHOLDER_PLAN,
    RUN_FAILED,
    RUN_MEASURED,
    RUN_SKIPPED,
    Finding,
    MeasuredRun,
    Review,
)
from mirqab.production_run import MEASURED_PREFIX, approved_functions, check_production_select, unknown_functions
from mirqab.sources.base import Source, SourceError, UnsafeQueryError

# Rules that propose nothing because no pattern matched the plan.
UNEXPLAINED_RULES = ("heavy_read", "review_manually")
UNTYPICAL_RATIO = 2.0
CAVEAT = "One run with one set of parameter values sampled from production's statistics, not the statement's average"


def selected(f: Finding, mode: str) -> bool:
    return mode == MEASURE_ALL or (mode == MEASURE_UNEXPLAINED and f.diagnosis in UNEXPLAINED_RULES)


def run(review: Review, source: Source, settings: ReviewSettings, column_types: dict | None = None) -> None:
    """Measure the findings `settings.measure_findings` selects and record the result on each."""
    if settings.measure_findings == MEASURE_OFF or review.stopped:
        return
    for f in review.findings:
        if not selected(f, settings.measure_findings):
            continue
        try:
            f.measured = measure(f, source, settings, column_types or {})
        except Exception as exc:  # a measured run must never fail the review
            f.measured = MeasuredRun(RUN_FAILED, f"Mirqab could not read the result ({type(exc).__name__})")
        describe(f)


def _skipped(reason: str) -> MeasuredRun:
    return MeasuredRun(RUN_SKIPPED, reason)


def sample_text(samples: T.Samples) -> str:
    if not samples.sampled:
        return "no values from statistics were needed"
    kinds = "most common values and histogram bounds" if samples.from_histogram else "most common values"
    return f"{kinds} from production's pg_stats"


def missing_text(samples: T.Samples) -> str:
    groups: dict[str, list[str]] = {}
    for n in samples.missing:
        groups.setdefault(samples.missing_columns.get(n, ""), []).append(f"${n}")
    names = [fmt.and_(params) + (f" ({column})" if column else "") for column, params in groups.items()]
    text = f"no sample value for {fmt.and_(names)} in production's statistics"
    if samples.unanalyzed:
        verb = "has" if len(samples.unanalyzed) == 1 else "have"
        text += f"; {fmt.and_(list(samples.unanalyzed))} {verb} no statistics on production"
    return text


def measure(f: Finding, source: Source, settings: ReviewSettings, column_types: dict) -> MeasuredRun:
    if source.measured_run_refusal:
        return _skipped(source.measured_run_refusal)
    if f.kind != "SELECT":
        return _skipped(f"only a plain SELECT runs on production, and this is {M.article(f.kind)} {f.kind}")
    select = measured_form(statement_body(f.statement.query), "SELECT")
    if select is None:
        return _skipped("the statement cannot be run as one read-only SELECT")
    mean = f.statement.mean_ms
    if mean > settings.measure_max_mean_ms:
        return _skipped(f"takes {fmt.ms(mean)} per call, above the {fmt.ms(settings.measure_max_mean_ms)} ceiling of "
                        "measure_max_mean_ms")
    try:
        samples = production_samples(source, select, select, column_types, f.statement.rows_per_call)
    except SourceError:
        return _skipped("production's statistics could not be read for sample values")
    if samples.missing:
        return _skipped(missing_text(samples))
    text = apply_values(select, samples.values)
    approved = approved_functions(source, unknown_functions(text))
    try:
        check_production_select(text, approved)
        rows = source.query_measured(MEASURED_PREFIX + text, approved, settings.measure_timeout_ms)
    except UnsafeQueryError as exc:
        return _skipped(f"the guard refused it: {exc}")
    except SourceError as exc:
        if "statement timeout" in str(exc).lower():
            return MeasuredRun(RUN_FAILED, f"timed out on production after {settings.measure_timeout_ms:,} ms",
                               sample_text(samples))
        return MeasuredRun(RUN_FAILED, "failed on production with the sample values", sample_text(samples))
    try:
        output = T._explain_output(rows)
    except (T.TrialError, ValueError):
        return MeasuredRun(RUN_FAILED, "the measured plan could not be read", sample_text(samples))
    return analyse(output, f, sample_text(samples))


def planned_words(f: Finding) -> str:
    return "plan with placeholder values" if f.plan_note.startswith(PLACEHOLDER_PLAN) else "generic plan"


def analyse(output: dict, f: Finding, samples: str = "") -> MeasuredRun:
    """The measured result of one `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` output for finding `f`."""
    plan = output["Plan"]
    root = build_tree(plan)
    t = M.totals(output)
    nodes = M.breakdown(root)
    found = M.disagreements(f.generic_plan, plan, planned_words(f), f.diagnosed_table, f.diagnosis)
    rule_ok, candidate_ok = M.support(f.diagnosis, f.diagnosed_table, f.generic_plan, found,
                                      bool(f.candidate_index))
    return MeasuredRun(RUN_MEASURED, sample_values=samples, ms=t.ms, blocks=t.blocks, blocks_read=t.blocks_read,
                       io_ms=t.io_ms, rows=t.rows, temp_blocks=t.temp_blocks, top_node=root.type or None,
                       nodes=M.top_nodes(nodes), observations=M.observations(root, nodes, t), disagreements=found,
                       rule_supported=rule_ok, candidate_supported=candidate_ok)


def caveat(m: MeasuredRun, f: Finding) -> str:
    s = f.statement
    if m.blocks is not None:
        measured, average = m.blocks, s.blocks_per_call
        text = (f"{CAVEAT}: this run read {fmt.count(m.blocks, 'block')} against an average of "
                f"{fmt.num(s.blocks_per_call)} per call.")
    elif m.ms is not None:
        measured, average = m.ms, s.mean_ms
        text = f"{CAVEAT}: this run took {fmt.ms(m.ms)} against an average of {fmt.ms(s.mean_ms)} per call."
    else:
        return f"{CAVEAT}."
    if average > 0 and measured >= UNTYPICAL_RATIO * average:
        text += f" That is {fmt.num(measured / average)} times the average, so these values are not typical."
    elif average > 0 and measured <= average / UNTYPICAL_RATIO:
        text += " That is under half the average, so these values are not typical."
    return text


def summary(m: MeasuredRun) -> str:
    """One line for the Slack summary: the strongest thing the run showed, or why it did not run."""
    if m.status == RUN_SKIPPED:
        return f"skipped ({m.reason})."
    if m.status == RUN_FAILED:
        return f"failed ({m.reason})."
    if m.rule_supported is False:
        d = m.disagreements[0]
        text = d.sentence.rstrip(".")
        if d.table and d.measured != "not read":
            text = f"With sampled values the planner reads {d.table} with {d.measured}, not {d.planned}"
        if m.candidate_supported is False:
            text += "; the candidate index is not supported"
        return text + "."
    if m.observations:
        text = m.observations[0].short
        return text[:1].upper() + text[1:]
    if m.blocks is not None:
        text = f"One run read {fmt.count(m.blocks, 'block')}" + (f" in {fmt.ms(m.ms)}" if m.ms is not None else "")
    else:
        text = f"One run took {fmt.ms(m.ms)}" if m.ms is not None else "One run"
    return text + "; no pattern stood out."


def describe(f: Finding) -> None:
    """Fill in the measured result's summary and caveat, and replace a heavy_read finding's advice to run EXPLAIN
    (ANALYZE, BUFFERS) by hand with what the run found."""
    m = f.measured
    if m is None:
        return
    m.summary = summary(m)
    if m.status != RUN_MEASURED:
        return
    m.caveat = caveat(m, f)
    if f.diagnosis == "heavy_read" and MANUAL_EXPLAIN_ADVICE in f.explanation:
        found = m.observations[0].sentence if m.observations else m.summary
        f.headline = MEASURED_HEADLINE
        f.explanation = f.explanation.replace(
            MANUAL_EXPLAIN_ADVICE, f"Mirqab ran it once on production with EXPLAIN (ANALYZE, BUFFERS) and sampled "
                                   f"values. {found}")
