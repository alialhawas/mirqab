using System.Text.Json.Serialization;
using Mirqab.Client.Serialization;

namespace Mirqab.Client;

/// <summary>
/// What one suggestion is expected to save on production: an estimate, or with <see cref="Ceiling"/> an upper bound
/// (the statement's share of database time).
/// </summary>
public sealed record Projection
{
    /// <summary>Which suggestion it belongs to.</summary>
    public required ProjectionKind Kind { get; init; }

    /// <summary>Percent of database time saved, between 0 and the finding's <see cref="Finding.SharePct"/>.</summary>
    public required double ShareSavedPct { get; init; }

    /// <summary>Hours of database time saved per day.</summary>
    public required double HoursPerDaySaved { get; init; }

    /// <summary><c>true</c>: <see cref="ShareSavedPct"/> is the most it can save, not an estimate.</summary>
    public required bool Ceiling { get; init; }

    /// <summary>
    /// The evidence: <c>production planner + staging calibration</c>, <c>production planner only</c>,
    /// <c>production statistics + staging calibration</c>, <c>production statistics only</c>,
    /// <c>production planner</c> (it would not use the index), <c>staging dependencies + production statistics</c> or
    /// <c>statement share</c>. An index estimate that has rows adds which: <c>; rows: production planner</c>,
    /// <c>; rows: production statistics</c> or <c>; rows: production statistics corrected by staging dependencies</c>.
    /// </summary>
    public required string Basis { get; init; }

    /// <summary>How far the estimate can be trusted; <see cref="Reason"/> says why when it is low.</summary>
    public required ProjectionConfidence Confidence { get; init; }

    /// <summary>Index: the finding's blocks per call today.</summary>
    public required double? BlocksPerCallBefore { get; init; }

    /// <summary>Index: rows read through the index times blocks per row, plus the descent of the tree.</summary>
    public required double? BlocksPerCallAfter { get; init; }

    /// <summary>Index: blocks read per row, from the staging trial or a default.</summary>
    public required double? BlocksPerRow { get; init; }

    /// <summary>Statistics: the production planner's estimate for the driving scan today.</summary>
    public required double? RowsEstimateBefore { get; init; }

    /// <summary>
    /// Index: rows read through the index per call. Statistics: the production planner's estimate with the
    /// statistics.
    /// </summary>
    public required double? RowsEstimateAfter { get; init; }

    /// <summary>What the projection rests on and what it assumes, or <c>null</c>.</summary>
    public required string? Reason { get; init; }

    /// <summary>
    /// <c>false</c>: an index estimate left out of the review's total, for <see cref="NotCountedReason"/>. Always
    /// <c>true</c> for statistics and options.
    /// </summary>
    public required bool Counted { get; init; }

    /// <summary>
    /// Why an index estimate is not counted; <c>null</c> when it is, and in documents of older engines. With
    /// <see cref="Client.NotCountedReason.UnderestimatedRows"/> the blocks per call after lie between
    /// <see cref="BlocksPerCallAfter"/> and <see cref="BlocksPerCallBefore"/>.
    /// </summary>
    public NotCountedReason? NotCountedReason { get; init; }

    /// <summary>The sentence the reports show after "Expected on production:".</summary>
    public required string Sentence { get; init; }
}

/// <summary>Which suggestion a <see cref="Projection"/> belongs to.</summary>
[JsonConverter(typeof(ProjectionKindConverter))]
public enum ProjectionKind
{
    /// <summary>A value this version of the library does not know (a newer engine may add kinds).</summary>
    Unknown = 0,

    /// <summary>The candidate index (<c>index</c>).</summary>
    Index,

    /// <summary>The statistics candidate (<c>statistics</c>).</summary>
    Statistics,

    /// <summary>A code or schema change Mirqab cannot apply or test (<c>option</c>).</summary>
    Option,
}

/// <summary>Why an index estimate is left out of the review's total.</summary>
[JsonConverter(typeof(NotCountedReasonConverter))]
public enum NotCountedReason
{
    /// <summary>A value this version of the library does not know.</summary>
    Unknown = 0,

    /// <summary>Staging's planner did not use the index and the production planner gave no answer (<c>staging_not_used</c>).</summary>
    StagingNotUsed,

    /// <summary>
    /// Staging used the index and measured at least 10 blocks per call on either side, and blocks did not fall
    /// (<c>staging_no_gain</c>).
    /// </summary>
    StagingNoGain,

    /// <summary>
    /// The planner's row estimate for the scan is known to be too low and no dependency-corrected count exists
    /// (<c>underestimated_rows</c>).
    /// </summary>
    UnderestimatedRows,

    /// <summary>Neither the production planner nor staging tested the index (<c>untested</c>).</summary>
    Untested,
}

/// <summary>How far a <see cref="Projection"/> can be trusted.</summary>
[JsonConverter(typeof(ProjectionConfidenceConverter))]
public enum ProjectionConfidence
{
    /// <summary>A value this version of the library does not know.</summary>
    Unknown = 0,

    /// <summary>The evidence is what the method expects (<c>normal</c>).</summary>
    Normal,

    /// <summary>The evidence is thin; the projection's reason says why (<c>low</c>).</summary>
    Low,
}

/// <summary>A suggestion that needs a code or schema change, which Mirqab cannot apply or test.</summary>
public sealed record FindingOption
{
    /// <summary>The suggestion.</summary>
    public required string Text { get; init; }

    /// <summary>Its ceiling: the statement's whole share of database time.</summary>
    public required Projection? Projection { get; init; }
}

/// <summary>
/// The review's expected saving: per finding the largest estimate of its suggestions (they overlap, so they are not
/// added), summed; and separately what the ceilings of suggestions Mirqab cannot estimate could add above that.
/// </summary>
public sealed record ProjectionTotal
{
    /// <summary>Percent of database time expected to be saved.</summary>
    public required double ShareSavedPct { get; init; }

    /// <summary>Hours of database time expected to be saved per day.</summary>
    public required double HoursPerDaySaved { get; init; }

    /// <summary>Percent more that the suggestions Mirqab cannot estimate could save at most.</summary>
    public required double CeilingSharePct { get; init; }

    /// <summary>Hours per day more that the suggestions Mirqab cannot estimate could save at most.</summary>
    public required double CeilingHoursPerDay { get; init; }

    /// <summary>Findings with an estimate.</summary>
    public required int FindingsEstimated { get; init; }

    /// <summary>Findings whose ceiling is above their estimate.</summary>
    public required int FindingsWithCeiling { get; init; }

    /// <summary>
    /// Findings whose index estimate is not counted, by <c>not_counted_reason</c> (empty in documents of older
    /// engines).
    /// </summary>
    public IReadOnlyDictionary<string, int> NotCounted { get => _notCounted; init => _notCounted = value ?? new Dictionary<string, int>(); }

    private readonly IReadOnlyDictionary<string, int> _notCounted = new Dictionary<string, int>();

    /// <summary>The sentence the report shows, or <c>null</c>.</summary>
    public required string? Sentence { get; init; }
}

/// <summary>A functional dependency <c>ANALYZE</c> measured on the trial database.</summary>
public sealed record Dependency
{
    /// <summary>The columns that fix <see cref="Column"/>.</summary>
    public required IReadOnlyList<string> Columns { get; init; }

    /// <summary>The column they fix.</summary>
    public required string Column { get; init; }

    /// <summary>The share of rows (0 to 1) where they fix it.</summary>
    public required double Degree { get; init; }
}
