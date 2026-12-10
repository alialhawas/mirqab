"""The full report as one self-contained HTML file: inline CSS, no external requests, and no script that runs. The
review document travels in an inert JSON data element, so `mirqab listen` can answer from the file alone."""

import re
from html import escape
from pathlib import Path

from mirqab import fmt
from mirqab import hypothetical as H
from mirqab import projection as P
from mirqab.analyze.indexes import UNUSED_CAUTION
from mirqab.export import embedded_review
from mirqab.models import (
    HIDE_KEEP,
    HIDE_NOT_RUN,
    HIDE_SAFE,
    RUN_MEASURED,
    Consequences,
    Finding,
    Followup,
    HideCheck,
    Review,
)
from mirqab.report_markdown import (
    HIDE_LABEL,
    HYPOTHETICAL_LABEL,
    LLM_LABEL,
    MEASURED_COLUMNS,
    MEASURED_TITLE,
    REVERT_TEXT,
    STATISTICS_LABEL,
    VACUUM_RULE,
    candidate_note,
    dead_rows_text,
    followup_bullets,
    followup_intro,
    followup_title,
    hide_check_text,
    hide_counts,
    hypothetical_sentence,
    inactive_intro,
    last_scan,
    llm_footer,
    llm_lines,
    low_volume_text,
    measured_cells,
    measured_points,
    other_statement_parts,
    projection_sentence,
    projection_total_text,
    reset_note,
    revert_note,
    review_title,
    slow_statements_text,
    statistics_consequences,
    statistics_trial_bullets,
    statistics_trial_title,
    status_lines,
    trial_bullets,
    trial_summary_text,
    trial_title,
    usage_window_text,
)

CSS = """
:root {
  --bg: #f7f6f2; --surface: #ffffff; --text: #1c1e22; --muted: #5a606a; --faint: #8a9099;
  --border: #e2dfd7; --rule: #d6d2c8; --accent: #0d5c63; --accent-soft: #e3f0f0;
  --code-bg: #f3f1ec; --code-text: #23262b; --good: #26663a; --good-soft: #e5f2e8;
  --warn: #8c4a0c; --warn-soft: #fbeedd; --bad: #9b2c2c; --bad-soft: #fbe6e4;
  --mono: ui-monospace, "SFMono-Regular", "SF Mono", Menlo, Consolas, "Liberation Mono", monospace;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #111316; --surface: #181b1f; --text: #e5e7ea; --muted: #a4abb5; --faint: #7d848e;
    --border: #2a2f36; --rule: #353b43; --accent: #6cc4ca; --accent-soft: #15303a;
    --code-bg: #0c0e10; --code-text: #dfe3e8; --good: #7fd08f; --good-soft: #15291b;
    --warn: #f0b46b; --warn-soft: #2f2414; --bad: #f19a92; --bad-soft: #341b1a;
  }
}
*, *::before, *::after { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--text); font-family: var(--sans);
  font-size: 16px; line-height: 1.6; font-variant-numeric: tabular-nums;
}
.page { max-width: 1040px; margin: 0 auto; padding: 48px 32px 96px; }
.prose { max-width: 72ch; }
a { color: var(--accent); text-underline-offset: 2px; }
h1, h2, h3, h4 { line-height: 1.25; margin: 0; }
h1 { font-size: 2.4rem; letter-spacing: -0.02em; font-weight: 700; }
h2 {
  font-size: 1.65rem; letter-spacing: -0.01em; font-weight: 700; margin: 72px 0 20px; padding-top: 24px;
  border-top: 2px solid var(--rule);
}
h3 { font-size: 1.3rem; font-weight: 650; }
h4 {
  font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); font-weight: 650;
  margin: 28px 0 8px;
}
p { margin: 0 0 12px; }
ul, ol { margin: 0 0 12px; padding-left: 1.3em; }
li { margin: 4px 0; }
code, pre { font-family: var(--mono); font-size: 0.86em; }
:not(pre) > code {
  background: var(--code-bg); color: var(--code-text); padding: 0.1em 0.35em; border-radius: 4px;
  overflow-wrap: anywhere;
}
pre {
  background: var(--code-bg); color: var(--code-text); border: 1px solid var(--border); border-radius: 8px;
  padding: 14px 16px; margin: 0 0 16px; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.5;
}
pre.sql { max-height: 32rem; overflow: auto; }
pre.ddl { user-select: all; -webkit-user-select: all; border-left: 4px solid var(--accent); }
.masthead { padding-bottom: 28px; border-bottom: 1px solid var(--border); }
.eyebrow {
  font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.12em; color: var(--accent); font-weight: 650;
  margin-bottom: 10px;
}
.meta { color: var(--muted); margin-top: 10px; }
.meta span + span::before { content: " · "; color: var(--faint); }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin: 0 0 24px; }
.tile { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 16px 18px; }
.tile .value { font-size: 1.9rem; font-weight: 700; letter-spacing: -0.02em; line-height: 1.15; }
.tile .label { color: var(--muted); font-size: 0.88rem; margin-top: 4px; }
.callout {
  background: var(--accent-soft); border-radius: 8px; padding: 12px 16px; margin: 0 0 16px; max-width: 72ch;
}
.callout.warn { background: var(--warn-soft); }
.muted { color: var(--muted); }
.small { font-size: 0.9rem; }
.table-wrap {
  overflow-x: auto; margin: 0 0 20px; border: 1px solid var(--border); border-radius: 10px;
  background: var(--surface);
}
table { border-collapse: collapse; width: 100%; font-size: 0.92rem; }
th, td { text-align: left; vertical-align: top; padding: 9px 12px; border-bottom: 1px solid var(--border); }
th { font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); font-weight: 650;
     white-space: nowrap; background: var(--surface); }
tbody tr:last-child td { border-bottom: 0; }
td.num, th.num { text-align: right; white-space: nowrap; }
td.name { font-family: var(--mono); font-size: 0.84rem; }
section > h3 { margin: 36px 0 12px; }
td.wide { min-width: 26ch; }
table.kv th { width: 34%; text-transform: none; letter-spacing: 0; font-size: 0.92rem; color: var(--muted);
              font-weight: 500; white-space: normal; }
nav.contents ol { margin: 0; max-width: 72ch; }
nav.contents ol ol { margin: 4px 0 8px; font-size: 0.94rem; }
#summary h2 { border-top: 0; margin-top: 36px; padding-top: 0; }
ul.quiet { list-style: none; padding: 0; max-width: 72ch; }
ul.quiet a { color: inherit; text-decoration: none; }
ul.quiet a::after { content: " →"; color: var(--accent); }
.finding { background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
           padding: 28px 32px 20px; margin: 0 0 28px; }
.finding-head { display: flex; gap: 14px; align-items: baseline; }
.rank {
  flex: none; display: inline-flex; align-items: center; justify-content: center; min-width: 2.1rem;
  height: 2.1rem; border-radius: 999px; background: var(--accent); color: var(--surface); font-weight: 700;
  font-size: 1rem;
}
.finding-head h3 { overflow-wrap: anywhere; }
.tags { display: flex; flex-wrap: wrap; gap: 6px; margin: 12px 0 16px; }
.tag {
  display: inline-block; font-size: 0.8rem; padding: 2px 10px; border-radius: 999px; background: var(--code-bg);
  color: var(--muted); border: 1px solid var(--border);
}
.tag.share { background: var(--accent-soft); color: var(--accent); border-color: transparent; font-weight: 650; }
.tag.good, .verdict.good { background: var(--good-soft); color: var(--good); border-color: transparent; }
.tag.warn, .verdict.warn { background: var(--warn-soft); color: var(--warn); border-color: transparent; }
.verdict { display: inline-block; font-size: 0.8rem; padding: 1px 8px; border-radius: 999px; white-space: nowrap;
           background: var(--code-bg); color: var(--muted); }
.lede { font-size: 1.08rem; }
.metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px 20px; padding: 14px 18px;
           background: var(--bg); border: 1px solid var(--border); border-radius: 10px; margin: 0 0 10px; }
.metric .label { font-size: 0.78rem; color: var(--muted); }
.metric .value { font-size: 1.15rem; font-weight: 650; }
dl.facts { display: grid; grid-template-columns: minmax(9rem, 13rem) 1fr; gap: 6px 18px; margin: 0 0 14px; }
dl.facts dt { color: var(--muted); }
dl.facts dd { margin: 0; overflow-wrap: anywhere; }
.saving { font-weight: 600; }
footer { margin-top: 72px; color: var(--faint); font-size: 0.85rem; }
@media (max-width: 640px) {
  .page { padding: 28px 16px 64px; }
  h1 { font-size: 1.85rem; }
  h2 { font-size: 1.4rem; margin-top: 52px; }
  .finding { padding: 20px 16px 12px; border-radius: 10px; }
  dl.facts { grid-template-columns: 1fr; gap: 2px; }
  dl.facts dd { margin-bottom: 8px; }
  .tile .value { font-size: 1.5rem; }
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media print {
  :root {
    --bg: #ffffff; --surface: #ffffff; --text: #000000; --muted: #444444; --faint: #666666; --border: #cccccc;
    --rule: #999999; --accent: #0d5c63; --accent-soft: #eef5f5; --code-bg: #f5f5f5; --code-text: #000000;
  }
  @page { margin: 16mm 14mm; }
  body { font-size: 10.5pt; line-height: 1.45; }
  .page { max-width: none; padding: 0; }
  h2 { break-before: page; margin-top: 0; border-top: 0; }
  #summary h2, #contents h2 { break-before: auto; }
  h2, h3, h4, .finding-head, .tags { break-after: avoid; }
  pre, pre.sql { max-height: none; overflow: visible; white-space: pre-wrap; overflow-wrap: anywhere; }
  pre, .tile, dl.facts, tr, .callout { break-inside: avoid; }
  .finding { border: 0; padding: 0; margin: 0 0 24px; border-radius: 0; }
  .finding + .finding { border-top: 1px solid var(--border); padding-top: 18px; }
  .table-wrap { overflow: visible; border-radius: 0; }
  table { font-size: 9pt; }
  td.name { overflow-wrap: anywhere; }
  a { color: inherit; text-decoration: none; }
}
"""


def e(value: object) -> str:
    return escape(str(value), quote=True)


def br(value: object) -> str:
    """Escaped text that may wrap after underscores, dots and commas and inside camel case, for long identifiers in
    table cells."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", "<wbr>", re.sub(r"([_.,])", r"\1<wbr>", e(value)))


def _p(text: str, cls: str = "") -> str:
    return f'<p class="{cls}">{e(text)}</p>' if cls else f"<p>{e(text)}</p>"


def _table(headers: list[str], rows: list[list[str]], num: tuple[int, ...] = (), cls: str = "") -> str:
    """A scrollable table. Cells are HTML already; header indexes in `num` are right-aligned."""
    head = "".join(f'<th class="num">{e(h)}</th>' if i in num else f"<th>{e(h)}</th>" for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(cell if cell.startswith("<td") else f"<td>{cell}</td>" for cell in row) + "</tr>"
                   for row in rows)
    table_cls = f' class="{cls}"' if cls else ""
    return (f'<div class="table-wrap"><table{table_cls}><thead><tr>{head}</tr></thead><tbody>{body}</tbody>'
            "</table></div>")


def _num(text: str) -> str:
    return f'<td class="num">{e(text)}</td>'


def _name(text: str) -> str:
    return f'<td class="name">{br(text)}</td>'


def _facts(rows: list[tuple[str, str]]) -> str:
    """A definition list; values are HTML already."""
    return '<dl class="facts">' + "".join(f"<dt>{e(k)}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"


def _bullets(items: list[str]) -> str:
    """A list; items are HTML already."""
    return "<ul>" + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


def _labelled(pairs: list[tuple[str, str]]) -> str:
    return _bullets([f"<strong>{e(label)}:</strong> {e(text)}" if label else e(text) for label, text in pairs])


def _pre(text: str, cls: str) -> str:
    return f'<pre class="{cls}"><code>{e(text)}</code></pre>'


def finding_id(f: Finding) -> str:
    return f"finding-{f.rank}"


def change_kind(f: Finding) -> str:
    if f.candidate_index:
        return "Candidate index"
    if f.option:
        return "Code or schema change"
    if f.statistics is not None:
        return "Extended statistics"
    if f.diagnosis == "lock_wait":
        return "None: waits on locks"
    if f.measured is not None and f.measured.status == RUN_MEASURED:
        return "None: measured on production"
    return "Manual EXPLAIN needed"


def saving_text(f: Finding) -> str:
    estimate, ceiling = P.best(f)
    if estimate is not None and estimate.share_saved_pct > 0:
        low = " (low confidence)" if estimate.confidence == P.CONFIDENCE_LOW else ""
        return f"~{fmt.pct(estimate.share_saved_pct)}{low}"
    if P.not_counted(f):
        return "not counted"
    if ceiling is not None and ceiling.share_saved_pct > 0:
        return f"up to {fmt.pct(ceiling.share_saved_pct)}"
    return "none expected" if estimate is not None else "not estimated"


def _header(review: Review) -> str:
    meta = []
    if p := review.period:
        meta.append(f"{fmt.day(p.start)} to {fmt.day(p.end)} ({fmt.duration(p.days)})")
    meta += [f"PostgreSQL {review.server_version}", f"generated {fmt.when(review.generated_at)}"]
    return ('<header class="masthead"><p class="eyebrow">Mirqab · read-only PostgreSQL review</p>'
            f"<h1>{e(review_title(review))}</h1>"
            f'<p class="meta">{"".join(f"<span>{e(m)}</span>" for m in meta)}</p>'
            f'<p class="meta small">Source: <code>{e(review.source_name)}</code></p></header>')


def _tile(value: str, label: str) -> str:
    return f'<div class="tile"><div class="value">{e(value)}</div><div class="label">{e(label)}</div></div>'


def _summary(review: Review) -> str:
    out = ['<section id="summary"><h2>Summary</h2>']
    h = review.hygiene
    tiles = []
    if review.findings:
        tiles.append(_tile(str(len(review.findings)), "findings"))
        tiles.append(_tile(fmt.pct(review.covered_share_pct), "of database time covered by the findings"))
        t = review.projection
        if t is not None and t.estimated and fmt.pct(t.share_saved_pct) != "0.0%":
            tiles.append(_tile(f"~{fmt.pct(t.share_saved_pct)}", "expected saving if all are applied "
                                                                 f"(~{fmt.hours(t.hours_per_day_saved)}/day)"))
        if t is not None and t.ceilings:
            tiles.append(_tile(f"≤ {fmt.pct(t.ceiling_share_pct)}", "more from changes Mirqab cannot test"))
    out.append(f'<div class="tiles">{"".join(tiles)}</div>')
    if review.findings:
        verb = "covers" if len(review.findings) == 1 else "cover"
        text = (f"{fmt.plural(len(review.findings), 'finding')} {verb} {fmt.pct(review.covered_share_pct)} of the "
                f"reviewed roles' database time ({fmt.hours(review.scope_total_ms / 3_600_000)} in the period).")
        out.append(_p(text, "prose"))
        if total := projection_total_text(review.projection):
            out.append(_p(total, "prose"))
    else:
        out.append(_p("No statement passed the thresholds in this period.", "prose"))
    p = review.period
    if p is not None and p.first_run:
        out.append(_p("First run: the totals cover the time since the statement statistics (pg_stat_statements) "
                      "were last reset.", "callout"))
    if review.llm and review.llm.overview:
        out += ["<h4>Overview</h4>", _p(review.llm.overview, "prose")]
    if review.findings:
        rows = [[_num(str(f.rank)),
                 f'<a href="#{finding_id(f)}">{e(f.label)}</a>' + (' <span class="tag">new</span>' if f.new else ""),
                 _num(fmt.pct(f.share_pct)), f'<td class="wide">{e(f.reason or f.headline)}</td>', e(change_kind(f)),
                 _num(saving_text(f))]
                for f in review.findings]
        out += ["<h4>Findings at a glance</h4>",
                _table(["#", "Statement", "Share", "Problem", "Proposed change", "Expected saving"], rows, (0, 2, 5))]
    parts = []
    if h.unused:
        parts.append(f"{len(h.unused)} unused ({fmt.size(h.unused_bytes)})")
    if h.duplicates:
        parts.append(fmt.plural(len(h.duplicates), "duplicate"))
    if h.invalid:
        parts.append(f"{len(h.invalid)} invalid")
    if h.fk_missing:
        parts.append(fmt.plural(len(h.fk_missing), "foreign key without an index", "foreign keys without an index"))
    text = "Indexes: " + (" · ".join(parts) + "." if parts else "nothing to report.")
    safe, checked = hide_counts(h)
    if checked:
        text += f" Production planner: {safe} of {fmt.plural(checked, 'drop candidate')} safe to drop."
    links = [f'<a href="#indexes">{e(text)}</a>']
    if review.inactive:
        n = len(review.inactive)
        links.append(f'<a href="#inactive">Not ranked: {e(fmt.plural(n, "statement"))} that stopped running since the '
                     "last reading.</a>")
    out.append('<ul class="quiet">' + "".join(f"<li>{link}</li>" for link in links) + "</ul>")
    if review.hypopg is not None and review.hypopg.suggestion:
        out += [f"<h4>{e(H.suggestion_title(review.hypopg))}</h4>", _pre(review.hypopg.suggestion, "plain")]
    return "".join(out) + "</section>"


def _contents(review: Review) -> str:
    items = ['<li><a href="#summary">Summary</a></li>']
    if review.followups:
        items.append('<li><a href="#followups">Since the last review</a></li>')
    if review.findings:
        sub = "".join(f'<li><a href="#{finding_id(f)}">{e(f.label)}</a></li>' for f in review.findings)
        items.append(f'<li><a href="#findings">Findings</a><ol>{sub}</ol></li>')
    items.append('<li><a href="#indexes">Index hygiene</a></li>')
    if review.other_users:
        items.append('<li><a href="#other-users">Other database users</a></li>')
    if review.inactive:
        items.append('<li><a href="#inactive">No longer running</a></li>')
    items.append('<li><a href="#details">Report details</a></li>')
    return f'<nav class="contents" id="contents"><h2>Contents</h2><ol>{"".join(items)}</ol></nav>'


def _numbers(f: Finding) -> str:
    s = f.statement
    disk = s.disk_share
    calls = (f"{fmt.num(s.calls / s.days)}/day" if s.days >= 1 else f"{s.calls:,.0f} in {fmt.duration(s.days)}")
    metrics = [("Share of database time", fmt.pct(f.share_pct)),
               ("Time in the period", fmt.hours(s.total_exec_time / 3_600_000)),
               ("Calls", calls), ("Mean time per call", fmt.ms(s.mean_ms)),
               ("Blocks per call", fmt.num(s.blocks_per_call)), ("Rows per call", fmt.num(s.rows_per_call)),
               ("Disk time", "not tracked" if disk is None and s.read_time == 0 else fmt.pct(100 * (disk or 0)))]
    if s.days >= 1:
        metrics.insert(3, ("Calls in the period", f"{s.calls:,.0f}"))
    cells = "".join(f'<div class="metric"><div class="label">{e(k)}</div><div class="value">{e(v)}</div></div>'
                    for k, v in metrics)
    ids = (f"Role <code>{e(s.rolname)}</code> · query id <code>{e(s.queryid)}</code> · tables "
           f"{e(', '.join(f.tables) or 'unknown')}")
    return f'<div class="metrics">{cells}</div><p class="muted small">{ids}</p>'


def _consequences(c: Consequences) -> str:
    items = [e(f"Table {c.table}: ~{fmt.rows(c.reltuples)} rows, {fmt.size(c.total_bytes)}, "
               f"{fmt.plural(c.index_count, 'existing index', 'existing indexes')}.")]
    if c.writers:
        items.append("Writes that maintain one more index entry:" + _bullets(
            [e(f"{w.label} · {w.kind} · {w.rate}") for w in c.writers]))
    else:
        items.append("No other reviewed statement writes to this table.")
    if c.readers:
        items.append("Reads whose plan may change:" + _bullets(
            [e(f"{r.label} · {r.rate} · {fmt.pct(r.share_pct)}") for r in c.readers]))
    else:
        items.append("No other reviewed statement reads this table.")
    if c.low_volume_statements:
        items.append(e(low_volume_text(c.low_volume_statements) + "."))
    items.append(e(f"Benefit is at most {fmt.pct(c.benefit_upper_bound_pct)} of database time (this statement's "
                   "share; an upper bound)."))
    return _bullets(items)


def _change(f: Finding) -> list[str]:
    out = ["<h4>Proposed change</h4>"]
    if f.candidate_index:
        out += [_p("Candidate index. Test it on a copy of the database before applying it."),
                _pre(f.candidate_index, "ddl")]
        if note := candidate_note(f):
            out.append(_p(note, "callout warn"))
    if f.option:
        out.append(f"<p><strong>Code or schema change:</strong> {e(f.option)}</p>")
        if f.rewrite is not None:
            out.append(_p(f"Rewrite: {f.rewrite.detail} Check it with mirqab compare before it ships.", "muted"))
    if (c := f.statistics) is not None:
        out += [_p(f"{STATISTICS_LABEL}. Test them on a copy of the database before applying them."),
                _pre(c.sql, "ddl"),
                _p(statistics_consequences(c), "muted small prose")]
    if not (f.candidate_index or f.option or f.statistics):
        if f.diagnosis == "lock_wait":
            out.append(_p("None: the statement waits on locks, and an index will not help.", "prose"))
        elif f.measured is not None and f.measured.status == RUN_MEASURED:
            out.append(_p("None proposed. No known pattern matched: see what the run on production measured above.",
                          "prose"))
        else:
            out.append(_p("None proposed. No known pattern matched: run EXPLAIN (ANALYZE, BUFFERS) on this statement "
                          "to find the cause.", "prose"))
    return out


def _measured(f: Finding) -> list[str]:
    m = f.measured
    if m is None:
        return []
    out = [f"<h4>{e(MEASURED_TITLE)}</h4>"]
    if m.status != RUN_MEASURED:
        return out + [_p(f"{m.status.capitalize()}: {m.reason}.", "muted")]
    out.append(_labelled(measured_points(m, f)))
    if m.nodes:
        rows = [[e(cells[0]), *(_num(c) for c in cells[1:])] for cells in (measured_cells(n) for n in m.nodes)]
        out.append(_table(list(MEASURED_COLUMNS), rows, num=tuple(range(1, len(MEASURED_COLUMNS)))))
    return out


def _tests(f: Finding) -> list[str]:
    rows = []
    h = f.hypothetical
    if h is not None and h.status != "not_run":
        rows.append((HYPOTHETICAL_LABEL, e(hypothetical_sentence(h))))
    if f.trial is not None:
        rows.append((trial_title(f.trial), _labelled(trial_bullets(f.trial))))
    if (c := f.statistics) is not None and c.trial is not None:
        rows.append((statistics_trial_title(c.trial), _labelled(statistics_trial_bullets(c, c.trial))))
    if not rows:
        return []
    return ["<h4>What the tests showed</h4>", _facts(rows)]


def _expected(f: Finding) -> list[str]:
    rows = []
    if f.index_projection is not None:
        rows.append(("Candidate index", e(projection_sentence(f.index_projection))))
    if f.option_projection is not None:
        rows.append(("Code or schema change", e(projection_sentence(f.option_projection))))
    if f.statistics is not None and f.statistics.projection is not None:
        rows.append(("Extended statistics", e(projection_sentence(f.statistics.projection))))
    if not rows:
        return []
    return ["<h4>Expected on production</h4>", _facts(rows)]


def _status(f: Finding, review: Review) -> list[str]:
    return [f'<p class="callout"><strong>{e(label)}:</strong> {e(text)}</p>' for label, text in status_lines(f, review)]


def _finding(f: Finding, review: Review) -> str:
    tags = [f'<span class="tag share">{e(fmt.pct(f.share_pct))} of database time</span>',
            f'<span class="tag">{e(f.diagnosis)}</span>',
            f'<span class="tag">expected saving: {e(saving_text(f))}</span>']
    if f.new:
        tags.append('<span class="tag warn">new</span>')
    lede = f"<strong>{e(_capital(f.headline))}.</strong> {e(f.reason)}" if f.reason else e(_capital(f.headline))
    out = [f'<section class="finding" id="{finding_id(f)}">',
           f'<div class="finding-head"><span class="rank">{f.rank}</span><h3>{e(f.label)}</h3></div>',
           f'<div class="tags">{"".join(tags)}</div>', f'<p class="lede prose">{lede}</p>', *_status(f, review)]
    if plain := llm_lines(review, f):
        out += [f"<h4>{e(LLM_LABEL)}</h4>", _facts([(label, e(text)) for label, text in plain])]
    out += ["<h4>The numbers</h4>", _numbers(f)]
    if f.flags:
        out.append(_p("Also: " + " · ".join(f.flags), "muted small"))
    out += ["<h4>What is wrong</h4>", _p(f.explanation, "prose")]
    out += _measured(f)
    out += _change(f)
    out += _tests(f)
    out += _expected(f)
    if f.consequences:
        out += ["<h4>What the change touches</h4>", _consequences(f.consequences)]
    out += ["<h4>Statement</h4>", _pre(f.statement.query.strip(), "sql")]
    plan = []
    if f.plan_note:
        plan.append(f"Plan: {f.plan_note}")
    if f.plan_shape:
        plan.append(f"Plan nodes: {' → '.join(f.plan_shape)}")
    if plan:
        out.append(_p(" · ".join(plan), "muted small"))
    return "".join(out) + "</section>"


def _findings(review: Review) -> str:
    if not review.findings:
        return ""
    body = "".join(_finding(f, review) for f in review.findings)
    footer = _p(llm_footer(review), "muted small") if llm_footer(review) else ""
    return f'<section id="findings"><h2>Findings</h2>{body}{footer}</section>'


def _followup(fu: Followup) -> str:
    out = [f"<h3>{e(fu.label)}: {e(followup_title(fu))}</h3>", _labelled(followup_bullets(fu))]
    if fu.revert_sql:
        out += [_p(REVERT_TEXT, "callout warn"), _pre(fu.revert_sql, "ddl"), _p(revert_note(fu), "muted small")]
    return f'<div class="followup">{"".join(out)}</div>'


def _followups(review: Review) -> str:
    if not review.followups:
        return ""
    out = ['<section id="followups"><h2>Since the last review</h2>', _p(followup_intro(review), "prose")]
    if note := reset_note(review):
        out.append(_p(note, "callout"))
    out += [_followup(fu) for fu in review.followups]
    return "".join(out) + "</section>"


def _verdict(c: HideCheck | None, table: str) -> str:
    text = hide_check_text(c, table)
    if not text:
        return "<td>—</td>"
    cls = {HIDE_SAFE: "good", HIDE_KEEP: "warn"}.get(c.status, "")
    word = {HIDE_SAFE: "safe to drop", HIDE_KEEP: "keep"}.get(c.status)
    if word:
        rest = text.split(": ", 1)[1] if ": " in text else ""
        return f'<td class="wide"><span class="verdict {cls}">{e(word)}</span> {br(rest)}</td>'
    return f'<td class="wide">{br(text)}</td>'


def _hygiene(review: Review) -> str:
    h = review.hygiene
    out = ['<section id="indexes"><h2>Index hygiene</h2>']
    if window := usage_window_text(h.usage_window, h.usage_window.required_days if h.usage_window else None):
        out.append(_p(window, "prose"))
    ran = any(e_.hide_check is not None and e_.hide_check.status != HIDE_NOT_RUN for e_ in [*h.unused, *h.duplicates])
    if ran:
        out.append(_p(f"{HIDE_LABEL}: the production planner's plan for the busiest statements on the table with the "
                      "index hidden in Mirqab's session (plain EXPLAIN only).", "prose muted small"))
    out.append(f"<h3>Unused indexes ({len(h.unused)}, {e(fmt.size(h.unused_bytes))})</h3>")
    if h.unused:
        out.append(_p(UNUSED_CAUTION, "callout warn"))
        rows = [[_name(u.index.name), br(u.index.table_name), _num(fmt.size(u.index.bytes)),
                 _num(f"{u.index.idx_scan:,}"), e(last_scan(u.index)), _num(f"{u.table_writes:,}"),
                 _verdict(u.hide_check, u.index.table_name)] for u in h.unused]
        out.append(_table(["Index", "Table", "Size", "Scans", "Last scan", "Table writes", HIDE_LABEL], rows,
                          (2, 3, 5)))
    else:
        out.append(_p("None."))
    out.append(f"<h3>Duplicate indexes ({len(h.duplicates)})</h3>")
    if h.duplicates:
        rows = []
        for d in h.duplicates:
            covered = br(d.covered_by.name)
            if d.redundant.definition and d.covered_by.definition:
                covered += (f'<div class="muted small"><code>{e(d.redundant.definition)}</code> vs '
                            f"<code>{e(d.covered_by.definition)}</code></div>")
            rows.append([_name(d.redundant.name), f'<td class="name">{covered}</td>', br(d.redundant.table_name),
                         _num(fmt.size(d.redundant.bytes)), _verdict(d.hide_check, d.redundant.table_name)])
        out.append(_table(["Index", "Covered by", "Table", "Size", HIDE_LABEL], rows, (3,)))
    else:
        out.append(_p("None."))
    out.append(f"<h3>Invalid indexes ({len(h.invalid)})</h3>")
    if h.invalid:
        out.append(_p("Failed CREATE INDEX CONCURRENTLY builds: drop and rebuild them.", "prose"))
        out.append(_table(["Index", "Table", "Size"],
                          [[_name(ix.name), br(ix.table_name), _num(fmt.size(ix.bytes))] for ix in h.invalid], (2,)))
    else:
        out.append(_p("None."))
    out.append(f"<h3>Foreign keys without an index ({len(h.fk_missing)})</h3>")
    if h.fk_missing:
        out.append(_p("Deletes and key updates on the referenced table scan the referencing table.", "prose"))
        rows = [[_name(m.fk.name), br(m.fk.table_name), e(", ".join(m.fk.columns)), e(m.fk.referenced_table),
                 _num(f"~{fmt.rows(m.reltuples)}")] for m in h.fk_missing]
        out.append(_table(["Constraint", "Table", "Columns", "References", "Table rows"], rows, (4,)))
    else:
        out.append(_p("None."))
    out.append(_drop_candidates(review))
    out.append("<h3>Vacuum state of tables used by the findings</h3>")
    if h.vacuum:
        out.append(_p(VACUUM_RULE, "prose muted small"))
        rows = []
        for v in h.vacuum:
            t = v.table
            visible = t.all_visible_ratio
            status = v.reason if v.flagged else f"ok: under {fmt.rows(v.dead_threshold)} dead rows"
            rows.append([e(t.qualified), _num(fmt.rows(t.reltuples)), _num(dead_rows_text(t)),
                         _num("n/a" if visible is None else f"{visible:.0%}"), e(fmt.day(t.last_autovacuum)),
                         f'<td class="wide">{e(status)}</td>'])
        out.append(_table(["Table", "Rows", "Dead rows", "All-visible pages", "Last autovacuum", "Status"], rows,
                          (1, 2, 3)))
    else:
        out.append(_p("Not in this report.", "muted"))
    return "".join(out) + "</section>"


def _drop_candidates(review: Review) -> str:
    h = review.hygiene
    seen: dict[str, tuple[str, str, HideCheck, str]] = {}
    for u in h.unused:
        if u.hide_check is not None and u.hide_check.status != HIDE_NOT_RUN:
            seen.setdefault(u.index.name, ("unused", u.index.table_name, u.hide_check, ""))
    for d in h.duplicates:
        if d.hide_check is not None and d.hide_check.status != HIDE_NOT_RUN:
            seen.setdefault(d.redundant.name, ("duplicate", d.redundant.table_name, d.hide_check, d.covered_by.name))
    if not seen:
        return ""
    safe, checked = hide_counts(h)
    order = {HIDE_SAFE: 0, HIDE_KEEP: 1}
    rows = [[_name(name), e(kind), br(table), _verdict(check, table)]
            for name, (kind, table, check, _) in sorted(seen.items(), key=lambda kv: order.get(kv[1][2].status, 2))]
    return (f"<h3>Drop candidates checked by the production planner ({safe} of {checked} safe to drop)</h3>"
            + _table(["Index", "Why it is a candidate", "Table", HIDE_LABEL], rows))


def _other_users(review: Review) -> str:
    if not review.other_users:
        return ""
    out = ['<section id="other-users"><h2>Other database users</h2>',
           _p("These roles are not reviewed for index advice, but their load competes with the application. Shares "
              "are of all database time in the period.", "prose")]
    for u in review.other_users:
        head = f"{u.rolname}: {fmt.pct(u.share_pct)} of database time ({fmt.hours(u.hours)})"
        out.append(f"<h3>{e(head)}</h3>")
        if slow := slow_statements_text(u):
            out.append(_p(slow + ".", "muted"))
        rows = []
        for s in u.heaviest:
            text, stats = other_statement_parts(s)
            rows.append([f'<td class="name wide">{br(text)}</td>', *(_num(x) for x in stats)])
        out.append(_table(["Statement", "Calls", "Mean", "Blocks per call"], rows, (1, 2, 3)))
    return "".join(out) + "</section>"


def _inactive(review: Review) -> str:
    if not review.inactive:
        return ""
    rows = [[e(s.label), _num(fmt.pct(s.share_pct)), _num(s.rate), _num(fmt.num(s.expected_calls))]
            for s in review.inactive]
    return ('<section id="inactive"><h2>No longer running</h2>' + _p(inactive_intro(review), "prose")
            + _table(["Statement", "Share in the period", "Calls in the period", "Calls expected since"], rows,
                     (1, 2, 3)) + "</section>")


def _details(review: Review) -> str:
    out = ['<section id="details"><h2>Report details</h2>']
    rows = []
    if p := review.period:
        rows.append(("Period", e(f"{fmt.when(p.start)} to {fmt.when(p.end)} ({fmt.duration(p.days)})")))
    rows.append(("Source", f"<code>{e(review.source_name)}</code>, PostgreSQL {e(review.server_version)}"))
    rows.append(("Generated", e(fmt.when(review.generated_at))))
    roles = ", ".join(review.app_roles) or "none"
    rows.append(("Reviewed roles", e(roles + (" (selected automatically; set app_roles in the config to fix the "
                                              "list)" if review.roles_auto_selected else ""))))
    if review.ignored_roles:
        rows.append(("Ignored roles", _bullets([f"<code>{e(r)}</code>: {e(why)}"
                                                for r, why in review.ignored_roles.items()])))
    scope = f"; {review.scope_statements:,} statements in scope" if review.scope_statements else ""
    rows.append(("Thresholds", e(f"at least {review.min_calls:,} calls and {fmt.pct(review.min_share_pct)} of the "
                                 f"reviewed roles' time in the period{scope}. Percentages are shares of the time "
                                 "spent by the reviewed roles.")))
    if review.trial is not None:
        trial = e(trial_summary_text(review.trial))
        if review.trial.warnings:
            trial += _bullets([e(w) for w in review.trial.warnings])
        rows.append(("Staging trial", trial))
    if review.notes:
        rows.append(("Notes", _bullets([e(_capital(n)) for n in review.notes])))
    if review.hypopg is not None and review.hypopg.note:
        rows.append(("Hypothetical indexes", e(_capital(review.hypopg.note))))
    out.append(_facts(rows))
    if review.roles:
        table_rows = [[e(r.rolname), _num(f"{r.entries:,}"), _num(f"{r.calls:,}"), _num(fmt.hours(r.hours)),
                       _num(fmt.pct(r.share_pct)), _num(fmt.hours(r.low_volume_hours))] for r in review.roles]
        out += ["<h3>Roles</h3>", _table(["Role", "Entries", "Calls", "Time", "Share",
                                          "Time in low-volume statements"], table_rows, (1, 2, 3, 4, 5))]
    if footer := llm_footer(review):
        out.append(_p(footer, "muted small"))
    return "".join(out) + "</section>"


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def _stopped(review: Review) -> str:
    return f'<section id="summary"><h2>Review stopped</h2><pre class="plain">{e(review.stopped)}</pre></section>'


def render_html(review: Review, secrets: list[str] | None = None) -> str:
    """The full report as one HTML page that works offline and prints cleanly. It carries the review document
    (`review_to_dict`, with `secrets` redacted) in a data element that no browser runs."""
    title = review_title(review) + (f" · {fmt.day(review.period.end)}" if review.period else "")
    if review.stopped:
        body = _header(review) + _stopped(review)
    else:
        body = "".join([_header(review), _summary(review), _contents(review), _followups(review),
                        _findings(review), _hygiene(review), _other_users(review), _inactive(review),
                        _details(review)])
    footer = ('<footer>Written by Mirqab from read-only statistics. Candidate indexes and changes are candidates: '
              "test them before applying.</footer>")
    css = re.sub(r"\n\s*", "\n", CSS.strip())
    return (f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<meta name="color-scheme" content="light dark">\n'
            f"<title>{e(title)}</title>\n<style>\n{css}\n</style>\n</head>\n"
            f'<body>\n<div class="page">\n{body}\n{footer}\n</div>\n{embedded_review(review, secrets)}\n</body>\n'
            '</html>\n')


def report_stem(review: Review) -> str:
    """The shared start of the report file names: mirqab-<database>-<date>."""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", review.database).strip("-.") or "review"
    return f"mirqab-{slug}-{fmt.day(review.generated_at)}"


def html_filename(review: Review) -> str:
    """A file name for the full report: mirqab-<database>-<date>-details.html."""
    return f"{report_stem(review)}-details.html"


def write_html(review: Review, path: Path, secrets: list[str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_html(review, secrets), encoding="utf-8")
    return path
