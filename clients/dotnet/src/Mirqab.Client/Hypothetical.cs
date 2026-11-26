using System.Text.Json.Serialization;
using Mirqab.Client.Serialization;

namespace Mirqab.Client;

/// <summary>
/// What the reviewed database's own planner did with a finding's candidate index, created as a hypopg hypothetical
/// index. Costs are the planner's estimates in its own units; nothing was executed.
/// </summary>
public sealed record Hypothetical
{
    /// <summary>The outcome.</summary>
    public required HypotheticalStatus Status { get; init; }

    /// <summary>
    /// Why the planner was not asked (<see cref="HypotheticalStatus.Untested"/>, <see cref="HypotheticalStatus.NotRun"/>),
    /// or <c>null</c>.
    /// </summary>
    public required string? Reason { get; init; }

    /// <summary>The planner's estimated total cost without the index, or <c>null</c>.</summary>
    public required double? CostBefore { get; init; }

    /// <summary>The planner's estimated total cost with the hypothetical index, or <c>null</c>.</summary>
    public required double? CostAfter { get; init; }

    /// <summary>hypopg's estimate of the index size in bytes, or <c>null</c>.</summary>
    public required long? IndexBytes { get; init; }

    /// <summary>The plan node that uses the index, or that reads the table, or <c>null</c>.</summary>
    public required string? PlanNode { get; init; }
}

/// <summary>What the reviewed database's planner did with a hypothetical index.</summary>
[JsonConverter(typeof(HypotheticalStatusConverter))]
public enum HypotheticalStatus
{
    /// <summary>A value this version of the library does not know (a newer engine may add statuses).</summary>
    Unknown = 0,

    /// <summary>The plan with the hypothetical index uses it (<c>would_use</c>).</summary>
    WouldUse,

    /// <summary>The planner kept a plan without the hypothetical index (<c>would_not_use</c>).</summary>
    WouldNotUse,

    /// <summary>The planner could not be asked; <see cref="Hypothetical.Reason"/> says why (<c>untested</c>).</summary>
    Untested,

    /// <summary>hypopg is not installed, or hypothetical indexes are turned off (<c>not_run</c>).</summary>
    NotRun,
}

/// <summary>Whether the reviewed database has the hypopg extension, and whether the review used it.</summary>
public sealed record Hypopg
{
    /// <summary>The installed version, or <c>null</c> when hypopg is not installed.</summary>
    public required string? InstalledVersion { get; init; }

    /// <summary>The version the server could install, or <c>null</c> when the package is missing.</summary>
    public required string? AvailableVersion { get; init; }

    /// <summary><c>true</c> when at least one candidate index was created as a hypothetical index.</summary>
    public required bool Used { get; init; }

    /// <summary>Why hypopg was not used (not installed, not available, turned off, or the check failed), or <c>null</c>.</summary>
    public required string? Note { get; init; }

    /// <summary>
    /// When hypopg is missing or older than 1.4.0 and not turned off: what installing (or updating) it would check and
    /// the statement an administrator runs; <c>null</c> otherwise and in documents from older engines.
    /// </summary>
    public string? Suggestion { get; init; }
}
