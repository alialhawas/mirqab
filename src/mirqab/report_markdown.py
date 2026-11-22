from pathlib import Path

from mirqab import fmt
from mirqab.analyze.indexes import UNUSED_CAUTION
from mirqab.analyze.statements import SLOW_STATEMENT_MS
from mirqab.models import Consequences, Finding, Review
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


def period_title(review: Review) -> str:
    p = review.period
    if p is None:
        return f"Database review: {review.database}"
    return (f"Database review: {review.database} — {fmt.duration(p.days)} "
            f"({fmt.day(p.start)} to {fmt.day(p.end)})")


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
    else:
        lines.append("Writers: no other reviewed statement writes to this table.")
    if c.readers:
        lines.append("Readers (their plan may change):")
        lines += [f"  - {r.label} — {r.rate} — {fmt.pct(r.share_pct)}"
                  for r in c.readers[:limit]]
    else:
        lines.append("Readers: no other reviewed statement reads this table.")
    if c.low_volume_statements:
        lines.append(f"{c.low_volume_statements} more statements below the minimum call count also use this table.")
    lines.append(f"Benefit is at most {fmt.pct(c.benefit_upper_bound_pct)} of database time (this statement's "
                 "share; an upper bound). Test the candidate on a copy of the database before applying.")
    return lines


def render_markdown(review: Review, slack_preview: list[str] | None = None) -> str:
    out: list[str] = [f"# {period_title(review)}", ""]
    out.append(f"- Source: `{review.source_name}`, PostgreSQL {review.server_version}")
    out.append(f"- Generated: {review.generated_at:%Y-%m-%d %H:%M} UTC")
    if review.stopped:
        out += ["", "## Review stopped", "", review.stopped, ""]
        return "\n".join(out)
    for note in review.notes:
        out.append(f"- Note: {note}")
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
        out.append(f"{f.rank}. **{f.label}** — {fmt.calls_rate(f.statement.calls, f.statement.days)} — "
                   f"{fmt.pct(f.share_pct)} — {f.headline}")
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


def other_statement_line(s) -> str:
    text = " ".join(split_comments(s.query)[1].split())
    text = text if len(text) <= 120 else text[:120] + "…"
    return (f"{text} — {s.calls:,} calls, mean {s.mean_ms / 1000:,.1f} s, "
            f"{fmt.num(s.blocks_per_call)} blocks per call")


def other_user_summary(review: Review) -> str:
    parts = []
    for u in review.other_users:
        part = f"`{u.rolname}` used {fmt.pct(u.share_pct)} of database time"
        limit = SLOW_STATEMENT_MS // 1000
        if u.slow_statements == 1:
            part += f"; 1 statement averages more than {limit} s"
        elif u.slow_statements > 1:
            part += f"; {u.slow_statements} statements average more than {limit} s each"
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
