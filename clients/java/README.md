# Mirqab client for Java

A small Java 17 library that runs a [Mirqab](../../README.md) review from a Java application and gives
you the result as typed, immutable records.

It does not analyse anything itself. It starts the `mirqab` engine as a process
(`mirqab run --json …`), reads the one JSON document the engine prints
([`docs/review.schema.json`](../../docs/review.schema.json), schema version 1) and maps it to `Review`,
`Finding`, `Trial` and the other records. Its only runtime dependency is `jackson-databind`.

## Requirements

- Java 17 or newer.
- **The Mirqab engine, version 0.4.0 or newer, installed on the machine that runs your code**, with a
  configuration (`mirqab init`, or a config file plus `MIRQAB_*` environment variables):

  ```bash
  uv tool install mirqab      # or: pipx install mirqab
  ```

  If you prefer not to install it, set the command to `uvx mirqab` (see below).

## Usage

```java
import io.github.alialhawas.mirqab.*;
import java.nio.file.Path;

MirqabOptions options = MirqabOptions.builder()
        .command("uvx", "mirqab")                         // default: "mirqab" on the PATH
        .configPath(Path.of("/etc/mirqab/config.toml"))
        .environment("MIRQAB_METABASE_API_KEY", System.getenv("METABASE_KEY"))
        .llm(false)
        .build();

Review review = new MirqabClient().run(options);         // a dry run: nothing is posted to Slack
for (Finding f : review.findings()) {
    System.out.printf("%d. %s: %.1f%% of database time, %s%n", f.rank(), f.label(), f.sharePct(), f.headline());
    if (f.trial() != null && f.trial().status() == TrialStatus.CONFIRMED) {
        System.out.println("   confirmed on staging: " + f.candidateIndex());
    }
}
```

If you already have a document (for example from a scheduled `mirqab run --json > review.json`), read
it with `MirqabClient.parse(String)` or `MirqabClient.parse(InputStream)`.

## Options

`MirqabOptions.builder()` sets these; every one is optional. The client always passes `run --json`.

| Builder method | Default | Engine flag |
|---|---|---|
| `command(String...)` / `command(List)` | `["mirqab"]` | the program and leading arguments, e.g. `["uvx", "mirqab"]` or a full path |
| `configPath(Path)` | engine default (`~/.config/mirqab/config.toml`) | `--config` |
| `statePath(Path)` | engine default (`~/.local/state/mirqab/state.db`) | `--state` |
| `periodDays(Integer)` | the configured period | `--period-days` |
| `postToSlack(boolean)` | `false` | `false` passes `--dry-run` (or `--no-slack` with `storeReview`); `true` lets the engine post, which also stores the review |
| `storeReview(boolean)` | `false` | `true` passes `--no-slack`: run and store the review without posting; no effect with `postToSlack` |
| `trial(Boolean)` | `null`: the engine decides (it skips trials in a dry run) | `true` → `--trial`, `false` → `--no-trial` |
| `llm(boolean)` | `true` | `false` passes `--no-llm` |
| `hypothetical(boolean)` | `true` (as configured) | `false` passes `--no-hypothetical` (engine 0.5.0 or newer) |
| `reportPath(Path)` | `mirqab-YYYY-MM-DD.md` in the working directory | `--output` |
| `timeout(Duration)` | 15 minutes | the process tree is stopped when it runs longer |
| `stopGracePeriod(Duration)` | 60 seconds | how long the engine may clean up after the timeout or an interrupt before it is killed |
| `environment(Map)` / `environment(name, value)` | none | added to the inherited environment; use it for secrets such as `MIRQAB_METABASE_API_KEY`, `MIRQAB_POSTGRES_DSN`, `MIRQAB_SLACK_TOKEN`, `MIRQAB_LLM_API_KEY`, `MIRQAB_TRIAL_DSN` |
| `workingDirectory(Path)` | this process's | where relative paths and the default report land |

The values in `environment` never appear in exception messages or in `MirqabOptions.toString()`.
`MirqabOptions.commandLine()` returns the exact command line the client will start. The client also sets
`PYTHONIOENCODING=utf-8` unless your environment already sets it, so non-ASCII text survives on any locale.

## The result

`Review` mirrors the JSON document field by field, in camelCase (`share_pct` → `sharePct()`; `new` is
`isNew()` and `short` is `shortSentence()`). Timestamps
are `Instant`, nullable numbers are boxed (`Double`, `Long`), everything else that may be absent is
`null` (for example `period()` and `llm()` on a review that stopped early, `Finding.trial()` when no
candidate was tried), and every list is immutable and never `null`.

`Trial.status()` is a `TrialStatus`: `CONFIRMED`, `USED_SMALL_GAIN`, `NOT_USED`, `ALREADY_PRESENT`,
`UNTESTED`, or `UNKNOWN` for a value a newer engine may add. Unknown JSON properties are ignored, so a
newer engine that adds fields keeps working; a document whose `schema` is not `1` is rejected.

`followups()` says what happened to the previous review's findings ("Since the last review"). Each `Followup` has a
`FollowupStatus` (`APPLIED`, `DECLINED`, `IN_PROGRESS`, `STOPPED`, `OPEN`), a `Followup.Result` (`IMPROVED`,
`WORSE`, `MIXED`, `TOO_EARLY`, `NO_CLEAR_CHANGE`, or `null` when the statement no longer runs), the per-call numbers `before()` and
`after()`, `readMsSavedPerDay()` and `writeMsAddedPerDay()` for an applied index, the recorded `decision()`, `notes()`,
and `revertSql()` when Mirqab suggests dropping an applied index again. Unknown
values map to `UNKNOWN`.

Follow-ups need a stored review. The default options make a dry run, which stores none, so `followups()` stays empty
unless something else writes the same state database. Use `storeReview(true)` to keep history without Slack, or
`postToSlack(true)` to post as well. Neither is a dry run, so a configured staging trial then runs unless you set
`trial(false)`.

`Finding.measured()` is one measured run of the statement on the reviewed database (`MeasuredRun.Status`: `MEASURED`,
`SKIPPED`, `FAILED`, or `UNKNOWN`). Check `measured().candidateSupported()` before proposing `candidateIndex()`: `false`
means the measured plan does not use the access path the candidate rests on. `Finding.decision()` is the decision the
team recorded, `Finding.rewrite()` is set when the fix is rewriting the statement, `Finding.attempts()` lists automatic
attempts that opened no pull request, and `Finding.indexEvidence()` holds the paired staging measurements of the
optional probe. `slack().channelId()`, `threadTs()`, `attached()` and `notAttached()` say where the review was posted.
Documents of older engines give `null` or an empty list for these.

`Finding.hypothetical()` says what the reviewed database's own planner did with the candidate index created as a
hypopg hypothetical index (`null` when the finding has no candidate): a `HypotheticalStatus` (`WOULD_USE`,
`WOULD_NOT_USE`, `UNTESTED`, `NOT_RUN`, or `UNKNOWN`), `reason()`, the estimated `costBefore()` and `costAfter()`,
`indexBytes()` and `planNode()`. `Review.hypopg()` holds the installed and available hypopg versions, whether the
review `used()` it, a `note()` when it did not, and a `suggestion()` when hypopg is missing or older than 1.4.0.

`Hygiene.UnusedIndex.hideCheck()` and `Hygiene.DuplicateIndex.hideCheck()` say what the planner does with the index
hidden in Mirqab's session: a `HideCheckStatus` (`SAFE_TO_DROP`, `KEEP`, `NOT_USED`, `UNTESTED`, `NOT_RUN`, or
`UNKNOWN`), `reason()` and `statements()` (each with `queryid()`, `rolname()`, `label()`, `outcome()`, `usesAfter()`,
`nodeAfter()`, `costBefore()`, `costAfter()`, `reason()`). A document without `hypopg.suggestion` or `hide_check`
gives `null`.

`Finding.statistics()` is a `CREATE STATISTICS` candidate (`sql()`, `schema()`, `table()`, `columns()`,
`estimatedRows()`, `otherStatements()`) with its staging `trial()` (a `StatisticsTrialStatus`, estimates and actual
rows before and after, `planChanged()`, blocks and time). `Hygiene.usageWindow()` says how long the index usage counts
cover (`UsageWindowKind`). Documents of older engines give `null` for both and 0 for `TrialSummary.statistics()` and
`statisticsTested()`.

Each suggestion carries what it is expected to save on production, as a `Projection` (`kind()`, `shareSavedPct()`,
`hoursPerDaySaved()`, `ceiling()`, `basis()`, `confidence()`, blocks per call and rows before and after, `reason()`,
`counted()`, `sentence()`): `Finding.indexProjection()`, `Statistics.projection()` and `Finding.option()` (a code or schema change,
with its ceiling). `Review.projection()` is the total if every suggestion is applied, and
`StatisticsTrial.dependencies()` the dependency degrees the trial measured. Documents of older engines give `null` for
these and an empty `dependencies()`.

A document from an older 0.4.x engine that does not write these fields still parses: `followups()` is empty,
`hypopg()` and `Finding.hypothetical()` are `null`, and a follow-up without `notes`, `read_ms_saved_per_day` or
`write_ms_added_per_day` gets an empty list or `null`.

## Errors

Every failure is an unchecked `MirqabException` or one of its subclasses:

| Exception | When |
|---|---|
| `EngineStartException` | the engine could not be started (not installed, not on the `PATH`); the message says how to install it |
| `EngineErrorException` | the engine printed `{"schema": 1, "error": "…"}`: configuration, connection or read-only check failed. `engineMessage()`, `exitCode()` |
| `EngineFailedException` | the engine exited without a usable document (a crash, an engine older than 0.4.0 without `--json`, invalid output). `exitCode()`, `stderrTail()` (the last 20 lines of stderr, also in the message) |
| `EngineTimeoutException` | the run took longer than `timeout`; the engine and its child processes were stopped (SIGTERM, then a forced kill after `stopGracePeriod`) |
| `UnsupportedSchemaException` | the document's `schema` is missing or not `1`; use a client version that matches the engine |
| `MirqabException` | a document given to `parse` is not JSON or lacks a required field; the working directory does not exist; the calling thread was interrupted |

A run that times out can take `stopGracePeriod` longer than `timeout`. A staging trial needs the grace period to drop its
index; without it a `mirqab_trial_*` index can stay on the staging database until the next trial. On Windows the engine
is killed at once. One trial index build alone may take 10 minutes, so raise `timeout` when trials run.

When the engine exits with a non-zero code but still prints a complete review, as it does when posting
to Slack fails, `run` returns the review. Check `review.slack().error()`:

```java
Review review = client.run(MirqabOptions.builder().postToSlack(true).build());
if (review.slack().error() != null) {
    log.warn("Mirqab review not posted: {}", review.slack().error());
}
```

The engine's stdout and stderr are read concurrently, so a chatty engine cannot block. Stderr (progress,
dry-run preview) is not forwarded; only its last lines are kept for error messages.

## Build and test

The Maven Wrapper is included; no Maven installation is needed (it downloads Maven 3.9.9 on first use).

```bash
cd clients/java
./mvnw -q test          # unit tests; the process tests use a fake engine script and are skipped on Windows
./mvnw -q package       # target/mirqab-client-0.10.0.jar
./mvnw -q install       # into ~/.m2, to use it from another local project
```

The tests read the shared example documents in [`../fixtures/`](../fixtures), which the engine's own
test suite keeps in sync with the schema. `SchemaTest` compares the records with `docs/review.schema.json` and fails
when a property has no counterpart.

## Dependency

```xml
<dependency>
    <groupId>io.github.alialhawas</groupId>
    <artifactId>mirqab-client</artifactId>
    <version>0.10.0</version>
</dependency>
```

Until a version is on Maven Central, run `./mvnw -q install` first so the dependency resolves from your
local repository.

## Releasing

Releases go to Maven Central through the [Central Publisher Portal](https://central.sonatype.com). The
`release` profile adds the sources and Javadoc jars, signs every artifact with GPG and uploads the bundle
with `central-publishing-maven-plugin`. Automatic publishing is off: an upload waits in the Portal until
someone presses **Publish**. The default build never needs GPG.

One-time set-up for a maintainer:

1. Sign in to the Portal with an account whose verified namespace covers `io.github.alialhawas`, then
   generate a user token (Account → Generate User Token).
2. Put the token in `~/.m2/settings.xml` under the server id `central`:

   ```xml
   <settings>
     <servers>
       <server>
         <id>central</id>
         <username><!-- token username --></username>
         <password><!-- token password --></password>
       </server>
     </servers>
   </settings>
   ```

3. Have a GPG key for signing and publish its public key to a key server, as described in
   [Central's GPG guide](https://central.sonatype.org/publish/requirements/gpg/).

Each release (set `<version>` in `pom.xml` first; it must not end in `-SNAPSHOT`):

```bash
cd clients/java
./mvnw -Prelease -Dgpg.skip=true verify    # optional dry run: builds all three jars, signs and uploads nothing
export MAVEN_GPG_PASSPHRASE='…'            # gpg runs with loopback pinentry; omit for a key without a passphrase
./mvnw -Prelease deploy                    # builds, tests, signs, uploads and waits for validation
```

Then open <https://central.sonatype.com/publishing/deployments>, check the validated deployment and press
**Publish** (or **Drop** to discard it). Published versions cannot be changed or removed.

## License

MIT, like the rest of Mirqab: see [LICENSE](../../LICENSE).
