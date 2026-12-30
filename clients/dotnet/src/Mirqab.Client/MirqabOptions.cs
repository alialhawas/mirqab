namespace Mirqab.Client;

/// <summary>How to run one Mirqab review. Every property maps to a <c>mirqab run</c> flag or to the process.</summary>
public sealed class MirqabOptions
{
    /// <summary>
    /// The command that starts the engine, before the <c>run</c> argument. Default <c>["mirqab"]</c>; use for example
    /// <c>["uvx", "mirqab"]</c> or a full path.
    /// </summary>
    public IReadOnlyList<string> Command { get; init; } = ["mirqab"];

    /// <summary>The config file (<c>--config</c>). <c>null</c> uses the engine default or <c>MIRQAB_CONFIG</c>.</summary>
    public string? ConfigPath { get; init; }

    /// <summary>The state database (<c>--state</c>). <c>null</c> uses the engine default or <c>MIRQAB_STATE</c>.</summary>
    public string? StatePath { get; init; }

    /// <summary>The review window in days (<c>--period-days</c>, at least 1). <c>null</c> uses the configured period.</summary>
    public int? PeriodDays { get; init; }

    /// <summary>
    /// Post the review to Slack; the engine then also stores it. Default <c>false</c>: the client passes
    /// <c>--dry-run</c>, or <c>--no-slack</c> with <see cref="StoreReview"/>.
    /// </summary>
    public bool PostToSlack { get; init; }

    /// <summary>
    /// Store the review in the state database without posting it (<c>--no-slack</c>), so the next review can fill
    /// <see cref="Review.Followups"/>. Default <c>false</c>: a dry run stores no review. Makes no difference with
    /// <see cref="PostToSlack"/>, which always stores the review.
    /// </summary>
    public bool StoreReview { get; init; }

    /// <summary>
    /// The staging trial: <c>null</c> uses the engine default (on when configured, off in a dry run; so on with <see cref="StoreReview"/>),
    /// <c>true</c> passes <c>--trial</c>, <c>false</c> passes <c>--no-trial</c>.
    /// </summary>
    public bool? Trial { get; init; }

    /// <summary>Ask the configured LLM for plain-language explanations. Default <c>true</c>; <c>false</c> passes <c>--no-llm</c>.</summary>
    public bool Llm { get; init; } = true;

    /// <summary>
    /// Let the engine ask the reviewed database's planner about candidate indexes with hypopg, as configured. Default
    /// <c>true</c>; <c>false</c> passes <c>--no-hypothetical</c> (engine 0.5.0 or newer).
    /// </summary>
    public bool Hypothetical { get; init; } = true;

    /// <summary>The Markdown report path (<c>--output</c>). <c>null</c> writes <c>mirqab-YYYY-MM-DD.md</c> in the working directory.</summary>
    public string? ReportPath { get; init; }

    /// <summary>How long the run may take before its process tree is stopped; see <see cref="StopGracePeriod"/>. Default 15 minutes; <see cref="System.Threading.Timeout.InfiniteTimeSpan"/> for none.</summary>
    public TimeSpan Timeout { get; init; } = TimeSpan.FromMinutes(15);

    /// <summary>
    /// How long the engine may take to clean up after the timeout or a cancellation, before its process tree is killed.
    /// Default 60 seconds; <see cref="TimeSpan.Zero"/> kills it at once. On Linux and macOS the engine gets SIGTERM
    /// first and drops the index of a running staging trial; on Windows it is killed without a grace period.
    /// </summary>
    public TimeSpan StopGracePeriod { get; init; } = TimeSpan.FromSeconds(60);

    /// <summary>
    /// Extra environment variables for the engine, for secrets such as <c>MIRQAB_METABASE_API_KEY</c>. A <c>null</c>
    /// value removes an inherited variable. Never logged and never included in exception messages.
    /// </summary>
    public IReadOnlyDictionary<string, string?>? Environment { get; init; }

    /// <summary>The engine's working directory. <c>null</c> uses the current directory.</summary>
    public string? WorkingDirectory { get; init; }
}
