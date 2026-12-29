from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class StatementStat:
    rolname: str
    queryid: str
    calls: int
    total_exec_time: float
    rows: int
    shared_blks_hit: int
    shared_blks_read: int
    read_time: float
    query: str
    stats_since: datetime | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.rolname, self.queryid)


@dataclass
class Snapshot:
    taken_at: datetime
    stats_reset: datetime | None
    statements: list[StatementStat]
    source_key: str = ""
    server_version: int = 0
    id: int | None = None


@dataclass
class PeriodStatement:
    rolname: str
    queryid: str
    calls: int
    total_exec_time: float
    rows: int
    shared_blks_hit: int
    shared_blks_read: int
    read_time: float
    query: str
    days: float

    @property
    def mean_ms(self) -> float:
        return self.total_exec_time / self.calls if self.calls else 0.0

    @property
    def calls_per_day(self) -> float:
        return self.calls / self.days if self.days > 0 else float(self.calls)

    @property
    def blocks_per_call(self) -> float:
        return (self.shared_blks_hit + self.shared_blks_read) / self.calls if self.calls else 0.0

    @property
    def rows_per_call(self) -> float:
        return self.rows / self.calls if self.calls else 0.0

    @property
    def disk_share(self) -> float | None:
        if self.read_time <= 0 or self.total_exec_time <= 0:
            return None
        return min(1.0, self.read_time / self.total_exec_time)


@dataclass
class Period:
    statements: list[PeriodStatement]
    start: datetime
    end: datetime
    first_run: bool
    reason: str = ""

    @property
    def days(self) -> float:
        return max((self.end - self.start).total_seconds() / 86400, 1e-6)


@dataclass
class ServerInfo:
    version_num: int
    version: str
    database: str
    reader: str
    has_pss: bool
    pss_schema: str = "public"
    pss_version: str = ""
    pss_columns: list[str] = field(default_factory=list)
    has_pss_info: bool = False
    track_io_timing: bool = False
    can_read_all_stats: bool = False
    stats_reset: datetime | None = None
    stats_reset_source: str = ""
    now: datetime | None = None
    postmaster_start: datetime | None = None
    db_stats_reset: datetime | None = None

    @property
    def supports_generic_plan(self) -> bool:
        return self.version_num >= 160000

    @property
    def has_last_idx_scan(self) -> bool:
        return self.version_num >= 160000


@dataclass
class TableInfo:
    relid: int
    schema: str
    name: str
    reltuples: float
    relpages: int
    relallvisible: int
    table_bytes: int
    total_bytes: int
    index_bytes: int
    n_live_tup: int
    n_dead_tup: int
    n_tup_ins: int
    n_tup_upd: int
    n_tup_hot_upd: int
    n_tup_del: int
    seq_scan: int
    seq_tup_read: int
    idx_scan: int
    last_autovacuum: datetime | None = None

    @property
    def qualified(self) -> str:
        return self.name if self.schema == "public" else f"{self.schema}.{self.name}"

    @property
    def dead_ratio(self) -> float:
        return self.n_dead_tup / self.n_live_tup if self.n_live_tup else (1.0 if self.n_dead_tup else 0.0)

    @property
    def all_visible_ratio(self) -> float | None:
        return min(1.0, self.relallvisible / self.relpages) if self.relpages else None

    @property
    def writes(self) -> int:
        return self.n_tup_ins + (self.n_tup_upd - self.n_tup_hot_upd) + self.n_tup_del


@dataclass
class IndexInfo:
    """`sort_options`: pg_index.indoption of each key column (1 = DESC, 2 = NULLS FIRST); `collations`: its collation as
    schema.name, empty for a type without one."""
    index_id: int
    table_id: int
    schema: str
    table_name: str
    name: str
    definition: str
    bytes: int
    idx_scan: int
    last_idx_scan: datetime | None
    is_unique: bool
    is_primary: bool
    is_valid: bool
    backs_constraint: bool
    method: str
    predicate: str | None
    columns: list[str]
    opclasses: list[str]
    has_expressions: bool
    covers_fk: bool = False
    include: list[str] = field(default_factory=list)
    sort_options: list[int] = field(default_factory=list)
    collations: list[str] = field(default_factory=list)


@dataclass
class ColumnStat:
    """pg_stats for one column: `n_distinct` as PostgreSQL stores it (negative: a fraction of the rows)."""
    schema: str
    table: str
    column: str
    null_frac: float | None = None
    n_distinct: float | None = None
    top_freq: float | None = None
    avg_width: float | None = None
    common_values: list[str] | None = None
    common_freqs: list[float] | None = None

    def distinct(self, reltuples: float | None = None) -> float | None:
        if self.n_distinct is None or self.n_distinct == 0:
            return None
        if self.n_distinct > 0:
            return self.n_distinct
        return -self.n_distinct * reltuples if reltuples else None


@dataclass
class ExtendedStat:
    schema: str
    table: str
    name: str
    columns: list[str]
    kinds: list[str]


@dataclass
class ForeignKeyInfo:
    constraint_id: int
    name: str
    table_id: int
    schema: str
    table_name: str
    referenced_table: str
    columns: list[str]


GENERIC_PLAN = "generic plan"
PLACEHOLDER_PLAN = "plan with placeholder values"


@dataclass
class PlanResult:
    plan: dict | None = None
    error: str = ""
    note: str = ""
    method: str = ""


@dataclass
class StatementRef:
    label: str
    kind: str
    calls_per_day: float
    share_pct: float
    calls: int = 0
    days: float = 1.0

    @property
    def rate(self) -> str:
        from mirqab.fmt import calls_rate

        return calls_rate(self.calls, self.days)


@dataclass
class Consequences:
    table: str
    reltuples: float
    total_bytes: int
    index_count: int
    writers: list[StatementRef]
    readers: list[StatementRef]
    low_volume_statements: int
    benefit_upper_bound_pct: float


@dataclass
class TableFact:
    name: str
    reltuples: float
    total_bytes: int
    indexes: list[str] = field(default_factory=list)


TRIAL_CONFIRMED = "confirmed"
TRIAL_SMALL_GAIN = "used_small_gain"
TRIAL_NOT_USED = "not_used"
TRIAL_UNTESTED = "untested"
TRIAL_ALREADY_PRESENT = "already_present"
TRIAL_STATUSES = (TRIAL_CONFIRMED, TRIAL_SMALL_GAIN, TRIAL_NOT_USED, TRIAL_ALREADY_PRESENT, TRIAL_UNTESTED)
TRIAL_CHEAP_LIMIT = 10.0
STATS_CONFIRMED = "confirmed"
STATS_SMALL_GAIN = "small_gain"
STATS_PLAN_UNCHANGED = "plan_unchanged"
STATS_NOT_REPRODUCED = "not_reproduced"
STATS_UNTESTED = "untested"
STATS_STATUSES = (STATS_CONFIRMED, STATS_SMALL_GAIN, STATS_PLAN_UNCHANGED, STATS_NOT_REPRODUCED, STATS_UNTESTED)


@dataclass
class PlanSummary:
    node: str
    index: str | None
    cost: float
    uses_trial_index: bool = False


@dataclass
class Measurement:
    blocks: float | None = None
    ms: float | None = None
    runs: int = 0
    timed_out: bool = False


@dataclass
class TrialResult:
    status: str
    reason: str = ""
    database: str = ""
    trial_rows: float | None = None
    production_rows: float | None = None
    build_seconds: float | None = None
    index_bytes: int | None = None
    plan_before: PlanSummary | None = None
    plan_after: PlanSummary | None = None
    measured_before: Measurement | None = None
    measured_after: Measurement | None = None
    sample_values: str = ""
    missing_samples: list[int] = field(default_factory=list)
    unanalyzed_tables: list[str] = field(default_factory=list)
    existing_index: str | None = None
    existing_used: bool | None = None
    index_rows: float | None = None
    index_loops: float | None = None
    build_wait_seconds: float | None = None
    missing_columns: dict[int, str] = field(default_factory=dict)
    schema_difference: "SchemaDifference | None" = None

    @property
    def tested(self) -> bool:
        return self.status != TRIAL_UNTESTED

    @property
    def measured(self) -> bool:
        return bool(self.measured_before and self.measured_after and self.measured_before.blocks is not None
                    and self.measured_after.blocks is not None)


@dataclass
class StatisticsTrial:
    """A statistics candidate measured on the trial database: the driving scan's estimated and actual rows, and the
    statement's blocks and time, before and after the trial statistics object existed."""
    status: str
    reason: str = ""
    database: str = ""
    estimate_before: float | None = None
    estimate_after: float | None = None
    actual_before: float | None = None
    actual_after: float | None = None
    plan_changed: bool | None = None
    plan_before: list[str] = field(default_factory=list)
    plan_after: list[str] = field(default_factory=list)
    measured_before: Measurement | None = None
    measured_after: Measurement | None = None
    sample_values: str = ""
    missing_samples: list[int] = field(default_factory=list)
    trial_rows: float | None = None
    production_rows: float | None = None
    dependencies: list["Dependency"] = field(default_factory=list)
    staging_distinct: dict[str, float] = field(default_factory=dict)
    missing_columns: dict[int, str] = field(default_factory=dict)
    unanalyzed_tables: list[str] = field(default_factory=list)
    schema_difference: "SchemaDifference | None" = None

    @property
    def tested(self) -> bool:
        return self.status != STATS_UNTESTED


@dataclass
class SchemaDifference:
    """The valid indexes of the statement's tables on the trial database against production's, compared by
    definition. `plan_uses`: indexes only staging has that a staging plan of the statement used."""
    tables: list[str] = field(default_factory=list)
    staging_only: list[str] = field(default_factory=list)
    production_only: list[str] = field(default_factory=list)
    plan_uses: list[str] = field(default_factory=list)


@dataclass
class Dependency:
    """A functional dependency the trial statistics object measured: `determinants` → `dependent` with `degree`
    (0 to 1, the share of rows where the determinants fix the dependent column)."""
    determinants: list[str]
    dependent: str
    degree: float


PROJECTION_INDEX = "index"
PROJECTION_STATISTICS = "statistics"
PROJECTION_OPTION = "option"
CONFIDENCE_NORMAL = "normal"
CONFIDENCE_LOW = "low"
NOT_COUNTED_STAGING_NOT_USED = "staging_not_used"
NOT_COUNTED_STAGING_NO_GAIN = "staging_no_gain"
NOT_COUNTED_UNDERESTIMATED = "underestimated_rows"
NOT_COUNTED_UNTESTED = "untested"
NOT_COUNTED_REASONS = (NOT_COUNTED_STAGING_NOT_USED, NOT_COUNTED_STAGING_NO_GAIN, NOT_COUNTED_UNDERESTIMATED,
                       NOT_COUNTED_UNTESTED)


@dataclass
class Projection:
    """What one suggestion is expected to save on production. `ceiling`: `share_saved_pct` is an upper bound (the
    statement's share), not an estimate. `counted` false: an index estimate left out of the review's total, for
    `not_counted_reason`. With `underestimated_rows` the blocks per call after lie between `blocks_per_call_after` and
    `blocks_per_call_before`. Blocks are per call; rows are the planner's estimate for the scan."""
    kind: str
    share_saved_pct: float
    hours_per_day_saved: float
    basis: str
    ceiling: bool = False
    confidence: str = CONFIDENCE_NORMAL
    blocks_per_call_before: float | None = None
    blocks_per_call_after: float | None = None
    blocks_per_row: float | None = None
    rows_estimate_before: float | None = None
    rows_estimate_after: float | None = None
    reason: str = ""
    counted: bool = True
    not_counted_reason: str | None = None


@dataclass
class ProjectionTotal:
    """The review's expected saving: per finding the largest estimate of its suggestions (they overlap on one
    statement), and separately the ceiling of the suggestions Mirqab cannot estimate, above that."""
    share_saved_pct: float = 0.0
    hours_per_day_saved: float = 0.0
    ceiling_share_pct: float = 0.0
    ceiling_hours_per_day: float = 0.0
    estimated: int = 0
    ceilings: int = 0
    not_counted: dict[str, int] = field(default_factory=dict)


@dataclass
class StatisticsCandidate:
    """CREATE STATISTICS for columns the planner treats as independent on a finding's driving scan."""
    schema: str
    table: str
    columns: list[str]
    sql: str
    estimated_rows: float | None = None
    readers: int = 0
    trial: StatisticsTrial | None = None
    projection: Projection | None = None

    @property
    def qualified(self) -> str:
        return self.table if self.schema == "public" else f"{self.schema}.{self.table}"


@dataclass
class TrialSummary:
    database: str = ""
    host: str = ""
    role: str = ""
    candidates: int = 0
    tested: int = 0
    statistics: int = 0
    statistics_tested: int = 0
    statistics_distinct: int = 0
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


HYPO_WOULD_USE = "would_use"
HYPO_WOULD_NOT_USE = "would_not_use"
HYPO_UNTESTED = "untested"
HYPO_NOT_RUN = "not_run"
UNPROVEN_SESSION = "through Metabase the session of the plan cannot be proven"


@dataclass
class HypotheticalResult:
    """What the reviewed database's planner said about a candidate index that hypopg made hypothetical."""
    status: str
    reason: str = ""
    cost_before: float | None = None
    cost_after: float | None = None
    index_bytes: int | None = None
    plan_node: str | None = None
    plan_rows: float | None = None
    loops: float = 1.0
    row_cap: float | None = None


@dataclass
class HypopgSummary:
    installed_version: str | None = None
    available_version: str | None = None
    schema: str | None = None
    used: bool = False
    note: str = ""
    suggestion: str = ""
    checked: bool = True
    enabled: bool = True


HIDE_SAFE = "safe_to_drop"
HIDE_KEEP = "keep"
HIDE_NOT_USED = "not_used"
HIDE_UNTESTED = "untested"
HIDE_NOT_RUN = "not_run"
HIDE_STATUSES = (HIDE_SAFE, HIDE_KEEP, HIDE_NOT_USED, HIDE_UNTESTED, HIDE_NOT_RUN)
SWITCHES = "switches"
SLOWER = "slower"
SEQ_SCAN = "seq_scan"
UNPROVEN = "unproven"
NOT_PLANNED = "untested"


@dataclass
class HiddenStatement:
    """One statement planned again while a drop candidate was hidden from the planner."""
    queryid: str
    rolname: str
    label: str
    outcome: str
    uses_after: str | None = None
    node_after: str | None = None
    cost_before: float | None = None
    cost_after: float | None = None
    reason: str = ""


@dataclass
class HideCheck:
    """What the production planner does without a drop candidate, hidden with hypopg_hide_index."""
    status: str
    reason: str = ""
    statements: list[HiddenStatement] = field(default_factory=list)


@dataclass
class CandidateScan:
    """The production scan a candidate index would replace: its key columns by kind, and where it sits in the
    production plan (`loops`: runs per call; `row_cap`: rows a LIMIT right above it stops at)."""
    table: str
    equality: list[str]
    range_column: str | None = None
    range_two_sided: bool = False
    loops: float = 1.0
    row_cap: float | None = None


@dataclass
class ProductionFacts:
    """Production statistics the projections are computed from: tables by name (and schema.name) and pg_stats by
    (table, column). Read from statistics views only; never exported."""
    tables: dict[str, TableInfo] = field(default_factory=dict)
    columns: dict[tuple[str, str], ColumnStat] = field(default_factory=dict)
    indexes: dict[str, list[IndexInfo]] | None = None

    def table(self, name: str | None) -> TableInfo | None:
        if not name:
            return None
        return self.tables.get(name) or self.tables.get(name.rsplit(".", 1)[-1])

    def column(self, table: str, column: str) -> ColumnStat | None:
        return self.columns.get((table.rsplit(".", 1)[-1], column))

    def table_indexes(self, name: str) -> list[IndexInfo] | None:
        """Production's valid indexes of a table; None when the index list was not kept."""
        if self.indexes is None:
            return None
        return self.indexes.get(name.rsplit(".", 1)[-1], [])


@dataclass
class MeasuredNode:
    """One plan node of a measured run. `blocks`: its exclusive shared blocks (hit + read; its own buffers minus its
    children's, over all loops). `rows` is the total over all loops; `rows_per_loop` what EXPLAIN shows."""
    node: str
    relation: str | None = None
    index: str | None = None
    relationship: str | None = None
    loops: float = 1.0
    rows_per_loop: float = 0.0
    rows: float = 0.0
    rows_removed_by_filter: float | None = None
    heap_fetches: float | None = None
    blocks: float = 0.0
    share_pct: float = 0.0

    @property
    def blocks_per_loop(self) -> float:
        return self.blocks / self.loops if self.loops else self.blocks


OBSERVE_REPEATED_PROBE = "repeated_probe"
OBSERVE_FILTER_AFTER_READ = "filter_after_read"
OBSERVE_DISK_BOUND = "disk_bound"
OBSERVE_HEAP_FETCHES = "heap_fetches"
OBSERVE_SPILL = "spill"
OBSERVATION_KINDS = (OBSERVE_REPEATED_PROBE, OBSERVE_FILTER_AFTER_READ, OBSERVE_SPILL, OBSERVE_HEAP_FETCHES,
                     OBSERVE_DISK_BOUND)


@dataclass
class Observation:
    """A named pattern in a measured plan: `sentence` for the reports, `short` for one Slack line."""
    kind: str
    sentence: str
    short: str


@dataclass
class PlanDisagreement:
    """The measured plan reads `table` differently from the plan the diagnosis came from (`table` is None when the
    difference is not about one table, for example a sort that is gone)."""
    table: str | None
    planned: str
    measured: str
    sentence: str


@dataclass
class MeasuredRun:
    """One EXPLAIN (ANALYZE, BUFFERS) of a finding's statement on the reviewed database, with parameter values sampled
    from its pg_stats. `rule_supported` and `candidate_supported` are None unless the finding's rule depends on the
    plan's access path; False when the measured plan reads the diagnosed table another way."""
    status: str
    reason: str = ""
    sample_values: str = ""
    ms: float | None = None
    blocks: float | None = None
    blocks_read: float | None = None
    io_ms: float | None = None
    rows: float | None = None
    temp_blocks: float | None = None
    top_node: str | None = None
    nodes: list[MeasuredNode] = field(default_factory=list)
    observations: list[Observation] = field(default_factory=list)
    disagreements: list[PlanDisagreement] = field(default_factory=list)
    rule_supported: bool | None = None
    candidate_supported: bool | None = None
    summary: str = ""
    caveat: str = ""


REWRITE_REPEATED_LOOKUP = "repeated_lookup"
REWRITE_START_FROM_FILTERED_TABLE = "start_from_filtered_table"


@dataclass
class Decision:
    kind: str
    reason: str = ""
    pr_url: str = ""
    decided_at: datetime | None = None


@dataclass
class Attempt:
    """An automatic attempt that opened no pull request for a finding. `by` names the service that tried it."""
    by: str
    reason: str
    attempted_at: datetime | None = None


@dataclass
class RewriteCandidate:
    """A finding whose fix is rewriting the statement rather than an index. `reason` is a short code."""
    reason: str
    detail: str


@dataclass
class Finding:
    rank: int
    statement: PeriodStatement
    kind: str
    tables: list[str]
    caller: str
    share_pct: float
    diagnosis: str
    headline: str
    explanation: str
    reason: str = ""
    candidate_index: str | None = None
    consequences: Consequences | None = None
    flags: list[str] = field(default_factory=list)
    plan_note: str = ""
    plan_shape: list[str] = field(default_factory=list)
    plan_cost: float | None = None
    table_facts: list[TableFact] = field(default_factory=list)
    hypothetical: HypotheticalResult | None = None
    trial: TrialResult | None = None
    statistics: StatisticsCandidate | None = None
    option: str | None = None
    candidate_scan: CandidateScan | None = None
    facts: ProductionFacts | None = None
    index_projection: Projection | None = None
    option_projection: Projection | None = None
    new: bool | None = None
    rewrite: RewriteCandidate | None = None
    measured: MeasuredRun | None = None
    diagnosed_table: str | None = None
    generic_plan: dict | None = None
    decision: Decision | None = None
    attempts: list[Attempt] = field(default_factory=list)
    index_evidence: dict | None = None

    @property
    def label(self) -> str:
        return self.caller or (f"{self.kind} on {', '.join(self.tables)}" if self.tables else self.kind)


@dataclass
class RoleSummary:
    rolname: str
    entries: int
    calls: int
    hours: float
    share_pct: float
    low_volume_hours: float
    heaviest_query: str
    monitoring: bool = False
    preselected: bool = False
    reason: str = ""


@dataclass
class UnusedIndex:
    index: IndexInfo
    table_writes: int
    hide_check: HideCheck | None = None


@dataclass
class DuplicateIndex:
    redundant: IndexInfo
    covered_by: IndexInfo
    hide_check: HideCheck | None = None


@dataclass
class MissingFkIndex:
    fk: ForeignKeyInfo
    reltuples: float


@dataclass
class VacuumStatus:
    table: TableInfo
    flagged: bool
    reason: str
    dead_threshold: float = 0.0


USAGE_SINCE_RESET = "reset"
USAGE_LOWER_BOUND = "lower_bound"
USAGE_UNKNOWN = "unknown"


@dataclass
class UsageWindow:
    """How long the index usage counters (pg_stat_user_indexes) cover. `reset`: since pg_stat_database.stats_reset;
    `lower_bound`: at least since the oldest last_idx_scan (PostgreSQL 16+); `unknown`: neither is known."""
    kind: str
    since: datetime | None = None
    days: float | None = None
    required_days: int | None = None


@dataclass
class Hygiene:
    usage_window: UsageWindow | None = None
    unused: list[UnusedIndex] = field(default_factory=list)
    duplicates: list[DuplicateIndex] = field(default_factory=list)
    invalid: list[IndexInfo] = field(default_factory=list)
    fk_missing: list[MissingFkIndex] = field(default_factory=list)
    vacuum: list[VacuumStatus] = field(default_factory=list)

    @property
    def unused_bytes(self) -> int:
        return sum(u.index.bytes for u in self.unused)


@dataclass
class OtherUser:
    rolname: str
    share_pct: float
    hours: float
    heaviest: list[PeriodStatement]
    slow_statements: int


@dataclass
class Explanation:
    what_it_does: str
    why_slow: str
    what_to_try: str
    watch_out: str


@dataclass
class LlmExplanations:
    model: str
    overview: str = ""
    findings: dict[int, Explanation] = field(default_factory=dict)


@dataclass
class InactiveStatement:
    label: str
    share_pct: float
    calls: int
    days: float
    expected_calls: float

    @property
    def rate(self) -> str:
        from mirqab.fmt import calls_rate

        return calls_rate(self.calls, self.days)


FOLLOWUP_APPLIED = "applied"
FOLLOWUP_DECLINED = "declined"
FOLLOWUP_IN_PROGRESS = "in_progress"
FOLLOWUP_STOPPED = "stopped"
FOLLOWUP_OPEN = "open"
FOLLOWUP_STATUSES = (FOLLOWUP_APPLIED, FOLLOWUP_DECLINED, FOLLOWUP_IN_PROGRESS, FOLLOWUP_STOPPED, FOLLOWUP_OPEN)
RESULT_IMPROVED = "improved"
RESULT_WORSE = "worse"
RESULT_MIXED = "mixed"
RESULT_TOO_EARLY = "too_early"
RESULT_NO_CLEAR_CHANGE = "no_clear_change"
METRIC_MS = "ms"
METRIC_BLOCKS = "blocks"
DECISION_DECLINED = "declined"
DECISION_PR = "pr"


@dataclass
class StoredFinding:
    rank: int
    rolname: str
    queryid: str
    label: str
    rule: str
    tables: list[str]
    candidate_index: str | None
    share_pct: float
    calls_per_day: float
    mean_ms: float
    blocks_per_call: float
    rows_per_call: float


@dataclass
class StoredWrite:
    rolname: str
    queryid: str
    target: str
    calls: int
    total_exec_time: float
    days: float

    @property
    def mean_ms(self) -> float:
        return self.total_exec_time / self.calls if self.calls else 0.0


@dataclass
class StoredIndex:
    """A valid index of the reviewed database, reduced to what the equivalence check compares. `predicate` is
    normalised (`normalize_predicate`): an empty string for a full index."""
    schema: str
    table: str
    name: str
    method: str
    columns: list[str]
    predicate: str
    has_expressions: bool
    opclasses: list[str]
    include: list[str] = field(default_factory=list)
    is_unique: bool = False
    backs_constraint: bool = False
    sort_options: list[int] = field(default_factory=list)


@dataclass
class StoredReview:
    """`indexes` is None for a review stored before index lists were kept."""
    id: int
    source_key: str
    generated_at: datetime
    period_start: datetime
    period_end: datetime
    findings: list[StoredFinding] = field(default_factory=list)
    writes: list[StoredWrite] = field(default_factory=list)
    indexes: list[StoredIndex] | None = None


@dataclass
class PerCall:
    mean_ms: float
    blocks_per_call: float


@dataclass
class WriteCost:
    table: str
    statements: int
    before_ms_per_day: float
    after_ms_per_day: float
    before_mean_ms: float
    after_mean_ms: float


@dataclass
class Followup:
    label: str
    queryid: str
    rolname: str
    previous_rank: int
    previous_review_at: datetime
    status: str
    tables: list[str] = field(default_factory=list)
    index: str | None = None
    decision: Decision | None = None
    result: str | None = None
    before: PerCall | None = None
    after: PerCall | None = None
    writes: WriteCost | None = None
    writes_slower: bool = False
    read_ms_saved_per_day: float | None = None
    write_ms_added_per_day: float | None = None
    revert_sql: str | None = None
    notes: list[str] = field(default_factory=list)
    after_days: float | None = None
    reset_at: datetime | None = None
    current_rank: int | None = None
    after_since: datetime | None = None

    @property
    def revert_suggested(self) -> bool:
        return self.revert_sql is not None


@dataclass
class StatsReset:
    """A statistics reset between the end of the previous review's period and this review."""
    at: datetime
    period_days: float
    period_starts_at_reset: bool
    server_restarted: bool


@dataclass
class Delivery:
    posted: bool = False
    messages: int = 0
    error: str = ""
    report_path: str | None = None
    attached: list[str] = field(default_factory=list)
    not_attached: str = ""
    channel_id: str = ""
    thread_ts: str = ""


@dataclass
class Review:
    database: str
    source_name: str
    server_version: str
    generated_at: datetime
    period: Period | None
    findings: list[Finding] = field(default_factory=list)
    hygiene: Hygiene = field(default_factory=Hygiene)
    roles: list[RoleSummary] = field(default_factory=list)
    app_roles: list[str] = field(default_factory=list)
    ignored_roles: dict[str, str] = field(default_factory=dict)
    roles_auto_selected: bool = False
    min_calls: int = 1000
    min_share_pct: float = 1.0
    scope_statements: int = 0
    scope_total_ms: float = 0.0
    notes: list[str] = field(default_factory=list)
    stopped: str = ""
    other_users: list[OtherUser] = field(default_factory=list)
    llm: LlmExplanations | None = None
    previous_reading: datetime | None = None
    inactive: list[InactiveStatement] = field(default_factory=list)
    inactive_unchecked: bool = False
    hypopg: HypopgSummary | None = None
    trial: TrialSummary | None = None
    previous_review: StoredReview | None = None
    followup_since: datetime | None = None
    reset_since_previous: StatsReset | None = None
    followups: list[Followup] = field(default_factory=list)
    delivery: Delivery = field(default_factory=Delivery)
    projection: ProjectionTotal | None = None
    stored_id: int | None = None

    @property
    def covered_share_pct(self) -> float:
        return sum(f.share_pct for f in self.findings)


COMPARE_IMPROVED = "improved"
COMPARE_NOT_IMPROVED = "not_improved"
COMPARE_NOT_EQUIVALENT = "not_equivalent"
COMPARE_UNTESTED = "untested"
COMPARE_VERDICTS = (COMPARE_IMPROVED, COMPARE_NOT_IMPROVED, COMPARE_NOT_EQUIVALENT, COMPARE_UNTESTED)

PLAN_GENERIC = "generic"
PLAN_SAMPLE_VALUES = "sample_values"
PLAN_PLACEHOLDERS = "placeholders"

RUN_MEASURED = "measured"
RUN_SKIPPED = "skipped"
RUN_FAILED = "failed"
RUN_OFF = "off"


@dataclass
class ScanOutline:
    node: str
    relation: str
    index: str | None = None


@dataclass
class PlanOutline:
    """A plan without its conditions (which can hold sample values): the top node, the estimated total cost, the
    scans and the indexes used, and `text`, the node tree."""
    top_node: str
    cost: float | None
    scans: list[ScanOutline] = field(default_factory=list)
    indexes: list[str] = field(default_factory=list)
    text: str = ""


@dataclass
class CompareStatement:
    sql: str
    kind: str
    origin: str
    parameters: list[int] = field(default_factory=list)


@dataclass
class AnswerSet:
    """One set of sample values both statements ran with on the trial database, and whether their results matched."""
    kind: str
    description: str
    equivalent: bool | None = None
    rows_before: int | None = None
    rows_after: int | None = None
    order_checked: bool = False
    order_matches: bool | None = None
    reason: str = ""
    zero_count: bool = False

    @property
    def has_matches(self) -> bool:
        return bool(self.rows_before) and not self.zero_count


@dataclass
class Equivalence:
    equivalent: bool | None = None
    reason: str = ""
    compares: str = "rows"
    ordered: bool = False
    sets: list[AnswerSet] = field(default_factory=list)


@dataclass
class SideMeasurement:
    blocks: float | None = None
    ms: float | None = None
    runs: int = 0
    timed_out: bool = False
    plan: PlanOutline | None = None


@dataclass
class StagingComparison:
    measured: bool = False
    reason: str = ""
    database: str = ""
    host: str = ""
    runs: int = 0
    sample_values: str = ""
    before: SideMeasurement | None = None
    after: SideMeasurement | None = None


@dataclass
class ProductionPlans:
    method: str = ""
    before: PlanOutline | None = None
    after: PlanOutline | None = None
    reason: str = ""


@dataclass
class ProductionRun:
    status: str = RUN_OFF
    reason: str = ""
    before: SideMeasurement | None = None
    after: SideMeasurement | None = None


@dataclass
class Comparison:
    queryid: str
    database: str
    source_name: str
    server_version: str
    generated_at: datetime
    before: CompareStatement
    after: CompareStatement
    production_mean_ms: float | None = None
    production_calls: int | None = None
    equivalence: Equivalence = field(default_factory=Equivalence)
    staging: StagingComparison = field(default_factory=StagingComparison)
    production_plan: ProductionPlans = field(default_factory=ProductionPlans)
    production_run: ProductionRun = field(default_factory=ProductionRun)
    verdict: str = COMPARE_UNTESTED
    sentence: str = ""
    not_tested: list[str] = field(default_factory=list)
    report_path: str | None = None
