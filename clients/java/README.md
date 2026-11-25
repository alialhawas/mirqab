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
| `postToSlack(boolean)` | `false` | `false` passes `--dry-run` (nothing is sent) |
| `trial(Boolean)` | `null`: the engine decides (it skips trials in a dry run) | `true` → `--trial`, `false` → `--no-trial` |
| `llm(boolean)` | `true` | `false` passes `--no-llm` |
| `reportPath(Path)` | `mirqab-YYYY-MM-DD.md` in the working directory | `--output` |
| `timeout(Duration)` | 15 minutes | the process tree is stopped when it runs longer |
| `environment(Map)` / `environment(name, value)` | none | added to the inherited environment; use it for secrets such as `MIRQAB_METABASE_API_KEY`, `MIRQAB_POSTGRES_DSN`, `MIRQAB_SLACK_TOKEN`, `MIRQAB_LLM_API_KEY`, `MIRQAB_TRIAL_DSN` |
| `workingDirectory(Path)` | this process's | where relative paths and the default report land |

The values in `environment` never appear in exception messages or in `MirqabOptions.toString()`.
`MirqabOptions.commandLine()` returns the exact command line the client will start. The client also sets
`PYTHONIOENCODING=utf-8` unless your environment already sets it, so non-ASCII text survives on any locale.

## The result

`Review` mirrors the JSON document field by field, in camelCase (`share_pct` → `sharePct()`). Timestamps
are `Instant`, nullable numbers are boxed (`Double`, `Long`), everything else that may be absent is
`null` (for example `period()` and `llm()` on a review that stopped early, `Finding.trial()` when no
candidate was tried), and every list is immutable and never `null`.

`Trial.status()` is a `TrialStatus`: `CONFIRMED`, `USED_SMALL_GAIN`, `NOT_USED`, `ALREADY_PRESENT`,
`UNTESTED`, or `UNKNOWN` for a value a newer engine may add. Unknown JSON properties are ignored, so a
newer engine that adds fields keeps working; a document whose `schema` is not `1` is rejected.

## Errors

Every failure is an unchecked `MirqabException` or one of its subclasses:

| Exception | When |
|---|---|
| `EngineStartException` | the engine could not be started (not installed, not on the `PATH`); the message says how to install it |
| `EngineErrorException` | the engine printed `{"schema": 1, "error": "…"}`: configuration, connection or read-only check failed. `engineMessage()`, `exitCode()` |
| `EngineFailedException` | the engine exited without a usable document (a crash, an engine older than 0.4.0 without `--json`, invalid output). `exitCode()`, `stderrTail()` (the last 20 lines of stderr, also in the message) |
| `EngineTimeoutException` | the run took longer than `timeout`; the engine and its child processes were stopped (SIGTERM, then a forced kill after 10 seconds) |
| `UnsupportedSchemaException` | the document's `schema` is missing or not `1`; use a client version that matches the engine |
| `MirqabException` | a document given to `parse` is not JSON or lacks a required field; the working directory does not exist; the calling thread was interrupted |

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
./mvnw -q package       # target/mirqab-client-0.4.0.jar
./mvnw -q install       # into ~/.m2, to use it from another local project
```

The tests read the shared example documents in [`../fixtures/`](../fixtures), which the engine's own
test suite keeps in sync with the schema.

## Availability

The library is **not published to Maven Central yet**. Build it from source and install it into your local
repository, then depend on:

```xml
<dependency>
    <groupId>io.github.alialhawas</groupId>
    <artifactId>mirqab-client</artifactId>
    <version>0.4.0</version>
</dependency>
```

## License

MIT, like the rest of Mirqab: see [LICENSE](../../LICENSE).
