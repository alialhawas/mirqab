# Mirqab.Client

A thin .NET client for [Mirqab](https://github.com/alialhawas/mirqab), the read-only PostgreSQL review
that reports slow statements, candidate indexes and index clean-up. It does not reimplement the
analysis: it starts the `mirqab` engine as a process (`mirqab run --json`), reads the one JSON document
the engine prints ([`docs/review.schema.json`](https://github.com/alialhawas/mirqab/blob/dev/docs/review.schema.json), schema version 1) and
returns it as typed records.

Targets `net8.0`; no dependencies beyond the base class library.

## Requirement

The Mirqab engine (Python, 0.4.0 or newer) must be installed on the machine that runs your code and
configured there (`mirqab init`, or a config file plus environment variables):

```bash
uv tool install mirqab      # or: pipx install mirqab
```

Or run it without installing by setting `Command = ["uvx", "mirqab"]`.

## Usage

```csharp
using Mirqab.Client;

var client = new MirqabClient();
var review = await client.RunAsync(new MirqabOptions
{
    ConfigPath = "/etc/mirqab/config.toml",
    Llm = false,
    Environment = new Dictionary<string, string?> { ["MIRQAB_METABASE_API_KEY"] = apiKey },
});

if (review.IsStopped) Console.WriteLine($"Stopped: {review.Stopped}");
foreach (var finding in review.Findings)
{
    Console.WriteLine($"{finding.Rank}. {finding.Label} {finding.SharePct:0}% {finding.CandidateIndex}");
    if (finding.Trial is { Status: TrialStatus.Confirmed } trial)
        Console.WriteLine($"   trial: {trial.BlocksBefore} -> {trial.BlocksAfter} blocks per call");
}
```

`MirqabClient.Parse(string)` and `MirqabClient.Parse(Stream)` read a document you already have, for
example one written by `mirqab run --json > review.json` in a scheduled job. `IMirqabClient` is the
interface to mock in your own tests.

## Options

| `MirqabOptions` property | Default | Engine flag / effect |
|---|---|---|
| `Command` | `["mirqab"]` | the program and leading arguments, e.g. `["uvx", "mirqab"]` or a full path |
| `ConfigPath` | engine default | `--config` |
| `StatePath` | engine default | `--state` |
| `PeriodDays` | configured period | `--period-days` (at least 1) |
| `PostToSlack` | `false` | `false` passes `--dry-run` (or `--no-slack` with `StoreReview`); `true` lets the engine post, which also stores the review |
| `StoreReview` | `false` | `true` → `--no-slack`: run and store the review without posting; no effect with `PostToSlack` |
| `Trial` | `null` (engine default) | `true` → `--trial`, `false` → `--no-trial` |
| `Llm` | `true` | `false` → `--no-llm` |
| `Hypothetical` | `true` (as configured) | `false` → `--no-hypothetical` (engine 0.5.0 or newer) |
| `ReportPath` | `mirqab-YYYY-MM-DD.md` | `--output` |
| `Timeout` | 15 minutes | the process tree is stopped when it runs longer |
| `StopGracePeriod` | 60 seconds | how long the engine may clean up after the timeout or a cancellation before it is killed |
| `Environment` | none | extra variables for the engine (secrets such as `MIRQAB_METABASE_API_KEY`); `null` removes one |
| `WorkingDirectory` | current directory | where the engine runs |

`--json` is always passed. Arguments go through `ProcessStartInfo.ArgumentList`, so paths with spaces
need no quoting. The client sets `PYTHONIOENCODING=utf-8` unless you set it, so non-ASCII text survives
on Windows.

## Errors

Everything except cancellation raises `MirqabException`; `Kind` says what happened:

| `Kind` | When |
|---|---|
| `EngineNotFound` | the command could not be started; the message says how to install Mirqab |
| `EngineError` | the engine printed `{"schema": 1, "error": "…"}` (configuration, connection, read-only check) |
| `EngineFailed` | non-zero exit without a parseable document; `StandardErrorTail` holds the last 20 stderr lines |
| `InvalidDocument` | the output is not a valid review (bad JSON, missing or mistyped field) |
| `UnsupportedSchema` | the document's `schema` is not 1 |
| `TimedOut` | `Timeout` elapsed; the process tree was stopped |

Cancelling the `CancellationToken` stops the process tree and throws `OperationCanceledException`. On Linux and macOS
a timeout or cancellation sends SIGTERM and kills what is still running after `StopGracePeriod`, so the call can take
that much longer. A staging trial needs the grace period to drop its index; without it a `mirqab_trial_*` index can
stay on the staging database until the next trial. On Windows the process tree is killed at once. One trial index build
alone may take 10 minutes, so raise `Timeout` when trials run.

When the engine exits non-zero but still prints a full review (for example the Slack post failed), the
review is returned; check `review.Slack.Error`. Exception messages never include the environment you pass.

Unknown JSON properties are ignored, so a newer engine that adds fields still parses. A trial status the
library does not know becomes `TrialStatus.Unknown`.

`review.Followups` says what happened to the previous review's findings ("Since the last review"). Each `Followup` has
a `FollowupStatus` (`Applied`, `Declined`, `InProgress`, `Stopped`, `Open`), a `FollowupResult?` (`Improved`,
`Worse`, `Mixed`, `TooEarly`, `NoClearChange`, or `null` when the statement no longer runs), the per-call numbers `Before` and `After`,
`ReadMsSavedPerDay` and `WriteMsAddedPerDay` for an applied index, the recorded `Decision`, `Notes`, and `RevertSql`
when Mirqab suggests dropping an applied index again. Unknown values become
`Unknown`.

Follow-ups need a stored review. The default options make a dry run, which stores none, so `Followups` stays empty
unless something else writes the same state database. Set `StoreReview = true` to keep history without Slack, or
`PostToSlack = true` to post as well. Neither is a dry run, so a configured staging trial then runs unless
`Trial = false`.

`Finding.Measured` is one measured run of the statement on the reviewed database (`MeasuredRunStatus`: `Measured`,
`Skipped`, `Failed`, or `Unknown`). Check `Measured.CandidateSupported` before proposing `CandidateIndex`: `false` means
the measured plan does not use the access path the candidate rests on. `Finding.Decision` is the decision the team
recorded, `Finding.Rewrite` is set when the fix is rewriting the statement, `Finding.Attempts` lists automatic attempts
that opened no pull request, and `Finding.IndexEvidence` holds the paired staging measurements of the optional probe.
`Slack.ChannelId`, `ThreadTs`, `Attached` and `NotAttached` say where the review was posted. Documents of older engines
give `null` or an empty list for these.

`Finding.Hypothetical` says what the reviewed database's own planner did with the candidate index created as a
hypopg hypothetical index (`null` when the finding has no candidate): a `HypotheticalStatus` (`WouldUse`,
`WouldNotUse`, `Untested`, `NotRun`, or `Unknown`), `Reason`, the estimated `CostBefore` and `CostAfter`,
`IndexBytes` and `PlanNode`. `review.Hypopg` holds the installed and available hypopg versions, whether the review
`Used` it, a `Note` when it did not, and a `Suggestion` when hypopg is missing or older than 1.4.0.

`UnusedIndex.HideCheck` and `DuplicateIndex.HideCheck` say what the planner does with the index hidden in Mirqab's
session: a `HideCheckStatus` (`SafeToDrop`, `Keep`, `NotUsed`, `Untested`, `NotRun`, or `Unknown`), `Reason` and
`Statements` (each with `QueryId`, `RolName`, `Label`, `Outcome`, `UsesAfter`, `NodeAfter`, `CostBefore`,
`CostAfter`, `Reason`). A document without `hypopg.suggestion` or `hide_check` gives `null`.

`Finding.Statistics` is a `CREATE STATISTICS` candidate (`Sql`, `Schema`, `Table`, `Columns`, `EstimatedRows`,
`OtherStatements`) with its staging `Trial` (`StatisticsTrialStatus`, estimates and actual rows before and after,
`PlanChanged`, blocks and time). `Hygiene.UsageWindow` says how long the index usage counts cover. Documents of
older engines give `null` for both and 0 for `TrialSummary.Statistics` and `StatisticsTested`.

Each suggestion carries what it is expected to save on production, as a `Projection` (`Kind`, `ShareSavedPct`,
`HoursPerDaySaved`, `Ceiling`, `Basis`, `Confidence`, blocks per call and rows before and after, `Reason`,
`Counted`, `Sentence`): `Finding.IndexProjection`, `Statistics.Projection` and `Finding.Option` (a code or schema change, with
its ceiling). `Review.Projection` is the total if every suggestion is applied, and `StatisticsTrial.Dependencies` the
dependency degrees the trial measured. Documents of older engines give `null` for these and an empty
`Dependencies`.

A document from an older 0.4.x engine that does not write these fields still parses: `Followups` is empty,
`Hypopg` and `Finding.Hypothetical` are `null`, and a follow-up without `notes`, `read_ms_saved_per_day` or
`write_ms_added_per_day` gets an empty list or `null`.

## Build, test, pack

From the repository root:

```bash
dotnet build clients/dotnet/Mirqab.Client.sln
dotnet test clients/dotnet/Mirqab.Client.sln
dotnet pack clients/dotnet/src/Mirqab.Client/Mirqab.Client.csproj -c Release   # → clients/dotnet/artifacts/
```

The tests parse the shared fixtures in `clients/fixtures/` and run a fake engine (a shell script) to
check the arguments, errors, timeout and cancellation. One test compares the types with
`docs/review.schema.json` and fails when a property has no counterpart; the fake-engine tests are skipped on Windows.
The test project targets `net9.0`.

## Status

Not published to NuGet yet. Build the package locally with `dotnet pack` and reference the `.nupkg`
from a local feed.

## License

MIT, see [LICENSE](https://github.com/alialhawas/mirqab/blob/dev/LICENSE).
