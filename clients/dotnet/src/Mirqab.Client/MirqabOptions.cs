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

    /// <summary>Post the review to Slack. Default <c>false</c>: the client passes <c>--dry-run</c>.</summary>
    public bool PostToSlack { get; init; }

    /// <summary>
    /// The staging trial: <c>null</c> uses the engine default (on when configured, off in a dry run),
    /// <c>true</c> passes <c>--trial</c>, <c>false</c> passes <c>--no-trial</c>.
    /// </summary>
    public bool? Trial { get; init; }

    /// <summary>Ask the configured LLM for plain-language explanations. Default <c>true</c>; <c>false</c> passes <c>--no-llm</c>.</summary>
    public bool Llm { get; init; } = true;

    /// <summary>The Markdown report path (<c>--output</c>). <c>null</c> writes <c>mirqab-YYYY-MM-DD.md</c> in the working directory.</summary>
    public string? ReportPath { get; init; }

    /// <summary>How long the run may take before its process tree is killed. Default 15 minutes; <see cref="System.Threading.Timeout.InfiniteTimeSpan"/> for none.</summary>
    public TimeSpan Timeout { get; init; } = TimeSpan.FromMinutes(15);

    /// <summary>
    /// Extra environment variables for the engine, for secrets such as <c>MIRQAB_METABASE_API_KEY</c>. A <c>null</c>
    /// value removes an inherited variable. Never logged and never included in exception messages.
    /// </summary>
    public IReadOnlyDictionary<string, string?>? Environment { get; init; }

    /// <summary>The engine's working directory. <c>null</c> uses the current directory.</summary>
    public string? WorkingDirectory { get; init; }
}
