"""The result of `mirqab compare` as a JSON document (docs/compare.schema.json) and as Markdown for a pull request."""

from pathlib import Path
from typing import Any

from mirqab import __version__, fmt
from mirqab.export import SCHEMA_VERSION, _iso, _num
from mirqab.models import (
    PLAN_GENERIC,
    PLAN_SAMPLE_VALUES,
    RUN_FAILED,
    RUN_MEASURED,
    RUN_OFF,
    AnswerSet,
    CompareStatement,
    Comparison,
    PlanOutline,
    SideMeasurement,
)

VERDICT_TITLES = {"improved": "Improved", "not_improved": "Not improved", "not_equivalent": "Not equivalent",
                  "untested": "Untested"}
PLAN_METHODS = {PLAN_GENERIC: "generic plans (no values)", PLAN_SAMPLE_VALUES: "plans with production sample values",
                "placeholders": "plans with placeholder values"}


def _plan(p: PlanOutline | None) -> dict | None:
    if p is None:
        return None
    return {"top_node": p.top_node, "cost": _num(p.cost),
            "scans": [{"node": s.node, "relation": s.relation, "index": s.index} for s in p.scans],
            "indexes": list(p.indexes), "text": p.text}


def _side(m: SideMeasurement | None) -> dict | None:
    if m is None:
        return None
    return {"blocks_per_call": _num(m.blocks), "ms_per_call": _num(m.ms), "runs": m.runs, "timed_out": m.timed_out,
            "plan": _plan(m.plan)}


def _statement(s: CompareStatement) -> dict:
    return {"sql": s.sql, "kind": s.kind, "origin": s.origin, "parameters": list(s.parameters)}


def _set(s: AnswerSet) -> dict:
    return {"kind": s.kind, "description": s.description, "equivalent": s.equivalent, "rows_before": s.rows_before,
            "rows_after": s.rows_after, "order_checked": s.order_checked, "order_matches": s.order_matches,
            "reason": s.reason or None}


def comparison_to_dict(c: Comparison) -> dict[str, Any]:
    """The comparison as plain JSON types. It holds no secrets and no sample values."""
    eq, staging, plans, run = c.equivalence, c.staging, c.production_plan, c.production_run
    return {
        "schema": SCHEMA_VERSION,
        "kind": "compare",
        "mirqab_version": __version__,
        "database": c.database,
        "source": c.source_name,
        "server_version": c.server_version,
        "generated_at": _iso(c.generated_at),
        "queryid": c.queryid,
        "verdict": c.verdict,
        "sentence": c.sentence,
        "before": _statement(c.before),
        "after": _statement(c.after),
        "production": {"mean_ms": _num(c.production_mean_ms), "calls": c.production_calls},
        "equivalence": {"equivalent": eq.equivalent, "reason": eq.reason or None, "compares": eq.compares,
                        "ordered": eq.ordered, "sets": [_set(s) for s in eq.sets]},
        "staging": {"measured": staging.measured, "reason": staging.reason or None,
                    "database": staging.database or None, "host": staging.host or None, "runs": staging.runs,
                    "sample_values": staging.sample_values or None, "before": _side(staging.before),
                    "after": _side(staging.after)},
        "production_plan": {"method": plans.method or None, "reason": plans.reason or None,
                            "before": _plan(plans.before), "after": _plan(plans.after)},
        "production_run": {"status": run.status, "reason": run.reason or None, "before": _side(run.before),
                           "after": _side(run.after)},
        "not_tested": list(c.not_tested),
        "report_path": c.report_path,
    }


def _blocks(m: SideMeasurement | None) -> str:
    if m is None:
        return "—"
    if m.timed_out:
        return "timed out"
    return fmt.num(m.blocks) if m.blocks is not None else "—"


def _time(m: SideMeasurement | None) -> str:
    if m is None or m.timed_out or m.ms is None:
        return "timed out" if m is not None and m.timed_out else "—"
    return fmt.ms(m.ms)


def _cost(p: PlanOutline | None) -> str:
    return fmt.num(p.cost) if p is not None and p.cost is not None else "—"


def _fence(sql: str) -> str:
    fence = "```"
    while fence in sql:
        fence += "`"
    return f"{fence}sql\n{sql}\n{fence}"


def _answer_word(value: bool | None) -> str:
    return {True: "yes", False: "no", None: "unknown"}[value]


def _set_result(s: AnswerSet) -> str:
    if s.equivalent is None:
        return f"not compared: {s.reason}" if s.reason else "not compared"
    return ("same" if s.equivalent else "different") + (f": {s.reason}" if s.reason else "")


def _details(title: str, text: str) -> list[str]:
    return [f"<details><summary>{title}</summary>", "", "```", text, "```", "", "</details>", ""]


def _run_sentence(c: Comparison) -> str:
    run = c.production_run
    if run.status == RUN_MEASURED:
        return "Production run: each statement ran once with EXPLAIN (ANALYZE, BUFFERS) and production sample values."
    if run.status == RUN_OFF:
        return "Production run: turned off."
    word = "failed" if run.status == RUN_FAILED else "skipped"
    return f"Production run: {word}, {run.reason}."


def render_comparison(c: Comparison) -> str:
    """Markdown for a pull request description: the statements, the verdict, the numbers, the plans and what was not
    tested. Sample values are described by kind, never printed."""
    eq, staging, plans, run = c.equivalence, c.staging, c.production_plan, c.production_run
    lines = [f"## Mirqab rewrite check: queryid {c.queryid}", "",
             f"**{VERDICT_TITLES.get(c.verdict, c.verdict)}.** {c.sentence.split(': ', 1)[-1]}", "",
             f"Database {c.database} (PostgreSQL {c.server_version}), checked {fmt.when(c.generated_at)}."]
    if c.production_mean_ms is not None:
        lines[-1] += (f" On production the original takes {fmt.ms(c.production_mean_ms)} per call on average over "
                      f"{c.production_calls:,} calls.")
    origin = "from pg_stat_statements" if c.before.origin == "pg_stat_statements" else "as given"
    lines += ["", f"### Original ({origin})", "", _fence(c.before.sql), "", "### Rewritten", "", _fence(c.after.sql),
              "", "### Before and after", "", "| | Original | Rewritten |", "|---|---:|---:|",
              f"| Staging blocks per call | {_blocks(staging.before)} | {_blocks(staging.after)} |",
              f"| Staging time per call | {_time(staging.before)} | {_time(staging.after)} |",
              f"| Production estimated cost | {_cost(plans.before)} | {_cost(plans.after)} |",
              f"| Production blocks (one run) | {_blocks(run.before)} | {_blocks(run.after)} |",
              f"| Production time (one run) | {_time(run.before)} | {_time(run.after)} |", ""]
    if staging.measured:
        lines.append(f"Staging: median of {fmt.plural(staging.runs, 'run')} after one warm-up on {staging.database}, "
                     f"with {staging.sample_values}.")
    else:
        lines.append(f"Staging: not measured, {staging.reason or 'no measurement'}.")
    if plans.method:
        text = f"Production plans: {PLAN_METHODS.get(plans.method, plans.method)}"
        lines.append(text + (f"; {plans.reason}." if plans.reason else "."))
    lines += [_run_sentence(c), "", "### Same answer", "",
              f"Equivalent: {_answer_word(eq.equivalent)}" + (f", {eq.reason}." if eq.reason else ".")]
    if eq.sets:
        what = ("rows of the result as a multiset (duplicates and NULLs count; column names do not)"
                if eq.compares == "rows" else "the rows of the target table the statement changes")
        if eq.ordered:
            what += ", and their order, because the original has ORDER BY"
        lines += [f"Compared on the trial database: {what}.", "",
                  "| Sample values | Result | Rows (original) | Rows (rewritten) |", "|---|---|---:|---:|"]
        for s in eq.sets:
            rows = [("—" if n is None else f"{n:,}") for n in (s.rows_before, s.rows_after)]
            lines.append(f"| {s.description} | {_set_result(s)} | {rows[0]} | {rows[1]} |")
    lines += ["", "### Plans", ""]
    shown = False
    for title, outline in (("Staging, original", staging.before and staging.before.plan),
                           ("Staging, rewritten", staging.after and staging.after.plan),
                           ("Production estimate, original", plans.before),
                           ("Production estimate, rewritten", plans.after),
                           ("Production run, original", run.before and run.before.plan),
                           ("Production run, rewritten", run.after and run.after.plan)):
        if outline is not None:
            lines += _details(title, outline.text)
            shown = True
    if not shown:
        lines += ["No plan was read.", ""]
    else:
        lines += ["Conditions are left out of the plans: with sample values they would show them.", ""]
    lines += ["### Not tested", ""]
    lines += [f"- {item}" for item in c.not_tested] or ["- Nothing: every check ran."]
    return "\n".join(lines).rstrip() + "\n"


def write_comparison(c: Comparison, path: Path) -> None:
    path.write_text(render_comparison(c))
