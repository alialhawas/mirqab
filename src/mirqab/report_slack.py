import re
from dataclasses import dataclass, field

from mirqab import fmt
from mirqab import hypothetical as H
from mirqab.analyze.indexes import UNUSED_CAUTION
from mirqab.analyze.statements import FIRST_RUN_NOTE
from mirqab.models import (
    FOLLOWUP_APPLIED,
    FOLLOWUP_DECLINED,
    FOLLOWUP_IN_PROGRESS,
    FOLLOWUP_OPEN,
    FOLLOWUP_STOPPED,
    RESULT_WORSE,
    Consequences,
    Finding,
    Followup,
    Review,
)
from mirqab.report_markdown import (
    EXPECTED_LABEL,
    HYPOTHETICAL_LABEL,
    LLM_LABEL,
    REVERT_TEXT,
    evidence,
    followup_bullets,
    followup_intro,
    followup_label,
    followup_sentence,
    followup_title,
    hide_check_text,
    hide_checks_ran,
    hide_counts,
    hypothetical_line,
    hypothetical_sentence,
    inactive_intro,
    inactive_parts,
    llm_footer,
    llm_lines,
    low_volume_text,
    other_statement_parts,
    projection_sentence,
    projection_total_text,
    reset_note,
    revert_note,
    review_title,
    scans_text,
    slow_statements_text,
    statistics_result_sentence,
    statistics_trial_title,
    summary_reason,
    trial_bullets,
    trial_summary_text,
    trial_title,
    usage_window_text,
)
from mirqab.sqllex import split_comments

SLACK_LIMIT = 3500
QUERY_PREVIEW = 600
FENCE = "```"
SLACK_CANDIDATE_LABEL = "candidate, test on a copy of the database before applying"
CONSEQUENCE_LIMIT = 5
HYGIENE_LIMIT = 10
INACTIVE_LIMIT = 10
FOLLOWUP_SUMMARY_LIMIT = 3
SUMMARY_TARGET = 1100
FOLLOWUP_PRIORITY = (FOLLOWUP_IN_PROGRESS, FOLLOWUP_DECLINED, FOLLOWUP_OPEN, FOLLOWUP_STOPPED)
MORE_IN_THREAD = " more in the thread."
MORE_BELOW = " more below."
DETAILS_BELOW = " Details below."


def esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def italic(text: str) -> str:
    return text if "`" in text or "*" in text else f"_{text}_"


def bold(text: str) -> str:
    return text if "`" in text or "*" in text else f"*{text}*"


def code(text: str) -> str:
    return text if "`" in text else f"`{text}`"


def capital(text: str) -> str:
    return text[:1].upper() + text[1:]


THREAD_POINTER = "_Full detail in the thread._"
WEBHOOK_POINTER = "_Full detail below._"
WEBHOOK_CUT_POINTER = "_Detail below is shortened; the full report has all of it._"


@dataclass
class SlackReport:
    summary: str
    details: list[str] = field(default_factory=list)

    def summary_message(self) -> str:
        return f"{self.summary}\n{THREAD_POINTER}" if self.details else self.summary

    def thread_messages(self) -> list[str]:
        out = split_message(self.summary_message())
        for detail in self.details:
            out.extend(split_message(detail))
        return out

    def webhook_message(self, report_path: str | None) -> str:
        footer = f"\n\n_Full report: {esc(report_path)}_" if report_path else ""
        summary = self.summary.replace(MORE_IN_THREAD, MORE_BELOW).replace(H.DETAILS_IN_THREAD, DETAILS_BELOW)
        if not self.details:
            return truncate(summary, SLACK_LIMIT - len(footer)) + footer
        body = "".join("\n\n" + d for d in self.details)
        text = f"{summary}\n{WEBHOOK_POINTER}{body}"
        if len(text) + len(footer) <= SLACK_LIMIT:
            return text + footer
        pointer = WEBHOOK_CUT_POINTER if report_path else "_Detail below is shortened._"
        note = "\n\n_Details truncated._" + footer
        return truncate(f"{summary}\n{pointer}{body}", SLACK_LIMIT - len(note)) + note


def short_label(f: Finding) -> str:
    if f.caller or len(f.tables) <= 2:
        return f.label
    return f"{f.kind} on {f.tables[0]} +{len(f.tables) - 1}"


def render_summary(review: Review) -> str:
    title = f"*{esc(review_title(review))}*"
    if p := review.period:
        title += f" · {fmt.duration(p.days)} to {fmt.day(p.end)}"
    lines = [title]
    if review.stopped:
        lines += ["", esc(review.stopped)]
        return "\n".join(lines)
    if review.findings:
        verb = "covers" if len(review.findings) == 1 else "cover"
        head = (f"{fmt.plural(len(review.findings), 'finding')} {verb} {fmt.pct(review.covered_share_pct)} "
                "of database time.")
    else:
        head = "No statement passed the thresholds this period."
    if clause := first_run_clause(review):
        head += " " + clause
    lines.append(head)
    if review.findings and (total := projection_total_text(review.projection, short=True)):
        lines.append(total)
    if review.findings:
        lines.append("")
    for f in review.findings:
        new = " · new" if f.new else ""
        lines += [bold(f"{f.rank}. {esc(short_label(f))} · {fmt.pct(f.share_pct)}{new}"), esc(summary_reason(f))]
    tail = [""]
    if review.inactive:
        tail.append(f"Not ranked: {fmt.plural(len(review.inactive), 'statement')} that stopped running since "
                    "the last reading.")
    tail.append(index_line(review))
    if review.hypopg is not None and review.hypopg.suggestion:
        tail.append(esc(H.slack_suggestion(review.hypopg)))
    if review.followups:
        used = len("\n".join(lines + tail)) + len(THREAD_POINTER) + 2
        lines += ["", *followup_summary(review, SUMMARY_TARGET - used)]
    return "\n".join(lines + tail)


def _priority(fu: Followup) -> int:
    if fu.revert_suggested:
        return 0
    if fu.status == FOLLOWUP_APPLIED:
        return 1
    if fu.result == RESULT_WORSE:
        return 2
    return 3 + FOLLOWUP_PRIORITY.index(fu.status)


def _more_line(n: int) -> str:
    return f"• +{n}{MORE_IN_THREAD}"


def followup_summary(review: Review, budget: int = SUMMARY_TARGET) -> list[str]:
    """The most telling follow-ups first, as many as fit the budget (at least one, at most FOLLOWUP_SUMMARY_LIMIT)."""
    ordered = sorted(review.followups, key=_priority)
    lines = ["*Since the last review*"]
    for fu in ordered[:FOLLOWUP_SUMMARY_LIMIT]:
        line = f"• {esc(followup_label(fu))}: {esc(followup_sentence(fu, short=True))}"
        rest = len(ordered) - len(lines)
        reserve = len(_more_line(rest)) + 1 if rest else 0
        if len(lines) > 1 and len("\n".join([*lines, line])) + reserve > budget:
            break
        lines.append(line)
    if len(lines) - 1 < len(ordered):
        lines.append(_more_line(len(ordered) - len(lines) + 1))
    return lines


def render_followups(review: Review) -> str | None:
    if not review.followups:
        return None
    lines = ["*Since the last review*", esc(followup_intro(review))]
    if note := reset_note(review):
        lines += ["", italic(esc(note))]
    for fu in review.followups:
        lines += ["", bold(f"{esc(fu.label)} · {followup_title(fu)}")]
        lines += [f"• {label}: {esc(text)}" if label else f"• {esc(text)}" for label, text in followup_bullets(fu)]
        if fu.revert_sql:
            lines += [italic(REVERT_TEXT), f"{FENCE}{esc(fu.revert_sql)}{FENCE}", esc(revert_note(fu))]
    return "\n".join(lines)


def first_run_clause(review: Review) -> str:
    p = review.period
    if p is None or not p.first_run:
        return ""
    if p.reason.startswith("no snapshot"):
        return "No reading since the pg_stat_statements reset: totals since then."
    return "First run: totals since the pg_stat_statements reset."


def index_line(review: Review) -> str:
    h = review.hygiene
    parts = []
    if h.unused:
        parts.append(f"{len(h.unused)} unused ({fmt.size(h.unused_bytes)})")
    if h.duplicates:
        parts.append(fmt.plural(len(h.duplicates), "duplicate"))
    if h.invalid:
        parts.append(f"{len(h.invalid)} invalid")
    if h.fk_missing:
        parts.append(fmt.plural(len(h.fk_missing), "foreign key without an index", "foreign keys without an index"))
    if not parts:
        return "Indexes: nothing to report."
    text = "Indexes: " + " · ".join(parts) + "."
    safe, checked = hide_counts(h)
    if checked:
        text += f" Production planner: {safe} of {fmt.plural(checked, 'drop candidate')} safe to drop."
    return text


def render_report_details(review: Review) -> str:
    notes = list(review.notes)
    p = review.period
    if p is not None and p.first_run and p.reason and not any(n.startswith(p.reason) for n in notes):
        notes.insert(0, p.reason)
    if review.inactive_unchecked and FIRST_RUN_NOTE not in notes:
        notes.append(FIRST_RUN_NOTE)
    about_period = [n for n in notes if n == FIRST_RUN_NOTE or (p is not None and p.reason and n.startswith(p.reason))]
    other_notes = [n for n in notes if n not in about_period]
    lines = ["*Report details*"]
    period = [f"{fmt.when(p.start)} to {fmt.when(p.end)} · {fmt.duration(p.days)}"] if p is not None else []
    if period or about_period:
        lines += ["", "*Period*", *(f"• {esc(capital(n))}" for n in period + about_period)]
    if other_notes:
        lines += ["", "*Notes*", *(f"• {esc(capital(n))}" for n in other_notes)]
    if review.hypopg is not None and review.hypopg.suggestion:
        lines += ["", f"*{H.suggestion_title(review.hypopg)}*", esc(review.hypopg.suggestion)]
    if review.llm and review.llm.overview:
        lines += ["", "*Overview*", esc(review.llm.overview)]
    roles = ", ".join(review.app_roles) or "none"
    lines += ["", "*Roles*",
              f"• Reviewed: {esc(roles)}" + (" (picked automatically)" if review.roles_auto_selected else "")]
    if review.ignored_roles:
        lines.append("• Ignored: " + esc(" · ".join(f"{r} ({why})" for r, why in review.ignored_roles.items())))
    lines += ["", "*Thresholds*",
              f"• Minimum {review.min_calls:,} calls and {fmt.pct(review.min_share_pct)} of the reviewed roles' "
              "time in the period. Percentages are of the reviewed roles' time."]
    if review.trial is not None:
        lines += ["", "*Staging trial*", f"• {esc(trial_summary_text(review.trial))}"]
        lines += [f"• {esc(w)}" for w in review.trial.warnings]
    if review.inactive:
        lines += ["", "*No longer running*", esc(inactive_intro(review))]
        lines += [f"• {esc(' · '.join(inactive_parts(s)))}" for s in review.inactive[:INACTIVE_LIMIT]]
        lines += _more(len(review.inactive), INACTIVE_LIMIT)
    if footer := llm_footer(review):
        lines += ["", italic(esc(footer))]
    return "\n".join(lines)


def _more(total: int, shown: int, where: str = " in the full report") -> list[str]:
    return [f"• and {total - shown} more{where}"] if total > shown else []


def number_lines(f: Finding) -> list[str]:
    s = f.statement
    if s.days >= 1:
        calls = f"*{fmt.num(s.calls / s.days)}* calls/day ({s.calls:,} in the period)"
    else:
        calls = f"*{s.calls:,}* calls in {fmt.duration(s.days)}"
    first = (f"*{fmt.pct(f.share_pct)}* of database time ({fmt.hours(s.total_exec_time / 3_600_000)}) · {calls} · "
             f"*{fmt.ms(s.mean_ms)}* per call")
    return [first, " · ".join(evidence(f)[3:])]


NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?%?")


def remaining_flags(flags: list[str], shown: str) -> list[str]:
    plain = shown.replace("*", "")

    def present(token: str) -> bool:
        return re.search(rf"(?<![\d.,]){re.escape(token)}(?![\d%]|[.,]\d)", plain) is not None

    return [flag for flag in flags if not (numbers := NUMBER.findall(flag)) or not all(map(present, numbers))]


def render_finding(f: Finding, review: Review | None = None) -> str:
    total = len(review.findings) if review is not None else 0
    title = f"Finding {f.rank} of {total}" if total else f"Finding {f.rank}"
    lines = [bold(f"{title} · {esc(f.label)}"), f"> {bold(esc(capital(f.headline)))}", ""]
    if review is not None and (plain := llm_lines(review, f)):
        lines += [f"*{LLM_LABEL}*", *(f"• *{label}:* {esc(text)}" for label, text in plain), ""]
    numbers = number_lines(f)
    lines += numbers
    if flags := remaining_flags(f.flags, "\n".join(numbers)):
        lines.append(italic(esc("Also: " + " · ".join(flags))))
    lines += ["", "*What is wrong*", esc(f.explanation)]
    if f.option_projection is not None:
        lines.append(f"*{EXPECTED_LABEL}:* {esc(projection_sentence(f.option_projection))}")
    if f.candidate_index:
        lines += ["", f"*What to try* · {SLACK_CANDIDATE_LABEL}", f"{FENCE}{esc(f.candidate_index)}{FENCE}"]
    if hypothetical_line(f.hypothetical):
        lines.append(f"*{HYPOTHETICAL_LABEL}:* {esc(hypothetical_sentence(f.hypothetical))}")
    if f.trial is not None:
        lines += ["", bold(esc(trial_title(f.trial)))]
        lines += [f"• {label}: {esc(text)}" if label else f"• {esc(text)}" for label, text in trial_bullets(f.trial)]
    if f.index_projection is not None:
        lines.append(f"*{EXPECTED_LABEL}:* {esc(projection_sentence(f.index_projection))}")
    if (c := f.statistics) is not None:
        lines += ["", f"*Statistics candidate* · no write cost, ANALYZE a little slower, other plans on "
                      f"{esc(c.qualified)} may change: {code(esc(c.sql))}"]
        if c.trial is not None:
            lines.append(f"• {esc(statistics_trial_title(c.trial))}: {esc(statistics_result_sentence(c, c.trial))}")
        if c.projection is not None:
            lines.append(f"*{EXPECTED_LABEL}:* {esc(projection_sentence(c.projection))}")
    if f.consequences:
        lines += ["", "*What the change touches*", *consequence_bullets(f.consequences)]
    query = " ".join(split_comments(f.statement.query)[1].split())
    lines += ["", "*Statement*", f"{FENCE}{esc(truncate(query, QUERY_PREVIEW))}{FENCE}"]
    if f.plan_note:
        lines.append(italic(esc(f"Plan: {f.plan_note}")))
    return "\n".join(lines)


def _joined(items: list[str], limit: int = CONSEQUENCE_LIMIT) -> str:
    text = " · ".join(items[:limit])
    return text + (f" · and {len(items) - limit} more" if len(items) > limit else "")


def consequence_bullets(c: Consequences) -> list[str]:
    bare = c.table.rsplit(".", 1)[-1]
    lines = [f"• Table {esc(c.table)}: ~{fmt.rows(c.reltuples)} rows, {fmt.size(c.total_bytes)}, "
             f"{fmt.plural(c.index_count, 'existing index', 'existing indexes')}"]
    if c.writers:
        names = [w.kind if w.label in (f"{w.kind} on {c.table}", f"{w.kind} on {bare}") else w.label
                 for w in c.writers]
        items = [f"{name} {w.rate}" for name, w in zip(names, c.writers, strict=True)]
        lines.append(f"• Writes that maintain one more index entry: {esc(_joined(items))}")
    else:
        lines.append("• No other reviewed statement writes to this table.")
    if c.readers:
        items = [f"{r.label} {r.rate} ({fmt.pct(r.share_pct)})" for r in c.readers]
        lines.append(f"• Reads whose plan may change: {esc(_joined(items))}")
    else:
        lines.append("• No other reviewed statement reads this table.")
    if c.low_volume_statements:
        lines.append(f"• {low_volume_text(c.low_volume_statements)}")
    lines.append(f"• Benefit is at most {fmt.pct(c.benefit_upper_bound_pct)} of database time "
                 "(this statement's share; an upper bound)")
    return lines


HIDE_INTRO = ("Planner without it: the production planner's plan for the busiest statements on the table with the "
              "index hidden in Mirqab's session (plain EXPLAIN only).")


def _hide_suffix(text: str) -> str:
    return f" · planner without it: {esc(text)}" if text else ""


def render_hygiene(review: Review) -> str | None:
    h = review.hygiene
    if not (h.unused or h.duplicates or h.invalid or h.fk_missing):
        return None
    lines = ["*Index clean-up*"]
    if window := usage_window_text(h.usage_window, h.usage_window.required_days if h.usage_window else None):
        lines.append(italic(esc(window)))
    if hide_checks_ran(h):
        lines.append(italic(HIDE_INTRO))
    if h.unused:
        lines += ["", f"*Unused indexes ({len(h.unused)}, {fmt.size(h.unused_bytes)})*"]
        for u in h.unused[:HYGIENE_LIMIT]:
            ix = u.index
            lines.append(f"• {code(esc(ix.name))} on {esc(ix.table_name)} · {fmt.size(ix.bytes)} · "
                         f"{scans_text(ix)} · table writes {u.table_writes:,}"
                         + _hide_suffix(hide_check_text(u.hide_check, ix.table_name)))
        lines += _more(len(h.unused), HYGIENE_LIMIT)
        lines.append(italic(esc(UNUSED_CAUTION)))
    if h.duplicates:
        size = sum({d.redundant.index_id: d.redundant.bytes for d in h.duplicates}.values())
        lines += ["", f"*Duplicate indexes ({len(h.duplicates)}, {fmt.size(size)})*"]
        lines += [f"• {code(esc(d.redundant.name))} is covered by {code(esc(d.covered_by.name))} · "
                  f"{fmt.size(d.redundant.bytes)}" + _hide_suffix(hide_check_text(d.hide_check, d.redundant.table_name))
                  for d in h.duplicates[:HYGIENE_LIMIT]]
        lines += _more(len(h.duplicates), HYGIENE_LIMIT)
    if h.invalid:
        size = sum(ix.bytes for ix in h.invalid)
        lines += ["", f"*Invalid indexes ({len(h.invalid)}, {fmt.size(size)})*",
                  "_Failed concurrent builds; drop and rebuild them._"]
        lines += [f"• {code(esc(ix.name))} on {esc(ix.table_name)} · {fmt.size(ix.bytes)}"
                  for ix in h.invalid[:HYGIENE_LIMIT]]
        lines += _more(len(h.invalid), HYGIENE_LIMIT)
    if h.fk_missing:
        lines += ["", f"*Foreign keys without an index ({len(h.fk_missing)})*"]
        lines += [f"• {code(esc(m.fk.name))} on {esc(m.fk.table_name)} ({esc(', '.join(m.fk.columns))})"
                  for m in h.fk_missing[:HYGIENE_LIMIT]]
        lines += _more(len(h.fk_missing), HYGIENE_LIMIT)
    return "\n".join(lines)


def render_other_users(review: Review) -> str | None:
    if not review.other_users:
        return None
    lines = ["*Other database users*",
             "_Not reviewed for index advice, but their load competes with the application._"]
    for u in review.other_users:
        line = f"{bold(esc(u.rolname))} · *{fmt.pct(u.share_pct)}* of database time ({fmt.hours(u.hours)})"
        if slow := slow_statements_text(u):
            line += f" · {slow}"
        lines += ["", line]
        for s in u.heaviest:
            text, stats = other_statement_parts(s)
            lines.append(f"• {code(esc(text))} · {esc(' · '.join(stats))}")
    return "\n".join(lines)


def render_slack(review: Review) -> SlackReport:
    report = SlackReport(render_summary(review))
    if review.stopped:
        return report
    report.details = [render_report_details(review), *(render_finding(f, review) for f in review.findings)]
    if followups := render_followups(review):
        report.details.append(followups)
    if others := render_other_users(review):
        report.details.append(others)
    if hygiene := render_hygiene(review):
        report.details.append(hygiene)
    return report


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: max(0, limit - 1)]
    if cut.count(FENCE) % 2 == 1:
        cut = cut[: max(0, limit - 1 - len(FENCE))] + "…" + FENCE
        return cut
    return cut + "…"


def _paragraphs(text: str) -> list[str]:
    blocks, current, in_code = [], [], False
    for line in text.split("\n"):
        if line == "" and not in_code:
            if current:
                blocks.append("\n".join(current))
            current = []
            continue
        current.append(line)
        if line.count(FENCE) % 2 == 1:
            in_code = not in_code
    if current:
        blocks.append("\n".join(current))
    return blocks


def split_message(text: str, limit: int = SLACK_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for block in _paragraphs(text):
        joined = block if not current else current + "\n\n" + block
        if len(joined) <= limit:
            current = joined
            continue
        if current:
            chunks.append(current)
        if len(block) <= limit:
            current = block
        else:
            parts = _split_lines(block, limit)
            chunks.extend(parts[:-1])
            current = parts[-1]
    if current:
        chunks.append(current)
    return chunks


def _split_lines(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    in_code = False
    for line in text.split("\n"):
        pieces = [line[i:i + limit - 20] for i in range(0, len(line), limit - 20)] or [""]
        for piece in pieces:
            addition = piece if not current else "\n" + piece
            closing = FENCE if in_code else ""
            if len(current) + len(addition) + len(closing) > limit:
                chunks.append(current + closing)
                current = (FENCE if in_code else "") + piece
            else:
                current += addition
            if piece.count(FENCE) % 2 == 1:
                in_code = not in_code
    if current:
        chunks.append(current)
    return chunks
