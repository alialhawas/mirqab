from pathlib import Path

from mirqab import fmt
from mirqab import hypothetical as H
from mirqab import projection as P
from mirqab.analyze.indexes import UNUSED_CAUTION
from mirqab.analyze.statements import SLOW_STATEMENT_MS
from mirqab.followups import (
    FOLLOWUP_MIN_CALLS,
    FOLLOWUP_MIN_DAYS,
    IMPROVED_FALL,
    MIXED_FALL,
    MIXED_WINDOW_NOTE,
    REVERT_PR_NOTE,
    judge,
)
from mirqab.models import (
    DECISION_DECLINED,
    FOLLOWUP_APPLIED,
    FOLLOWUP_DECLINED,
    FOLLOWUP_IN_PROGRESS,
    FOLLOWUP_OPEN,
    FOLLOWUP_STOPPED,
    HIDE_KEEP,
    HIDE_NOT_RUN,
    HIDE_NOT_USED,
    HIDE_SAFE,
    HYPO_NOT_RUN,
    HYPO_WOULD_NOT_USE,
    HYPO_WOULD_USE,
    METRIC_BLOCKS,
    METRIC_MS,
    NOT_COUNTED_REASONS,
    RESULT_IMPROVED,
    RESULT_MIXED,
    RESULT_NO_CLEAR_CHANGE,
    RESULT_TOO_EARLY,
    RESULT_WORSE,
    RUN_MEASURED,
    SEQ_SCAN,
    SLOWER,
    STATS_CONFIRMED,
    STATS_NOT_REPRODUCED,
    STATS_PLAN_UNCHANGED,
    STATS_SMALL_GAIN,
    TRIAL_ALREADY_PRESENT,
    TRIAL_CHEAP_LIMIT,
    TRIAL_CONFIRMED,
    TRIAL_NOT_USED,
    TRIAL_SMALL_GAIN,
    UNPROVEN_SESSION,
    USAGE_LOWER_BOUND,
    USAGE_SINCE_RESET,
    Attempt,
    Consequences,
    Decision,
    Finding,
    Followup,
    HiddenStatement,
    HideCheck,
    Hygiene,
    HypopgSummary,
    HypotheticalResult,
    MeasuredNode,
    MeasuredRun,
    Measurement,
    PlanSummary,
    Projection,
    ProjectionTotal,
    Review,
    SchemaDifference,
    StatisticsCandidate,
    StatisticsTrial,
    TableInfo,
    TrialResult,
    TrialSummary,
    UsageWindow,
)
from mirqab.sqllex import split_comments

CANDIDATE_LABEL = "candidate — test before applying"
LLM_LABEL = "In plain words"
LLM_FIELDS = (("What it does", "what_it_does"), ("Why it costs time", "why_slow"), ("What to try", "what_to_try"),
              ("Watch out", "watch_out"))


MEASURED_TITLE = "Measured on production"
MEASURED_COLUMNS = ("Node", "Blocks", "Share", "Loops", "Rows per loop", "Removed by filter", "Heap fetches")
CANDIDATE_NOT_SUPPORTED = "Not supported by the measured plan"


def measured_totals(m: MeasuredRun, f: Finding) -> str:
    """For example "12 ms, 1,234 blocks (1,000 from disk, 3 ms reading) against 1,100 per call on average, 10 rows"."""
    parts = [fmt.ms(m.ms)] if m.ms is not None else []
    if m.blocks is not None:
        blocks = fmt.count(m.blocks, "block")
        disk = [f"{fmt.num(m.blocks_read)} from disk"] if m.blocks_read else []
        if m.io_ms is not None and m.blocks_read:
            disk.append(f"{fmt.ms(m.io_ms)} reading")
        if disk:
            blocks += f" ({', '.join(disk)})"
        parts.append(f"{blocks} against {fmt.num(f.statement.blocks_per_call)} per call on average")
    if m.rows is not None:
        parts.append(fmt.count(m.rows, "row") + " returned")
    if m.temp_blocks:
        parts.append(fmt.count(m.temp_blocks, "temporary block"))
    return ", ".join(parts)


def measured_cells(n: MeasuredNode) -> list[str]:
    label = n.node + (f" ({n.relationship})" if n.relationship else "")
    if n.relation:
        label += f" on {n.relation}"
    if n.index:
        label += f" using {n.index}"
    return [label, fmt.num(n.blocks), fmt.pct(n.share_pct), fmt.num(n.loops), fmt.num(n.rows_per_loop),
            "" if n.rows_removed_by_filter is None else fmt.num(n.rows_removed_by_filter),
            "" if n.heap_fetches is None else fmt.num(n.heap_fetches)]


def measured_points(m: MeasuredRun, f: Finding) -> list[tuple[str, str]]:
    """The labelled lines of a measured run, without the nodes table."""
    if m.status != RUN_MEASURED:
        return [("", f"{m.status.capitalize()}: {m.reason}.")]
    out = [("Run", measured_totals(m, f) + ".")]
    out += [("Seen", o.sentence) for o in m.observations]
    out += [("Plan", d.sentence) for d in m.disagreements]
    if m.rule_supported is False:
        out.append(("Diagnosis", f"the {f.diagnosis} pattern was read from the planned access path, which this run "
                                 "did not use."))
    if m.sample_values:
        out.append(("Values", m.sample_values + "."))
    out.append(("Caveat", m.caveat))
    return out


def measured_lines(f: Finding) -> list[str]:
    m = f.measured
    if m is None:
        return []
    if m.status != RUN_MEASURED:
        return [f"{MEASURED_TITLE}: {m.status} ({m.reason}).", ""]
    out = [f"{MEASURED_TITLE}:", ""]
    out += [f"- {label}: {text}" if label else f"- {text}" for label, text in measured_points(m, f)]
    if m.nodes:
        out += ["", "| " + " | ".join(MEASURED_COLUMNS) + " |", "|" + "---|" * len(MEASURED_COLUMNS)]
        out += ["| " + " | ".join(c.replace("|", "\\|") for c in measured_cells(n)) + " |" for n in m.nodes]
    return out + [""]


def candidate_note(f: Finding) -> str:
    """The line printed under a candidate index the measured plan does not support."""
    m = f.measured
    if m is None or m.candidate_supported is not False:
        return ""
    why = next((d.sentence for d in m.disagreements), "")
    return f"{CANDIDATE_NOT_SUPPORTED}: {why}".rstrip()


def llm_footer(review: Review) -> str:
    if review.llm is None:
        return ""
    return f"Explanations written by {review.llm.model} from the measurements shown. Verify before acting."


def llm_lines(review: Review, f: Finding) -> list[tuple[str, str]]:
    if review.llm is None or f.rank not in review.llm.findings:
        return []
    text = review.llm.findings[f.rank]
    return [(label, getattr(text, attr)) for label, attr in LLM_FIELDS]


def review_title(review: Review) -> str:
    return f"Mirqab review: {review.database}"


def period_text(review: Review) -> str:
    p = review.period
    if p is None:
        return ""
    return f"{fmt.day(p.start)} to {fmt.day(p.end)} · {fmt.duration(p.days)}"


def inactive_intro(review: Review) -> str:
    n = len(review.inactive)
    expected = sum(s.expected_calls for s in review.inactive)
    if n == 1:
        return (f"1 statement had no calls since the previous reading ({fmt.when(review.previous_reading)}), "
                f"where about {fmt.num(expected)} were expected. It is not ranked: its code was probably changed "
                "or removed.")
    return (f"{n} statements had no calls since the previous reading ({fmt.when(review.previous_reading)}), "
            f"where about {fmt.num(expected)} were expected. They are not ranked: their code was probably changed "
            "or removed.")


def inactive_parts(s) -> list[str]:
    return [s.label, f"{fmt.pct(s.share_pct)} of database time in the period", f"{s.rate} in the period"]


def evidence(f: Finding) -> list[str]:
    s = f.statement
    disk = s.disk_share
    return [
        f"{fmt.calls_rate(s.calls, s.days)}" + (f" ({s.calls:,} in the period)" if s.days >= 1 else ""),
        f"mean {fmt.ms(s.mean_ms)}",
        f"{fmt.pct(f.share_pct)} of database time ({fmt.hours(s.total_exec_time / 3_600_000)})",
        f"{fmt.num(s.blocks_per_call)} blocks per call",
        f"{fmt.num(s.rows_per_call)} {'row' if round(s.rows_per_call, 2) == 1 else 'rows'} per call",
        "disk time not tracked" if disk is None and s.read_time == 0 else f"disk time {fmt.pct(100 * (disk or 0))}",
    ]


def consequences_lines(c: Consequences, limit: int = 10) -> list[str]:
    lines = [f"Table {c.table}: ~{fmt.rows(c.reltuples)} rows, {fmt.size(c.total_bytes)}, "
             f"{c.index_count} existing indexes."]
    if c.writers:
        lines.append("Writers (each call maintains one more index entry):")
        lines += [f"  - {w.label} — {w.kind} — {w.rate}" for w in c.writers[:limit]]
        if len(c.writers) > limit:
            lines.append(f"  - and {len(c.writers) - limit} more")
    else:
        lines.append("Writers: no other reviewed statement writes to this table.")
    if c.readers:
        lines.append("Readers (their plan may change):")
        lines += [f"  - {r.label} — {r.rate} — {fmt.pct(r.share_pct)}"
                  for r in c.readers[:limit]]
        if len(c.readers) > limit:
            lines.append(f"  - and {len(c.readers) - limit} more")
    else:
        lines.append("Readers: no other reviewed statement reads this table.")
    if c.low_volume_statements:
        lines.append(low_volume_text(c.low_volume_statements) + ".")
    lines.append(f"Benefit is at most {fmt.pct(c.benefit_upper_bound_pct)} of database time (this statement's "
                 "share; an upper bound). Test the candidate on a copy of the database before applying.")
    return lines


HYPOTHETICAL_LABEL = "Production planner (hypothetical index)"


def hypothetical_sentence(h: HypotheticalResult) -> str:
    if h.status == HYPO_WOULD_USE:
        parts = ["would use it"]
        if h.cost_after is not None:
            before = f"{fmt.num(h.cost_before)} → " if h.cost_before is not None else ""
            parts.append(f"estimated cost {before}{fmt.num(h.cost_after)}")
        if h.index_bytes is not None:
            parts.append(f"estimated size {fmt.size(h.index_bytes)}")
        return ", ".join(parts) + "."
    if h.status == HYPO_WOULD_NOT_USE:
        if h.reason == UNPROVEN_SESSION:
            return "would not use it (through Metabase the plan's session cannot be proven)."
        return f"would not use it ({h.reason})." if h.reason else "would not use it."
    return _ends(f"could not ask: {h.reason or 'unknown reason'}")


def hypothetical_line(h: HypotheticalResult | None) -> str:
    """The finding's line about the production planner; empty when hypopg did not run."""
    if h is None or h.status == HYPO_NOT_RUN:
        return ""
    return f"{HYPOTHETICAL_LABEL}: {hypothetical_sentence(h)}"


def hypothetical_clause(h: HypotheticalResult | None) -> str:
    if h is None or h.status not in (HYPO_WOULD_USE, HYPO_WOULD_NOT_USE):
        return ""
    return "Planner: would use it." if h.status == HYPO_WOULD_USE else "Planner: would not use it."


HIDE_LABEL = "Planner without it"
HIDE_SHORT = {HIDE_SAFE: "safe to drop", HIDE_KEEP: "keep", HIDE_NOT_USED: "not used by the busiest statements"}


def _cost(value: float | None) -> str:
    if value is None:
        return "?"
    return f"{value:,.1f}" if value < 1000 else fmt.num(value)


def _cost_pair(s: HiddenStatement) -> str:
    return f"{_cost(s.cost_before)} → {_cost(s.cost_after)}"


def _target(s: HiddenStatement) -> str:
    return s.uses_after or s.node_after or "another plan"


def _ratio(s: HiddenStatement) -> float:
    return (s.cost_after or 0.0) / s.cost_before if s.cost_before else 0.0


def _switches(statements: list[HiddenStatement], table: str) -> str:
    if len(statements) == 1:
        s = statements[0]
        return f"{s.label} switches to {_target(s)}, cost {_cost_pair(s)}"
    targets = list(dict.fromkeys(_target(s) for s in statements))
    worst = max(statements, key=_ratio)
    return (f"{len(statements)} statements on {table} switch to {', '.join(targets)}, largest cost change "
            f"{_cost_pair(worst)}")


def _keep(statements: list[HiddenStatement]) -> str:
    slower = [s for s in statements if s.outcome in (SEQ_SCAN, SLOWER)]
    s = slower[0]
    if s.outcome == SEQ_SCAN:
        text = f"{s.label} falls back to a Seq Scan, cost {_cost_pair(s)}"
    else:
        text = f"{s.label} switches to {_target(s)} but its cost rises {_cost_pair(s)}"
    if len(slower) > 1:
        text += f"; {fmt.plural(len(slower) - 1, 'more statement')} also slow down"
    return text


def hide_check_text(c: HideCheck | None, table: str) -> str:
    """What the production planner does without a drop candidate; empty when the check did not run."""
    if c is None or c.status == HIDE_NOT_RUN:
        return ""
    if c.status == HIDE_SAFE:
        return f"safe to drop: {_switches(c.statements, table)}"
    if c.status == HIDE_KEEP:
        return f"keep: {_keep(c.statements)}"
    if c.status == HIDE_NOT_USED:
        return c.reason or "not used by the busiest statements"
    return f"could not check: {c.reason or 'unknown reason'}"


def hide_short(c: HideCheck | None) -> str:
    if c is None or c.status == HIDE_NOT_RUN:
        return ""
    return HIDE_SHORT.get(c.status, "could not check")


def hide_checks_ran(h: Hygiene) -> bool:
    return any(hide_short(e.hide_check) for e in [*h.unused, *h.duplicates])


def hide_counts(h: Hygiene) -> tuple[int, int]:
    """(safe to drop, checked) over the distinct drop candidates whose hide check ran."""
    checks = {e.redundant.index_id if hasattr(e, "redundant") else e.index.index_id: e.hide_check
              for e in [*h.duplicates, *h.unused] if hide_short(e.hide_check)}
    return sum(1 for c in checks.values() if c.status == HIDE_SAFE), len(checks)


def suggestion_lines(summary: HypopgSummary | None) -> list[str]:
    if summary is None or not summary.suggestion:
        return []
    return [f"## {H.suggestion_title(summary)}", "", summary.suggestion]


def summary_reason(f: Finding) -> str:
    """The finding's sentence in the summaries, with the production planner's, the trial's and the projection's
    clauses."""
    clauses = [hypothetical_clause(f.hypothetical), trial_clause(f.trial) if f.trial is not None else "",
               statistics_clause(f.statistics), projection_clause(f)]
    return " ".join([f.reason, *(c for c in clauses if c)])


EXPECTED_LABEL = "Expected on production"


def _daily(hours: float) -> str:
    return f"~{fmt.hours(hours)}/day"


def _estimate_change(p: Projection) -> str:
    return (f"With these statistics the production planner would estimate ~{fmt.count(p.rows_estimate_after, 'row')} "
            f"instead of {fmt.num(p.rows_estimate_before)}.")


def projection_sentence(p: Projection) -> str:
    """What one suggestion is expected to save on production, with the evidence it rests on."""
    saved = f"{fmt.pct(p.share_saved_pct)} of database time ({_daily(p.hours_per_day_saved)})"
    basis = f"basis: {p.basis}"
    parts: list[str]
    if p.kind == P.PROJECTION_OPTION:
        parts = [f"up to {saved}: the statement's whole share."]
    elif p.kind == P.PROJECTION_STATISTICS:
        if p.ceiling and p.rows_estimate_after is not None:
            parts = [f"up to {saved}, the statement's share; {P.CONFIRMED_LATER} · {basis}.", _estimate_change(p)]
        elif p.ceiling:
            parts = [f"up to {saved}: the statement's whole share · {basis}."]
        else:
            parts = [f"saves nothing · {basis}.", _estimate_change(p)]
    elif p.share_saved_pct <= 0 and p.blocks_per_call_after is None:
        parts = [f"saves nothing · {basis}."]
    elif p.not_counted_reason == P.NOT_COUNTED_UNDERESTIMATED:
        blocks = ""
        if p.blocks_per_call_before is not None and p.blocks_per_call_after is not None:
            low = min(p.blocks_per_call_after, p.blocks_per_call_before)
            blocks = f" · blocks per call ~{fmt.num(low)} to {fmt.num(p.blocks_per_call_before)}"
        parts = [f"not counted: {P.UNDERESTIMATED_SENTENCE}{blocks} · {basis}."]
    else:
        blocks = ""
        if p.blocks_per_call_before is not None and p.blocks_per_call_after is not None:
            blocks = f" · blocks per call {fmt.num(p.blocks_per_call_before)} → ~{fmt.num(p.blocks_per_call_after)}"
        if p.counted:
            lead = "saves"
        elif p.not_counted_reason == P.NOT_COUNTED_STAGING_NO_GAIN:
            lead = "not counted. Estimate:"
        else:
            lead = "not counted. If production used it:"
        parts = [f"{lead} ~{saved}{blocks} · {basis}."]
    return " ".join([*parts, p.reason] if p.reason else parts)


def projection_line(p: Projection | None) -> str:
    return f"{EXPECTED_LABEL}: {projection_sentence(p)}" if p is not None else ""


def projection_clause(f: Finding) -> str:
    estimate, ceiling = P.best(f)
    if estimate is not None and estimate.share_saved_pct > 0:
        low = " (low confidence)" if estimate.confidence == P.CONFIDENCE_LOW else ""
        return f"Expected ~{fmt.pct(estimate.share_saved_pct)} saved{low}."
    clauses = [P.not_counted_clause(f)] if P.not_counted(f) else []
    if ceiling is not None and ceiling.share_saved_pct > 0:
        clauses.append(f"Expected up to {fmt.pct(ceiling.share_saved_pct)} saved.")
    elif estimate is not None:
        clauses.append("Not expected to save time.")
    return " ".join(clauses)


def nothing_counted(t: ProjectionTotal) -> bool:
    return not t.estimated or fmt.pct(t.share_saved_pct) == "0.0%"


def nothing_counted_reason(t: ProjectionTotal, short: bool = False) -> str:
    if t.not_counted:
        return "; ".join(P.NOT_COUNTED_SHORT[r] + ("" if short else f" ({fmt.plural(t.not_counted[r], 'finding')})")
                         for r in NOT_COUNTED_REASONS if r in t.not_counted)
    if t.estimated:
        return "no estimate shows a saving"
    return "only the most each suggestion could save is known"


def projection_total_text(t: ProjectionTotal | None, short: bool = False) -> str:
    if t is None or not (t.estimated or t.ceilings or t.not_counted):
        return ""
    none = nothing_counted(t)
    if short:
        if none:
            text = f"No saving can be counted yet: {nothing_counted_reason(t, short=True)}; see each finding."
            if t.ceilings:
                text += f" Up to {fmt.pct(t.ceiling_share_pct)} from options Mirqab cannot test."
            return text
        text = f"Expected if all are applied: ~{fmt.pct(t.share_saved_pct)}"
        if t.ceilings:
            text += f", up to {fmt.pct(t.ceiling_share_pct)} more from options Mirqab cannot test"
        return text + "."
    if none:
        parts = [f"No saving can be counted yet: {nothing_counted_reason(t)}; see each finding."]
    else:
        parts = [f"Expected if every suggestion is applied: ~{fmt.pct(t.share_saved_pct)} of database time "
                 f"({_daily(t.hours_per_day_saved)})."]
    if t.ceilings:
        further = "" if none else "a further "
        parts.append("Suggestions Mirqab cannot estimate (code or schema changes, new statistics) could save up to "
                     f"{further}{fmt.pct(t.ceiling_share_pct)} ({_daily(t.ceiling_hours_per_day)}).")
    return " ".join(parts)


STATISTICS_LABEL = "Suggested statistics"
STATISTICS_CLAUSES = {STATS_CONFIRMED: "confirmed", STATS_SMALL_GAIN: "plan changes, small gain",
                      STATS_PLAN_UNCHANGED: "plan unchanged",
                      STATS_NOT_REPRODUCED: "staging does not show the misestimate"}


def statistics_clause(c: StatisticsCandidate | None) -> str:
    if c is None or c.trial is None:
        return ""
    return f"Statistics trial: {STATISTICS_CLAUSES.get(c.trial.status, 'could not test')}."


def statistics_consequences(c: StatisticsCandidate) -> str:
    others = ""
    if c.readers:
        others = f" ({fmt.plural(c.readers, 'other reviewed statement uses', 'other reviewed statements use')} it)"
    return (f"No write cost: extended statistics are not maintained on writes. ANALYZE of {c.qualified} takes a "
            f"little longer. The plans of other statements on {c.qualified} may change{others}.")


def _rows_text(value: float | None) -> str:
    return "?" if value is None else fmt.num(value)


def estimate_text(c: StatisticsCandidate, t: StatisticsTrial) -> str:
    if t.estimate_before is None and t.estimate_after is None:
        return ""
    actual = t.actual_after if t.actual_after is not None else t.actual_before
    text = (f"the planner's estimate for {c.table} moves from {_rows_text(t.estimate_before)} to "
            f"{fmt.count(t.estimate_after, 'row') if t.estimate_after is not None else '?'}")
    return text + (f" (actual {fmt.count(actual, 'row')} per loop)" if actual is not None else "")


def statistics_result_sentence(c: StatisticsCandidate, t: StatisticsTrial) -> str:
    if not t.tested:
        return _ends(f"Could not test: {t.reason or 'unknown reason'}")
    before, after = t.measured_before, t.measured_after
    estimate = estimate_text(c, t)
    tail = f"; {estimate}." if estimate else "."
    if t.status == STATS_NOT_REPRODUCED:
        production = (f"; production estimates {fmt.count(c.estimated_rows, 'row')}"
                      if c.estimated_rows is not None else "")
        return (f"Staging does not underestimate this scan ({_rows_text(t.estimate_before)} estimated, "
                f"{_rows_text(t.actual_before)} actual rows per loop), so the trial cannot show whether the "
                f"statistics help{production}.")
    if t.status == STATS_PLAN_UNCHANGED:
        return f"The planner keeps the same plan{tail}"
    if after is not None and after.timed_out:
        return f"With the statistics the plan changes and the statement ran past the time limit{tail}"
    if before is not None and before.timed_out:
        blocks = fmt.count(after.blocks, "block per call", "blocks per call") if after and after.blocks is not None \
            else "fewer blocks"
        return f"Without the statistics the statement ran past the time limit; with them it reads {blocks}{tail}"
    b, a = (before.blocks if before else None), (after.blocks if after else None)
    if b is None or a is None:
        return f"With the statistics the plan changes{tail}"
    pair = f"{fmt.num(b)} to {fmt.num(a)}"
    change = {"cheap": f"the statement is already cheap on the trial database ({pair} blocks per call)",
              "halved": f"blocks per call fall from {pair}",
              "fell": f"blocks per call fall by less than half ({pair})",
              "same": f"blocks per call are unchanged ({fmt.num(b)})",
              "rose": f"blocks per call rise from {pair}"}[movement(b, a)]
    joiner = "and" if t.status == STATS_CONFIRMED else "but"
    return f"With the statistics the plan changes, {joiner} {change}{tail}"


def statistics_trial_bullets(c: StatisticsCandidate, t: StatisticsTrial) -> list[tuple[str, str]]:
    out = [("Result", statistics_result_sentence(c, t))]
    if not t.tested:
        return out
    if estimate := estimate_text(c, t):
        out.append(("Estimate", f"{estimate[0].upper()}{estimate[1:]}"))
    if t.plan_changed is not None and (t.plan_before or t.plan_after):
        out.append(("Plan", f"changed; before: {' → '.join(t.plan_before)}; after: {' → '.join(t.plan_after)}"
                    if t.plan_changed else f"unchanged: {' → '.join(t.plan_after or t.plan_before)}"))
    before, after = t.measured_before, t.measured_after
    if before is not None and after is not None and before.blocks is not None and after.blocks is not None:
        change = fmt.change(before.blocks, after.blocks, "block per call", "blocks per call")
        out.append(("Measured", _with_runs(f"{change} · {fmt.ms(before.ms)} → {fmt.ms(after.ms)}",
                                           _runs_text(t, after, before))))
    if schema := schema_difference_sentence(t.schema_difference):
        out.append(("Schema", schema))
    if t.trial_rows is not None and t.production_rows and t.trial_rows < SMALL_TRIAL_RATIO * t.production_rows:
        rows = fmt.rows(t.trial_rows)
        out.append(("", f"The trial table has {rows} {'row' if rows == '1' else 'rows'}; production has "
                        f"~{fmt.rows(t.production_rows)}. This shows how the estimate and the plan change, not how "
                        "much time production saves."))
    return out


def statistics_trial_title(t: StatisticsTrial) -> str:
    return f"Statistics tested on {t.database}" if t.database else "Statistics tested on the trial database"


def usage_window_text(w: UsageWindow | None, required_days: int | None = None) -> str:
    """How long the index usage counters cover; empty when the window was not computed."""
    if w is None:
        return ""
    if w.kind == USAGE_SINCE_RESET:
        text = (f"Index usage counts cover {fmt.duration(w.days or 0)}, since the index usage statistics "
                f"(pg_stat_database) were reset on {fmt.when(w.since)}.")
        if required_days and (w.days or 0) < required_days:
            text += (f" That is less than the {required_days} days Mirqab wants before calling an index unused, so "
                     "treat the unused list as provisional.")
        return text
    if w.kind == USAGE_LOWER_BOUND:
        return (f"Index usage counts cover at least {fmt.duration(w.days or 0)} (since {fmt.day(w.since)}, the oldest "
                "recorded index scan; the index usage statistics (pg_stat_database) were never reset).")
    return ("How long the index usage counts cover is not known: the index usage statistics (pg_stat_database) were "
            "never reset and no index has a recorded last scan.")


def trial_title(t: TrialResult) -> str:
    return f"Tested on {t.database}" if t.database else "Tested on the trial database"


def movement(before: float, after: float) -> str:
    """How a trial number moved: cheap (both tiny), halved, fell, same or rose."""
    if before < TRIAL_CHEAP_LIMIT and after < TRIAL_CHEAP_LIMIT:
        return "cheap"
    if fmt.num(before) == fmt.num(after):
        return "same"
    if after > before:
        return "rose"
    return "halved" if after <= before / 2 else "fell"


def compared_pair(t: TrialResult) -> tuple[str, float, float] | None:
    """The pair a used index is judged by: measured blocks, or else the estimated cost."""
    if t.measured:
        return "blocks", t.measured_before.blocks, t.measured_after.blocks
    if t.plan_before and t.plan_after and not (t.measured_before and t.measured_before.timed_out):
        return "cost", t.plan_before.cost, t.plan_after.cost
    return None


def trial_clause(t: TrialResult) -> str:
    if t.status == TRIAL_ALREADY_PRESENT:
        return "Trial: staging already has this index."
    if t.status == TRIAL_NOT_USED:
        return "Trial: index not used."
    if t.status not in (TRIAL_CONFIRMED, TRIAL_SMALL_GAIN):
        return "Trial: could not test."
    compared = compared_pair(t)
    if compared is None:
        return "Trial: confirmed." if t.status == TRIAL_CONFIRMED else "Trial: index used, small gain."
    what, before, after = compared
    numbers = fmt.change(before, after, "block") if what == "blocks" else f"cost {fmt.num(before)} → {fmt.num(after)}"
    if t.status == TRIAL_CONFIRMED:
        return f"Trial: confirmed, {numbers}."
    lead = {"cheap": "already cheap on staging", "same": "no gain", "rose": "no gain",
            "fell": "small gain", "halved": "small gain"}[movement(before, after)]
    return f"Trial: index used, {lead}, {numbers}."


def _ends(text: str) -> str:
    return text if text.endswith(".") else text + "."


def _used_sentence(t: TrialResult) -> str:
    before, after = t.measured_before, t.measured_after
    compared = compared_pair(t)
    if compared is None:
        if before is not None and before.timed_out and after is not None and after.blocks is not None:
            return "The planner uses the index. Without it, the statement ran past the time limit."
        return "The planner uses the index."
    what, b, a = compared
    if what == "blocks":
        subject, verb, plural_verb = "blocks per call", "fall", "are"
        pair = fmt.change(b, a, "block per call", "blocks per call")
    else:
        subject, verb, plural_verb = "the estimated cost", "falls", "is"
        pair = f"estimated cost {fmt.num(b)} → {fmt.num(a)}"
    rise = "rise" if what == "blocks" else "rises"
    return {
        "cheap": f"The planner uses the index, but the statement is already cheap on the trial database ({pair}), "
                 "so the test cannot show a difference.",
        "halved": f"The planner uses the index, and {subject} {verb} from {fmt.num(b)} to {fmt.num(a)}.",
        "fell": f"The planner uses the index, but {subject} {verb} by less than half ({fmt.num(b)} to {fmt.num(a)}).",
        "same": f"The planner uses the index, but {subject} {plural_verb} unchanged ({fmt.num(b)}).",
        "rose": f"The planner uses the index, but {subject} {rise} from {fmt.num(b)} to {fmt.num(a)}.",
    }[movement(b, a)]


def trial_result_sentence(t: TrialResult) -> str:
    if t.status == TRIAL_ALREADY_PRESENT:
        text = (f"The trial database already has this index under the name {t.existing_index}, so Mirqab did not "
                "build another.")
        if t.existing_used is None:
            return text + (_ends(f" The plan could not be shown: {t.reason}") if t.reason else "")
        return text + (" The planner uses that index for this statement." if t.existing_used
                       else " The planner does not use that index for this statement.")
    if t.status == TRIAL_NOT_USED:
        return "The planner does not use the index on the trial database."
    if t.status in (TRIAL_CONFIRMED, TRIAL_SMALL_GAIN):
        return _used_sentence(t)
    return _ends(f"Could not test: {t.reason or 'unknown reason'}")


def _plan_text(p: PlanSummary) -> str:
    text = p.node + (f" using {p.index}" if p.index else "")
    return f"{text}, cost {fmt.num(p.cost)}" if text else f"cost {fmt.num(p.cost)}"


def _runs_text(t: TrialResult | StatisticsTrial, m: Measurement, other: Measurement | None = None) -> str:
    """How the numbers were measured; empty when the run count is not known (a review loaded from its JSON)."""
    runs = m.runs or (other.runs if other else 0)
    if not runs:
        return ""
    return f"median of {fmt.plural(runs, 'run')}" + (f" with {t.sample_values}" if t.sample_values else "")


def _with_runs(text: str, runs: str) -> str:
    return f"{text} · {runs}" if runs else text


def _measure_text(t: TrialResult) -> str:
    if t.unanalyzed_tables:
        return "not measured, so only the plans are compared"
    if t.missing_samples:
        missing = fmt.missing_samples(t.missing_samples, t.missing_columns)
        return f"not measured: {missing}, so only the plans are compared"
    before, after = t.measured_before, t.measured_after
    if t.status == TRIAL_ALREADY_PRESENT:
        if after is None:
            return ""
        if after.timed_out:
            return _with_runs("the statement ran past the time limit", _runs_text(t, after))
        return _with_runs(f"{fmt.count(after.blocks, 'block per call', 'blocks per call')} · {fmt.ms(after.ms)}",
                          _runs_text(t, after))
    if before is None or after is None:
        return ""
    runs = _runs_text(t, after, before)
    if after.timed_out:
        return _with_runs("with the index, the statement ran past the time limit", runs)
    if before.timed_out:
        return _with_runs(f"without the index, the statement ran past the time limit · with it "
                          f"{fmt.count(after.blocks, 'block per call', 'blocks per call')}, {fmt.ms(after.ms)}", runs)
    return _with_runs(f"{fmt.change(before.blocks, after.blocks, 'block per call', 'blocks per call')} · "
                      f"{fmt.ms(before.ms)} → {fmt.ms(after.ms)}", runs)


WAIT_SHOWN_S = 1.0


def build_text(seconds: float, wait: float | None) -> str:
    text = f"built in {fmt.ms(seconds * 1000)}"
    if wait is not None and wait >= WAIT_SHOWN_S:
        text += f" ({fmt.num(wait)} s of it waiting for other transactions on the trial database to finish)"
    return text


def schema_difference_sentence(d: SchemaDifference | None) -> str:
    """How the statement's tables' indexes on the trial database differ from production's; empty when they match."""
    if d is None or not (d.staging_only or d.production_only):
        return ""
    parts = []
    if d.plan_uses:
        parts.append(f"Staging's plan uses {fmt.and_(d.plan_uses)}, which production does not have, so staging plans "
                     "this statement differently.")
    parts.append(f"Indexes on {fmt.and_(d.tables)}: {len(d.staging_only)} only on staging, "
                 f"{len(d.production_only)} only on production.")
    return " ".join(parts)


def analyze_advice(tables: list[str]) -> str:
    if not tables:
        return ""
    quoted = ", ".join('"' + t.replace('"', '""') + '"' for t in tables)
    if len(tables) == 1:
        return (f"Table {tables[0]} has no statistics on the trial database. Run ANALYZE {quoted} there and try "
                "again.")
    names = ", ".join(tables[:-1]) + f" and {tables[-1]}"
    return f"Tables {names} have no statistics on the trial database. Run ANALYZE {quoted} there and try again."


SMALL_TRIAL_RATIO = 0.1


def trial_size_note(t: TrialResult) -> str:
    used = t.status in (TRIAL_CONFIRMED, TRIAL_SMALL_GAIN) or (t.status == TRIAL_ALREADY_PRESENT and t.existing_used)
    if not used or t.trial_rows is None or not t.production_rows \
            or t.trial_rows >= SMALL_TRIAL_RATIO * t.production_rows:
        return ""
    trial_rows = fmt.rows(t.trial_rows)
    return (f"The trial table has {trial_rows} {'row' if trial_rows == '1' else 'rows'}; production has "
            f"~{fmt.rows(t.production_rows)}. This shows the index is used, not how much time production saves.")


def trial_bullets(t: TrialResult) -> list[tuple[str, str]]:
    out = [("Result", trial_result_sentence(t))]
    if not t.tested:
        return out
    if t.plan_before and t.plan_after:
        out.append(("Planner", f"{_plan_text(t.plan_before)} → {_plan_text(t.plan_after)}"))
    elif t.plan_after:
        out.append(("Planner", _plan_text(t.plan_after)))
    if measured := _measure_text(t):
        out.append(("Measured", measured))
    if advice := analyze_advice(t.unanalyzed_tables):
        out.append(("", advice))
    if schema := schema_difference_sentence(t.schema_difference):
        out.append(("Schema", schema))
    parts = []
    if t.build_seconds is not None:
        parts.append(build_text(t.build_seconds, t.build_wait_seconds))
    if t.index_bytes is not None:
        parts.append(f"{fmt.size(t.index_bytes)} on the trial database")
    if parts:
        out.append(("Index", " · ".join(parts)))
    if note := trial_size_note(t):
        out.append(("", note))
    return out


def trial_summary_text(summary: TrialSummary) -> str:
    where = " at ".join(p for p in (summary.database, summary.host) if p)
    if summary.role:
        where += f" as {summary.role}"
    if summary.reason:
        return f"Did not run: {summary.reason}" + (f" ({where})" if where else "")
    parts = []
    if summary.candidates or not summary.statistics:
        word = "candidate index" if summary.candidates == 1 else "candidate indexes"
        parts.append(f"{summary.tested} of {summary.candidates} {word} tested")
    if summary.statistics:
        word = "statistics candidate" if summary.statistics == 1 else "statistics candidates"
        distinct = summary.statistics_distinct
        same = f" ({distinct} distinct)" if 0 < distinct < summary.statistics else ""
        parts.append(f"{summary.statistics} {word}{same}")
        parts.append(f"{summary.statistics_tested} tested")
    return " · ".join([where, *parts])


FOLLOWUP_TITLES = {FOLLOWUP_APPLIED: "index applied", FOLLOWUP_DECLINED: "declined",
                   FOLLOWUP_IN_PROGRESS: "change in progress", FOLLOWUP_STOPPED: "no longer runs",
                   FOLLOWUP_OPEN: "still open"}
RESULT_WORDS = {RESULT_IMPROVED: "improved", RESULT_WORSE: "worse", RESULT_MIXED: "mixed",
                RESULT_TOO_EARLY: "too early to judge", RESULT_NO_CLEAR_CHANGE: "no clear change"}
METRIC_ORDER = (METRIC_MS, METRIC_BLOCKS)
STOPPED_TEXT = ("The statement no longer runs. Its replacement, if any, has a new queryid and cannot be matched "
                "automatically.")
REVERT_TEXT = "Revert suggested. Mirqab only prints this statement; it never runs it."


def followup_label(fu: Followup) -> str:
    joined = ", ".join(fu.tables)
    if len(fu.tables) > 2 and fu.label.endswith(" on " + joined):
        return f"{fu.label[: -len(joined)]}{fu.tables[0]} +{len(fu.tables) - 1}"
    return fu.label


def ms_change(before: float, after: float) -> str:
    if before < 1000 and after < 1000:
        return f"{fmt.num(before)} → {fmt.num(after)} ms"
    return f"{fmt.ms(before)} → {fmt.ms(after)}"


def metric_change(fu: Followup, metric: str, verb: str = "") -> str:
    b, a = fu.before, fu.after
    if metric == METRIC_MS:
        name, pair, change = "time per call", ms_change(b.mean_ms, a.mean_ms), fmt.change_pct(b.mean_ms, a.mean_ms)
    else:
        name = "blocks per call"
        pair = f"{fmt.num(b.blocks_per_call)} → {fmt.num(a.blocks_per_call)}"
        change = fmt.change_pct(b.blocks_per_call, a.blocks_per_call)
    text = f"{name} {verb} {pair}" if verb else f"{name} {pair}"
    return f"{text} ({change})" if change else text


def result_text(fu: Followup) -> str:
    """The result with the metric that decided it first, for example "mixed: time per call fell 44 → 19 ms (−57%)
    but blocks per call rose 6,254 → 8,201 (+31%)"."""
    word = RESULT_WORDS[fu.result]
    result, deciding = judge(fu.before, fu.after)
    if result != fu.result:
        deciding = []
    if fu.result == RESULT_MIXED and deciding:
        fell, rose = deciding
        return f"{word}: {metric_change(fu, fell, 'fell')} but {metric_change(fu, rose, 'rose')}"
    parts = [" and ".join(metric_change(fu, m) for m in deciding)] if deciding else []
    parts += [metric_change(fu, m) for m in METRIC_ORDER if m not in deciding]
    if fu.result == RESULT_TOO_EARLY and (reason := _too_early_reason(fu)):
        parts.insert(0, reason)
    if fu.result == RESULT_NO_CLEAR_CHANGE and _fell_by(fu, MIXED_FALL):
        parts.append(f"improved needs a fall of at least {IMPROVED_FALL:.0%}")
    return f"{word}: " + "; ".join(parts)


def _too_early_reason(fu: Followup) -> str:
    days = fu.after_days
    if MIXED_WINDOW_NOTE in fu.notes and (days is None or days >= FOLLOWUP_MIN_DAYS):
        return "the numbers after include calls from before the index existed"
    if days is None:
        return ""
    needed = (f"less than the {fmt.count(FOLLOWUP_MIN_DAYS, 'day')}" if days < FOLLOWUP_MIN_DAYS
              else f"fewer than the {FOLLOWUP_MIN_CALLS} calls")
    return f"{fmt.duration(days)} of data{_since_text(fu)}, {needed} needed"


def _since_text(fu: Followup) -> str:
    if fu.reset_at:
        return f" since the statement statistics were reset on {fmt.when(fu.reset_at)}"
    if fu.after_since is None:
        return ""
    if abs((fmt.utc(fu.after_since) - fmt.utc(fu.previous_review_at)).total_seconds()) <= 60:
        return " since the previous review"
    return f" since {fmt.when(fu.after_since)}"


def _fell_by(fu: Followup, share: float) -> bool:
    return any(before > 0 and after <= before * (1 - share)
               for before, after in ((fu.before.mean_ms, fu.after.mean_ms),
                                     (fu.before.blocks_per_call, fu.after.blocks_per_call)))


def followup_title(fu: Followup) -> str:
    if fu.status == FOLLOWUP_OPEN and fu.current_rank is None and fu.after is not None:
        return "no longer among the top findings"
    return FOLLOWUP_TITLES[fu.status]


def _writes_text(fu: Followup) -> str:
    w = fu.writes
    return f"writes on {w.table} slower, {ms_change(w.before_mean_ms, w.after_mean_ms)} per call"


def per_day(ms: float) -> str:
    return fmt.hours(abs(ms) / 3_600_000)


def net_text(fu: Followup) -> str:
    """Read time saved minus write time added, per day; empty when either is unknown."""
    if fu.read_ms_saved_per_day is None or fu.write_ms_added_per_day is None:
        return ""
    net = fu.read_ms_saved_per_day - fu.write_ms_added_per_day
    return f"net: {per_day(net)} {'saved' if net >= 0 else 'added'} per day"


def followup_sentence(fu: Followup, short: bool = False) -> str:
    """The sentence after the label in the summaries; `short` leaves the pull request URL to the detail."""
    if fu.status == FOLLOWUP_DECLINED:
        return f"declined ({fu.decision.reason})."
    if fu.status == FOLLOWUP_IN_PROGRESS:
        return "change in progress, pull request recorded." if short else \
            f"change in progress ({fu.decision.pr_url})."
    if fu.status == FOLLOWUP_STOPPED:
        return "no longer runs; its replacement cannot be matched automatically."
    if fu.status == FOLLOWUP_OPEN:
        title = followup_title(fu)
        if fu.result == RESULT_NO_CLEAR_CHANGE:
            return f"{title}, no clear change."
        joiner = {RESULT_IMPROVED: "but ", RESULT_WORSE: "and "}.get(fu.result, "") if title == "still open" else ""
        return f"{title}, {joiner}{result_text(fu)}."
    if fu.result is None:
        text = "index applied; the statement no longer runs"
    else:
        text = f"index applied, {result_text(fu)}"
    if fu.writes_slower and fu.writes is not None:
        text += f"; {_writes_text(fu)}"
        if not fu.revert_suggested and net_text(fu):
            text += f"; {net_text(fu)}"
    return text + ("; revert suggested." if fu.revert_suggested else ".")


def followup_intro(review: Review) -> str:
    prev = review.previous_review
    if prev is None:
        when = fmt.day(review.followups[0].previous_review_at) if review.followups else "the previous review"
        return f"What happened to the findings of the review of {when}. Numbers are per call, from production."
    earlier = f"that review's period ({fmt.when(prev.period_start)} to {fmt.when(prev.period_end)})"
    p = review.period
    if review.followup_since is not None:
        later = f"then since that review ({fmt.when(review.followup_since)} to {fmt.when(p.end)})"
    elif p is not None and p.start < prev.period_end:
        later = f"then this period ({fmt.when(p.start)} to {fmt.when(p.end)}), which includes it"
    else:
        later = "then this one"
    return (f"What happened to the findings of the review of {fmt.day(prev.generated_at)} "
            f"({fmt.day(prev.period_start)} to {fmt.day(prev.period_end)}). Numbers are per call, from production: "
            f"{earlier}, {later}.")


def reset_note(review: Review) -> str:
    r = review.reset_since_previous
    if r is None:
        return ""
    what = ("The server restarted and the statement statistics (pg_stat_statements) were reset" if r.server_restarted
            else "The statement statistics (pg_stat_statements) were reset")
    since = " since then" if r.period_starts_at_reset else ""
    text = (f"{what} on {fmt.when(r.at)}, after the previous review's period ended, so this comparison uses "
            f"{fmt.duration(r.period_days)} of data{since}.")
    if r.period_days < FOLLOWUP_MIN_DAYS:
        text += f" Results are judged once at least {fmt.num(FOLLOWUP_MIN_DAYS)} days have accumulated."
    return text


def followup_bullets(fu: Followup) -> list[tuple[str, str]]:
    out = [("Previous review", f"finding {fu.previous_rank} on {fmt.day(fu.previous_review_at)}, "
                               f"queryid {fu.queryid}")]
    if fu.after is not None:
        out.append(("This review", f"finding {fu.current_rank}" if fu.current_rank is not None
                    else "no longer among the top findings; its current numbers are in the result"))
    if fu.index:
        out.append(("Index", f"{fu.index} exists on the reviewed database"))
    if fu.status == FOLLOWUP_STOPPED or (fu.after is None and fu.status != FOLLOWUP_APPLIED):
        out.append(("", STOPPED_TEXT))
    elif fu.after is None:
        out.append(("Result", "the statement no longer runs, so there is nothing to compare"))
    else:
        out.append(("Result", result_text(fu)))
    if fu.writes is not None:
        w = fu.writes
        statements = fmt.plural(w.statements, "other write statement")
        verdict = ("slower" if fu.writes_slower else RESULT_WORDS[RESULT_TOO_EARLY] if MIXED_WINDOW_NOTE in fu.notes
                   else "no clear change")
        text = (f"{verdict}: {statements}, {ms_change(w.before_mean_ms, w.after_mean_ms)} per call, "
                f"{fmt.hours(w.before_ms_per_day / 3_600_000)} → {fmt.hours(w.after_ms_per_day / 3_600_000)} per day "
                "at the earlier call rates")
        if net_text(fu):
            saved = fu.read_ms_saved_per_day
            text += (f"; {net_text(fu)} (the statement's reads {'save' if saved >= 0 else 'add'} {per_day(saved)}, "
                     f"the writes {'add' if fu.write_ms_added_per_day >= 0 else 'save'} "
                     f"{per_day(fu.write_ms_added_per_day)})")
        out.append((f"Writes on {w.table}", text))
    elif fu.status == FOLLOWUP_APPLIED:
        out.append(("Writes", "no other reviewed write on this table ran in both periods"))
    out += [("Note", note) for note in fu.notes]
    if fu.decision is not None:
        d = fu.decision
        out.append(("Decision", f"declined: {d.reason}" if d.kind == DECISION_DECLINED
                    else f"pull request {d.pr_url}"))
    return out


STATUS_PR = "Pull request"
STATUS_DECLINED = "Declined"


def recorded_decision(f: Finding, review: Review | None = None) -> Decision | None:
    """The finding's recorded decision. A review from an earlier engine carries it on the follow-up only."""
    if f.decision is not None or review is None:
        return f.decision
    return next((fu.decision for fu in review.followups
                 if fu.decision is not None and fu.queryid == f.statement.queryid), None)


def attempt_label(a: Attempt) -> str:
    when = f" {fmt.day(a.attempted_at)}" if a.attempted_at else ""
    return f"Tried{when} by {a.by}, no pull request"


def status_lines(f: Finding, review: Review | None = None) -> list[tuple[str, str]]:
    """What was recorded about the finding, as (label, text): its pull request or why it was declined, or else each
    automatic attempt that opened no pull request."""
    d = recorded_decision(f, review)
    if d is not None:
        if d.kind == DECISION_DECLINED:
            return [(STATUS_DECLINED, d.reason)]
        return [(STATUS_PR, d.pr_url)] if d.pr_url else []
    return [(attempt_label(a), a.reason) for a in f.attempts]


def revert_note(fu: Followup) -> str:
    if fu.decision is not None and fu.decision.pr_url:
        return f"{REVERT_PR_NOTE} Recorded pull request: {fu.decision.pr_url}"
    return REVERT_PR_NOTE


def low_volume_text(n: int) -> str:
    if n == 1:
        return "1 more statement below the minimum call count also uses this table"
    return f"{n} more statements below the minimum call count also use this table"


VACUUM_RULE = ("A table is flagged at 100,000 dead rows or 20% of its live rows, whichever is larger, or when under "
               "half of its pages are all-visible on a big table.")
DEAD_SHARE_MIN_ROWS = 1000


def dead_rows_text(t: TableInfo) -> str:
    """Dead rows, with their share of live rows unless the table is small or the share is over 100%."""
    if max(t.reltuples, t.n_live_tup) < DEAD_SHARE_MIN_ROWS or t.dead_ratio > 1:
        return f"{t.n_dead_tup:,}"
    return f"{t.n_dead_tup:,} ({t.dead_ratio:.0%})"


def render_markdown(review: Review, slack_preview: list[str] | None = None) -> str:
    out: list[str] = [f"# {review_title(review)}", ""]
    if p := review.period:
        out.append(f"- Period: {fmt.day(p.start)} to {fmt.day(p.end)} ({fmt.duration(p.days)})")
    out.append(f"- Source: `{review.source_name}`, PostgreSQL {review.server_version}")
    out.append(f"- Generated: {fmt.when(review.generated_at)}")
    if review.stopped:
        out += ["", "## Review stopped", "", review.stopped, ""]
        return "\n".join(out)
    for note in review.notes:
        out.append(f"- Note: {note}")
    if review.trial is not None:
        out.append(f"- Staging trial: {trial_summary_text(review.trial)}")
        out += [f"- Staging trial note: {w}" for w in review.trial.warnings]
    if review.llm and review.llm.overview:
        out += ["", "## Overview", "", review.llm.overview]
    out += ["", "## Summary", ""]
    if review.findings:
        verb = "covers" if len(review.findings) == 1 else "cover"
        out.append(f"{fmt.plural(len(review.findings), 'finding')} {verb} {fmt.pct(review.covered_share_pct)} "
                   "of database time "
                   f"(time of the reviewed roles: {fmt.hours(review.scope_total_ms / 3_600_000)}).")
    else:
        out.append("No statement passed the thresholds.")
    if review.findings and (total := projection_total_text(review.projection)):
        out += ["", total]
    out.append("")
    for f in review.findings:
        new = " (new)" if f.new else ""
        out.append(f"{f.rank}. **{f.label}**{new} — {fmt.pct(f.share_pct)} of database time — {summary_reason(f)}")
    if suggestion := suggestion_lines(review.hypopg):
        out += ["", *suggestion]
    out += _followups(review)
    if review.inactive:
        out += ["", "## No longer running", "", inactive_intro(review), ""]
        out += [f"- {' · '.join(inactive_parts(s))} · about {fmt.num(s.expected_calls)} calls expected since "
                "the previous reading" for s in review.inactive]
    out += ["", "## Findings", ""]
    for f in review.findings:
        out += [f"### {f.rank}. {f.label}", ""]
        if plain := llm_lines(review, f):
            out += [f"**{LLM_LABEL}:**", ""] + [f"- {label}: {text}" for label, text in plain] + [""]
        out.append(f"- Diagnosis: `{f.diagnosis}` — {f.headline}")
        out.append(f"- Role: `{f.statement.rolname}`, queryid `{f.statement.queryid}`")
        out.append(f"- Tables: {', '.join(f.tables) or 'unknown'}")
        out.append(f"- Evidence: {' · '.join(evidence(f))}")
        for flag in f.flags:
            out.append(f"- Also: {flag}")
        if f.plan_note:
            out.append(f"- Plan: {f.plan_note}")
        if f.plan_shape:
            out.append(f"- Plan nodes: {' → '.join(f.plan_shape)}")
        out += [f"- {label}: {text}" for label, text in status_lines(f, review)]
        out += ["", f.explanation, ""]
        if line := projection_line(f.option_projection):
            out += [line, ""]
        out += measured_lines(f)
        if f.candidate_index:
            out += [f"Suggested index ({CANDIDATE_LABEL}):", "", "```sql", f.candidate_index, "```", ""]
            if note := candidate_note(f):
                out += [note, ""]
        if line := hypothetical_line(f.hypothetical):
            out += [line, ""]
        if f.trial is not None:
            out += [f"{trial_title(f.trial)}:", ""]
            out += [f"- {label}: {text}" if label else f"- {text}" for label, text in trial_bullets(f.trial)]
            out.append("")
        if line := projection_line(f.index_projection):
            out += [line, ""]
        if (c := f.statistics) is not None:
            out += [f"{STATISTICS_LABEL} ({CANDIDATE_LABEL}):", "", "```sql", c.sql, "```", "",
                    f"Consequences: {statistics_consequences(c)}", ""]
            if c.trial is not None:
                out += [f"{statistics_trial_title(c.trial)}:", ""]
                out += [f"- {label}: {text}" if label else f"- {text}"
                        for label, text in statistics_trial_bullets(c, c.trial)]
                out.append("")
            if line := projection_line(c.projection):
                out += [line, ""]
        if f.consequences:
            out += ["Consequences:", ""] + [f"- {line}" if not line.startswith("  ") else line
                                            for line in consequences_lines(f.consequences)] + [""]
        out += ["Statement:", "", "```sql", f.statement.query.strip(), "```", ""]
    if footer := llm_footer(review):
        out += [f"_{footer}_", ""]
    out += _other_users(review)
    out += _hygiene(review)
    out += _scope(review)
    if slack_preview:
        out += ["## Slack messages", ""]
        for msg in slack_preview:
            out += ["```", msg, "```", ""]
    return "\n".join(out).rstrip() + "\n"


def _followups(review: Review) -> list[str]:
    if not review.followups:
        return []
    out = ["", "## Since the last review", "", followup_intro(review)]
    if note := reset_note(review):
        out += ["", note]
    for fu in review.followups:
        out += ["", f"### {fu.label}: {followup_title(fu)}", ""]
        out += [f"- {label}: {text}" if label else f"- {text}" for label, text in followup_bullets(fu)]
        if fu.revert_sql:
            out += ["", REVERT_TEXT, "", "```sql", fu.revert_sql, "```", "", revert_note(fu)]
    return out


def other_statement_parts(s) -> tuple[str, list[str]]:
    text = " ".join(split_comments(s.query)[1].split())
    text = text if len(text) <= 120 else text[:120] + "…"
    return text, [f"{s.calls:,} calls", f"mean {s.mean_ms / 1000:,.1f} s",
                  f"{fmt.num(s.blocks_per_call)} blocks per call"]


def other_statement_line(s) -> str:
    text, stats = other_statement_parts(s)
    return f"{text} — {', '.join(stats)}"


def slow_statements_text(u) -> str:
    limit = SLOW_STATEMENT_MS // 1000
    if u.slow_statements == 1:
        return f"1 statement averages more than {limit} s"
    if u.slow_statements > 1:
        return f"{u.slow_statements} statements average more than {limit} s each"
    return ""


def other_user_summary(review: Review) -> str:
    parts = []
    for u in review.other_users:
        part = f"`{u.rolname}` used {fmt.pct(u.share_pct)} of database time"
        if slow := slow_statements_text(u):
            part += f"; {slow}"
        parts.append(part + ".")
    return "Other database users: " + " ".join(parts) if parts else ""


def _other_users(review: Review) -> list[str]:
    if not review.other_users:
        return []
    out = ["## Other database users", "",
           "These roles are not reviewed for index advice, but their load competes with the application. "
           "Shares are of all database time in the period.", ""]
    for u in review.other_users:
        out.append(f"### {u.rolname}: {fmt.pct(u.share_pct)} of database time ({fmt.hours(u.hours)})")
        out.append("")
        out += [f"- {other_statement_line(s)}" for s in u.heaviest]
        out.append("")
    return out


def _cell(text: str) -> str:
    return text.replace("|", "\\|") if text else "—"


def last_scan(ix) -> str:
    if ix.last_idx_scan:
        return fmt.day(ix.last_idx_scan)
    return "never" if ix.idx_scan == 0 else "not tracked"


def scans_text(ix) -> str:
    if ix.idx_scan == 0:
        return "never scanned"
    last = f", last {fmt.day(ix.last_idx_scan)}" if ix.last_idx_scan else ""
    return f"{fmt.plural(ix.idx_scan, 'scan')}{last}"


def _hygiene(review: Review) -> list[str]:
    h = review.hygiene
    out = ["## Index hygiene", ""]
    if window := usage_window_text(h.usage_window, h.usage_window.required_days if h.usage_window else None):
        out += [window, ""]
    ran = hide_checks_ran(h)
    out += [f"### Unused indexes ({len(h.unused)}, {fmt.size(h.unused_bytes)})", ""]
    if h.unused:
        header, rule = "| Index | Table | Size | Scans | Last scan | Table writes |", "|---|---|---|---|---|---|"
        if ran:
            header, rule = f"{header} {HIDE_LABEL} |", f"{rule}---|"
        out += [f"> {UNUSED_CAUTION}", "", header, rule]
        for u in h.unused:
            ix = u.index
            row = (f"| `{ix.name}` | {ix.table_name} | {fmt.size(ix.bytes)} | {ix.idx_scan:,} | "
                   f"{last_scan(ix)} | {u.table_writes:,} |")
            if ran:
                row += f" {_cell(hide_check_text(u.hide_check, ix.table_name))} |"
            out.append(row)
    else:
        out.append("None.")
    out += ["", f"### Duplicate indexes ({len(h.duplicates)})", ""]
    if h.duplicates:
        for d in h.duplicates:
            line = (f"- `{d.redundant.name}` ({fmt.size(d.redundant.bytes)}) is covered by "
                    f"`{d.covered_by.name}` on {d.redundant.table_name}")
            if d.redundant.definition and d.covered_by.definition:
                line += f": `{d.redundant.definition}` vs `{d.covered_by.definition}`"
            if text := hide_check_text(d.hide_check, d.redundant.table_name):
                line += f". {HIDE_LABEL}: {text}."
            out.append(line)
    else:
        out.append("None.")
    out += ["", f"### Invalid indexes ({len(h.invalid)})", ""]
    out += [f"- `{ix.name}` on {ix.table_name} ({fmt.size(ix.bytes)}): a failed CREATE INDEX CONCURRENTLY; "
            "drop and rebuild it." for ix in h.invalid] or ["None."]
    out += ["", f"### Foreign keys without an index ({len(h.fk_missing)})", ""]
    out += [f"- `{m.fk.name}` on {m.fk.table_name} ({', '.join(m.fk.columns)}) → {m.fk.referenced_table}; "
            f"~{fmt.rows(m.reltuples)} rows. Deletes and key updates on the referenced table scan this table."
            for m in h.fk_missing] or ["None."]
    out += ["", "### Vacuum state of tables used by the findings", ""]
    if h.vacuum:
        out += [VACUUM_RULE, "", "| Table | Rows | Dead rows | All-visible pages | Last autovacuum | Status |",
                "|---|---|---|---|---|---|"]
        for v in h.vacuum:
            t = v.table
            visible = t.all_visible_ratio
            out.append(f"| {t.qualified} | {fmt.rows(t.reltuples)} | {dead_rows_text(t)} | "
                       f"{'n/a' if visible is None else f'{visible:.0%}'} | {fmt.day(t.last_autovacuum)} | "
                       f"{v.reason if v.flagged else f'ok: under {fmt.rows(v.dead_threshold)} dead rows'} |")
    else:
        out.append("No tables referenced.")
    return out + [""]


def _scope(review: Review) -> list[str]:
    out = ["## Rules applied", ""]
    out.append(f"- Reviewed roles: {', '.join(review.app_roles) or 'none'}"
               + (" (selected automatically; set app_roles in the config to fix the list)"
                  if review.roles_auto_selected else ""))
    for role, why in review.ignored_roles.items():
        out.append(f"- Ignored role `{role}`: {why}")
    out.append(f"- Minimum calls in the period: {review.min_calls:,}; minimum share: "
               f"{review.min_share_pct}% of the reviewed roles' time; {review.scope_statements} statements in scope.")
    out.append("- Percentages are shares of the time spent by the reviewed roles.")
    if review.roles:
        out += ["", "| Role | Entries | Calls | Time | Share | Time in low-volume statements |",
                "|---|---|---|---|---|---|"]
        for r in review.roles:
            out.append(f"| {r.rolname} | {r.entries:,} | {r.calls:,} | {fmt.hours(r.hours)} | {fmt.pct(r.share_pct)} "
                       f"| {fmt.hours(r.low_volume_hours)} |")
    return out + [""]


def write_markdown(review: Review, path: Path, slack_preview: list[str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(review, slack_preview))
    return path
