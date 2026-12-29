using System.Text.Json.Serialization;
using Mirqab.Client.Serialization;

namespace Mirqab.Client;

/// <summary>
/// One <c>EXPLAIN (ANALYZE, BUFFERS)</c> of a finding's statement on the reviewed database, with parameter values
/// sampled from its statistics. One run, not the statement's average.
/// </summary>
public sealed record MeasuredRun
{
    /// <summary>The outcome.</summary>
    public required MeasuredRunStatus Status { get; init; }

    /// <summary>Why the run was skipped or failed, or <c>null</c>.</summary>
    public required string? Reason { get; init; }

    /// <summary>Where the parameter values came from, or <c>null</c>. The values themselves are never exported.</summary>
    public required string? SampleValues { get; init; }

    /// <summary>Execution time in milliseconds, or <c>null</c>.</summary>
    public required double? Ms { get; init; }

    /// <summary>Shared blocks hit and read, or <c>null</c> when the plan carries no buffer counts.</summary>
    public required double? Blocks { get; init; }

    /// <summary>Shared blocks read from outside shared_buffers, or <c>null</c>.</summary>
    public required double? BlocksRead { get; init; }

    /// <summary>Milliseconds spent reading, or <c>null</c> when <c>track_io_timing</c> is off.</summary>
    public required double? IoMs { get; init; }

    /// <summary>Rows the statement returned, or <c>null</c>.</summary>
    public required double? Rows { get; init; }

    /// <summary>Temporary blocks read and written, or <c>null</c>.</summary>
    public required double? TempBlocks { get; init; }

    /// <summary>The top node of the plan, or <c>null</c>.</summary>
    public required string? TopNode { get; init; }

    /// <summary>The plan nodes that read the most blocks.</summary>
    public required IReadOnlyList<MeasuredNode> Nodes { get; init; }

    /// <summary>What stood out in the measured plan.</summary>
    public required IReadOnlyList<MeasuredObservation> Observations { get; init; }

    /// <summary>Where the measured plan reads a table differently from the plan the finding was diagnosed from.</summary>
    public required IReadOnlyList<PlanDisagreement> Disagreements { get; init; }

    /// <summary>
    /// <c>false</c> when the finding's <see cref="Finding.Rule"/> reads an access path and the measured plan reads the
    /// diagnosed table another way; <c>null</c> for rules that do not depend on the access path.
    /// </summary>
    public required bool? RuleSupported { get; init; }

    /// <summary>
    /// <c>false</c> when <see cref="Finding.CandidateIndex"/> rests on an access path the measured plan does not use;
    /// <c>null</c> without a candidate or for a rule that does not depend on the access path.
    /// </summary>
    public required bool? CandidateSupported { get; init; }

    /// <summary>The result in one line, or <c>null</c>.</summary>
    public required string? Summary { get; init; }

    /// <summary>What limits the result, for example values that are not typical, or <c>null</c>.</summary>
    public required string? Caveat { get; init; }
}

/// <summary>One node of a measured plan.</summary>
public sealed record MeasuredNode
{
    /// <summary>The node type, for example <c>Seq Scan</c>.</summary>
    public required string Node { get; init; }

    /// <summary>The table it reads, or <c>null</c>.</summary>
    public required string? Relation { get; init; }

    /// <summary>The index it uses, or <c>null</c>.</summary>
    public required string? Index { get; init; }

    /// <summary><c>InitPlan</c> or <c>SubPlan</c> when the node heads one, or <c>null</c>.</summary>
    public required string? Relationship { get; init; }

    /// <summary>How often the node ran.</summary>
    public required double Loops { get; init; }

    /// <summary>Rows returned per loop.</summary>
    public required double RowsPerLoop { get; init; }

    /// <summary>Rows returned over all loops.</summary>
    public required double Rows { get; init; }

    /// <summary>Rows its filter removed, or <c>null</c>.</summary>
    public required double? RowsRemovedByFilter { get; init; }

    /// <summary>Heap fetches of an index-only scan, or <c>null</c>.</summary>
    public required double? HeapFetches { get; init; }

    /// <summary>The node's own blocks over all loops, without its children's.</summary>
    public required double Blocks { get; init; }

    /// <summary>The node's own blocks per loop.</summary>
    public required double BlocksPerLoop { get; init; }

    /// <summary>The node's share of the run's blocks, 0 to 100.</summary>
    public required double SharePct { get; init; }
}

/// <summary>Something that stood out in a measured plan.</summary>
public sealed record MeasuredObservation
{
    /// <summary>
    /// <c>repeated_probe</c>, <c>filter_after_read</c>, <c>spill</c>, <c>heap_fetches</c> or <c>disk_bound</c>. A newer
    /// engine may add kinds.
    /// </summary>
    public required string Kind { get; init; }

    /// <summary>The observation as a sentence.</summary>
    public required string Sentence { get; init; }

    /// <summary>The short form of <see cref="Sentence"/> (JSON <c>short</c>).</summary>
    [JsonPropertyName("short")]
    public required string ShortSentence { get; init; }
}

/// <summary>A table the measured plan reads differently from the plan the finding was diagnosed from.</summary>
public sealed record PlanDisagreement
{
    /// <summary>The table, or <c>null</c>.</summary>
    public required string? Table { get; init; }

    /// <summary>How the diagnosed plan reads it.</summary>
    public required string Planned { get; init; }

    /// <summary>How the measured plan reads it.</summary>
    public required string Measured { get; init; }

    /// <summary>The sentence the reports show.</summary>
    public required string Sentence { get; init; }
}

/// <summary>The outcome of a measured run.</summary>
[JsonConverter(typeof(MeasuredRunStatusConverter))]
public enum MeasuredRunStatus
{
    /// <summary>A value this version of the library does not know (a newer engine may add statuses).</summary>
    Unknown = 0,

    /// <summary>The statement ran (<c>measured</c>).</summary>
    Measured,

    /// <summary>The statement was not run; <see cref="MeasuredRun.Reason"/> says why (<c>skipped</c>).</summary>
    Skipped,

    /// <summary>The run failed; <see cref="MeasuredRun.Reason"/> says why (<c>failed</c>).</summary>
    Failed,
}
