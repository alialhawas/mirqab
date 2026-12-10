"""The review as a Slideify slide deck.

The page is Slideify's template (templates/slideify.html, copied unchanged): its styles, its diagram markers and its
navigation script stay as they are, and only the slides and the title are filled in. Diagrams use the template's
dg-* classes and shared markers only; every review value is escaped."""

import math
import re
from dataclasses import dataclass
from html import escape
from importlib import resources
from pathlib import Path

from mirqab import __version__, fmt
from mirqab import projection as P
from mirqab.models import (
    HIDE_SAFE,
    HYPO_NOT_RUN,
    HYPO_WOULD_USE,
    RUN_MEASURED,
    STATS_UNTESTED,
    TRIAL_CONFIRMED,
    TRIAL_SMALL_GAIN,
    TRIAL_UNTESTED,
    Finding,
    Hygiene,
    Projection,
    Review,
)
from mirqab.report_html import br, html_filename, report_stem
from mirqab.report_markdown import (
    STATUS_PR,
    compared_pair,
    hide_counts,
    hide_short,
    movement,
    period_text,
    status_lines,
)
from mirqab.report_slack import (
    INDEX_TARGET,
    MANUAL_EXPLAIN,
    MEASURED_NO_CHANGE,
    NO_CHANGE,
    NOT_SUPPORTED_SHORT,
    STATISTICS_PLAIN,
    _first_clause,
    _unquote,
    planner_text,
    saving_text,
    staging_text,
)

TEMPLATE = "slideify.html"
MAIN_OPEN = re.compile(r'<main class="deck" aria-label="[^"]*">')
MAIN_CLOSE = "</main>"
TITLE = re.compile(r"<title>[^<]*</title>")

MAX_SLIDES = 20
MAX_LINE = 6
OVERVIEW_LEAD_LINES = 4
STATION_MAX = 24
BAR_ROWS = 10
TABLE_ROWS = 7
STATUS_CHARS = 140

SIDE_W = 1144
VALUE_END = 1124
MIN_PX = 1.0


def e(value: object) -> str:
    return escape(str(value), quote=True)


def shorten(text: str, limit: int) -> str:
    """`text` cut to `limit` characters with an ellipsis."""
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def sentence(text: str) -> str:
    text = capital(text.strip())
    return text if not text or text.endswith((".", "?", "!")) else text + "."


def n(value: float) -> str:
    """An SVG coordinate: at most one decimal."""
    return f"{value:.1f}".rstrip("0").rstrip(".")


def axis_max(value: float) -> float:
    """The next round number (1, 2, 2.5 or 5 times a power of ten) at or above `value`."""
    if value <= 0:
        return 1.0
    power = 10 ** math.floor(math.log10(value))
    for step in (1, 2, 2.5, 5, 10):
        if step * power >= value * (1 - 1e-9):
            return step * power
    return 10 * power


def axis_ticks(top: float) -> list[float]:
    power = 10 ** math.floor(math.log10(top))
    parts = 4 if round(top / power, 6) == 2 else 5
    return [top * i / parts for i in range(parts + 1)]


def bar_width(value: float, top: float, plot_w: float) -> float:
    """patterns.md D6: w = (value − axisMin) / (axisMax − axisMin) × plotW, with axisMin 0."""
    return max(value, 0.0) / top * plot_w if top > 0 else 0.0


def funnel_bar(count: float, largest: float, width: float = 720, centre: float = 620,
               minimum: float = 6) -> tuple[float, float, bool]:
    """patterns.md D11: w = count / maxCount × 720, x = 620 − w/2. A bar narrower than `minimum` is drawn at
    `minimum` so it stays visible; the flag says so."""
    w = bar_width(count, largest, width)
    clamped = w < minimum
    w = max(w, minimum)
    return centre - w / 2, w, clamped


def tick_text(value: float, unit: str) -> str:
    text = f"{value:g}" if value < 1000 else f"{value:,.0f}"
    return f"{text}{unit}"


@dataclass
class Bar:
    name: str
    value: float
    label: str
    note: str = ""
    overlay: float | None = None
    overlay_dashed: bool = False
    second: str = ""
    second_muted: bool = False
    here: bool = False


def bars_svg(bars: list[Bar], *, label: str, unit: str = "", name_end: int = 300, plot_w: int = 640,
             second_heading: tuple[str, str] | None = None) -> str:
    """patterns.md D6, bars drawn to scale. Each bar is a route ending in a station; the one that matters is in the
    line colour and ends in the highlighted station. `overlay` draws a thin line-colour route over a bar (solid, or
    dashed for a ceiling); `second` is a second value column."""
    x0 = name_end + 30
    top = axis_max(max([b.value for b in bars] + [0]))
    pitch = 76 if any(b.note for b in bars) else 64
    head = 40 if second_heading else 0
    y0 = 40 + head + pitch // 2
    axis_y = y0 + pitch * (len(bars) - 1) + pitch // 2
    value_end = 1000 if second_heading else VALUE_END
    out = []
    ticks = axis_ticks(top)
    grid = " ".join(f"M {n(x0 + bar_width(t, top, plot_w))} {40 + head} V {axis_y}" for t in ticks[1:])
    out.append(f'<path class="dg-grid" d="{grid}"/>')
    out.append(f'<path class="dg-axis" d="M {x0} {40 + head} V {axis_y} H {x0 + plot_w}"/>')
    for t in ticks:
        out.append(f'<text class="dg-note" x="{n(x0 + bar_width(t, top, plot_w))}" y="{axis_y + 26}">'
                   f"{e(tick_text(t, unit if t == ticks[-1] else ''))}</text>")
    if second_heading:
        out.append(f'<text class="dg-cap end" x="{value_end}" y="{40}">{e(second_heading[0])}</text>')
        out.append(f'<text class="dg-cap end" x="{VALUE_END}" y="{40}">{e(second_heading[1])}</text>')
    for i, b in enumerate(bars):
        y = y0 + i * pitch
        name_y = y - 12 if b.note else y
        bold = " b" if b.here else ""
        out.append(f'<text class="dg-name{bold} end" x="{name_end}" y="{name_y}">{e(b.name)}</text>')
        if b.note:
            out.append(f'<text class="dg-note end" x="{name_end}" y="{y + 16}">{e(b.note)}</text>')
        end = x0 + bar_width(b.value, top, plot_w)
        route = "dg-route" if b.here and b.overlay is None else "dg-route grey"
        out.append(f'<path class="{route}" d="M {x0} {y} H {n(max(end, x0 + MIN_PX))}"/>')
        if b.overlay is not None and b.overlay > 0:
            dashed = " dashed" if b.overlay_dashed else ""
            out.append(f'<path class="dg-route thin{dashed}" d="M {x0} {y} '
                       f'H {n(max(x0 + bar_width(b.overlay, top, plot_w), x0 + MIN_PX))}"/>')
        if b.here:
            out.append(f'<circle class="dg-here" cx="{n(end)}" cy="{y}" r="13"/>')
        else:
            out.append(f'<circle class="dg-stn grey" cx="{n(end)}" cy="{y}" r="11"/>')
        lc = " lc" if b.here and not second_heading else ""
        out.append(f'<text class="dg-val{lc} end" x="{value_end}" y="{y}">{e(b.label)}</text>')
        if second_heading:
            cls = "dg-note end" if b.second_muted else "dg-val lc end"
            out.append(f'<text class="{cls}" x="{VALUE_END}" y="{y}">{e(b.second)}</text>')
    height = axis_y + 50
    return svg(height, label, "\n".join(out))


def svg(height: float, label: str, body: str) -> str:
    h = n(height)
    return (f'<svg class="dg" viewBox="0 0 {SIDE_W} {h}" width="{SIDE_W}" height="{h}" role="img" '
            f'aria-label="{e(label)}">\n{body}\n</svg>')


@dataclass
class Slide:
    station: str
    headline: str
    pattern: str
    body: str
    cls: str = "slide body"
    extra: str = ""
    section: str = ""

    @property
    def has_diagram(self) -> bool:
        return "<svg" in self.body

    def html(self) -> str:
        attrs = f'class="{self.cls}"'
        if self.section:
            attrs += f' data-section="{e(self.section)}"'
        attrs += self.extra + f' data-station="{e(shorten(self.station, STATION_MAX))}"'
        return f"<section {attrs}>\n{self.body}\n</section>"


def rail(headline: str, lead: str = "", extra: str = "") -> str:
    lead_html = f'<p class="lead">{lead}</p>' if lead else ""
    return f'<div class="rail">\n<h2 class="headline">{e(headline)}</h2>\n{lead_html}{extra}\n</div>'


def visual(*parts: str) -> str:
    return '<div class="visual">\n' + "\n".join(p for p in parts if p) + "\n</div>"


def vcap(text: str) -> str:
    return f'<p class="vcap">{e(text)}</p>'


def note(text: str) -> str:
    return f'<p class="note">{text}</p>' if text else ""


# ---- wording -------------------------------------------------------------------------------------------------------


def table_name(f: Finding, limit: int) -> str:
    """The finding's first table, shortened, with "+N" for the others."""
    if not f.tables:
        return shorten(f.caller or f.kind, limit)
    more = f" +{len(f.tables) - 1}" if len(f.tables) > 1 else ""
    return shorten(f.tables[0], max(limit - len(more), 4)) + more


def index_words(ddl: str) -> str:
    """A CREATE INDEX statement in plain words: "a partial index on Contacts (WorkspaceId)"."""
    match = INDEX_TARGET.match(" ".join(ddl.split()))
    if match is None:
        return "the candidate index in the full report"
    table, _, rest = match.group(2).partition("(")
    columns, _, after = rest.partition(")")
    names = ", ".join(_unquote(c) for c in columns.split(","))
    kind = ("unique " if match.group(1) else "") + ("partial index" if " WHERE " in f" {after.upper()} " else "index")
    article = "an" if kind[0] in "aeiou" else "a"
    return f"{article} {kind} on {_unquote(table.strip().removeprefix('ONLY '))} ({names})"


def change_words(f: Finding) -> str:
    if f.candidate_index:
        text = f"add {index_words(f.candidate_index)}."
    elif f.option:
        text = _first_clause(f.option)
    elif f.statistics is not None:
        text = ""
    elif f.diagnosis in NO_CHANGE:
        return NO_CHANGE[f.diagnosis]
    else:
        return MEASURED_NO_CHANGE if _measured(f) else MANUAL_EXPLAIN
    if f.candidate_index and f.measured is not None and f.measured.candidate_supported is False:
        text += NOT_SUPPORTED_SHORT
    if (c := f.statistics) is not None:
        statistics = f"extended statistics on {c.qualified} ({', '.join(c.columns)})."
        text = f"{text} Also: {statistics}" if text else f"add {statistics}"
    return text


def change_kind(f: Finding) -> str:
    if f.candidate_index:
        return "candidate index"
    if f.option:
        return "code or schema change"
    if f.statistics is not None:
        return "extended statistics"
    if f.diagnosis == "lock_wait":
        return "no change: lock waits"
    return "no change: measured" if _measured(f) else "manual EXPLAIN"


def _measured(f: Finding) -> bool:
    return f.measured is not None and f.measured.status == RUN_MEASURED


def verdict_words(f: Finding) -> str:
    estimate, ceiling = P.best(f)
    if estimate is not None and estimate.share_saved_pct > 0:
        return f"~{fmt.pct(estimate.share_saved_pct)} saved"
    if P.not_counted(f):
        return "not counted"
    if ceiling is not None and ceiling.share_saved_pct > 0:
        return f"up to {fmt.pct(ceiling.share_saved_pct)}"
    return "none expected" if estimate is not None else "not estimated"


def saving_short(f: Finding) -> tuple[str, float | None, bool]:
    """(the saving column text, the saving to draw, whether it is a ceiling)."""
    estimate, ceiling = P.best(f)
    if estimate is not None and estimate.share_saved_pct > 0:
        return f"~{fmt.pct(estimate.share_saved_pct)}", estimate.share_saved_pct, False
    if ceiling is not None and ceiling.share_saved_pct > 0:
        return f"≤{fmt.pct(ceiling.share_saved_pct)}", ceiling.share_saved_pct, True
    return ("not counted" if P.not_counted(f) else "none"), None, False


def staging_words(f: Finding) -> list[str]:
    t = f.trial
    if t is not None and t.status != TRIAL_UNTESTED:
        text = staging_text(t)
        head, _, rest = text.partition(" (")
        return [head, rest.rstrip(")")] if rest else [head]
    s = f.statistics
    if s is not None and s.trial is not None and s.trial.status != STATS_UNTESTED:
        return ["statistics:", STATISTICS_PLAIN.get(s.trial.status, "could not test")]
    return ["not tested"]


def planner_words(f: Finding) -> list[str]:
    h = f.hypothetical
    text = planner_text(h)
    if not text:
        return ["not asked"]
    if h.cost_before is not None and h.cost_after is not None:
        return [text, f"cost {fmt.num(h.cost_before)} → {fmt.num(h.cost_after)}"]
    return [text]


def blocks_estimate(f: Finding) -> Projection | None:
    estimate, _ = P.best(f)
    if estimate is None or estimate.blocks_per_call_before is None or estimate.blocks_per_call_after is None:
        return None
    return estimate


GROUPS = [
    ("Both tests", "the production planner would use the index and staging measured a gain",
     "both tests back the index"),
    ("Planner only", "the production planner would use the index; staging did not measure a gain",
     "the planner would use the index"),
    ("Staging only", "staging measured a gain; the production planner would not use the index",
     "staging measured a gain"),
    ("Not backed", "neither test backs the index yet", "neither test backs it yet"),
    ("Code or schema", "a code or schema change Mirqab cannot test", "changes Mirqab cannot test"),
    ("Manual review", "no change proposed; read the plan by hand", "read the plan by hand"),
]


def staging_supports(f: Finding) -> bool:
    t = f.trial
    if t is None or t.status not in (TRIAL_CONFIRMED, TRIAL_SMALL_GAIN):
        return False
    compared = compared_pair(t)
    if compared is None:
        return t.status == TRIAL_CONFIRMED
    return movement(compared[1], compared[2]) in ("halved", "fell")


def evidence_group(f: Finding) -> int:
    """Where the finding sits in the order of work, strongest evidence first (an index into GROUPS)."""
    if f.candidate_index:
        planner = f.hypothetical is not None and f.hypothetical.status == HYPO_WOULD_USE
        staging = staging_supports(f)
        return 0 if planner and staging else 1 if planner else 2 if staging else 3
    if f.option or f.statistics is not None:
        return 4
    return 5


# ---- slides --------------------------------------------------------------------------------------------------------


def cover(review: Review, stations: int, lines: int, diagrams: int) -> Slide:
    title = f"{review.database} review." if len(review.database) <= 22 else "Database review."
    p = review.period
    when = f"from {fmt.day(p.start)} to {fmt.day(p.end)}" if p else "in the review period"
    if review.stopped:
        sub = f"The review of {review.database} stopped before it found anything: {review.stopped.splitlines()[0]}"
    elif review.findings:
        sub = (f"{_statements(len(review.findings))} took {fmt.pct(review.covered_share_pct)} of database time "
               f"{when}. {_saving_sentence(review)}")
    else:
        sub = f"No statement of {review.database} crossed the review thresholds {when}."
    meta = f"{stations} stations · {lines} lines · {diagrams} diagrams"
    body = (f'<div class="station-sign">\n<h1 class="cover-title">{e(title)}</h1>\n'
            f'<p class="cover-sub">{e(sub)}</p>\n</div>\n<div class="netmap big" data-detail="sections"></div>\n'
            f'<p class="cover-meta">{e(meta)}</p>')
    return Slide(f"{review.database} review", title, "T1 cover", body, cls="slide cover active")


def _statements(count: int) -> str:
    return "One statement" if count == 1 else f"{count} statements"


def _saving_sentence(review: Review) -> str:
    t = review.projection
    if t is None or not (t.estimated or t.ceilings):
        return "Mirqab could not estimate a saving yet; each finding says why."
    text = (f"If the suggestions land, expect about {fmt.pct(t.share_saved_pct)} of it back"
            if t.share_saved_pct > 0 else "No saving can be counted yet")
    if t.ceilings and t.ceiling_share_pct > 0:
        text += f", and up to {fmt.pct(t.ceiling_share_pct)} more from changes Mirqab cannot test"
    return text + "."


def time_slide(review: Review) -> Slide:
    findings = review.findings
    headline = f"{_statements(len(findings))} take{'s' if len(findings) == 1 else ''} " \
               f"{fmt.pct(review.covered_share_pct)} of database time."
    rows = findings if len(findings) <= BAR_ROWS else findings[:BAR_ROWS - 1]
    savings = [(f, *saving_short(f)) for f in rows]
    counted = [(s, f) for f, _, s, ceiling in savings if s is not None and not ceiling]
    here = max(counted, key=lambda x: x[0])[1] if counted else rows[0]
    bars = []
    for f, text, value, ceiling in savings:
        bars.append(Bar(f"{f.rank} · {table_name(f, 22)}", f.share_pct, fmt.pct(f.share_pct), overlay=value,
                        overlay_dashed=ceiling, second=text, second_muted=value is None, here=f is here))
    if len(findings) > len(rows):
        rest = findings[len(rows):]
        share = sum(f.share_pct for f in rest)
        bars.append(Bar(f"{len(rest)} more", share, fmt.pct(share), second="see each", second_muted=True))
    label = "Share of database time per finding, to scale: " + "; ".join(
        f"{b.name} {b.label}, saving {b.second}" for b in bars)
    chart = bars_svg(bars, label=label, unit="%", name_end=330, plot_w=520, second_heading=("SHARE", "SAVING"))
    legend = ("<strong>Grey:</strong> share of database time. <strong>Solid line:</strong> the expected saving. "
              "<strong>Dashed:</strong> the most a change Mirqab cannot test could save.")
    body = rail(headline, e(_saving_sentence(review))) + "\n" + visual(
        vcap("Share of database time per finding · to scale"), chart, note(legend))
    return Slide("Where the time goes", headline, "D6 bars", body)


def overview(lines: list[str], stations: int) -> Slide:
    named = ", ".join(lines[:-1]) + f" and {lines[-1]}" if len(lines) > 1 else lines[0]
    headline = f"{_words(len(lines))} lines, {_words(stations).lower()} stations."
    lead = e(f"The route: {named}.") if len(lines) <= OVERVIEW_LEAD_LINES else ""
    body = (rail(headline, lead) + '\n<div class="visual">\n<div class="netmap" data-detail="stations"></div>\n</div>')
    return Slide("The route", headline, "T2 network map", body, cls="slide body wide overview",
                 extra=' data-strip="off"')


NUMBER_WORDS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven",
                "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen", "Twenty"]


def _words(count: int) -> str:
    return NUMBER_WORDS[count] if count < len(NUMBER_WORDS) else str(count)


def finding_slide(review: Review, f: Finding) -> Slide:
    s = f.statement
    headline = sentence(f.headline or f.reason or f.label)
    lead = (f"<strong>{e(_short_label(f))}</strong>&nbsp;· {e(fmt.pct(f.share_pct))} of database time&nbsp;· "
            f"{e(fmt.calls_rate(s.calls, s.days))}.")
    saving = saving_text(f) or "not estimated."
    status = "".join(f"<li><strong>{e(label)}:</strong> "
                     f"{e(text if label == STATUS_PR else sentence(shorten(text, STATUS_CHARS)))}</li>\n"
                     for label, text in status_lines(f, review)[-1:])
    stops = (f'<ul class="stops tight">\n<li><strong>Problem:</strong> {e(sentence(f.reason or f.headline))}</li>\n'
             f"<li><strong>Change:</strong> {e(sentence(change_words(f)))}</li>\n"
             + (f"<li><strong>Measured:</strong> {e(sentence(f.measured.summary))}</li>\n"
                if f.measured is not None and f.measured.summary else "")
             + f"<li><strong>Saving:</strong> {e(sentence(saving))}</li>\n{status}</ul>")
    estimate = blocks_estimate(f)
    notes = []
    if estimate is not None:
        top, height, small = before_after(f, estimate)
        caption = "Blocks read per call, now and expected · to scale"
        pattern = "D9 before/after + D1 route"
        if small:
            notes.append(f"At this scale {fmt.num(estimate.blocks_per_call_after)} blocks is under 1 px, so it "
                         "shows as a station on the zero line.")
    else:
        top, height, true_width = funnel(f)
        caption = "Blocks read and rows returned per call · to scale"
        pattern = "D11 funnel + D1 route"
        if true_width is not None:
            scale = "under 1 px" if true_width < 1 else f"{true_width:.0f} px"
            notes.append(f"The rows bar is drawn at the smallest visible width; to scale it would be {scale} wide.")
    chart = svg(height, f"Finding {f.rank}: {f.reason or f.headline}", top)
    route, route_h = test_route(f, 0)
    tested = svg(route_h, f"How finding {f.rank} was tested. Production planner: {' '.join(planner_words(f))}. "
                          f"Staging trial: {' '.join(staging_words(f))}. Verdict: {verdict_words(f)}.", route)
    tables = f"<strong>Tables:</strong> {e(', '.join(f.tables))}. " if len(f.tables) > 1 or (
        f.tables and len(f.tables[0]) > 22) else ""
    pointer = f"Full SQL, plan and evidence: finding {f.rank} in the full report."
    body = rail(headline, lead, stops) + "\n" + visual(vcap(caption), chart, tested,
                                                       note(tables + e(" ".join([*notes, pointer]))))
    return Slide(shorten(f"{f.rank} {f.tables[0] if f.tables else f.kind}", STATION_MAX), headline, pattern, body)


def _short_label(f: Finding) -> str:
    if f.caller:
        return shorten(f.label, 80)
    if len(f.tables) <= 2 and len(f.label) <= 60:
        return f.label
    return f"{f.kind} on {table_name(f, 40)}"


def before_after(f: Finding, p: Projection) -> tuple[str, int, bool]:
    """patterns.md D9 in two compact panels: the blocks read per call now (grey) and expected after the change (line
    colour), both on one D6 scale."""
    before, after = p.blocks_per_call_before or 0.0, p.blocks_per_call_after or 0.0
    top = axis_max(max(before, after))
    x0, plot_w = 230, 760
    w1, w2 = bar_width(before, top, plot_w), bar_width(after, top, plot_w)
    rows = f.statement.rows_per_call
    what = "INDEX" if p.kind == "index" else "STATISTICS" if p.kind == "statistics" else "CHANGE"
    out = [
        '<rect class="dg-zone" x="0" y="0" width="1144" height="150"/>',
        '<rect class="dg-plate" x="0" y="0" width="236" height="44"/>',
        '<text class="dg-plate-t start" x="20" y="22">Now</text>',
        f'<text class="dg-note end" x="1120" y="22">{e(fmt.num(rows))} rows returned per call</text>',
        '<text class="dg-name end" x="200" y="98">Blocks read</text>',
        f'<path class="dg-route grey" d="M {x0} 98 H {n(x0 + max(w1, MIN_PX))}"/>',
        f'<circle class="dg-stn grey" cx="{n(x0 + w1)}" cy="98" r="11"/>',
        f'<text class="dg-val end" x="{VALUE_END}" y="98">{e(fmt.num(before))}</text>',
        '<path class="dg-msg" d="M 572 158 V 196"/>',
        f'<text class="dg-cap start" x="592" y="177">WITH THE {what}</text>',
        '<rect class="dg-zone lc" x="0" y="204" width="1144" height="150"/>',
        '<rect class="dg-plate" x="0" y="204" width="236" height="44"/>',
        '<text class="dg-plate-t start" x="20" y="226">Expected</text>',
        f'<text class="dg-note end" x="1120" y="226">saves ~{e(fmt.pct(p.share_saved_pct))} of database time</text>',
        '<text class="dg-name b end" x="200" y="302">Blocks read</text>',
        f'<path class="dg-route" d="M {x0} 302 H {n(x0 + max(w2, MIN_PX))}"/>',
        f'<circle class="dg-here" cx="{n(x0 + w2)}" cy="302" r="13"/>',
        f'<text class="dg-val lc end" x="{VALUE_END}" y="302">{e(fmt.num(after))}</text>',
    ]
    return "\n".join(out), 354, after > 0 and w2 < MIN_PX


def funnel(f: Finding) -> tuple[str, int, float | None]:
    """patterns.md D11 with two stages: blocks read and rows returned per call. The third value is the to-scale
    width of a bar drawn wider than that to stay visible."""
    s = f.statement
    blocks, rows = s.blocks_per_call, s.rows_per_call
    largest = max(blocks, rows, 1e-9)
    stages = [("Blocks read", "per call", blocks, False),
              ("Rows returned", f"{fmt.num(blocks / rows)} blocks per row" if rows > 0 else "no rows returned",
               rows, True)]
    out, edges, clamped = [], [], None
    for i, (name, sub, value, drop) in enumerate(stages):
        y = 38 + i * 92
        x, w, small = funnel_bar(value, largest)
        if small and value > 0:
            clamped = bar_width(value, largest, 720)
        edges.append((x, x + w, y))
        lc = " lc" if drop else ""
        bold = " b" if drop else ""
        out.append(f'<text class="dg-name{bold} end" x="230" y="{y + 10}">{e(name)}</text>')
        out.append(f'<text class="dg-note{lc} end" x="230" y="{y + 36}">{e(sub)}</text>')
        out.append(f'<rect class="dg-bar{lc}" x="{n(x)}" y="{y}" width="{n(w)}" height="44"/>')
        out.append(f'<text class="dg-val{lc} start" x="1004" y="{y + 22}">{e(fmt.num(value))}</text>')
    (l1, r1, y1), (l2, r2, y2) = edges
    out.insert(0, f'<path class="dg-grid" d="M {n(l1)} {y1 + 44} L {n(l2)} {y2} M {n(r1)} {y1 + 44} L {n(r2)} {y2}"/>')
    return "\n".join(out), 38 + 92 + 44 + 20, clamped


def test_route(f: Finding, oy: float) -> tuple[str, int]:
    """patterns.md D1: production planner → staging trial → verdict, with each result under its station."""
    y = oy + 110
    tested = (f.hypothetical is not None and f.hypothetical.status != HYPO_NOT_RUN) or staging_words(f) != [
        "not tested"]
    route = "dg-route" if tested else "dg-route grey"
    stations = [("Production planner", planner_words(f), 190), ("Staging trial", staging_words(f), 572),
                ("Verdict", [verdict_words(f), change_kind(f)], 954)]
    out = [f'<text class="dg-cap start" x="60" y="{n(oy + 14)}">HOW IT WAS TESTED</text>',
           f'<path class="{route}" d="M 60 {n(y)} H 1084"/>',
           f'<path class="dg-term{"" if tested else " grey"}" d="M 60 {n(y - 24)} V {n(y + 24)} '
           f'M 1084 {n(y - 24)} V {n(y + 24)}"/>']
    for i, (name, lines, x) in enumerate(stations):
        last = i == len(stations) - 1
        if last:
            out.append(f'<circle class="dg-here" cx="{x}" cy="{n(y)}" r="20"/>')
        else:
            out.append(f'<circle class="dg-stn{"" if tested else " grey"}" cx="{x}" cy="{n(y)}" r="13"/>')
        out.append(f'<text class="dg-name{" b" if last else ""}" x="{x}" y="{n(y - 52)}">{e(name)}</text>')
        for j, line in enumerate(lines[:2]):
            cls = "dg-note lc" if last and j == 0 else "dg-note"
            out.append(f'<text class="{cls}" x="{x}" y="{n(y + 46 + 28 * j)}">{e(shorten(line, 36))}</text>')
    return "\n".join(out), 200


def more_findings_slide(rest: list[Finding]) -> Slide:
    headline = f"{_words(len(rest))} more finding{'s' if len(rest) != 1 else ''}."
    lead = e("Ranked by share of database time. Each one is in full in the full report.")
    rows = rest if len(rest) <= TABLE_ROWS else rest[:TABLE_ROWS - 1]
    body_rows = [f'<tr><td class="k">{f.rank}</td><td>{br(_short_label(f))}</td><td>{e(fmt.pct(f.share_pct))}</td>'
                 f"<td>{e(capital(change_kind(f)))}</td><td>{e(saving_short(f)[0])}</td></tr>" for f in rows]
    if len(rest) > len(rows):
        body_rows.append(f'<tr><td class="k">…</td><td colspan="4">{len(rest) - len(rows)} more in the full report'
                         "</td></tr>")
    table = ('<table class="tbl compact">\n<thead><tr><th>#</th><th>Statement</th><th>Share</th><th>Change</th>'
             f"<th>Saving</th></tr></thead>\n<tbody>\n{''.join(body_rows)}\n</tbody>\n</table>")
    return Slide("More findings", headline, "T4 table", rail(headline, lead) + "\n" + visual(table))


def hygiene_counts(h: Hygiene) -> list[tuple[str, int, str]]:
    safe, checked = hide_counts(h)
    rows = [("Unused", len(h.unused), fmt.size(h.unused_bytes) if h.unused else ""),
            ("Duplicates", len(h.duplicates), ""),
            ("Invalid", len(h.invalid), fmt.size(sum(i.bytes for i in h.invalid)) if h.invalid else ""),
            ("FK without an index", len(h.fk_missing), "")]
    if checked:
        rows.append(("Safe to drop", safe, f"of {checked} checked"))
    return rows


def hygiene_slide(review: Review) -> Slide | None:
    h = review.hygiene
    counts = hygiene_counts(h)
    if not any(c for _, c, _ in counts):
        return None
    safe, checked = hide_counts(h)
    if h.invalid:
        headline = f"{fmt.plural(len(h.invalid), 'invalid index', 'invalid indexes')} " \
                   f"need{'s' if len(h.invalid) == 1 else ''} a rebuild."
        focus = "Invalid"
    elif safe:
        headline = f"{safe} of {checked} drop candidates are safe to drop."
        focus = "Safe to drop"
    elif h.unused:
        headline = f"{fmt.plural(len(h.unused), 'unused index', 'unused indexes')} hold {fmt.size(h.unused_bytes)}."
        focus = "Unused"
    else:
        focus = max(counts, key=lambda c: c[1])[0]
        headline = f"{fmt.plural(len(h.duplicates), 'duplicate index', 'duplicate indexes')}." if focus == \
            "Duplicates" else f"{fmt.plural(len(h.fk_missing), 'foreign key')} without an index."
    if headline[0].isdigit() and headline.startswith("1 "):
        headline = "One " + headline[2:]
    lead = (f"{len(h.unused)} unused ({fmt.size(h.unused_bytes)}), {len(h.duplicates)} duplicates, "
            f"{len(h.invalid)} invalid and {len(h.fk_missing)} foreign keys without an index"
            + (f"; {safe} of {checked} drop candidates passed the hide check." if checked else "."))
    bars = [Bar(name, count, f"{count:,}", note=sub, here=name == focus) for name, count, sub in counts]
    label = "Index hygiene counts, to scale: " + "; ".join(f"{b.name} {b.label}" for b in bars)
    chart = bars_svg(bars, label=label, name_end=300, plot_w=640)
    body = rail(headline, e(lead)) + "\n" + visual(vcap("Index hygiene · counts to scale"), chart,
                                                   note("The full lists are in the Indexes section of the full "
                                                        "report."))
    return Slide("Index hygiene", headline, "D6 bars", body)


def index_table_slide(review: Review) -> Slide | None:
    h = review.hygiene
    rows = []
    for i in h.invalid:
        rows.append((i.name, i.table_name, i.bytes, "Invalid: the index build failed",
                     "Rebuild with REINDEX CONCURRENTLY, or drop it", True))
    for u in sorted(h.unused, key=lambda u: -u.index.bytes):
        check = hide_short(u.hide_check)
        action = "Safe to drop" if u.hide_check is not None and u.hide_check.status == HIDE_SAFE else (
            capital(check) if check else "Check the application code before dropping")
        rows.append((u.index.name, u.index.table_name, u.index.bytes, f"Unused: {u.index.idx_scan:,} scans", action,
                     False))
    if not rows:
        return None
    shown = rows[:TABLE_ROWS]
    headline = "Fix these indexes first."
    lead = e(f"{'Invalid indexes, then ' if h.invalid else ''}the largest unused indexes. "
             "Duplicates and foreign keys are in the full report.")
    body_rows = []
    for name, table, size, why, action, hl in shown:
        cls = ' class="hl"' if hl else ""
        body_rows.append(f'<tr{cls}><td class="k">{br(name)}</td><td>{br(table)}</td><td>{e(fmt.size(size))}</td>'
                         f"<td>{e(why)}</td><td>{e(action)}</td></tr>")
    table_html = ('<table class="tbl compact">\n<thead><tr><th>Index</th><th>Table</th><th>Size</th><th>Why</th>'
                  f"<th>Action</th></tr></thead>\n<tbody>\n{''.join(body_rows)}\n</tbody>\n</table>")
    more = len(rows) - len(shown)
    extra = note(e(f"{more} more in the full report.")) if more else ""
    return Slide("Fix first", headline, "T4 table", rail(headline, lead) + "\n" + visual(table_html, extra),
                 cls="slide body wide")


def next_slide(review: Review) -> Slide | None:
    if not review.findings:
        return None
    groups: dict[int, list[Finding]] = {}
    for f in review.findings:
        groups.setdefault(evidence_group(f), []).append(f)
    order = sorted(groups)
    spacing = 216 if len(order) <= 5 else 180
    start = SIDE_W / 2 - (len(order) - 1) * spacing / 2
    out = ['<path class="dg-route" d="M 60 260 H 1084"/>', '<path class="dg-term" d="M 60 236 V 284"/>',
           '<path class="dg-term" d="M 1084 236 V 284"/>']
    first_x = start
    for i, g in enumerate(order):
        x = start + i * spacing
        found = groups[g]
        ranks = " · ".join(f"#{f.rank}" for f in found)
        saved = sum((P.best(f)[0].share_saved_pct if P.best(f)[0] is not None else 0.0) for f in found)
        sub = f"~{fmt.pct(saved)} saved" if saved > 0 else f"{fmt.pct(sum(f.share_pct for f in found))} of time"
        name = GROUPS[g][0]
        if i == 0:
            out.append(f'<circle class="dg-here" cx="{n(x)}" cy="260" r="20"/>')
        else:
            out.append(f'<path class="dg-tick" d="M {n(x)} 260 V 234"/>')
        bold = " b" if i == 0 else ""
        out.append(f'<text class="dg-name{bold}" x="{n(x)}" y="150">{e(name)}</text>')
        out.append(f'<text class="dg-note" x="{n(x)}" y="182">{e(shorten(ranks, 20))}</text>')
        out.append(f'<text class="dg-note" x="{n(x)}" y="210">{e(sub)}</text>')
    first = groups[order[0]]
    sign_w = 460
    sx = min(max(first_x - 60, 20), SIDE_W - 20 - sign_w)
    out += [f'<path class="dg-leader" d="M {n(first_x)} 280 V 360"/>',
            f'<rect class="dg-sign" x="{n(sx)}" y="360" width="{sign_w}" height="88"/>',
            f'<text class="dg-sign-t start" x="{n(sx + 24)}" y="388">'
            f'{e(shorten("Start with " + ", ".join(f"#{f.rank}" for f in first), 30))}</text>',
            f'<text class="dg-sign-s start" x="{n(sx + 24)}" y="420">{e(GROUPS[order[0]][2])}</text>']
    label = "Order of work, strongest evidence first: " + "; ".join(
        f"{GROUPS[g][0]}: " + ", ".join(f"finding {f.rank}" for f in groups[g]) for g in order)
    chart = svg(468, label, "\n".join(out))
    legend = " ".join(f"<strong>{e(GROUPS[g][0])}:</strong> {e(GROUPS[g][1])}." for g in order)
    headline = "Start where the evidence is strongest."
    lead = e("The findings grouped by how strongly the tests back each change, strongest first.")
    body = rail(headline, lead) + "\n" + visual(vcap("Order of work"), chart, note(legend))
    return Slide("What to do first", headline, "D1 route", body)


def other_users_slide(review: Review) -> Slide | None:
    users = review.other_users[:6]
    if not users:
        return None
    top = max(users, key=lambda u: u.share_pct)
    if len(review.other_users) == 1:
        headline = f"{shorten(top.rolname, 24)} uses {fmt.pct(top.share_pct)} of database time."
    else:
        total = sum(u.share_pct for u in review.other_users)
        headline = f"{_words(len(review.other_users))} other roles use {fmt.pct(total)} of database time."
    bars = [Bar(shorten(u.rolname, 24), u.share_pct, fmt.pct(u.share_pct), note=fmt.hours(u.hours),
                here=u is top) for u in users]
    if review.findings:
        bars.append(Bar("The findings", review.covered_share_pct, fmt.pct(review.covered_share_pct),
                        note=f"{len(review.findings)} statements, reviewed"))
    label = "Share of database time, to scale: " + "; ".join(f"{b.name} {b.label}" for b in bars)
    chart = bars_svg(bars, label=label, unit="%", name_end=300, plot_w=640)
    names = ", ".join(u.rolname for u in review.other_users if len(u.rolname) > 24)
    full = f"<strong>Full names:</strong> {e(names)}. " if names else ""
    lead = e("These roles are not reviewed for index advice, but their load competes with the application.")
    body = rail(headline, lead) + "\n" + visual(
        vcap("Share of database time · to scale"), chart,
        note(full + e("Their heaviest statements are in the full report.")))
    return Slide("Other users", headline, "D6 bars", body)


def terminus(review: Review, stations: int, lines: int) -> Slide:
    facts = [period_text(review) or "no period", f"source {review.source_name}",
             f"thresholds: at least {review.min_calls:,} calls and {fmt.pct(review.min_share_pct)} of database time",
             f"generated {fmt.when(review.generated_at)}", f"Mirqab {__version__}"]
    body = (f'<div class="station-sign">\n<h2 class="terminus-title">The full report has the rest.</h2>\n'
            f'<p class="cover-sub">{br(" · ".join(facts))}.</p>\n'
            f'<p class="cover-sub">Every statement, plan, SQL change and index is in '
            f"{br(html_filename(review))}.</p>\n</div>\n"
            f'<div class="terminus-route"><span>End of the line<small>{stations} stations · {lines} lines'
            "</small></span></div>")
    return Slide("Terminus", "The full report has the rest.", "T8 terminus", body, cls="slide terminus")


# ---- the deck ------------------------------------------------------------------------------------------------------


def plan(review: Review) -> list[tuple[str, list[Slide]]]:
    """The deck's lines and their slides, in order. The findings fill what the 20-slide limit leaves after the other
    slides; past that they go into one table slide."""
    hygiene = [s for s in (hygiene_slide(review), index_table_slide(review)) if s is not None]
    nexts = [s for s in (next_slide(review), other_users_slide(review)) if s is not None]
    findings = list(review.findings)
    fixed = 2 + (1 if findings else 0) + len(hygiene) + len(nexts) + 1
    room = MAX_SLIDES - fixed
    shown, rest = (findings, []) if len(findings) <= room else (findings[:room - 1], findings[room - 1:])
    review_line = [time_slide(review)] if findings else []
    finding_slides = [finding_slide(review, f) for f in shown]
    if rest:
        finding_slides.append(more_findings_slide(rest))
    lines = [("The review", review_line)]
    chunks = math.ceil(len(finding_slides) / MAX_LINE)
    size = math.ceil(len(finding_slides) / chunks) if chunks else 0
    for i in range(chunks):
        part = finding_slides[i * size:(i + 1) * size]
        name = "Findings" if chunks == 1 else f"Findings {i * size + 1}–{i * size + len(part)}"
        lines.append((name, part))
    lines += [("Indexes", hygiene), ("Next", nexts)]
    return [(name, slides) for name, slides in lines if slides or name == "The review"]


def build(review: Review) -> list[Slide]:
    lines = plan(review)
    count = sum(len(s) for _, s in lines) + 3
    names = [name for name, _ in lines]
    diagrams = sum(1 for _, slides in lines for s in slides if s.has_diagram)
    slides = []
    for i, (name, line) in enumerate(lines):
        if i == 0:
            first = cover(review, count, len(lines), diagrams)
            line = [first, *line[:1], overview(names, count), *line[1:]]
        line[0].section = name
        slides += line
    slides.append(terminus(review, count, len(lines)))
    return slides


def template() -> str:
    return resources.files("mirqab").joinpath("templates", TEMPLATE).read_text(encoding="utf-8")


def render_deck(review: Review) -> str:
    """The review as one Slideify deck: the vendored template with its slides, title and language filled in."""
    page = template()
    opening = MAIN_OPEN.search(page)
    closing = page.index(MAIN_CLOSE, opening.end())
    title = f"Mirqab review: {review.database}" + (f" · {fmt.day(review.period.end)}" if review.period else "")
    slides = "\n\n".join(s.html() for s in build(review))
    head = TITLE.sub(lambda _: f"<title>{e(title)}</title>", page[:opening.start()], count=1)
    return (f'{head}<main class="deck" aria-label="{e(title)}">\n\n{slides}\n\n'
            f"{page[closing:]}")


def deck_filename(review: Review) -> str:
    """A file name for the slides: mirqab-<database>-<date>-slides.html."""
    return f"{report_stem(review)}-slides.html"


def write_deck(review: Review, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_deck(review), encoding="utf-8")
    return path
