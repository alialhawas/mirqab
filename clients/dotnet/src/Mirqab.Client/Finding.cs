using System.Text.Json.Serialization;
using Mirqab.Client.Serialization;

namespace Mirqab.Client;

/// <summary>One slow statement and what Mirqab found about it.</summary>
public sealed record Finding
{
    /// <summary>Position in the report, starting at 1.</summary>
    public required int Rank { get; init; }

    /// <summary>
    /// <c>true</c> when the statement was not among the previous review's findings; <c>null</c> without a previous
    /// review and in documents of older engines.
    /// </summary>
    public bool? New { get; init; }

    /// <summary>A short name for the statement (an endpoint tag, a comment, or "UPDATE on table").</summary>
    public required string Label { get; init; }

    /// <summary>The statement kind: <c>SELECT</c>, <c>UPDATE</c>, <c>DELETE</c>, <c>INSERT</c>, …</summary>
    public required string Kind { get; init; }

    /// <summary>The tables the statement touches.</summary>
    public required IReadOnlyList<string> Tables { get; init; }

    /// <summary>The role that runs the statement.</summary>
    public required string Role { get; init; }

    /// <summary>The <c>pg_stat_statements</c> query id, as a string (JSON <c>queryid</c>).</summary>
    [JsonPropertyName("queryid")]
    public required string QueryId { get; init; }

    /// <summary>
    /// The diagnosis code: <c>lock_wait</c>, <c>repeated_subquery</c>, <c>seq_scan_big_table</c>,
    /// <c>index_then_filter</c>, <c>join_then_filter</c>, <c>sort_before_limit</c>, <c>high_frequency</c>,
    /// <c>heavy_read</c> or <c>review_manually</c>. A newer engine may add codes.
    /// </summary>
    public required string Rule { get; init; }

    /// <summary>One line naming the problem.</summary>
    public required string Headline { get; init; }

    /// <summary>The measured numbers that triggered the rule.</summary>
    public required string Reason { get; init; }

    /// <summary>Mirqab's built-in explanation.</summary>
    public required string Explanation { get; init; }

    /// <summary>Share of the reviewed roles' time, 0 to 100.</summary>
    public required double SharePct { get; init; }

    /// <summary>Calls in the period.</summary>
    public required long Calls { get; init; }

    /// <summary>Calls per day.</summary>
    public required double CallsPerDay { get; init; }

    /// <summary>Mean time per call in milliseconds.</summary>
    public required double MeanMs { get; init; }

    /// <summary>Blocks read per call.</summary>
    public required double BlocksPerCall { get; init; }

    /// <summary>Rows returned per call.</summary>
    public required double RowsPerCall { get; init; }

    /// <summary>Fraction (0 to 1) of the time spent reading from disk, or <c>null</c> when not tracked.</summary>
    public required double? DiskShare { get; init; }

    /// <summary>Extra observations, as sentences.</summary>
    public required IReadOnlyList<string> Flags { get; init; }

    /// <summary>The proposed <c>CREATE INDEX CONCURRENTLY</c> statement, or <c>null</c> when an index will not help.</summary>
    public required string? CandidateIndex { get; init; }

    /// <summary>How the plan was obtained, or why there is none.</summary>
    public required string PlanNote { get; init; }

    /// <summary>The statement text as <c>pg_stat_statements</c> stores it.</summary>
    public required string Statement { get; init; }

    /// <summary>The LLM's plain-language explanation, or <c>null</c>.</summary>
    public required LlmExplanation? Explained { get; init; }

    /// <summary>
    /// What the reviewed database's planner did with <see cref="CandidateIndex"/> as a hypothetical index, or
    /// <c>null</c> when the finding has no candidate.
    /// </summary>
    public Hypothetical? Hypothetical { get; init; }

    /// <summary>The staging trial result for <see cref="CandidateIndex"/>, or <c>null</c> when it was not tried.</summary>
    public required Trial? Trial { get; init; }

    /// <summary>
    /// A <c>CREATE STATISTICS</c> candidate for the columns of the finding's driving scan, or <c>null</c> (also in
    /// documents of older engines).
    /// </summary>
    public Statistics? Statistics { get; init; }

    /// <summary>
    /// What <see cref="CandidateIndex"/> is expected to save on production, or <c>null</c> (also in documents of older
    /// engines).
    /// </summary>
    public Projection? IndexProjection { get; init; }

    /// <summary>
    /// A suggestion that needs a code or schema change, with its ceiling, or <c>null</c> (also in documents of older
    /// engines).
    /// </summary>
    public FindingOption? Option { get; init; }

    /// <summary>
    /// Set when the fix is rewriting the statement rather than adding an index, or <c>null</c> (also in documents of
    /// older engines).
    /// </summary>
    public Rewrite? Rewrite { get; init; }

    /// <summary>
    /// One measured run of the statement on the reviewed database, or <c>null</c> when measuring is off or did not
    /// select the finding (also in documents of older engines). Check <see cref="MeasuredRun.CandidateSupported"/>
    /// before proposing <see cref="CandidateIndex"/>.
    /// </summary>
    public MeasuredRun? Measured { get; init; }

    /// <summary>
    /// The decision recorded for the statement with <c>mirqab decide</c>, or <c>null</c> (also in documents of older
    /// engines).
    /// </summary>
    public Decision? Decision { get; init; }

    /// <summary>
    /// Automatic attempts recorded with <c>mirqab attempt</c> that opened no pull request, oldest first (empty in
    /// documents of older engines).
    /// </summary>
    public IReadOnlyList<Attempt> Attempts { get => _attempts; init => _attempts = value ?? []; }

    // The source generator assigns null to an absent init-only property, overwriting an initializer.
    private readonly IReadOnlyList<Attempt> _attempts = [];

    /// <summary>
    /// Paired staging measurements for <see cref="CandidateIndex"/>, or <c>null</c> when the extra probe is off or was
    /// skipped (also in documents of older engines).
    /// </summary>
    public IndexEvidence? IndexEvidence { get; init; }
}

/// <summary>A finding whose fix is rewriting the statement. Check a rewrite with <c>mirqab compare</c>.</summary>
public sealed record Rewrite
{
    /// <summary><c>repeated_lookup</c> or <c>start_from_filtered_table</c>. A newer engine may add codes.</summary>
    public required string Reason { get; init; }

    /// <summary>What to rewrite, as a sentence.</summary>
    public required string Detail { get; init; }
}

/// <summary>An automatic attempt at a finding that opened no pull request, recorded with <c>mirqab attempt</c>.</summary>
public sealed record Attempt
{
    /// <summary>The short name of the service that tried, such as <c>index</c> or <c>rewrite</c>.</summary>
    public required string By { get; init; }

    /// <summary>Why it opened no pull request.</summary>
    public required string Reason { get; init; }

    /// <summary>When it was recorded, or <c>null</c>.</summary>
    public required DateTimeOffset? AttemptedAt { get; init; }
}

/// <summary>
/// Extended statistics (dependencies) for two or more columns the driving scan compares with <c>=</c>. No write cost;
/// <c>ANALYZE</c> of the table takes a little longer; other plans on the table may change.
/// </summary>
public sealed record Statistics
{
    /// <summary>The proposed <c>CREATE STATISTICS</c> statement.</summary>
    public required string Sql { get; init; }

    /// <summary>The table's schema.</summary>
    public required string Schema { get; init; }

    /// <summary>The table name.</summary>
    public required string Table { get; init; }

    /// <summary>The columns, in the order of the statement's conditions.</summary>
    public required IReadOnlyList<string> Columns { get; init; }

    /// <summary>The production planner's estimated rows (per loop) for the driving scan.</summary>
    public required double? EstimatedRows { get; init; }

    /// <summary>Other reviewed statements on the table whose plans may change.</summary>
    public required int OtherStatements { get; init; }

    /// <summary>The staging trial result, or <c>null</c> when it was not tried.</summary>
    public required StatisticsTrial? Trial { get; init; }

    /// <summary>
    /// What the statistics are expected to save on production, or <c>null</c> (also in documents of older engines).
    /// </summary>
    public Projection? Projection { get; init; }
}

/// <summary>
/// The statistics candidate measured on the trial database: the driving scan's estimated and actual rows per loop,
/// and the statement's blocks and time per call, before and after the trial statistics object and <c>ANALYZE</c>.
/// </summary>
public sealed record StatisticsTrial
{
    /// <summary>The outcome.</summary>
    public required StatisticsTrialStatus Status { get; init; }

    /// <summary>The result sentence the reports show.</summary>
    public required string Sentence { get; init; }

    /// <summary>Why the candidate could not be tested, or <c>null</c>.</summary>
    public required string? Reason { get; init; }

    /// <summary>The planner's estimated rows without the statistics.</summary>
    public required double? EstimateBefore { get; init; }

    /// <summary>The planner's estimated rows with the statistics.</summary>
    public required double? EstimateAfter { get; init; }

    /// <summary>Actual rows per loop without the statistics.</summary>
    public required double? ActualBefore { get; init; }

    /// <summary>Actual rows per loop with the statistics.</summary>
    public required double? ActualAfter { get; init; }

    /// <summary>Whether the plan changed, or <c>null</c> when not measured.</summary>
    public required bool? PlanChanged { get; init; }

    /// <summary>Blocks per call without the statistics.</summary>
    public required double? BlocksBefore { get; init; }

    /// <summary>Blocks per call with the statistics.</summary>
    public required double? BlocksAfter { get; init; }

    /// <summary>Milliseconds per call without the statistics.</summary>
    public required double? MsBefore { get; init; }

    /// <summary>Milliseconds per call with the statistics.</summary>
    public required double? MsAfter { get; init; }

    /// <summary><c>true</c> when the measurement without the statistics hit the statement timeout.</summary>
    public required bool TimedOutBefore { get; init; }

    /// <summary><c>true</c> when the measurement with the statistics hit the statement timeout.</summary>
    public required bool TimedOutAfter { get; init; }

    /// <summary>Rows in the table on the trial database.</summary>
    public required long? TrialRows { get; init; }

    /// <summary>Rows in the table in production.</summary>
    public required long? ProductionRows { get; init; }

    /// <summary>Parameter numbers (<c>$n</c>) for which no sample value was found.</summary>
    public required IReadOnlyList<int> MissingSamples { get; init; }

    /// <summary>Trial tables without planner statistics (empty in documents of older engines).</summary>
    public IReadOnlyList<string> UnanalyzedTables { get => _unanalyzed; init => _unanalyzed = value ?? []; }

    private readonly IReadOnlyList<string> _unanalyzed = [];

    /// <summary>How the trial tables' indexes differ from production's, or <c>null</c>.</summary>
    public SchemaDifference? SchemaDifference { get; init; }

    /// <summary>
    /// The functional dependencies <c>ANALYZE</c> measured on the trial database (empty in documents of older
    /// engines).
    /// </summary>
    public IReadOnlyList<Dependency> Dependencies { get => _dependencies; init => _dependencies = value ?? []; }

    private readonly IReadOnlyList<Dependency> _dependencies = [];
}

/// <summary>The outcome of testing a statistics candidate.</summary>
[JsonConverter(typeof(StatisticsTrialStatusConverter))]
public enum StatisticsTrialStatus
{
    /// <summary>A value this version of the library does not know (a newer engine may add statuses).</summary>
    Unknown = 0,

    /// <summary>The plan changes and blocks per call fall by at least half (<c>confirmed</c>).</summary>
    Confirmed,

    /// <summary>The plan changes but the gain is small or absent (<c>small_gain</c>).</summary>
    SmallGain,

    /// <summary>The trial database misestimates the scan and the planner still keeps its plan (<c>plan_unchanged</c>).</summary>
    PlanUnchanged,

    /// <summary>
    /// The plan is unchanged and the trial database already estimates the scan well, so the trial cannot show whether
    /// the statistics help (<c>not_reproduced</c>).
    /// </summary>
    NotReproduced,

    /// <summary>The candidate could not be tested (<c>untested</c>).</summary>
    Untested,
}

/// <summary>The LLM's plain-language explanation of a finding.</summary>
public sealed record LlmExplanation
{
    /// <summary>What the statement does.</summary>
    public required string WhatItDoes { get; init; }

    /// <summary>Why it is slow.</summary>
    public required string WhySlow { get; init; }

    /// <summary>What to try.</summary>
    public required string WhatToTry { get; init; }

    /// <summary>What to watch out for.</summary>
    public required string WatchOut { get; init; }
}

/// <summary>
/// The result of testing a candidate index on the staging trial database. With
/// <see cref="TrialStatus.AlreadyPresent"/> only the <c>*After</c> numbers are set: they describe the
/// trial database as it is, with its existing index.
/// </summary>
public sealed record Trial
{
    /// <summary>The outcome.</summary>
    public required TrialStatus Status { get; init; }

    /// <summary>The result sentence the reports show.</summary>
    public required string Sentence { get; init; }

    /// <summary>Why the trial could not test the candidate, or <c>null</c>.</summary>
    public required string? Reason { get; init; }

    /// <summary>Rows in the table on the trial database.</summary>
    public required long? TrialRows { get; init; }

    /// <summary>Rows in the table in production.</summary>
    public required long? ProductionRows { get; init; }

    /// <summary>Time to build the index, in milliseconds.</summary>
    public required double? BuildMs { get; init; }

    /// <summary>
    /// Seconds of the build spent waiting for other transactions on the trial database to finish; <c>null</c> when it
    /// could not be polled, and in documents of older engines.
    /// </summary>
    [JsonPropertyName("build_wait_s")]
    public double? BuildWaitSeconds { get; init; }

    /// <summary>Size of the built index in bytes.</summary>
    public required long? IndexBytes { get; init; }

    /// <summary>Blocks per call without the index.</summary>
    public required double? BlocksBefore { get; init; }

    /// <summary>Blocks per call with the index.</summary>
    public required double? BlocksAfter { get; init; }

    /// <summary>Milliseconds per call without the index.</summary>
    public required double? MsBefore { get; init; }

    /// <summary>Milliseconds per call with the index.</summary>
    public required double? MsAfter { get; init; }

    /// <summary>Planner cost estimate without the index.</summary>
    public required double? CostBefore { get; init; }

    /// <summary>Planner cost estimate with the index.</summary>
    public required double? CostAfter { get; init; }

    /// <summary><c>true</c> when the measurement without the index hit the statement timeout.</summary>
    public required bool TimedOutBefore { get; init; }

    /// <summary><c>true</c> when the measurement with the index hit the statement timeout.</summary>
    public required bool TimedOutAfter { get; init; }

    /// <summary>The equivalent index the trial database already has (set with <see cref="TrialStatus.AlreadyPresent"/>).</summary>
    public required string? ExistingIndex { get; init; }

    /// <summary>Whether the planner uses <see cref="ExistingIndex"/>, or <c>null</c>.</summary>
    public required bool? ExistingIndexUsed { get; init; }

    /// <summary>Parameter numbers (<c>$n</c>) for which no sample value was found.</summary>
    public required IReadOnlyList<int> MissingSamples { get; init; }

    /// <summary>Trial tables without planner statistics.</summary>
    public required IReadOnlyList<string> UnanalyzedTables { get; init; }

    /// <summary>How the trial tables' indexes differ from production's, or <c>null</c>.</summary>
    public SchemaDifference? SchemaDifference { get; init; }
}

/// <summary>
/// The valid indexes of the statement's tables on the trial database against production's, compared by definition
/// (for a plain btree: key columns, included columns and condition), not by name.
/// </summary>
public sealed record SchemaDifference
{
    /// <summary>The statement's tables.</summary>
    public required IReadOnlyList<string> Tables { get; init; }

    /// <summary>Indexes only the trial database has.</summary>
    public required IReadOnlyList<string> StagingOnly { get; init; }

    /// <summary>Indexes only production has.</summary>
    public required IReadOnlyList<string> ProductionOnly { get; init; }

    /// <summary>Indexes only the trial database has that a staging plan of the statement used.</summary>
    public required IReadOnlyList<string> PlanUses { get; init; }

    /// <summary>The sentence the reports show, or <c>null</c> when the indexes match.</summary>
    public required string? Sentence { get; init; }
}

/// <summary>The outcome of a staging trial.</summary>
[JsonConverter(typeof(TrialStatusConverter))]
public enum TrialStatus
{
    /// <summary>A value this version of the library does not know (a newer engine may add statuses).</summary>
    Unknown = 0,

    /// <summary>The planner uses the index and the statement gets much cheaper (<c>confirmed</c>).</summary>
    Confirmed,

    /// <summary>The planner uses the index but the gain is small or absent (<c>used_small_gain</c>).</summary>
    UsedSmallGain,

    /// <summary>The planner does not use the index (<c>not_used</c>).</summary>
    NotUsed,

    /// <summary>The trial database already has an equivalent index (<c>already_present</c>).</summary>
    AlreadyPresent,

    /// <summary>The candidate could not be tested (<c>untested</c>).</summary>
    Untested,
}
