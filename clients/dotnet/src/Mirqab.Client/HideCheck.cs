using System.Text.Json.Serialization;
using Mirqab.Client.Serialization;

namespace Mirqab.Client;

/// <summary>
/// What the reviewed database's own planner does without a duplicate or unused index, hidden with
/// <c>hypopg_hide_index</c> in Mirqab's session for plain <c>EXPLAIN</c> only. Costs are the planner's estimates;
/// nothing was executed or dropped.
/// </summary>
public sealed record HideCheck
{
    private readonly IReadOnlyList<HiddenStatement> _statements = [];

    /// <summary>The outcome.</summary>
    public required HideCheckStatus Status { get; init; }

    /// <summary>Why the index is not used, or why it was not checked, or <c>null</c>.</summary>
    public required string? Reason { get; init; }

    /// <summary>The statements whose plan used the index, planned again while it was hidden.</summary>
    public IReadOnlyList<HiddenStatement> Statements { get => _statements; init => _statements = value ?? []; }

    /// <inheritdoc />
    public bool Equals(HideCheck? other) =>
        other is not null && Status == other.Status && Reason == other.Reason
        && Statements.SequenceEqual(other.Statements);

    /// <inheritdoc />
    public override int GetHashCode() => HashCode.Combine(Status, Reason, Statements.Count);
}

/// <summary>One statement planned again while a drop candidate was hidden.</summary>
public sealed record HiddenStatement
{
    /// <summary>The <c>pg_stat_statements</c> query id, as a string (JSON <c>queryid</c>).</summary>
    [JsonPropertyName("queryid")]
    public required string QueryId { get; init; }

    /// <summary>The role that ran it (JSON <c>rolname</c>).</summary>
    [JsonPropertyName("rolname")]
    public required string RolName { get; init; }

    /// <summary>A short name for the statement.</summary>
    public required string Label { get; init; }

    /// <summary>
    /// <c>switches</c>, <c>slower</c>, <c>seq_scan</c>, <c>unproven</c> (through Metabase the plan ran in another
    /// session) or <c>untested</c>; a newer engine may add values.
    /// </summary>
    public required string Outcome { get; init; }

    /// <summary>The index the plan uses instead, or <c>null</c>.</summary>
    public required string? UsesAfter { get; init; }

    /// <summary>The plan node that reads the table instead, or <c>null</c>.</summary>
    public required string? NodeAfter { get; init; }

    /// <summary>The estimated total cost with the index, or <c>null</c>.</summary>
    public required double? CostBefore { get; init; }

    /// <summary>The estimated total cost without it, or <c>null</c>.</summary>
    public required double? CostAfter { get; init; }

    /// <summary>Why the statement could not be checked, or <c>null</c>.</summary>
    public required string? Reason { get; init; }
}

/// <summary>What the reviewed database's planner does without a drop candidate.</summary>
[JsonConverter(typeof(HideCheckStatusConverter))]
public enum HideCheckStatus
{
    /// <summary>A value this version of the library does not know (a newer engine may add statuses).</summary>
    Unknown = 0,

    /// <summary>Every busiest statement that used the index switches to another plan without its cost more than doubling (<c>safe_to_drop</c>).</summary>
    SafeToDrop,

    /// <summary>A statement falls back to a Seq Scan or its estimated cost more than doubles (<c>keep</c>).</summary>
    Keep,

    /// <summary>None of the busiest statements on the table use the index (<c>not_used</c>).</summary>
    NotUsed,

    /// <summary>The planner could not be asked; <see cref="HideCheck.Reason"/> says why (<c>untested</c>).</summary>
    Untested,

    /// <summary>hypopg is missing, older than 1.4.0, or turned off (<c>not_run</c>).</summary>
    NotRun,
}
