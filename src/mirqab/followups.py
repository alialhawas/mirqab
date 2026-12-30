"""Since the last review: what happened in production to the previous review's findings."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from mirqab import fmt
from mirqab.analyze.indexmatch import (
    CandidateParts,
    normalize_predicate,
    same_normalized_shape,
    serves_candidate_order,
    split_candidate,
)
from mirqab.analyze.sqltext import WRITE_KINDS, analyze_sql, bare_name
from mirqab.collect import ident
from mirqab.models import (
    DECISION_DECLINED,
    DECISION_PR,
    FOLLOWUP_APPLIED,
    FOLLOWUP_DECLINED,
    FOLLOWUP_IN_PROGRESS,
    FOLLOWUP_OPEN,
    FOLLOWUP_STOPPED,
    METRIC_BLOCKS,
    METRIC_MS,
    RESULT_IMPROVED,
    RESULT_MIXED,
    RESULT_NO_CLEAR_CHANGE,
    RESULT_TOO_EARLY,
    RESULT_WORSE,
    Decision,
    Followup,
    IndexInfo,
    PerCall,
    Period,
    PeriodStatement,
    StatsReset,
    StoredFinding,
    StoredIndex,
    StoredReview,
    StoredWrite,
    WriteCost,
)
from mirqab.sources.base import UnsafeQueryError

PREVIOUS_REVIEW_TOLERANCE = timedelta(days=1)
FOLLOWUP_MIN_DAYS = 3.0
FOLLOWUP_MIN_CALLS = 30
MAX_IDLE_REVIEWS = 6
RESTART_TOLERANCE = timedelta(minutes=5)
IMPROVED_FALL = 0.5
MIXED_FALL = 0.25
WORSE_RISE = 0.25
WORSE_MIN_MS = 1.0
WORSE_MIN_BLOCKS = 100.0
WRITES_SLOWER_RISE = 0.25
WRITES_SLOWER_MIN_MS_PER_DAY = 60_000.0
REVERT_PR_NOTE = "If this index came from a pull request, revert that pull request instead."
NON_DEFAULT_OPCLASS_SUFFIX = "_pattern_ops"
EXISTED_NOTE = "an equivalent index ({name}) already existed at the previous review"
UNKNOWN_IF_NEW_NOTE = ("the previous review was stored before Mirqab kept index lists, so it cannot tell whether "
                       "this index is new")
MIXED_WINDOW_NOTE = ("the numbers after include calls from before the index existed, so the result is not yet a "
                     "verdict on the index")
CLEAN_WINDOW_NOTE = "the numbers after start on {since}, when the index already existed"
CARRIED_NOTE = "carried over from the review of {day}: the last review could not judge the new index yet"
KEEPS_INTEGRITY_NOTE = "the index {name} {why}, so Mirqab does not suggest dropping it"


@dataclass
class IndexWindow:
    """The numbers of a period that lies entirely after an index appeared."""
    since: datetime
    statements: list[PeriodStatement]
    writes: list[StoredWrite]


IndexWindowFinder = Callable[[CandidateParts], IndexWindow | None]


def write_statements(statements: list[PeriodStatement],
                     inactive: frozenset[tuple[str, str]] = frozenset()) -> list[StoredWrite]:
    """The reviewed statements that write to a table, with their numbers for the period."""
    out = []
    for s in statements:
        if s.calls <= 0 or (s.rolname, s.queryid) in inactive:
            continue
        info = analyze_sql(s.query)
        if info.kind in WRITE_KINDS and info.target:
            out.append(StoredWrite(s.rolname, s.queryid, info.target, s.calls, s.total_exec_time, s.days))
    return out


def _fell(before: float, after: float, by: float = IMPROVED_FALL) -> bool:
    return before > 0 and after <= before * (1 - by)


def _rose(before: float, after: float) -> bool:
    return after > before and after >= before * (1 + WORSE_RISE)


def worse_metrics(before: PerCall, after: PerCall) -> tuple[bool, bool]:
    """Whether blocks per call and time per call each rose enough to count as worse."""
    blocks = _rose(before.blocks_per_call, after.blocks_per_call) \
        and after.blocks_per_call - before.blocks_per_call >= WORSE_MIN_BLOCKS
    ms = _rose(before.mean_ms, after.mean_ms) and after.mean_ms - before.mean_ms >= WORSE_MIN_MS
    return blocks, ms


def judge(before: PerCall, after: PerCall) -> tuple[str, list[str]]:
    """The result and the metrics that decided it. A metric is worse when it rises by a quarter and by at least
    WORSE_MIN_BLOCKS blocks or WORSE_MIN_MS ms. mixed: one metric is worse and the other falls by MIXED_FALL (the
    fallen metric first). worse: a metric is worse and the other does not fall that much. improved: blocks or time
    per call fall by half and neither rises by a quarter."""
    blocks_worse, ms_worse = worse_metrics(before, after)
    ms_fell = _fell(before.mean_ms, after.mean_ms, MIXED_FALL)
    blocks_fell = _fell(before.blocks_per_call, after.blocks_per_call, MIXED_FALL)
    if blocks_worse and ms_fell:
        return RESULT_MIXED, [METRIC_MS, METRIC_BLOCKS]
    if ms_worse and blocks_fell:
        return RESULT_MIXED, [METRIC_BLOCKS, METRIC_MS]
    if ms_worse or blocks_worse:
        return RESULT_WORSE, [m for m, worse in ((METRIC_MS, ms_worse), (METRIC_BLOCKS, blocks_worse)) if worse]
    halved = [m for m, fell in ((METRIC_MS, _fell(before.mean_ms, after.mean_ms)),
                                (METRIC_BLOCKS, _fell(before.blocks_per_call, after.blocks_per_call))) if fell]
    if halved and not _rose(before.mean_ms, after.mean_ms) \
            and not _rose(before.blocks_per_call, after.blocks_per_call):
        return RESULT_IMPROVED, halved
    return RESULT_NO_CLEAR_CHANGE, []


def verdict(before: PerCall, after: PerCall) -> str:
    return judge(before, after)[0]


def stats_reset_since(previous: StoredReview, period: Period, stats_reset: datetime | None,
                      postmaster_start: datetime | None) -> StatsReset | None:
    """The statistics reset that happened after the previous review's period ended, if any. The server restarted
    when it started within RESTART_TOLERANCE of the reset."""
    if stats_reset is None or stats_reset <= previous.period_end:
        return None
    restarted = postmaster_start is not None and abs(postmaster_start - stats_reset) <= RESTART_TOLERANCE
    return StatsReset(stats_reset, period.days, period.start <= stats_reset, restarted)


def stored_indexes(indexes: list[IndexInfo]) -> list[StoredIndex]:
    """The valid indexes, reduced to what `equivalent_index` compares; a condition that cannot be parsed never
    matches, so its index is left out."""
    out = []
    for ix in indexes:
        predicate = normalize_predicate(ix.predicate)
        if ix.is_valid and predicate is not None:
            out.append(StoredIndex(ix.schema, ix.table_name, ix.name, ix.method, list(ix.columns), predicate,
                                   ix.has_expressions, list(ix.opclasses), list(ix.include), ix.is_unique,
                                   ix.backs_constraint, list(ix.sort_options)))
    return out


def equivalent_index(indexes: list[StoredIndex], candidate: CandidateParts) -> StoredIndex | None:
    """An index with the candidate's table, method, key columns and condition, a sort order that serves it, and at
    least its INCLUDE columns. The collected index list names operator classes without saying which are the default, so
    only the common non-default btree classes (text_pattern_ops and the like) are told apart."""
    schema = candidate.schema or "public"
    wanted = normalize_predicate(candidate.predicate)
    for ix in indexes:
        if ix.table != candidate.table or ix.schema != schema:
            continue
        if any(op.endswith(NON_DEFAULT_OPCLASS_SUFFIX) for op in ix.opclasses):
            continue
        if not serves_candidate_order(ix.sort_options):
            continue
        if same_normalized_shape(ix.method, ix.has_expressions, ix.columns, ix.predicate, candidate.columns, wanted,
                                 ix.include, candidate.include):
            return ix
    return None


def revert_sql(ix: StoredIndex) -> str:
    return f"DROP INDEX CONCURRENTLY IF EXISTS {ident(ix.schema)}.{ident(ix.name)};"


def _writes_to(target: str, candidate: CandidateParts) -> bool:
    if bare_name(target) != candidate.table:
        return False
    return "." not in target or target.rsplit(".", 1)[0] == (candidate.schema or "public")


def write_cost(previous: list[StoredWrite], current: list[StoredWrite], candidate: CandidateParts,
               exclude: tuple[str, str]) -> WriteCost | None:
    """The other write statements on the candidate's table that ran in both periods. Their time per day is weighted
    by the previous period's calls per day, so more traffic alone does not count as slower writes."""
    def on_table(writes: list[StoredWrite]) -> dict[tuple[str, str], StoredWrite]:
        return {(w.rolname, w.queryid): w for w in writes
                if (w.rolname, w.queryid) != exclude and w.calls > 0 and _writes_to(w.target, candidate)}

    before, after = on_table(previous), on_table(current)
    common = [key for key in before if key in after]
    if not common:
        return None
    rates = {key: before[key].calls / before[key].days if before[key].days > 0 else float(before[key].calls)
             for key in common}
    calls_per_day = sum(rates.values())
    before_ms = sum(before[key].mean_ms * rates[key] for key in common)
    after_ms = sum(after[key].mean_ms * rates[key] for key in common)
    table = f"{candidate.schema}.{candidate.table}" if candidate.schema else candidate.table
    return WriteCost(table, len(common), before_ms, after_ms,
                     before_ms / calls_per_day if calls_per_day else 0.0,
                     after_ms / calls_per_day if calls_per_day else 0.0)


def writes_slower(cost: WriteCost | None) -> bool:
    if cost is None:
        return False
    rise = cost.after_ms_per_day - cost.before_ms_per_day
    return (cost.after_ms_per_day >= cost.before_ms_per_day * (1 + WRITES_SLOWER_RISE)
            and rise >= WRITES_SLOWER_MIN_MS_PER_DAY)


def _candidate(f: StoredFinding) -> CandidateParts | None:
    if not f.candidate_index:
        return None
    try:
        return split_candidate(f.candidate_index)
    except UnsafeQueryError:
        return None


def revert_suggested(fu: Followup) -> bool:
    """For an applied index: the statement got worse, or the writes on its table got slower by more time per day
    than the statement's reads saved. Never while it is too early to judge."""
    if fu.result == RESULT_TOO_EARLY:
        return False
    if fu.result == RESULT_WORSE:
        return True
    return (fu.writes_slower and fu.read_ms_saved_per_day is not None and fu.write_ms_added_per_day is not None
            and fu.write_ms_added_per_day > fu.read_ms_saved_per_day)


def follow_up(previous: StoredReview, decisions: dict[str, Decision], statements: list[PeriodStatement],
              inactive: frozenset[tuple[str, str]], indexes: list[StoredIndex],
              writes: list[StoredWrite], reset: StatsReset | None = None,
              after_since: datetime | None = None, window_of: IndexWindowFinder | None = None) -> list[Followup]:
    """`window_of` finds the period since a new index first appeared. Without one the numbers after also cover the
    time before the index, so they are shown with a note and are too early to judge."""
    by_key = {(s.rolname, s.queryid): s for s in statements}
    out = []
    for f in previous.findings:
        key = (f.rolname, f.queryid)
        current = by_key.get(key)
        running = current is not None and current.calls > 0 and key not in inactive
        decision = decisions.get(f.queryid)
        item = Followup(label=f.label, queryid=f.queryid, rolname=f.rolname, previous_rank=f.rank,
                        previous_review_at=previous.generated_at, status=FOLLOWUP_OPEN, tables=list(f.tables),
                        decision=decision, before=PerCall(f.mean_ms, f.blocks_per_call))
        candidate = _candidate(f)
        ix = equivalent_index(indexes, candidate) if candidate is not None else None
        earlier = None
        if ix is not None and previous.indexes is not None:
            earlier = equivalent_index(previous.indexes, candidate)
        new_index = ix is not None and earlier is None and previous.indexes is not None
        window, since, table_writes = None, after_since, writes
        if running and new_index and window_of is not None:
            window = window_of(candidate)
            narrowed = next((s for s in window.statements if (s.rolname, s.queryid) == key), None) if window else None
            if narrowed is None or narrowed.calls <= 0:
                window = None
            else:
                current, since, table_writes = narrowed, window.since, window.writes
        mixed_window = running and new_index and window is None
        if running:
            item.after = PerCall(current.mean_ms, current.blocks_per_call)
            item.after_days = current.days
            item.after_since = since
            if current.days < FOLLOWUP_MIN_DAYS or current.calls < FOLLOWUP_MIN_CALLS:
                item.result = RESULT_TOO_EARLY
                if reset is not None and reset.period_starts_at_reset \
                        and current.days >= reset.period_days - 1 / 1440:
                    item.reset_at = reset.at
            elif mixed_window:
                item.result = RESULT_TOO_EARLY
            else:
                item.result = verdict(item.before, item.after)
        if earlier is not None:
            item.notes.append(EXISTED_NOTE.format(name=earlier.name))
        elif ix is not None:
            item.status, item.index = FOLLOWUP_APPLIED, ix.name
            if previous.indexes is None:
                item.notes.append(UNKNOWN_IF_NEW_NOTE)
            elif mixed_window:
                item.notes.append(MIXED_WINDOW_NOTE)
            elif running and since != after_since:
                item.notes.append(CLEAN_WINDOW_NOTE.format(since=fmt.when(since)))
            keeps_integrity = ix.is_unique or ix.backs_constraint
            if keeps_integrity:
                why = "backs a constraint" if ix.backs_constraint else "is unique"
                item.notes.append(KEEPS_INTEGRITY_NOTE.format(name=ix.name, why=why))
            item.writes = write_cost(previous.writes, table_writes, candidate, key)
            item.writes_slower = not mixed_window and writes_slower(item.writes)
            if item.writes is not None:
                item.write_ms_added_per_day = item.writes.after_ms_per_day - item.writes.before_ms_per_day
            if running:
                item.read_ms_saved_per_day = (item.before.mean_ms - item.after.mean_ms) * current.calls_per_day
                if window is not None and not keeps_integrity and revert_suggested(item):
                    item.revert_sql = revert_sql(ix)
            out.append(item)
            continue
        if decision is not None and decision.kind == DECISION_DECLINED:
            item.status = FOLLOWUP_DECLINED
        elif decision is not None and decision.kind == DECISION_PR:
            item.status = FOLLOWUP_IN_PROGRESS
        elif not running:
            item.status = FOLLOWUP_STOPPED
        out.append(item)
    return out


def awaiting_verdict(followups: list[Followup], idle_before: dict[tuple[str, str], int]) -> dict[tuple[str, str], int]:
    """The statements whose index is new but could not be judged on calls made after it appeared, each with the number
    of latest consecutive reviews in which the statement did not run. `idle_before` has that number up to the previous
    review. A statement idle for MAX_IDLE_REVIEWS reviews counts as stopped for good and is left out."""
    out = {}
    for fu in followups:
        if fu.status != FOLLOWUP_APPLIED or UNKNOWN_IF_NEW_NOTE in fu.notes \
                or fu.result not in (None, RESULT_TOO_EARLY):
            continue
        key = (fu.rolname, fu.queryid)
        idle = idle_before.get(key, 0) + 1 if fu.after is None else 0
        if idle < MAX_IDLE_REVIEWS:
            out[key] = idle
    return out


def with_carried(followups: list[Followup], carried: list[Followup]) -> list[Followup]:
    """Adds the follow-ups carried over from an earlier review whose index still exists. Each replaces the previous
    review's follow-up of the same statement, unless that one has a newer index."""
    newer = {(fu.rolname, fu.queryid) for fu in followups if fu.status == FOLLOWUP_APPLIED}
    kept = [fu for fu in carried if fu.status == FOLLOWUP_APPLIED and (fu.rolname, fu.queryid) not in newer]
    for fu in kept:
        fu.notes.insert(0, CARRIED_NOTE.format(day=fmt.day(fu.previous_review_at)))
    replaced = {(fu.rolname, fu.queryid) for fu in kept}
    return [fu for fu in followups if (fu.rolname, fu.queryid) not in replaced] + kept
