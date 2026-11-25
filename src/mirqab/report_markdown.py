from pathlib import Path

from mirqab import fmt
from mirqab.analyze.indexes import UNUSED_CAUTION
from mirqab.analyze.statements import SLOW_STATEMENT_MS
from mirqab.models import (
    TRIAL_ALREADY_PRESENT,
    TRIAL_CHEAP_LIMIT,
    TRIAL_CONFIRMED,
    TRIAL_NOT_USED,
    TRIAL_SMALL_GAIN,
    Consequences,
    Finding,
    Measurement,
    PlanSummary,
    Review,
    TrialResult,
    TrialSummary,
)
from mirqab.sqllex import split_comments

CANDIDATE_LABEL = "candidate — test before applying"
LLM_LABEL = "In plain words"
LLM_FIELDS = (("What it does", "what_it_does"), ("Why it costs time", "why_slow"), ("What to try", "what_to_try"),
              ("Watch out", "watch_out"))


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


def _compared(t: TrialResult) -> tuple[str, float, float] | None:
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
    compared = _compared(t)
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
    compared = _compared(t)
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
    return f"{text}, cost {fmt.num(p.cost)}"


def _runs_text(t: TrialResult, m: Measurement, other: Measurement | None = None) -> str:
    runs = f"median of {fmt.plural(m.runs or (other.runs if other else 0), 'run')}"
    return runs + (f" with {t.sample_values}" if t.sample_values else "")


def _measure_text(t: TrialResult) -> str:
    if t.unanalyzed_tables:
        return "not measured, so only the plans are compared"
    if t.missing_samples:
        names = ", ".join(f"${n}" for n in t.missing_samples)
        return (f"not measured: no sample value for {names} in the trial database's statistics, so only the plans "
                "are compared")
    before, after = t.measured_before, t.measured_after
    if t.status == TRIAL_ALREADY_PRESENT:
        if after is None:
            return ""
        if after.timed_out:
            return f"the statement ran past the time limit · {_runs_text(t, after)}"
        return (f"{fmt.count(after.blocks, 'block per call', 'blocks per call')} · {fmt.ms(after.ms)} · "
                f"{_runs_text(t, after)}")
    if before is None or after is None:
        return ""
    runs = _runs_text(t, after, before)
    if after.timed_out:
        return f"with the index, the statement ran past the time limit · {runs}"
    if before.timed_out:
        return (f"without the index, the statement ran past the time limit · with it "
                f"{fmt.count(after.blocks, 'block per call', 'blocks per call')}, {fmt.ms(after.ms)} · {runs}")
    return (f"{fmt.change(before.blocks, after.blocks, 'block per call', 'blocks per call')} · {fmt.ms(before.ms)} → "
            f"{fmt.ms(after.ms)} · {runs}")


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
    parts = []
    if t.build_seconds is not None:
        parts.append(f"built in {fmt.ms(t.build_seconds * 1000)}")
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
    word = "candidate index" if summary.candidates == 1 else "candidate indexes"
    return f"{where} · {summary.tested} of {summary.candidates} {word} tested"


def low_volume_text(n: int) -> str:
    if n == 1:
        return "1 more statement below the minimum call count also uses this table"
    return f"{n} more statements below the minimum call count also use this table"


def render_markdown(review: Review, slack_preview: list[str] | None = None) -> str:
    out: list[str] = [f"# {review_title(review)}", ""]
    if p := review.period:
        out.append(f"- Period: {fmt.day(p.start)} to {fmt.day(p.end)} ({fmt.duration(p.days)})")
    out.append(f"- Source: `{review.source_name}`, PostgreSQL {review.server_version}")
    out.append(f"- Generated: {review.generated_at:%Y-%m-%d %H:%M} UTC")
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
    out.append("")
    for f in review.findings:
        clause = f" {trial_clause(f.trial)}" if f.trial is not None else ""
        out.append(f"{f.rank}. **{f.label}** — {fmt.pct(f.share_pct)} of database time — {f.reason}{clause}")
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
        out += ["", f.explanation, ""]
        if f.candidate_index:
            out += [f"Suggested index ({CANDIDATE_LABEL}):", "", "```sql", f.candidate_index, "```", ""]
        if f.trial is not None:
            out += [f"{trial_title(f.trial)}:", ""]
            out += [f"- {label}: {text}" if label else f"- {text}" for label, text in trial_bullets(f.trial)]
            out.append("")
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
    out += [f"### Unused indexes ({len(h.unused)}, {fmt.size(h.unused_bytes)})", ""]
    if h.unused:
        out += [f"> {UNUSED_CAUTION}", "", "| Index | Table | Size | Scans | Last scan | Table writes |",
                "|---|---|---|---|---|---|"]
        for u in h.unused:
            ix = u.index
            out.append(f"| `{ix.name}` | {ix.table_name} | {fmt.size(ix.bytes)} | {ix.idx_scan:,} | "
                       f"{last_scan(ix)} | {u.table_writes:,} |")
    else:
        out.append("None.")
    out += ["", f"### Duplicate indexes ({len(h.duplicates)})", ""]
    if h.duplicates:
        for d in h.duplicates:
            out.append(f"- `{d.redundant.name}` ({fmt.size(d.redundant.bytes)}) is covered by "
                       f"`{d.covered_by.name}` on {d.redundant.table_name}: `{d.redundant.definition}` vs "
                       f"`{d.covered_by.definition}`")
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
        out += ["| Table | Rows | Dead rows | All-visible pages | Last autovacuum | Status |",
                "|---|---|---|---|---|---|"]
        for v in h.vacuum:
            t = v.table
            visible = t.all_visible_ratio
            out.append(f"| {t.qualified} | {fmt.rows(t.reltuples)} | {t.n_dead_tup:,} ({t.dead_ratio:.0%}) | "
                       f"{'n/a' if visible is None else f'{visible:.0%}'} | {fmt.day(t.last_autovacuum)} | "
                       f"{v.reason if v.flagged else 'ok'} |")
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
