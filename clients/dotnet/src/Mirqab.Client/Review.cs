using System.Text.Json.Serialization;

namespace Mirqab.Client;

/// <summary>
/// One Mirqab review: the document <c>mirqab run --json</c> prints (schema version 1,
/// <c>docs/review.schema.json</c> in the Mirqab repository).
/// </summary>
public sealed record Review
{
    /// <summary>The document schema version. Always 1 for a document this library accepts.</summary>
    public required int Schema { get; init; }

    /// <summary>The version of the Mirqab engine that produced the review.</summary>
    public required string MirqabVersion { get; init; }

    /// <summary>The reviewed database name.</summary>
    public required string Database { get; init; }

    /// <summary>The reviewed source, without credentials.</summary>
    public required string Source { get; init; }

    /// <summary>The PostgreSQL server version.</summary>
    public required string ServerVersion { get; init; }

    /// <summary>When the review was made (UTC).</summary>
    public required DateTimeOffset GeneratedAt { get; init; }

    /// <summary>Why the review stopped early (for example <c>pg_stat_statements</c> is missing), or <c>null</c>.</summary>
    public required string? Stopped { get; init; }

    /// <summary><c>true</c> when the review stopped early; see <see cref="Stopped"/>.</summary>
    [JsonIgnore]
    public bool IsStopped => Stopped is not null;

    /// <summary>The reviewed window, or <c>null</c> when the review stopped early.</summary>
    public required Period? Period { get; init; }

    /// <summary>The findings' share of the reviewed roles' time, 0 to 100.</summary>
    public required double CoveredSharePct { get; init; }

    /// <summary>
    /// The expected saving if every suggestion is applied, or <c>null</c> (a stopped review, or a document of an
    /// older engine).
    /// </summary>
    public ProjectionTotal? Projection { get; init; }

    /// <summary>Notes about the run (first run, missing privileges, findings without a plan, …).</summary>
    public required IReadOnlyList<string> Notes { get; init; }

    /// <summary>The roles that were reviewed and the ones that were left out.</summary>
    public required Roles Roles { get; init; }

    /// <summary>The thresholds a statement had to pass to become a finding.</summary>
    public required Thresholds Thresholds { get; init; }

    /// <summary>The findings, ordered by <see cref="Finding.Rank"/>.</summary>
    public required IReadOnlyList<Finding> Findings { get; init; }

    /// <summary>Statements that stopped running since the previous reading.</summary>
    public required IReadOnlyList<InactiveStatement> Inactive { get; init; }

    /// <summary>The reading the inactive check compared with, or <c>null</c>.</summary>
    public required DateTimeOffset? PreviousReading { get; init; }

    /// <summary>Since the last review: what happened to the previous stored review's findings. Empty on the first review.</summary>
    public IReadOnlyList<Followup> Followups { get => _followups; init => _followups = value ?? []; }

    // The source generator assigns null to an absent init-only property, overwriting an initializer.
    private readonly IReadOnlyList<Followup> _followups = [];

    /// <summary>Index clean-up: unused, duplicate and invalid indexes, and foreign keys without an index.</summary>
    public required Hygiene Hygiene { get; init; }

    /// <summary>Database users outside the reviewed roles, with their heaviest statements.</summary>
    public required IReadOnlyList<OtherUser> OtherUsers { get; init; }

    /// <summary>Whether the reviewed database has hypopg and whether the review used it, or <c>null</c> when the review stopped early.</summary>
    public Hypopg? Hypopg { get; init; }

    /// <summary>The LLM that wrote the plain-language explanations, or <c>null</c> when none was used.</summary>
    public required LlmInfo? Llm { get; init; }

    /// <summary>The staging trial summary, or <c>null</c> when no trial was configured.</summary>
    public required TrialSummary? Trial { get; init; }

    /// <summary>What happened when the review was posted to Slack.</summary>
    public required SlackDelivery Slack { get; init; }

    /// <summary>The Markdown report this run wrote, or <c>null</c>.</summary>
    public required string? ReportPath { get; init; }
}

/// <summary>The window a review covers.</summary>
public sealed record Period
{
    /// <summary>Start of the window (UTC).</summary>
    public required DateTimeOffset Start { get; init; }

    /// <summary>End of the window (UTC).</summary>
    public required DateTimeOffset End { get; init; }

    /// <summary>Length of the window in days; may be fractional.</summary>
    public required double Days { get; init; }

    /// <summary><c>true</c> when there was no earlier snapshot and the figures cover the time since the last statistics reset.</summary>
    public required bool FirstRun { get; init; }
}

/// <summary>The roles a review looked at.</summary>
public sealed record Roles
{
    /// <summary>The roles whose statements were reviewed.</summary>
    public required IReadOnlyList<string> Reviewed { get; init; }

    /// <summary><c>true</c> when Mirqab picked the application roles itself.</summary>
    public required bool AutoSelected { get; init; }

    /// <summary>Roles that were left out, with the reason.</summary>
    public required IReadOnlyList<IgnoredRole> Ignored { get; init; }
}

/// <summary>A role that was not reviewed.</summary>
public sealed record IgnoredRole
{
    /// <summary>The role name.</summary>
    public required string Role { get; init; }

    /// <summary>Why it was left out.</summary>
    public required string Reason { get; init; }
}

/// <summary>The thresholds a statement had to pass to become a finding.</summary>
public sealed record Thresholds
{
    /// <summary>Minimum calls in the period.</summary>
    public required long MinCalls { get; init; }

    /// <summary>Minimum share of the reviewed roles' time, 0 to 100.</summary>
    public required double MinSharePct { get; init; }
}

/// <summary>A statement that took a share of the time before but no longer runs.</summary>
public sealed record InactiveStatement
{
    /// <summary>The statement label.</summary>
    public required string Label { get; init; }

    /// <summary>Its share of the time in the previous reading, 0 to 100.</summary>
    public required double SharePct { get; init; }

    /// <summary>Calls per day in the previous reading.</summary>
    public required double CallsPerDay { get; init; }

    /// <summary>The calls expected in this period at the previous rate.</summary>
    public required double ExpectedCalls { get; init; }
}

/// <summary>A database user outside the reviewed roles.</summary>
public sealed record OtherUser
{
    /// <summary>The role name.</summary>
    public required string Role { get; init; }

    /// <summary>Share of all database time in the period, 0 to 100.</summary>
    public required double SharePct { get; init; }

    /// <summary>Database time used in the period, in hours.</summary>
    public required double Hours { get; init; }

    /// <summary>Number of slow statements.</summary>
    public required long SlowStatements { get; init; }

    /// <summary>The heaviest statements of this user.</summary>
    public required IReadOnlyList<HeavyStatement> Heaviest { get; init; }
}

/// <summary>One of another user's heaviest statements.</summary>
public sealed record HeavyStatement
{
    /// <summary>The statement text as <c>pg_stat_statements</c> stores it.</summary>
    public required string Statement { get; init; }

    /// <summary>Calls in the period.</summary>
    public required long Calls { get; init; }

    /// <summary>Mean time per call in milliseconds.</summary>
    public required double MeanMs { get; init; }

    /// <summary>Blocks read per call.</summary>
    public required double BlocksPerCall { get; init; }
}

/// <summary>The LLM that wrote the plain-language explanations.</summary>
public sealed record LlmInfo
{
    /// <summary>The model id.</summary>
    public required string Model { get; init; }

    /// <summary>The overview paragraph, or <c>null</c>.</summary>
    public required string? Overview { get; init; }
}

/// <summary>The staging trial as a whole.</summary>
public sealed record TrialSummary
{
    /// <summary>The trial database name, or <c>null</c>.</summary>
    public required string? Database { get; init; }

    /// <summary>The trial host, or <c>null</c>.</summary>
    public required string? Host { get; init; }

    /// <summary>The trial role, or <c>null</c>.</summary>
    public required string? Role { get; init; }

    /// <summary>Number of candidate indexes tested.</summary>
    public required int Tested { get; init; }

    /// <summary>Number of candidate indexes the review proposed.</summary>
    public required int Candidates { get; init; }

    /// <summary>Number of statistics candidates tested (0 in documents of older engines).</summary>
    public int StatisticsTested { get; init; }

    /// <summary>Number of statistics candidates the review proposed (0 in documents of older engines).</summary>
    public int Statistics { get; init; }

    /// <summary>Number of statistics candidates with different SQL (0 in documents of older engines).</summary>
    public int StatisticsDistinct { get; init; }

    /// <summary>Why the trial did not run, or <c>null</c> when it ran.</summary>
    public required string? Reason { get; init; }

    /// <summary>Warnings from the trial.</summary>
    public required IReadOnlyList<string> Warnings { get; init; }
}

/// <summary>What happened when the review was posted to Slack.</summary>
public sealed record SlackDelivery
{
    /// <summary><c>true</c> when the review was posted.</summary>
    public required bool Posted { get; init; }

    /// <summary>Number of Slack messages sent.</summary>
    public required int Messages { get; init; }

    /// <summary>Why posting failed, or <c>null</c>.</summary>
    public required string? Error { get; init; }

    /// <summary>
    /// The channel id the bot posted the summary to; <c>null</c> for a webhook, when nothing was posted, and in
    /// documents of older engines.
    /// </summary>
    public string? ChannelId { get; init; }

    /// <summary>
    /// The Slack timestamp of the bot's summary, the thread later replies go into; <c>null</c> for a webhook, when
    /// nothing was posted, and in documents of older engines.
    /// </summary>
    public string? ThreadTs { get; init; }

    /// <summary>The file names attached in the summary's thread, in order (empty in documents of older engines).</summary>
    public IReadOnlyList<string> Attached { get => _attached; init => _attached = value ?? []; }

    // The source generator assigns null to an absent init-only property, overwriting an initializer.
    private readonly IReadOnlyList<string> _attached = [];

    /// <summary>
    /// Why the files were not attached, or <c>null</c> when they were, when nothing was posted, and in documents of
    /// older engines.
    /// </summary>
    public string? NotAttached { get; init; }

    /// <inheritdoc />
    public bool Equals(SlackDelivery? other) =>
        other is not null && Posted == other.Posted && Messages == other.Messages && Error == other.Error
        && ChannelId == other.ChannelId && ThreadTs == other.ThreadTs && NotAttached == other.NotAttached
        && Attached.SequenceEqual(other.Attached);

    /// <inheritdoc />
    public override int GetHashCode() =>
        HashCode.Combine(Posted, Messages, Error, ChannelId, ThreadTs, NotAttached, Attached.Count);
}
