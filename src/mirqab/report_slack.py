from dataclasses import dataclass, field

from mirqab import fmt
from mirqab.analyze.indexes import UNUSED_CAUTION
from mirqab.models import Finding, Review
from mirqab.report_markdown import (
    CANDIDATE_LABEL,
    LLM_LABEL,
    consequences_lines,
    evidence,
    llm_footer,
    llm_lines,
    other_statement_line,
    other_user_summary,
    period_title,
    scans_text,
)
from mirqab.sqllex import split_comments

SLACK_LIMIT = 3500
QUERY_PREVIEW = 600
FENCE = "```"


def esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@dataclass
class SlackReport:
    summary: str
    details: list[str] = field(default_factory=list)

    def thread_messages(self) -> list[str]:
        out = split_message(self.summary)
        for detail in self.details:
            out.extend(split_message(detail))
        return out

    def webhook_message(self, report_path: str | None) -> str:
        footer = f"\n\n_Full report: {esc(report_path)}_" if report_path else ""
        text = self.summary + "".join("\n\n" + d for d in self.details)
        if len(text) + len(footer) <= SLACK_LIMIT:
            return text + footer
        note = "\n\n_Details truncated._" + footer
        return truncate(text, SLACK_LIMIT - len(note)) + note


def _label(f: Finding) -> str:
    return f"`{esc(f.label)}`"


def render_summary(review: Review) -> str:
    lines = [f"*{esc(period_title(review))}*"]
    if review.stopped:
        lines.append(esc(review.stopped))
        return "\n".join(lines)
    if review.period and review.period.first_run and review.period.reason:
        lines.append(f"_{esc(review.period.reason[0].upper() + review.period.reason[1:])}._")
    if review.findings:
        verb = "covers" if len(review.findings) == 1 else "cover"
        lines.append(f"{fmt.plural(len(review.findings), 'finding')} {verb} {fmt.pct(review.covered_share_pct)} "
                     "of database time.")
    else:
        lines.append("No statement passed the thresholds. Nothing to fix this period.")
    if review.llm and review.llm.overview:
        lines += ["", esc(review.llm.overview)]
    lines.append("")
    for f in review.findings:
        lines.append(f"{f.rank}. {_label(f)} — {fmt.calls_rate(f.statement.calls, f.statement.days)} — "
                     f"{fmt.pct(f.share_pct)} of database time — {esc(f.headline)}")
    h = review.hygiene
    lines.append("")
    lines.append(f"Unused indexes: {len(h.unused)}, {fmt.size(h.unused_bytes)} in total." if h.unused
                 else "Unused indexes: none.")
    lines.append(f"Duplicate indexes: {len(h.duplicates)}." if h.duplicates else "Duplicate indexes: none.")
    lines.append(f"Invalid indexes: {len(h.invalid)}." if h.invalid else "Invalid indexes: none.")
    if h.fk_missing:
        lines.append(f"Foreign keys without an index: {len(h.fk_missing)}.")
    if others := other_user_summary(review):
        lines.append(esc(others))
    lines.append("")
    lines.append(f"_{esc(rules_footer(review))}_")
    if footer := llm_footer(review):
        lines.append(f"_{esc(footer)}_")
    return "\n".join(lines)


def rules_footer(review: Review) -> str:
    roles = ", ".join(review.app_roles) or "none"
    parts = [f"Reviewed roles: {roles}" + (" (picked automatically)" if review.roles_auto_selected else "") + "."]
    if review.ignored_roles:
        ignored = ", ".join(f"{r} ({why})" for r, why in review.ignored_roles.items())
        parts.append(f"Ignored: {ignored}.")
    parts.append(f"Minimum {review.min_calls:,} calls in the period.")
    parts.append("Percentages are of the reviewed roles' time.")
    return " ".join(parts)


def render_finding(f: Finding, review: Review | None = None) -> str:
    lines = [f"*{f.rank}. {esc(f.label)}*", f"_{esc(f.headline)}_", ""]
    if review is not None and (plain := llm_lines(review, f)):
        lines += [f"*{LLM_LABEL}:*", *(f"• *{label}:* {esc(text)}" for label, text in plain), ""]
    lines += [f"*Why it is slow:* {esc(f.explanation)}", f"*Evidence:* {esc(' · '.join(evidence(f)))}"]
    for flag in f.flags:
        lines.append(f"*Also:* {esc(flag)}")
    if f.plan_note:
        lines.append(f"*Plan:* {esc(f.plan_note)}")
    if f.candidate_index:
        lines += [f"*Suggested index* ({CANDIDATE_LABEL}):", f"{FENCE}{esc(f.candidate_index)}{FENCE}"]
    if f.consequences:
        lines.append("*Consequences:*")
        for line in consequences_lines(f.consequences, limit=5):
            lines.append(("    ◦ " + esc(line.strip()[2:])) if line.startswith("  ") else f"• {esc(line)}")
    query = " ".join(split_comments(f.statement.query)[1].split())
    lines += ["*Statement:*", f"{FENCE}{esc(truncate(query, QUERY_PREVIEW))}{FENCE}"]
    return "\n".join(lines)


def render_hygiene(review: Review) -> str | None:
    h = review.hygiene
    if not (h.unused or h.duplicates or h.invalid or h.fk_missing):
        return None
    lines = ["*Index hygiene*"]
    if h.unused:
        lines.append(f"*Unused indexes* ({len(h.unused)}, {fmt.size(h.unused_bytes)}):")
        for u in h.unused[:10]:
            ix = u.index
            lines.append(f"• `{esc(ix.name)}` on {esc(ix.table_name)} — {fmt.size(ix.bytes)} — "
                         f"{scans_text(ix)} — table writes {u.table_writes:,}")
        if len(h.unused) > 10:
            lines.append(f"• …and {len(h.unused) - 10} more in the full report.")
        lines.append(f"_{esc(UNUSED_CAUTION)}_")
    if h.duplicates:
        lines.append("*Duplicate indexes:*")
        lines += [f"• `{esc(d.redundant.name)}` is covered by `{esc(d.covered_by.name)}` "
                  f"({fmt.size(d.redundant.bytes)})" for d in h.duplicates[:10]]
    if h.invalid:
        lines.append("*Invalid indexes* (failed concurrent builds; drop and rebuild):")
        lines += [f"• `{esc(ix.name)}` on {esc(ix.table_name)}" for ix in h.invalid[:10]]
    if h.fk_missing:
        lines.append("*Foreign keys without an index:*")
        lines += [f"• `{esc(m.fk.name)}` on {esc(m.fk.table_name)} ({esc(', '.join(m.fk.columns))})"
                  for m in h.fk_missing[:10]]
    return "\n".join(lines)


def render_other_users(review: Review) -> str | None:
    if not review.other_users:
        return None
    lines = ["*Other database users*",
             "_Not reviewed for index advice, but their load competes with the application._"]
    for u in review.other_users:
        lines.append(f"*{esc(u.rolname)}* — {fmt.pct(u.share_pct)} of database time ({fmt.hours(u.hours)})")
        lines += [f"• {esc(other_statement_line(s))}" for s in u.heaviest]
    return "\n".join(lines)


def render_slack(review: Review) -> SlackReport:
    report = SlackReport(render_summary(review))
    if review.stopped:
        return report
    report.details = [render_finding(f, review) for f in review.findings]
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


def split_message(text: str, limit: int = SLACK_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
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
