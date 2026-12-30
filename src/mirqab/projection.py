"""Expected on production: how much of a finding's database time each suggestion would save.

Built from production's own statistics (pg_stats, reltuples), the production planner's estimate with a hypothetical
index when hypopg ran, and what the staging trial measured. Nothing here reads a database; the inputs are collected
by the review (statistics views and EXPLAIN only) and by the staging trial.
"""

import math
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from mirqab import fmt
from mirqab.analyze.indexmatch import split_candidate
from mirqab.analyze.indexmatch import unwrap as _unwrap
from mirqab.index_evidence import representative
from mirqab.models import (
    CONFIDENCE_LOW,
    CONFIDENCE_NORMAL,
    HYPO_NOT_RUN,
    HYPO_WOULD_NOT_USE,
    HYPO_WOULD_USE,
    NOT_COUNTED_STAGING_NO_GAIN,
    NOT_COUNTED_STAGING_NOT_USED,
    NOT_COUNTED_UNDERESTIMATED,
    NOT_COUNTED_UNTESTED,
    PROJECTION_INDEX,
    PROJECTION_OPTION,
    PROJECTION_STATISTICS,
    TRIAL_ALREADY_PRESENT,
    TRIAL_CHEAP_LIMIT,
    TRIAL_CONFIRMED,
    TRIAL_NOT_USED,
    TRIAL_SMALL_GAIN,
    TRIAL_UNTESTED,
    UNPROVEN_SESSION,
    ColumnStat,
    Dependency,
    Finding,
    HypotheticalResult,
    Projection,
    ProjectionTotal,
    Review,
    TableInfo,
    TrialResult,
)
from mirqab.sources.base import UnsafeQueryError

# The planner's defaults (src/include/utils/selfuncs.h) for a clause it cannot estimate from statistics.
DEFAULT_EQ_SEL = 0.005
DEFAULT_INEQ_SEL = 1 / 3
DEFAULT_RANGE_INEQ_SEL = 0.005
DEFAULT_NUM_DISTINCT = 200

PAGE_BYTES = 8192
BTREE_USABLE = PAGE_BYTES - 24 - 16
LEAF_FILL = 0.9
INDEX_TUPLE_HEADER = 8
LINE_POINTER = 4
DEFAULT_WIDTH = 8
DEFAULT_STAGING_DESCENT = 2

LOW_CONFIDENCE_TRIAL_ROWS = 1000
FEW_CALIBRATION_ROWS = 10
ESTIMATE_CHANGE_FACTOR = 2.0
COST_DISAGREEMENT_FACTOR = 2.0

BASIS_PLANNER_STAGING = "production planner + staging calibration"
BASIS_PLANNER = "production planner only"
BASIS_STATISTICS_STAGING = "production statistics + staging calibration"
BASIS_STATISTICS = "production statistics only"
BASIS_PLANNER_REFUSES = "production planner"
BASIS_DEPENDENCIES = "staging dependencies + production statistics"
BASIS_SHARE = "statement share"
ROWS_PLANNER = "production planner"
ROWS_STATISTICS = "production statistics"
ROWS_CORRECTED = "production statistics corrected by staging dependencies"
NO_CODE_TEST = "Mirqab cannot apply or test a code change."
CONFIRMED_LATER = "confirmed by the first review after it is deployed"


@dataclass
class FilteredScanResult(HypotheticalResult):
    """The planner would use the index in a scan that filters the rows it reads: `plan_rows` and `row_cap` are the
    rows left after the filter, not the rows read through the index."""


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return min(high, max(low, value))


def _distinct(stat: ColumnStat, reltuples: float) -> float | None:
    """get_variable_numdistinct: n_distinct as a count (a negative value is a fraction of the rows), rounded, at
    least 1 and at most the table's rows."""
    d = stat.distinct(reltuples)
    if d is None:
        return None
    d = max(1.0, float(round(d)))
    return min(d, reltuples) if reltuples >= 1 else d


def eq_selectivity(stat: ColumnStat | None, reltuples: float) -> float:
    """`col = $n` for an unknown value, as var_eq_non_const estimates it: (1 − null_frac) / n_distinct, never more
    than the most common value's frequency."""
    if stat is None:
        return DEFAULT_EQ_SEL
    nullfrac = clamp(stat.null_frac or 0.0)
    distinct = _distinct(stat, reltuples)
    if distinct is None:
        distinct = min(float(DEFAULT_NUM_DISTINCT), reltuples) if reltuples >= 1 else float(DEFAULT_NUM_DISTINCT)
    selectivity = 1.0 - nullfrac
    if distinct > 1:
        selectivity /= distinct
    if stat.top_freq is not None and selectivity > stat.top_freq:
        selectivity = stat.top_freq
    return clamp(selectivity)


def range_selectivity(two_sided: bool) -> float:
    """A range on an unknown value: the planner's default for `col > $n` (one third), or for `col BETWEEN $n AND $m`
    (0.5%)."""
    return DEFAULT_RANGE_INEQ_SEL if two_sided else DEFAULT_INEQ_SEL


# --- partial-index conditions ----------------------------------------------------------------------------------


def _column(node: exp.Expression) -> str | None:
    node = _unwrap(node)
    if isinstance(node, exp.Column) and isinstance(node.this, exp.Identifier):
        return node.this.this if node.this.quoted else node.this.this.lower()
    return None


def _constant_text(node: exp.Expression) -> str | None:
    node = _unwrap(node)
    while isinstance(node, exp.Cast):
        node = _unwrap(node.this)
    if isinstance(node, exp.Boolean):
        return "t" if node.this else "f"
    if isinstance(node, exp.Literal):
        return node.this
    if isinstance(node, exp.Neg) and isinstance(_unwrap(node.this), exp.Literal):
        return "-" + _unwrap(node.this).this
    return None


def _same_value(stored: str, wanted: str) -> bool:
    if stored == wanted:
        return True
    try:
        return float(stored) == float(wanted)
    except ValueError:
        return {stored.lower(), wanted.lower()} <= {"t", "true"} or {stored.lower(), wanted.lower()} <= {"f", "false"}


def _value_selectivity(stat: ColumnStat, value: str, reltuples: float) -> float | None:
    """`col = <constant>` as var_eq_const estimates it: the value's frequency when it is a most common value, else the
    rows left over spread over the other distinct values."""
    if stat.common_values is None or stat.common_freqs is None:
        return None
    nullfrac = clamp(stat.null_frac or 0.0)
    for stored, freq in zip(stat.common_values, stat.common_freqs, strict=False):
        if _same_value(stored, value):
            return clamp(freq)
    rest = clamp(1.0 - sum(stat.common_freqs) - nullfrac)
    distinct = _distinct(stat, reltuples)
    others = (distinct or DEFAULT_NUM_DISTINCT) - len(stat.common_values)
    return clamp(rest / others) if others > 0 else 0.0


def term_selectivity(term: str, stat_of, reltuples: float) -> float | None:
    """One conjunct of a partial-index condition, from production pg_stats; None when it cannot be estimated."""
    try:
        node = _unwrap(sqlglot.parse_one(term, read="postgres"))
    except Exception:
        return None
    negate = False
    if isinstance(node, exp.Not):
        negate, node = True, _unwrap(node.this)
    if (name := _column(node)) is not None:
        node = exp.EQ(this=node, expression=exp.Boolean(this=True))
    if isinstance(node, exp.Is):
        negate = negate != bool(node.args.get("negate"))
        name, target = _column(node.this), _unwrap(node.expression)
        stat = stat_of(name) if name else None
        if stat is None:
            return None
        nullfrac = clamp(stat.null_frac or 0.0)
        if isinstance(target, exp.Null):
            selectivity = nullfrac
        elif isinstance(target, exp.Boolean):
            selectivity = _value_selectivity(stat, "t" if target.this else "f", reltuples)
            if selectivity is None:
                return None
            if negate:
                return clamp(1.0 - selectivity)
            return selectivity
        else:
            return None
        return clamp(1.0 - selectivity) if negate else selectivity
    if isinstance(node, (exp.EQ, exp.NEQ)):
        name, value = _column(node.left), _constant_text(node.right)
        if name is None:
            name, value = _column(node.right), _constant_text(node.left)
        stat = stat_of(name) if name else None
        if stat is None or value is None:
            return None
        equal = _value_selectivity(stat, value, reltuples)
        if equal is None:
            return None
        nullfrac = clamp(stat.null_frac or 0.0)
        if isinstance(node, exp.NEQ) != negate:
            return clamp(1.0 - equal - nullfrac)
        return equal
    return None


def _terms(predicate: str) -> list[str]:
    try:
        tree = sqlglot.parse_one(predicate, read="postgres")
    except Exception:
        return [predicate]
    out: list[exp.Expression] = []
    stack = [_unwrap(tree)]
    while stack:
        node = stack.pop(0)
        if isinstance(node, exp.And):
            stack[:0] = [_unwrap(node.left), _unwrap(node.right)]
        else:
            out.append(node)
    return [n.sql(dialect="postgres") for n in out]


def predicate_selectivity(predicate: str | None, stat_of, reltuples: float) -> tuple[float, bool]:
    """(selectivity, known) of a partial-index condition, its conjuncts multiplied; a conjunct production statistics
    do not cover counts as 1 and makes `known` false."""
    if not predicate:
        return 1.0, True
    total, known = 1.0, True
    for term in _terms(predicate):
        value = term_selectivity(term, stat_of, reltuples)
        if value is None:
            known = False
        else:
            total *= value
    return clamp(total), known


# --- btree size and height -------------------------------------------------------------------------------------


def _maxalign(n: float) -> float:
    return math.ceil(n / 8) * 8


def tuples_per_page(width: float, fill: float = LEAF_FILL) -> float:
    """Index tuples on one btree leaf page: an 8-byte tuple header plus the column data, aligned to 8 bytes, plus a
    4-byte line pointer, at the default leaf fill factor (90%)."""
    size = _maxalign(INDEX_TUPLE_HEADER + width) + LINE_POINTER
    return max(1.0, math.floor(BTREE_USABLE * fill / size))


def tree_height(leaf_pages: float, fanout: float) -> int:
    """Pages read from the root down to the first leaf."""
    levels, pages = 1, max(1.0, leaf_pages)
    while pages > 1:
        pages = math.ceil(pages / max(2.0, fanout))
        levels += 1
    return levels


def _width(columns: list[str], stat_of) -> float:
    total = 0.0
    for column in columns:
        stat = stat_of(column)
        total += stat.avg_width if stat is not None and stat.avg_width else DEFAULT_WIDTH
    return total


# --- functional dependencies -----------------------------------------------------------------------------------


def dependency_selectivity(selectivities: dict[str, float],
                           dependencies: list[Dependency]) -> tuple[float, list[Dependency]]:
    """The selectivity of `=` clauses on these columns with functional-dependency statistics, as PostgreSQL 13 and
    later combine them (dependencies_clauselist_selectivity): repeatedly take the widest, then strongest dependency
    whose columns all have a clause and whose implied column is not yet implied; then, from the last chosen to the
    first, replace the implied column's selectivity by its probability given the implying columns,
    P(b|a) = f·min(P(a), P(b))/P(a) + (1 − f)·P(b); the product of all is the result. Returns it with the chosen
    dependencies."""
    available = set(selectivities)
    chosen: list[Dependency] = []
    while True:
        strongest = None
        for d in dependencies:
            attributes = [*d.determinants, d.dependent]
            if len(attributes) > len(available):
                continue
            if strongest is not None:
                width = len(strongest.determinants) + 1
                if len(attributes) < width or (len(attributes) == width and strongest.degree > d.degree):
                    continue
            if set(attributes) <= available:
                strongest = d
        if strongest is None:
            break
        chosen.append(strongest)
        available.discard(strongest.dependent)
    attr = dict(selectivities)
    for d in reversed(chosen):
        s1 = math.prod(attr[a] for a in d.determinants)
        s2, f = attr[d.dependent], clamp(d.degree)
        attr[d.dependent] = f + (1 - f) * s2 if s1 <= s2 else f * s2 / s1 + (1 - f) * s2
    return clamp(math.prod(attr.values())), chosen


# --- one suggestion at a time ----------------------------------------------------------------------------------


def _per_day_hours(f: Finding) -> float:
    s = f.statement
    days = s.days if s.days > 0 else 1.0
    return s.total_exec_time / 3_600_000 / days


def _saved(f: Finding, fraction_saved: float) -> tuple[float, float]:
    """(share of database time saved, hours per day) for a fraction of the statement's own time, within [0, share]."""
    share = max(0.0, f.share_pct)
    saved = clamp(share * fraction_saved, 0.0, share)
    hours = _per_day_hours(f) * (saved / share) if share > 0 else 0.0
    return saved, hours


def _staging_used(f: Finding) -> bool:
    t = f.trial
    if t is None:
        return False
    return t.status in (TRIAL_CONFIRMED, TRIAL_SMALL_GAIN) or (t.status == TRIAL_ALREADY_PRESENT
                                                               and bool(t.existing_used))


def _calibration(f: Finding, fanout: float) -> tuple[float, float] | None:
    """(blocks per row, staging rows read) from the trial: the blocks per call with the index, less its descent on
    the trial database, over the rows the index's scan node read per call."""
    t = f.trial
    if not _staging_used(f) or t.measured_after is None or t.measured_after.blocks is None \
            or t.measured_after.timed_out or not t.index_rows or t.index_rows < 1:
        return None
    if t.index_bytes:
        descent = tree_height(t.index_bytes / PAGE_BYTES, fanout)
    else:
        descent = DEFAULT_STAGING_DESCENT
    loops = t.index_loops or 1.0
    return max(0.0, t.measured_after.blocks - descent * loops) / t.index_rows, t.index_rows


def _cost_saving(h: HypotheticalResult | None) -> float | None:
    """The fraction of the statement's cost the planner expects the index to save; None when a cost is unknown."""
    if h is None or h.status != HYPO_WOULD_USE or not h.cost_before or h.cost_before < 0 or h.cost_after is None:
        return None
    return clamp(1.0 - h.cost_after / h.cost_before)


def _measured_saving(t: TrialResult | None) -> float | None:
    """The fraction of the statement's blocks a confirmed trial on a representative staging table measured the index
    to save; None without both runs."""
    if t is None or t.status != TRIAL_CONFIRMED or not representative(t.trial_rows, t.production_rows) \
            or not t.measured or t.measured_before.timed_out or t.measured_after.timed_out \
            or t.measured_before.blocks <= 0:
        return None
    return clamp(1.0 - t.measured_after.blocks / t.measured_before.blocks)


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


def project_index(f: Finding) -> Projection | None:
    if not f.candidate_index:
        return None
    try:
        parts = split_candidate(f.candidate_index)
    except UnsafeQueryError:
        return None
    today = f.statement.blocks_per_call
    h = f.hypothetical
    if h is not None and h.status == HYPO_WOULD_NOT_USE and h.reason != UNPROVEN_SESSION:
        return Projection(PROJECTION_INDEX, 0.0, 0.0, BASIS_PLANNER_REFUSES, blocks_per_call_before=today,
                          reason="It would not use the index.")
    facts = f.facts
    table = facts.table(parts.table) if facts is not None else None
    scan = f.candidate_scan
    planner = h is not None and h.status == HYPO_WOULD_USE and h.plan_rows is not None
    if not planner and (table is None or scan is None):
        return None
    notes: list[str] = []
    low: list[str] = []

    def stat_of(column: str | None) -> ColumnStat | None:
        return facts.column(parts.table, column) if facts is not None and column else None

    reltuples = table.reltuples if table is not None else 0.0
    pred_sel, pred_known = predicate_selectivity(parts.predicate, stat_of, reltuples)
    if planner:
        rows_loop, loops, cap = h.plan_rows, h.loops, h.row_cap
        source = ROWS_PLANNER
    else:
        rows_loop, loops, cap = _statistics_rows(parts, scan, table, stat_of, pred_sel, pred_known, notes)
        source = ROWS_STATISTICS
    after_filter = planner and isinstance(h, FilteredScanResult)
    if after_filter and _key_statistics(scan, table, stat_of):
        read, _, _ = _statistics_rows(parts, scan, table, stat_of, pred_sel, pred_known, notes)
        rows_loop, cap, after_filter = max(rows_loop, read), None, False
        source = ROWS_STATISTICS
        notes.append("The scan filters the rows it reads, so they are estimated from the index's key columns.")
    if after_filter:
        low.append("the planner's row estimate leaves out the rows the scan's filter discards")
    corrected = _corrected_rows(f, parts, scan, table, stat_of, pred_sel)
    if corrected is not None and corrected > rows_loop:
        rows_loop, source = corrected, ROWS_CORRECTED
    rows = rows_loop * loops
    if cap is not None and loops <= 1 and rows > cap:
        rows = cap
        notes.append(f"The LIMIT stops the scan at {fmt.count(cap, 'row')}.")
    stat_cols = parts.columns + parts.include
    width = _width(stat_cols, stat_of)
    leaf_tuples = tuples_per_page(width)
    fanout = tuples_per_page(_width(parts.columns, stat_of), fill=0.7)
    if h is not None and h.status == HYPO_WOULD_USE and h.index_bytes:
        leaf_pages = h.index_bytes / PAGE_BYTES
    else:
        leaf_pages = reltuples * pred_sel / leaf_tuples
    descent = tree_height(leaf_pages, fanout)
    calibration = _calibration(f, fanout)
    index_only = (h.plan_node == "Index Only Scan") if planner and h.plan_node else bool(parts.include)
    if calibration is not None:
        per_row, staging_rows = calibration
        if staging_rows < FEW_CALIBRATION_ROWS:
            low.append(f"staging read only {fmt.count(staging_rows, 'row')} per call through the index")
        if _staging_too_small(f.trial):
            low.append(f"the staging table has {fmt.count(f.trial.trial_rows, 'row')} against "
                       f"~{fmt.rows(f.trial.production_rows)} in production")
        basis = BASIS_PLANNER_STAGING if planner else BASIS_STATISTICS_STAGING
    else:
        visible = table.all_visible_ratio if table is not None else None
        if index_only:
            heap = 1.0 - (visible if visible is not None else 0.0)
            per_row = 1.0 / leaf_tuples + heap
        else:
            per_row = 1.0 + 1.0 / leaf_tuples
        basis = BASIS_PLANNER if planner else BASIS_STATISTICS
        notes.append("Blocks per row: the default for an index-only scan." if index_only else
                     "Blocks per row: the default for an index scan (one heap block per row).")
        if not planner:
            low.append("neither the production planner nor staging measured it")
    after = rows * per_row + descent * loops
    fraction = clamp(1.0 - after / today) if today > 0 else 0.0
    measured = _measured_saving(f.trial)
    supported = _cost_saving(h) if measured is None else None
    if measured is not None and today > 0 and fraction > measured:
        fraction, after = measured, today * (1.0 - measured)
        notes.append(f"Capped at the {measured:.1%} of the statement's blocks that staging measured the index to save.")
    if supported is not None and today > 0:
        if max(fraction, supported) > COST_DISAGREEMENT_FACTOR * min(fraction, supported):
            low.append("the block estimate and the planner's cost disagree by more than 2×")
        if fraction > supported:
            fraction, after = supported, today * (1.0 - supported)
            notes.append(f"Capped at the {fmt.pct(supported * 100)} by which the planner's cost for the whole "
                         "statement falls.")
    saved, hours = _saved(f, fraction)
    why = _not_counted(f, underestimated=after_filter or (corrected is None and _underestimated(f, parts)))
    notes[:0] = _evidence(f, planner, why)
    if low:
        notes.append("Low confidence: " + _and(low) + ".")
    return Projection(PROJECTION_INDEX, saved, hours, f"{basis}; rows: {source}",
                      confidence=CONFIDENCE_LOW if low else CONFIDENCE_NORMAL, blocks_per_call_before=today,
                      blocks_per_call_after=after, blocks_per_row=per_row, rows_estimate_after=rows,
                      reason=" ".join(notes), counted=why is None, not_counted_reason=why)


def _staging_too_small(t) -> bool:
    return t.trial_rows is not None and bool(t.production_rows) and t.production_rows > 0 \
        and not representative(t.trial_rows, t.production_rows)


def _key_statistics(scan, table: TableInfo | None, stat_of) -> bool:
    """Production statistics cover the table and every `=` key column of the candidate's scan."""
    return (table is not None and table.reltuples > 0 and scan is not None
            and bool(scan.equality or scan.range_column) and all(stat_of(c) is not None for c in scan.equality))


def _corrected_rows(f: Finding, parts, scan, table: TableInfo | None, stat_of, pred_sel: float) -> float | None:
    """Rows per loop with the dependency degrees the statistics trial measured on the same table applied to the
    scan's equality columns, and the range and partial-index factors on top; None without measured degrees."""
    c = f.statistics
    if c is None or c.trial is None or not c.trial.dependencies or table is None or scan is None \
            or not scan.equality or bare(c.table) != bare(parts.table):
        return None
    selectivities = {col: eq_selectivity(stat_of(col), table.reltuples) for col in scan.equality}
    combined, _ = dependency_selectivity(selectivities, c.trial.dependencies)
    if scan.range_column and scan.range_column in parts.columns:
        combined *= range_selectivity(scan.range_two_sided)
    return max(1.0, table.reltuples * combined * pred_sel)


def _underestimated(f: Finding, parts) -> bool:
    """The finding says the planner's estimate for this table's scan multiplies independent selectivities."""
    c = f.statistics
    return c is not None and c.estimated_rows is not None and bare(c.table) == bare(parts.table)


def bare(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _planner_silent(f: Finding) -> bool:
    h = f.hypothetical
    return h is None or h.status != HYPO_WOULD_USE


def _staging_timed_out(f: Finding) -> bool:
    """The statement ran past the time limit on staging with the index in its plan."""
    t = f.trial
    return t is not None and t.measured_after is not None and t.measured_after.timed_out \
        and (t.status == TRIAL_UNTESTED or _staging_used(f))


def _staging_no_gain(f: Finding) -> bool:
    t = f.trial
    if _staging_timed_out(f):
        return True
    if t is None or not _staging_used(f) or not t.measured:
        return False
    before, after = t.measured_before.blocks, t.measured_after.blocks
    if before < TRIAL_CHEAP_LIMIT:
        return False
    return after >= before


def _not_counted(f: Finding, underestimated: bool) -> str | None:
    """Why the index estimate is left out of the total, or None when it counts: the production planner or staging
    must show the index is used, staging must not have measured it without a gain, and the rows must not rest on an
    estimate known to be too low."""
    t = f.trial
    if t is not None and t.status == TRIAL_NOT_USED and _planner_silent(f):
        return NOT_COUNTED_STAGING_NOT_USED
    if _staging_no_gain(f):
        return NOT_COUNTED_STAGING_NO_GAIN
    if underestimated:
        return NOT_COUNTED_UNDERESTIMATED
    if _planner_silent(f) and not _staging_used(f):
        return NOT_COUNTED_UNTESTED
    return None


def _statistics_rows(parts, scan, table: TableInfo, stat_of, pred_sel: float, pred_known: bool,
                     notes: list[str]) -> tuple[float, float, float | None]:
    """Rows per loop the new index reads, as the planner would estimate them from production statistics."""
    reltuples = table.reltuples
    selectivity = 1.0
    missing = []
    for column in scan.equality:
        stat = stat_of(column)
        if stat is None:
            missing.append(column)
        selectivity *= eq_selectivity(stat, reltuples)
    if missing:
        notes.append(f"Production has no statistics for {_and(missing)}; the planner's default (0.5% of the rows "
                     "for each) is used.")
    if scan.range_column and scan.range_column in parts.columns:
        selectivity *= range_selectivity(scan.range_two_sided)
        share = "0.5%" if scan.range_two_sided else "one third"
        notes.append(f"The range on {scan.range_column} uses the planner's default for an unknown range ({share} of "
                     "the rows).")
    if not pred_known:
        notes.append("Terms of the partial-index condition without production statistics are not counted.")
    return max(1.0, reltuples * selectivity * pred_sel), scan.loops, scan.row_cap


NOT_COUNTED_CLAUSES = {
    NOT_COUNTED_STAGING_NOT_USED: "Not counted: staging did not use the index.",
    NOT_COUNTED_STAGING_NO_GAIN: "Not counted: staging measured no gain.",
    NOT_COUNTED_UNDERESTIMATED: "Not counted: the row estimate is known to be too low.",
    NOT_COUNTED_UNTESTED: "Not counted: neither the production planner nor staging tested the index.",
}
NOT_COUNTED_CLAUSE = NOT_COUNTED_CLAUSES[NOT_COUNTED_STAGING_NOT_USED]
NOT_COUNTED_SHORT = {
    NOT_COUNTED_STAGING_NOT_USED: "staging did not use the index",
    NOT_COUNTED_STAGING_NO_GAIN: "staging measured no gain",
    NOT_COUNTED_UNDERESTIMATED: "the row estimate is known to be too low",
    NOT_COUNTED_UNTESTED: "neither the production planner nor staging tested the index",
}
UNDERESTIMATED_SENTENCE = ("the planner's row estimate for this scan is known to be too low, so the saving cannot be "
                           "estimated yet")


def _evidence(f: Finding, planner: bool, why: str | None) -> list[str]:
    """Which evidence the projection rests on, when the production planner or staging did not confirm the index."""
    h, t = f.hypothetical, f.trial
    if why == NOT_COUNTED_STAGING_NOT_USED:
        if h is not None and h.status == HYPO_WOULD_NOT_USE:
            return ["Staging's planner did not use it, and through Metabase the production planner's answer cannot be "
                    "proven; a direct connection with hypopg lets the production planner decide."]
        return ["Staging's planner did not use it; installing hypopg lets the production planner decide."]
    out = []
    if why == NOT_COUNTED_STAGING_NO_GAIN and _staging_timed_out(f):
        out.append("With the index, the statement ran past the time limit on staging.")
    elif why == NOT_COUNTED_STAGING_NO_GAIN:
        pair = fmt.change(t.measured_before.blocks, t.measured_after.blocks, "block per call", "blocks per call")
        out.append(f"Staging measured no gain ({pair}).")
    if not planner:
        if h is None or h.status == HYPO_NOT_RUN:
            reason = f" ({h.reason})" if h is not None and h.reason else ""
            out.append(f"The production planner was not asked{reason}.")
        elif h.status == HYPO_WOULD_NOT_USE:
            out.append("Through Metabase the production planner's answer cannot be proven.")
        elif h.status == HYPO_WOULD_USE:
            out.append("The production planner would use it but gave no row estimate.")
        else:
            out.append("The production planner could not be asked.")
    if t is not None and t.status == TRIAL_NOT_USED:
        out.append("Staging did not use the index; this assumes production would.")
    return out


def project_statistics(f: Finding) -> Projection | None:
    c = f.statistics
    if c is None:
        return None
    share_saved, hours = _saved(f, 1.0)
    before = c.estimated_rows
    t = c.trial
    if t is None or not t.dependencies:
        return Projection(PROJECTION_STATISTICS, share_saved, hours, BASIS_SHARE, ceiling=True,
                          rows_estimate_before=before,
                          reason="The staging trial did not measure the dependencies, so Mirqab cannot say how the "
                                 "production estimate changes.")
    facts = f.facts
    table = facts.table(c.table) if facts is not None else None
    if table is None:
        return Projection(PROJECTION_STATISTICS, share_saved, hours, BASIS_SHARE, ceiling=True,
                          rows_estimate_before=before,
                          reason=f"Production statistics for {c.table} are not available.")
    reltuples = table.reltuples
    selectivities = {col: eq_selectivity(facts.column(c.table, col), reltuples) for col in c.columns}
    independent = math.prod(selectivities.values())
    combined, used = dependency_selectivity(selectivities, t.dependencies)
    base = reltuples * independent
    other = min(1.0, before / base) if before is not None and before > 1 and base > 0 else 1.0
    after = max(1.0, min(reltuples, reltuples * combined * other))
    if before is None:
        before = max(1.0, base)
    low = _statistics_low_confidence(t, used)
    notes = [f"Low confidence: {_and(low)}."] if low else []
    if after < before * ESTIMATE_CHANGE_FACTOR:
        notes.insert(0, "The estimate changes by less than 2×, so the plan is not expected to change.")
        return Projection(PROJECTION_STATISTICS, 0.0, 0.0, BASIS_DEPENDENCIES,
                          confidence=CONFIDENCE_LOW if low else CONFIDENCE_NORMAL, rows_estimate_before=before,
                          rows_estimate_after=after, reason=" ".join(notes))
    return Projection(PROJECTION_STATISTICS, share_saved, hours, BASIS_DEPENDENCIES, ceiling=True,
                      confidence=CONFIDENCE_LOW if low else CONFIDENCE_NORMAL, rows_estimate_before=before,
                      rows_estimate_after=after, reason=" ".join(notes))


def _statistics_low_confidence(t, used: list[Dependency]) -> list[str]:
    out = []
    if t.trial_rows is not None and t.trial_rows < LOW_CONFIDENCE_TRIAL_ROWS:
        out.append(f"the staging table has {fmt.count(t.trial_rows, 'row')}")
    constant = []
    for d in used:
        for column in [*d.determinants, d.dependent]:
            if t.staging_distinct.get(column, 2.0) <= 1.0 and column not in constant:
                constant.append(column)
    if constant:
        verb = "has" if len(constant) == 1 else "each have"
        out.append(f"{_and(constant)} {verb} one distinct value on staging, so the degree says little about "
                   "production")
    return out


def project_option(f: Finding) -> Projection | None:
    if not f.option:
        return None
    share_saved, hours = _saved(f, 1.0)
    return Projection(PROJECTION_OPTION, share_saved, hours, BASIS_SHARE, ceiling=True, reason=NO_CODE_TEST)


def projections(f: Finding) -> list[Projection]:
    out = [f.index_projection, f.statistics.projection if f.statistics is not None else None, f.option_projection]
    return [p for p in out if p is not None]


def best(f: Finding) -> tuple[Projection | None, Projection | None]:
    """(the largest estimate, the largest ceiling) among the finding's suggestions."""
    found = projections(f)
    estimates = [p for p in found if not p.ceiling and p.counted]
    ceilings = [p for p in found if p.ceiling]
    return _largest(estimates), _largest(ceilings)


def _largest(items: list[Projection]) -> Projection | None:
    return max(items, key=lambda p: p.share_saved_pct) if items else None


def not_counted(f: Finding) -> bool:
    """The finding's index estimate is left out of the total."""
    return f.index_projection is not None and not f.index_projection.counted


def not_counted_clause(f: Finding) -> str:
    p = f.index_projection
    if p is None or p.counted:
        return ""
    return NOT_COUNTED_CLAUSES.get(p.not_counted_reason or "", NOT_COUNTED_CLAUSE)


def total(review: Review) -> ProjectionTotal:
    """Per finding the largest counted estimate (its suggestions overlap on one statement, so they are not added),
    and separately what the largest ceiling adds above it."""
    out = ProjectionTotal()
    for f in review.findings:
        estimate, ceiling = best(f)
        saved = estimate.share_saved_pct if estimate is not None else 0.0
        hours = estimate.hours_per_day_saved if estimate is not None else 0.0
        if estimate is not None:
            out.estimated += 1
            out.share_saved_pct += saved
            out.hours_per_day_saved += hours
        if not_counted(f):
            why = f.index_projection.not_counted_reason or NOT_COUNTED_STAGING_NOT_USED
            out.not_counted[why] = out.not_counted.get(why, 0) + 1
        if ceiling is not None and ceiling.share_saved_pct > saved:
            out.ceilings += 1
            out.ceiling_share_pct += ceiling.share_saved_pct - saved
            out.ceiling_hours_per_day += ceiling.hours_per_day_saved - hours
    return out


def apply(review: Review) -> None:
    """Compute every suggestion's projection and the review's total; again after the staging trial."""
    if review.stopped:
        review.projection = None
        return
    for f in review.findings:
        if f.statistics is not None:
            f.statistics.projection = project_statistics(f)
        f.index_projection = project_index(f)
        f.option_projection = project_option(f)
    review.projection = total(review)

