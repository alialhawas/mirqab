using System.Text.Json.Serialization;
using Mirqab.Client.Serialization;

namespace Mirqab.Client;

/// <summary>Since the last review: what happened in production to one finding of the previous stored review.</summary>
public sealed record Followup
{
    /// <summary>The finding's label in the previous review.</summary>
    public required string Label { get; init; }

    /// <summary>The <c>pg_stat_statements</c> query id, as a string (JSON <c>queryid</c>).</summary>
    [JsonPropertyName("queryid")]
    public required string QueryId { get; init; }

    /// <summary>The finding's rank in the previous review.</summary>
    public required int PreviousRank { get; init; }

    /// <summary>When the previous review was made (UTC).</summary>
    public required DateTimeOffset PreviousReviewAt { get; init; }

    /// <summary>
    /// The statement's rank in this review; <c>null</c> when it is no longer among the findings, and in documents of
    /// older engines.
    /// </summary>
    public int? CurrentRank { get; init; }

    /// <summary>What happened to the finding.</summary>
    public required FollowupStatus Status { get; init; }

    /// <summary>
    /// The equivalent index that now exists and did not at the previous review (set with
    /// <see cref="FollowupStatus.Applied"/>), or <c>null</c>.
    /// </summary>
    public required string? Index { get; init; }

    /// <summary>The decision recorded with <c>mirqab decide</c>, or <c>null</c>.</summary>
    public required Decision? Decision { get; init; }

    /// <summary>How the per-call numbers moved, or <c>null</c> when the statement no longer runs.</summary>
    public required FollowupResult? Result { get; init; }

    /// <summary>The previous review's numbers.</summary>
    public required PerCall? Before { get; init; }

    /// <summary>The numbers since <see cref="AfterSince"/>, or <c>null</c> when the statement no longer runs.</summary>
    public required PerCall? After { get; init; }

    /// <summary>
    /// Start of the window <see cref="After"/> covers: the end of the previous review's period when a snapshot from
    /// then counts from the same reset, else the start of this period; <c>null</c> in documents of older engines.
    /// </summary>
    public DateTimeOffset? AfterSince { get; init; }

    /// <summary><c>true</c> when the other writes on the indexed table got slower.</summary>
    public required bool WritesSlower { get; init; }

    /// <summary>
    /// With <see cref="FollowupStatus.Applied"/> and the statement running: milliseconds per day the statement's
    /// reads saved (negative when it got slower); otherwise <c>null</c>.
    /// </summary>
    public double? ReadMsSavedPerDay { get; init; }

    /// <summary>
    /// With <see cref="FollowupStatus.Applied"/>: milliseconds per day the other writes on the table added, at the
    /// earlier call rates; <c>null</c> when no other write ran in both periods.
    /// </summary>
    public double? WriteMsAddedPerDay { get; init; }

    /// <summary>
    /// The <c>DROP INDEX CONCURRENTLY</c> statement suggested when an applied index made the statement worse, or slowed
    /// the writes by more time per day than the reads saved; otherwise <c>null</c>. Mirqab never runs it.
    /// </summary>
    public required string? RevertSql { get; init; }

    /// <summary>Remarks, for example that an equivalent index already existed at the previous review.</summary>
    public IReadOnlyList<string> Notes { get => _notes; init => _notes = value ?? []; }

    // The source generator assigns null to an absent init-only property, overwriting an initializer.
    private readonly IReadOnlyList<string> _notes = [];

    /// <summary><c>true</c> when Mirqab suggests dropping the applied index again; see <see cref="RevertSql"/>.</summary>
    [JsonIgnore]
    public bool RevertSuggested => RevertSql is not null;
}

/// <summary>A decision recorded with <c>mirqab decide</c>.</summary>
public sealed record Decision
{
    /// <summary>Declined, or a pull request in progress.</summary>
    public required DecisionKind Kind { get; init; }

    /// <summary>The reason (with <see cref="DecisionKind.Declined"/>), or <c>null</c>.</summary>
    public required string? Reason { get; init; }

    /// <summary>The pull request (with <see cref="DecisionKind.PullRequest"/>), or <c>null</c>.</summary>
    public required string? PrUrl { get; init; }

    /// <summary>When it was recorded, or <c>null</c> (also in documents of older engines).</summary>
    public DateTimeOffset? DecidedAt { get; init; }
}

/// <summary>Per-call numbers of a statement in one period.</summary>
public sealed record PerCall
{
    /// <summary>Mean time per call in milliseconds.</summary>
    public required double MeanMs { get; init; }

    /// <summary>Shared blocks read per call.</summary>
    public required double BlocksPerCall { get; init; }
}

/// <summary>What happened to a finding of the previous review.</summary>
[JsonConverter(typeof(FollowupStatusConverter))]
public enum FollowupStatus
{
    /// <summary>A value this version of the library does not know (a newer engine may add statuses).</summary>
    Unknown = 0,

    /// <summary>An index equivalent to the candidate exists now and did not at the previous review (<c>applied</c>).</summary>
    Applied,

    /// <summary>A recorded decision says it will not be changed (<c>declined</c>).</summary>
    Declined,

    /// <summary>A recorded pull request makes the change and the index is not there yet (<c>in_progress</c>).</summary>
    InProgress,

    /// <summary>The statement no longer runs; its replacement cannot be matched automatically (<c>stopped</c>).</summary>
    Stopped,

    /// <summary>None of the above (<c>open</c>).</summary>
    Open,
}

/// <summary>How a statement's per-call numbers moved between the previous review's period and this one.</summary>
[JsonConverter(typeof(FollowupResultConverter))]
public enum FollowupResult
{
    /// <summary>A value this version of the library does not know.</summary>
    Unknown = 0,

    /// <summary>Blocks or time per call fell by at least half, and neither rose by a quarter (<c>improved</c>).</summary>
    Improved,

    /// <summary>
    /// Blocks or time per call rose by at least a quarter and by a minimum amount, and the other did not fall by a
    /// quarter (<c>worse</c>).
    /// </summary>
    Worse,

    /// <summary>One of blocks or time per call got worse while the other fell by at least a quarter (<c>mixed</c>).</summary>
    Mixed,

    /// <summary>This period has less than three days of data for the statement, so the numbers are not judged (<c>too_early</c>).</summary>
    TooEarly,

    /// <summary>Neither (<c>no_clear_change</c>).</summary>
    NoClearChange,
}

/// <summary>The kind of a recorded decision.</summary>
[JsonConverter(typeof(DecisionKindConverter))]
public enum DecisionKind
{
    /// <summary>A value this version of the library does not know.</summary>
    Unknown = 0,

    /// <summary>It will not be changed (<c>declined</c>).</summary>
    Declined,

    /// <summary>A pull request makes the change (<c>pr</c>).</summary>
    PullRequest,
}
