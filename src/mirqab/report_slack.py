import re
from dataclasses import dataclass, field

from mirqab import fmt
from mirqab import hypothetical as H
from mirqab import projection as P
from mirqab.analyze.indexes import UNUSED_CAUTION
from mirqab.analyze.statements import FIRST_RUN_NOTE
from mirqab.index_summary import finding_summary
from mirqab.models import (
    DECISION_DECLINED,
    DECISION_PR,
    FOLLOWUP_APPLIED,
    FOLLOWUP_DECLINED,
    FOLLOWUP_IN_PROGRESS,
    FOLLOWUP_OPEN,
    FOLLOWUP_STOPPED,
    HYPO_NOT_RUN,
    HYPO_WOULD_NOT_USE,
    HYPO_WOULD_USE,
    RESULT_IMPROVED,
    RESULT_MIXED,
    RESULT_WORSE,
    RUN_MEASURED,
    STATS_CONFIRMED,
    STATS_NOT_REPRODUCED,
    STATS_PLAN_UNCHANGED,
    STATS_SMALL_GAIN,
    TRIAL_ALREADY_PRESENT,
    TRIAL_CONFIRMED,
    TRIAL_NOT_USED,
    TRIAL_SMALL_GAIN,
    Consequences,
    Decision,
    Finding,
    Followup,
    HypotheticalResult,
    ProjectionTotal,
    Review,
    TrialResult,
)
from mirqab.report_markdown import (
    EXPECTED_LABEL,
    HYPOTHETICAL_LABEL,
    LLM_LABEL,
    MEASURED_TITLE,
    REVERT_TEXT,
    STATUS_DECLINED,
    STATUS_PR,
    attempt_label,
    candidate_note,
    compared_pair,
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
    measured_cells,
    measured_points,
    movement,
    nothing_counted,
    nothing_counted_reason,
    other_statement_parts,
    projection_sentence,
    recorded_decision,
    reset_note,
    revert_note,
    review_title,
    scans_text,
    slow_statements_text,
    statistics_result_sentence,
    statistics_trial_title,
    status_lines,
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
DETAILS_BELOW = " Details below."
STYLE_SHORT, STYLE_FULL = "short", "full"
SHORT_FINDINGS = 5
DIGEST_FINDINGS = 3
SHORT_SUBJECT = 100
SHORT_CHANGE = 200
SHORT_PR_LIMIT = 3
SHORT_REASON = 220
NO_CHANGE_SHORT = "none proposed"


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
ATTACHED_POINTER = "_In this thread: the slides and the full report, two HTML files to open in a browser._"
WEBHOOK_POINTER = "_Full detail below._"
WEBHOOK_CUT_POINTER = "_Detail below is shortened; the full report has all of it._"
SHORT_ATTACHED_POINTER = "_Slides and full report in this thread. Reply here to ask about a finding._"
DETAILS_IN_REPORT = " Details in the full report."
MORE_IN = re.compile(r"( more(?: findings?)?) in the thread\.")


def _retarget(text: str, where: str, details: str) -> str:
    """The summary with its "in the thread" pointers sent `where` instead."""
    return MORE_IN.sub(lambda m: f"{m.group(1)} {where}.", text).replace(H.DETAILS_IN_THREAD, details)


@dataclass
class SlackReport:
    """`style` "full": the summary has a block per finding, and the details go into the thread when the files cannot
    be attached. "short": a few lines per top finding, and the details stay in the full report."""
    summary: str
    details: list[str] = field(default_factory=list)
    style: str = STYLE_FULL
    blocks: list[dict] = field(default_factory=list)

    @property
    def short(self) -> bool:
        return self.style == STYLE_SHORT

    def summary_message(self, attached: bool = False) -> str:
        """The first message. `attached`: the slides and the full report go into the thread as files, not as replies."""
        if self.short:
            return f"{self.summary}\n\n{SHORT_ATTACHED_POINTER}" if attached else self.summary
        if attached:
            return _retarget(self.summary, "in the full report", DETAILS_IN_REPORT) + "\n" + ATTACHED_POINTER
        return f"{self.summary}\n{THREAD_POINTER}" if self.details else self.summary

    def attached_blocks(self) -> list[dict]:
        if not self.blocks:
            return []
        footer = "Slides and full report in the thread."
        return [*self.blocks, _section(footer, context=True)]

    def webhook_blocks(self, report_path: str | None) -> list[dict]:
        if not self.blocks or not report_path:
            return self.blocks
        return [*self.blocks, _section(f"Full report · {_cut(esc(report_path), 500)}", context=True)]

    def detail_messages(self) -> list[str]:
        return [part for detail in self.details for part in split_message(detail)]

    def thread_messages(self) -> list[str]:
        """What the bot posts when the files are not attached: in the short style the summary alone."""
        if self.short:
            return split_message(self.summary_message())
        return split_message(self.summary_message()) + self.detail_messages()

    def webhook_message(self, report_path: str | None) -> str:
        if self.short:
            pointer = f"_Detail in the full report: {esc(report_path)}_" if report_path else \
                "_Detail in the full report._"
            return truncate(self.summary, SLACK_LIMIT - len(pointer) - 2) + "\n\n" + pointer
        footer = f"\n\n_Full report: {esc(report_path)}_" if report_path else ""
        summary = _retarget(self.summary, "below", DETAILS_BELOW)
        if not self.details:
            return truncate(summary, SLACK_LIMIT - len(footer)) + footer
        body = "".join("\n\n" + d for d in self.details)
        text = f"{summary}\n{WEBHOOK_POINTER}{body}"
        if len(text) + len(footer) <= SLACK_LIMIT:
            return text + footer
        pointer = WEBHOOK_CUT_POINTER if report_path else "_Detail below is shortened._"
        note = "\n\n_Details truncated._" + footer
        return truncate(f"{summary}\n{pointer}{body}", SLACK_LIMIT - len(note)) + note


SUMMARY_LIMIT = SLACK_LIMIT - max(len(ATTACHED_POINTER), len(THREAD_POINTER), len(WEBHOOK_CUT_POINTER)) - 1
FOLLOWUP_BUDGET = 700


def short_label(f: Finding) -> str:
    if f.caller or len(f.tables) <= 2:
        return f.label
    return f"{f.kind} on {f.tables[0]} +{len(f.tables) - 1}"


def header_line(review: Review) -> str:
    title = f"*{esc(review_title(review))}*"
    if p := review.period:
        title += f" · {fmt.day(p.start)} to {fmt.day(p.end)} ({fmt.duration(p.days)})"
    return title


def saving_total_text(t: ProjectionTotal | None) -> str:
    """The review's expected saving in one sentence; empty when nothing was estimated."""
    if t is None or not (t.estimated or t.ceilings or t.not_counted):
        return ""
    if nothing_counted(t):
        text = f"No saving can be counted yet: {nothing_counted_reason(t, short=True)}; see each finding."
        if t.ceilings:
            text += f" Up to {fmt.pct(t.ceiling_share_pct)} from changes Mirqab cannot test."
        return text
    text = f"Expected saving if all are applied: ~{fmt.pct(t.share_saved_pct)} of database time"
    if t.ceilings:
        text += f", plus up to {fmt.pct(t.ceiling_share_pct)} from changes Mirqab cannot test"
    return text + "."


def overview_bullets(review: Review) -> list[str]:
    if review.findings:
        verb = "covers" if len(review.findings) == 1 else "cover"
        lines = [f"• {fmt.plural(len(review.findings), 'finding')} {verb} {fmt.pct(review.covered_share_pct)} of "
                 "database time."]
        if total := saving_total_text(review.projection):
            lines.append(f"• {total}")
    else:
        lines = ["• No statement passed the thresholds this period."]
    if clause := first_run_clause(review):
        lines.append(f"• {clause}")
    if review.inactive:
        n = len(review.inactive)
        lines.append(f"• Not ranked: {fmt.plural(n, 'statement')} that stopped running since the last reading.")
    return lines


INDEX_TARGET = re.compile(r'^CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?'
                          r'(?:"(?:[^"]|"")*"|\S+)\s+ON\s+(.+?);?\s*$', re.IGNORECASE | re.DOTALL)
NO_CHANGE = {"lock_wait": "none: the statement waits on locks, and an index will not help."}
MANUAL_EXPLAIN = "none proposed; needs a manual EXPLAIN (ANALYZE, BUFFERS)."
MEASURED_NO_CHANGE = "none proposed; no known pattern matched. See what the run on production measured."
NOT_SUPPORTED_SHORT = " Not supported by the measured plan."
NOT_SUPPORTED_LINE = " (not supported by the measured plan)"
PLANNER_PLAIN = {HYPO_WOULD_USE: "would use it", HYPO_WOULD_NOT_USE: "would not use it"}
STATISTICS_PLAIN = {STATS_CONFIRMED: "they help", STATS_SMALL_GAIN: "small gain", STATS_PLAN_UNCHANGED: "no change",
                    STATS_NOT_REPRODUCED: "inconclusive"}


def _unquote(name: str) -> str:
    name = name.strip()
    return name[1:-1].replace('""', '"') if len(name) > 1 and name[0] == name[-1] == '"' else name


def index_text(ddl: str) -> str:
    """A CREATE INDEX statement in a few words: "a partial index on Contacts (WorkspaceId)"."""
    match = INDEX_TARGET.match(" ".join(ddl.split()))
    if match is None:
        return f"the index {code(esc(' '.join(ddl.split())))}"
    target = match.group(2)
    table, _, rest = target.partition("(")
    columns, _, after = rest.partition(")")
    names = ", ".join(_unquote(c) for c in columns.split(","))
    kind = ("unique " if match.group(1) else "") + ("partial index" if " WHERE " in f" {after.upper()} " else "index")
    article = "an" if kind[0] in "aeiou" else "a"
    return f"{article} {kind} on {esc(_unquote(table.removeprefix('ONLY ')))} ({esc(names)})"


def _first_clause(option: str) -> str:
    head = option.split(", so ", 1)[0].rstrip(".")
    return head + "."


def change_text(f: Finding) -> str:
    if f.candidate_index:
        text = f"add {index_text(f.candidate_index)}."
    elif f.option:
        text = f"code or schema change. {esc(_first_clause(f.option))}"
    elif f.statistics is not None:
        text = ""
    elif f.diagnosis in NO_CHANGE:
        return NO_CHANGE[f.diagnosis]
    else:
        return MEASURED_NO_CHANGE if f.measured is not None and f.measured.status == RUN_MEASURED else MANUAL_EXPLAIN
    if f.candidate_index and f.measured is not None and f.measured.candidate_supported is False:
        text += NOT_SUPPORTED_SHORT
    if (c := f.statistics) is not None:
        statistics = f"extended statistics on {esc(c.qualified)} ({esc(', '.join(c.columns))})."
        text = f"{text} Also: {statistics}" if text else f"add {statistics}"
    return text


def planner_text(h: HypotheticalResult | None) -> str:
    if h is None or h.status == HYPO_NOT_RUN:
        return ""
    return PLANNER_PLAIN.get(h.status) or "could not ask"


STAGING_MOVES = {"cheap": "used, but the statement is already cheap there", "halved": "used, and it helps",
                 "fell": "used, small gain", "same": "used, no gain", "rose": "used, no gain"}


def staging_text(t: TrialResult) -> str:
    """What the staging trial showed, in a few plain words."""
    if t.status == TRIAL_ALREADY_PRESENT:
        return "already has this index"
    if t.status == TRIAL_NOT_USED:
        return "not used"
    if t.status not in (TRIAL_CONFIRMED, TRIAL_SMALL_GAIN):
        return "could not test"
    compared = compared_pair(t)
    if compared is None:
        return "used, and it helps" if t.status == TRIAL_CONFIRMED else "used, small gain"
    what, before, after = compared
    pair = (fmt.change(before, after, "block per call", "blocks per call") if what == "blocks"
            else f"estimated cost {fmt.num(before)} → {fmt.num(after)}")
    return f"{STAGING_MOVES[movement(before, after)]} ({pair})"


def saving_text(f: Finding) -> str:
    """The finding's expected saving in plain words; empty when there is no estimate."""
    estimate, ceiling = P.best(f)
    if estimate is not None and estimate.share_saved_pct > 0:
        low = " (low confidence)" if estimate.confidence == P.CONFIDENCE_LOW else ""
        return f"~{fmt.pct(estimate.share_saved_pct)} of database time{low}."
    parts = []
    if P.not_counted(f):
        parts.append(f"not counted: {P.NOT_COUNTED_SHORT.get(f.index_projection.not_counted_reason or '', '')}"
                     .rstrip(": "))
    if ceiling is not None and ceiling.share_saved_pct > 0:
        parts.append(f"up to {fmt.pct(ceiling.share_saved_pct)} of database time")
    elif estimate is not None:
        parts.append("none expected")
    return "; ".join(parts) + "." if parts else ""


FULL, NO_TESTS, BRIEF = 0, 1, 2


def tests_text(f: Finding) -> str:
    """What the production planner and the staging trial showed, in plain words; empty when nothing was tested."""
    parts = []
    if planner := planner_text(f.hypothetical):
        parts.append(f"production planner: {planner}")
    if f.trial is not None:
        parts.append(f"staging: {staging_text(f.trial)}")
    if (c := f.statistics) is not None and c.trial is not None:
        parts.append(f"statistics on staging: {STATISTICS_PLAIN.get(c.trial.status, 'could not test')}")
    return capital("; ".join(parts)) + "." if parts else ""


def status_bullets(f: Finding, review: Review | None = None) -> list[str]:
    return [f"• *{esc(label)}:* {pr_link(text) if label == STATUS_PR else esc(text)}"
            for label, text in status_lines(f, review)]


def finding_bullets(f: Finding, level: int = FULL, review: Review | None = None) -> list[str]:
    """The finding's title and bullets: the problem, the change, what the tests showed, the expected saving and what
    was recorded about it. NO_TESTS leaves out the tests; BRIEF keeps the problem, the expected saving and the record
    only (no change, tests or measured run)."""
    new = " · new" if f.new else ""
    lines = [bold(f"{f.rank}. {esc(short_label(f))} · {fmt.pct(f.share_pct)}{new}")]
    lines.append(f"• *Problem:* {esc(f.reason or capital(f.headline) + '.')}")
    if level < BRIEF and (change := change_text(f)):
        lines.append(f"• *Change:* {change}")
    if level < NO_TESTS and (tests := tests_text(f)):
        lines.append(f"• *Tests:* {esc(tests)}")
    if level < BRIEF and f.measured is not None and f.measured.summary:
        lines.append(f"• *Measured:* {esc(f.measured.summary)}")
    if saving := saving_text(f):
        lines.append(f"• *Expected saving:* {saving}")
    if level < NO_TESTS and (comparison := finding_summary(f)):
        lines.append(esc(comparison))
    return lines + status_bullets(f, review)


def index_bullets(review: Review) -> list[str]:
    h = review.hygiene
    lines = ["*Indexes*"]
    if h.unused:
        lines.append(f"• Unused: {len(h.unused)} ({fmt.size(h.unused_bytes)})")
    if h.duplicates:
        lines.append(f"• Duplicates: {len(h.duplicates)}")
    if h.invalid:
        lines.append(f"• Invalid: {len(h.invalid)}")
    if h.fk_missing:
        lines.append(f"• Foreign keys without an index: {len(h.fk_missing)}")
    safe, checked = hide_counts(h)
    if checked:
        lines.append(f"• Production planner check: {safe} of {fmt.plural(checked, 'drop candidate')} safe to drop")
    if len(lines) == 1:
        lines.append("• Nothing to report.")
    return lines


def _more_findings(n: int) -> str:
    return f"• and {fmt.plural(n, 'more finding')} in the thread."


def render_summary(review: Review) -> str:
    """The first Slack message: what the review covers, one block of bullets per finding, and the indexes. Findings
    lose their middle bullets from the last one up, then drop off, until the message fits one Slack message."""
    head = header_line(review)
    if review.stopped:
        return f"{head}\n\n{esc(review.stopped)}"
    top = [head, *overview_bullets(review)]
    tail = []
    if review.followups:
        tail.append("\n".join(followup_summary(review, FOLLOWUP_BUDGET)))
    tail.append("\n".join(index_bullets(review)))
    if review.hypopg is not None and review.hypopg.suggestion:
        tail.append(esc(H.slack_suggestion(review.hypopg)))
    blocks = ["\n".join(finding_bullets(f, review=review)) for f in review.findings]

    def text(shown: list[str]) -> str:
        hidden = len(review.findings) - len(shown)
        middle = shown + ([_more_findings(hidden)] if hidden else [])
        return "\n\n".join(["\n".join(top), *middle, *tail])

    for level in (NO_TESTS, BRIEF):
        for i in reversed(range(len(blocks))):
            if len(text(blocks)) <= SUMMARY_LIMIT:
                break
            blocks[i] = "\n".join(finding_bullets(review.findings[i], level, review))
    while blocks and len(text(blocks)) > SUMMARY_LIMIT:
        blocks.pop()
    return text(blocks)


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
    if status := status_bullets(f, review):
        lines += [*status, ""]
    if comparison := finding_summary(f):
        lines += [esc(comparison), ""]
    if review is not None and (plain := llm_lines(review, f)):
        lines += [f"*{LLM_LABEL}*", *(f"• *{label}:* {esc(text)}" for label, text in plain), ""]
    numbers = number_lines(f)
    lines += numbers
    if flags := remaining_flags(f.flags, "\n".join(numbers)):
        lines.append(italic(esc("Also: " + " · ".join(flags))))
    lines += ["", "*What is wrong*", esc(f.explanation)]
    if f.option_projection is not None:
        lines.append(f"*{EXPECTED_LABEL}:* {esc(projection_sentence(f.option_projection))}")
    lines += measured_bullets(f)
    if f.candidate_index:
        lines += ["", f"*What to try* · {SLACK_CANDIDATE_LABEL}", f"{FENCE}{esc(f.candidate_index)}{FENCE}"]
        if note := candidate_note(f):
            lines.append(italic(esc(note)))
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


def measured_bullets(f: Finding) -> list[str]:
    m = f.measured
    if m is None:
        return []
    if m.status != RUN_MEASURED:
        return ["", f"*{MEASURED_TITLE}:* {esc(m.status)} ({esc(m.reason)})."]
    lines = ["", bold(MEASURED_TITLE)]
    lines += [f"• *{label}:* {esc(text)}" if label else f"• {esc(text)}" for label, text in measured_points(m, f)]
    for n in m.nodes:
        node, blocks, share, loops, per_loop = measured_cells(n)[:5]
        lines.append(f"• {esc(node)}: {blocks} blocks ({share}), {loops} loops, {per_loop} rows per loop")
    return lines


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


KIND_PREFIX = re.compile(r"^[A-Z]+ on ")
PR_NUMBER = re.compile(r"/(\d+)/?(?:[?#].*)?$")
LINK_SAFE = re.compile(r"https?://[^\s|<>]+")


def _tables_subject(tables: list[str]) -> str:
    names = [t.rsplit(".", 1)[-1] for t in tables]
    return ", ".join(names) if len(names) <= 2 else f"{names[0]} +{len(names) - 1}"


def label_subject(label: str, tables: list[str] | tuple = ()) -> str:
    """A stored or followed-up finding's subject in a few words: its caller, or its tables without the statement kind
    and the schema."""
    match = KIND_PREFIX.match(label)
    if match is None:
        return label
    return _tables_subject(list(tables) or label[match.end():].split(", "))


def subject(f: Finding) -> str:
    if f.caller:
        return f.caller
    return _tables_subject(f.tables) if f.tables else f.kind


def short_change(f: Finding) -> str:
    if f.candidate_index:
        unsupported = f.measured is not None and f.measured.candidate_supported is False
        return f"add {index_text(f.candidate_index)}" + (NOT_SUPPORTED_LINE if unsupported else "")
    if f.option:
        clause = _first_clause(f.option).rstrip(".")
        return esc(clause[:1].lower() + clause[1:] if clause[1:2].islower() else clause)
    if (c := f.statistics) is not None:
        return f"add extended statistics on {esc(c.qualified)} ({esc(', '.join(c.columns))})"
    return NO_CHANGE_SHORT


def pr_label(url: str) -> str:
    match = PR_NUMBER.search(url)
    return f"PR #{match.group(1)}" if match else "pull request"


def pr_link(url: str) -> str:
    """A Slack link to a pull request, labelled with its number when the URL ends in one."""
    if LINK_SAFE.fullmatch(url):
        return f"<{url.replace('&', '&amp;')}|{pr_label(url)}>"
    return f"{pr_label(url)} {esc(url)}"


@dataclass
class PullRequest:
    """A pull request recorded for a statement. `rank`: the statement's finding in this review, if it is one."""
    url: str
    queryid: str
    subject: str
    rank: int | None = None
    evidence: str = ""


def _is_pr(d: Decision | None) -> bool:
    return d is not None and d.kind == DECISION_PR and bool(d.pr_url)


def pull_requests(review: Review) -> list[PullRequest]:
    """The pull requests recorded for the review's findings, then those of its follow-ups that are not among them."""
    out = [PullRequest(f.decision.pr_url, f.statement.queryid, subject(f), f.rank, finding_summary(f))
           for f in review.findings if _is_pr(f.decision)]
    seen = {(p.queryid, p.url) for p in out}
    for fu in review.followups:
        if _is_pr(fu.decision) and (fu.queryid, fu.decision.pr_url) not in seen:
            seen.add((fu.queryid, fu.decision.pr_url))
            out.append(PullRequest(fu.decision.pr_url, fu.queryid, label_subject(fu.label, fu.tables),
                                   fu.current_rank))
    return out


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = re.sub(r"&[a-z]*$", "", text[: max(0, limit - 1)].rstrip())
    if cut.count("`") % 2:
        cut = cut[: cut.rindex("`")].rstrip()
    return cut + "…"


def short_status(f: Finding, review: Review | None = None) -> str:
    """What was recorded about the finding as one bullet: its pull request link, why it was declined, or the newest
    automatic attempt. Empty when nothing was recorded."""
    d = recorded_decision(f, review)
    if d is not None:
        if d.kind == DECISION_DECLINED:
            return f"• *{STATUS_DECLINED}:* {_cut(esc(d.reason), SHORT_REASON)}"
        return f"• *{STATUS_PR}:* {pr_link(d.pr_url)}" if d.pr_url else ""
    if not f.attempts:
        return ""
    a = f.attempts[-1]
    reason = a.reason.removeprefix(f"{a.by}: ")
    return f"• *{esc(attempt_label(a))}:* {_cut(esc(reason), SHORT_REASON)}"


def finding_block(f: Finding, review: Review | None = None) -> str:
    """The finding in the short summary: its rank, subject and share in bold, then its change and what was recorded."""
    lines = [bold(f"{f.rank}. {_cut(esc(subject(f)), SHORT_SUBJECT)} · {fmt.pct(f.share_pct)}"),
             f"• *Change:* {_cut(short_change(f), SHORT_CHANGE)}"]
    if evidence := finding_summary(f):
        lines.append(esc(evidence))
    if status := short_status(f, review):
        lines.append(status)
    return "\n".join(lines)


def overview_line(review: Review) -> str:
    parts = [fmt.plural(len(review.findings), "finding"), f"{fmt.pct(review.covered_share_pct)} of database time"]
    t = review.projection
    if t is not None and (t.estimated or t.ceilings or t.not_counted):
        if not nothing_counted(t):
            parts.append(f"expected saving ~{fmt.pct(t.share_saved_pct)}")
        elif t.ceilings:
            parts.append(f"up to {fmt.pct(t.ceiling_share_pct)} from changes Mirqab cannot test")
    if review.period is not None and review.period.first_run:
        parts.append("totals since the statistics reset")
    return " · ".join(parts)


def index_section(review: Review) -> str:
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
    return "*Indexes*\n• " + " · ".join(parts) if parts else ""


def pull_request_section(prs: list[PullRequest]) -> str:
    lines = ["*Other pull requests*"]
    for p in prs[:SHORT_PR_LIMIT]:
        name = f"{p.rank}. {esc(p.subject)}" if p.rank else esc(p.subject)
        lines.append(f"• {pr_link(p.url)} · {name}")
        if p.evidence:
            lines.append(esc(p.evidence))
    if len(prs) > SHORT_PR_LIMIT:
        lines.append(f"• +{len(prs) - SHORT_PR_LIMIT} more")
    return "\n".join(lines)


def _short_text(review: Review, shown: list[Finding]) -> str:
    blocks = ["\n".join([header_line(review), overview_line(review)]), *(finding_block(f, review) for f in shown)]
    if rest := len(review.findings) - len(shown):
        blocks.append(f"_+{rest} more in the full report_")
    on_blocks = {f.statement.queryid for f in shown}
    if others := [p for p in pull_requests(review) if p.queryid not in on_blocks]:
        blocks.append(pull_request_section(others))
    if indexes := index_section(review):
        blocks.append(indexes)
    return "\n\n".join(blocks)


def render_short_summary(review: Review) -> str:
    """The short first Slack message: a block per top finding, the other recorded pull requests and the index counts.
    Findings drop off from the last one up until the message fits one Slack message."""
    if not review.findings:
        return _retarget(render_summary(review), "in the full report", DETAILS_IN_REPORT)
    shown = review.findings[:SHORT_FINDINGS]
    while len(shown) > 1 and len(_short_text(review, shown)) > SUMMARY_LIMIT:
        shown = shown[:-1]
    return _short_text(review, shown)


def _section(text: str, *, context: bool = False) -> dict:
    content = {"type": "mrkdwn", "text": text, "verbatim": True}
    if context:
        return {"type": "context", "elements": [content]}
    return {"type": "section", "text": content}


def _digest_link(url: str) -> str:
    link = pr_link(url)
    return link if len(link) <= 500 else "PR in the full report"


def _action(f: Finding, review: Review) -> tuple[str, str]:
    decision = recorded_decision(f, review)
    if _is_pr(decision):
        return "👀 Watch", f"{_digest_link(decision.pr_url)} · Compare calls and latency after rollout."
    if decision and decision.kind == DECISION_DECLINED:
        return "⏸️ Declined", _cut(esc(decision.reason), SHORT_REASON)
    if f.measured and f.measured.candidate_supported is False:
        return "⏸️ Hold", "The measured plan doesn’t support this index."
    if f.hypothetical and f.hypothetical.status == HYPO_WOULD_NOT_USE:
        return "⏸️ Hold", "The planner would skip this index."
    if f.trial and f.trial.status in (TRIAL_NOT_USED, TRIAL_SMALL_GAIN):
        return "⏸️ Hold", "The staging test didn’t show a clear benefit. Check the plan on representative data."
    if f.trial and f.trial.status == TRIAL_ALREADY_PRESENT:
        return "🔎 Verify", "Staging already has this index. Check coverage before adding another."
    if f.attempts:
        attempt = f.attempts[-1]
        reason = attempt.reason.removeprefix(f"{attempt.by}: ")
        return "⏸️ Hold", _cut(esc(reason), SHORT_REASON) or "Check the previous attempt in the report."
    change = short_change(f)
    if change == NO_CHANGE_SHORT:
        return "🔎 Investigate", "Check lock waits." if f.diagnosis == "lock_wait" else "Review the query plan."
    return "🧪 Test", _cut(capital(change), SHORT_CHANGE)


def _needs_attention(fu: Followup) -> bool:
    return (fu.revert_suggested or fu.writes_slower or fu.result in (RESULT_WORSE, RESULT_MIXED)
            or fu.status == FOLLOWUP_OPEN)


def _followup_line(fu: Followup) -> str:
    name = _cut(esc(label_subject(fu.label, fu.tables)), SHORT_SUBJECT)
    label = "📉 Improved" if fu.result == RESULT_IMPROVED else "👀 Watch"
    if _needs_attention(fu):
        label = "🚨 Review"
    if fu.before and fu.after and fu.result in (RESULT_IMPROVED, RESULT_WORSE, RESULT_MIXED):
        a, b = fu.before, fu.after
        detail = (f"{fmt.ms(a.mean_ms)} → {fmt.ms(b.mean_ms)} per call · "
                  f"{fmt.num(a.blocks_per_call)} → {fmt.num(b.blocks_per_call)} blocks per call")
        if fu.writes_slower:
            detail += " · Writes slowed down."
        if fu.revert_suggested:
            detail += " · Review the rollback recommendation."
    else:
        detail = _cut(esc(followup_sentence(fu, short=True)), SHORT_REASON)
    return f"*{label}* · {name}\n{detail}"


def _headline(top: list[Finding], attention: bool, maintenance: bool) -> str:
    if top:
        name = " ".join(subject(top[0]).split())[:SHORT_SUBJECT]
        if top[0].statement.mean_ms >= 1000:
            return f"🐢 {name} took the scenic route."
        return f"☕ {name} called. Again."
    if attention:
        return "🔎 A follow-up needs another look"
    if maintenance:
        return "🧹 The queries are quiet. Housekeeping isn’t."
    return "⚡ Mirqab in 10 seconds"


def _lead(finding: Finding) -> str:
    stmt = finding.statement
    minutes = stmt.total_exec_time / 60_000
    spent = f"{fmt.num(minutes / stmt.days)} min/day" if stmt.days >= 1 else f"{fmt.num(minutes)} min"
    mean = f"{stmt.mean_ms:.2f} ms" if 0.01 <= stmt.mean_ms < 1000 else fmt.ms(stmt.mean_ms)
    return (f"*{fmt.calls_rate(stmt.calls, stmt.days)}* at {mean} each on average. "
            f"That adds up to *{spent}* of database time.")


def _daily_blocks(review: Review) -> list[dict]:
    indexes = index_section(review)
    vacuum = sum(v.flagged for v in review.hygiene.vacuum)
    followups = sorted(review.followups, key=lambda fu: (not _needs_attention(fu), _priority(fu)))
    top = review.findings[:DIGEST_FINDINGS]
    attention = any(map(_needs_attention, followups))
    headline = _headline(top, attention, bool(indexes or vacuum))
    meta = _cut(esc(review.database), SHORT_SUBJECT) or "Mirqab"
    if p := review.period:
        meta += f" · {fmt.day(p.start)} to {fmt.day(p.end)}"
    if top or (review.period and review.period.first_run):
        meta += f"\n{overview_line(review)}"
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": headline}},
              _section(meta, context=True)]
    if top:
        blocks.append(_section(_lead(top[0])))
    elif not (indexes or vacuum or attention):
        blocks.append(_section("☕ *Quiet day.* No queries crossed the review thresholds. No index or vacuum flags."))
    if review.reset_since_previous:
        blocks.append(_section("⚠️ Statistics reset since the last review. Check the comparison window."))
    if followups:
        blocks.append({"type": "divider"})
        for fu in followups[:FOLLOWUP_SUMMARY_LIMIT]:
            blocks.append(_section(_followup_line(fu)))
        if (extra := len(followups) - FOLLOWUP_SUMMARY_LIMIT) > 0:
            blocks.append(_section(f"+{fmt.plural(extra, 'more follow-up')} in the full report", context=True))
    if top:
        blocks.append({"type": "divider"})
    for f in top:
        action, detail = _action(f, review)
        if evidence := finding_summary(f):
            detail += "\n" + esc(evidence)
        name = _cut(esc(subject(f)), SHORT_SUBJECT)
        blocks.append(_section(f"*{action}* · {f.rank}. *{name}* · {fmt.pct(f.share_pct)}\n{detail}"))
    if remaining := len(review.findings) - len(top):
        blocks.append(_section(f"+{fmt.plural(remaining, 'more finding')} in the full report", context=True))
    shown = {f.statement.queryid for f in top}
    links = {}
    for p in pull_requests(review):
        if p.queryid not in shown:
            links.setdefault(_digest_link(p.url), p.evidence)
    if links:
        extra = max(0, len(links) - SHORT_PR_LIMIT)
        tail = f" · +{extra} more" if extra else ""
        tracked = [link + ("\n" + esc(links[link]) if links[link] else "") for link in list(links)[:SHORT_PR_LIMIT]]
        blocks.append(_section("Also tracking · " + "\n".join(tracked) + tail, context=True))
    if indexes or vacuum:
        checks = [indexes] if indexes else []
        if vacuum:
            checks.append(f"*Vacuum* · {fmt.plural(vacuum, 'table')} flagged")
        if review.hygiene.invalid:
            invalid = fmt.plural(len(review.hygiene.invalid), "invalid index", "invalid indexes")
            checks.append(f"Check the {invalid} for interrupted builds.")
        blocks.append(_section("🧹 " + "\n".join(checks)))
    if review.notes and review.notes[0]:
        blocks.append(_section(_cut(esc(review.notes[0]), SHORT_REASON), context=True))
    return blocks


def render_slack(review: Review, style: str = STYLE_FULL) -> SlackReport:
    """The Slack messages. A stopped review is one message in either style."""
    if review.stopped:
        return SlackReport(render_summary(review))
    if style == STYLE_SHORT:
        report = SlackReport(render_short_summary(review), style=STYLE_SHORT, blocks=_daily_blocks(review))
    else:
        report = SlackReport(render_summary(review))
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
