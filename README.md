<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/mirqab-logo-dark.svg">
    <img src="assets/mirqab-logo-light.svg" alt="Mirqab, a lookout for your database" width="360">
  </picture>
</p>

# Mirqab

Mirqab (مرقاب, a lookout post) keeps watch on your PostgreSQL database and reports where the time goes and what to
try, every two weeks, in Slack.

Mirqab reads `pg_stat_statements`, the table and index statistics and query plans. It works out which statements
cost your application the most database time, says *why* in plain sentences, and suggests a candidate index when
one is likely. It also reports index hygiene: unused, duplicate and invalid indexes, foreign keys without an index,
and vacuum state. Each review then follows up the previous one's findings: applied or not, and whether it helped.

The analysis is deterministic. An LLM is optional and only rewrites the findings in plain language from the
measurements Mirqab already took ([what is sent](https://github.com/alialhawas/mirqab/blob/dev/docs/setup.md#what-is-sent-to-the-llm)).
With `none`, nothing leaves your network except the Slack message and the two files attached to it.

## Example

The Slack summary. With a bot token, two HTML files follow in the thread: the slides, then the full report;
without the `files:write` scope, or with a webhook, each finding's detail follows as messages instead.

> **Mirqab review: shop** · 2026-11-08 to 2026-11-22 (14 days)\
> • 7 findings cover 98% of database time.\
> • Expected saving if all are applied: ~20% of database time, plus up to 16% from changes Mirqab cannot test.\
> • First run: totals since the pg_stat_statements reset.
>
> **1. UPDATE on sessions · 46%**\
> • **Problem:** Index scan reads 507 blocks per call to return 1 row.\
> • **Change:** add a partial index on sessions (ConnectionId).\
> • **Tests:** Staging: already has this index.
>
> **2. SELECT on orders · 20%**\
> • **Problem:** Scans all ~2.4M rows of orders: 25,000 blocks per call.\
> • **Change:** add an index on orders (customer_id, status).\
> • **Tests:** Production planner: would use it; staging: used, and it helps (5,200 → 24 blocks per call).\
> • **Expected saving:** ~20% of database time.
>
> …
>
> **Since the last review**\
> • UPDATE on sessions: index applied, worse: 20 → 36 ms per call; revert suggested.\
> • +2 more in the full report.
>
> **Indexes**\
> • Unused: 2 (350.0 MB)\
> • Duplicates: 1\
> • Invalid: 1\
> • Foreign keys without an index: 1\
> _In this thread: the slides and the full report, two HTML files to open in a browser._

The slides are a [Slideify](https://github.com/alialhawas/mirqab/blob/dev/docs/setup.md#the-slides) deck: where the
time goes, one slide per finding with its numbers drawn to scale and how it was tested, index hygiene, and what to do
first. The full report is one self-contained page (no scripts, no external requests, light and dark, printable to
PDF): a summary and contents, then each finding with its numbers, statement, plan and trial evidence, copyable DDL
and expected saving, and index hygiene as tables.

## Read-only by design

- Mirqab never writes to the database it reviews. It checks its role on every run and refuses to run if the role
  can write, create objects or own tables.
- Every query passes a guard: only `SELECT`, `WITH`, `EXPLAIN` and `SHOW`, one statement at a time, nothing that
  changes server state.
- `mirqab run` plans with `EXPLAIN` without `ANALYZE`, so by default the reviewed statements are never executed.
  `mirqab compare` runs a rewrite and its original once each on production, with `EXPLAIN (ANALYZE, BUFFERS)`, and
  `mirqab run` does the same once per finding when you turn on `[review] measure_findings` (off by default).
  Either runs only one plain `SELECT` that passes a separate guard, in a read-only transaction with a timeout, under
  a mean-time ceiling, and you can turn it off ([details](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md#the-one-place-mirqab-runs-a-statement-on-the-reviewed-database)).
- A direct connection also runs with `default_transaction_read_only = on` and a 60-second statement timeout.
- When hypopg is installed, Mirqab asks the production planner about each candidate with a hypothetical index, and
  about each duplicate and unused index by hiding it: both live only in Mirqab's session, affect only plain
  `EXPLAIN`, write nothing, and are undone right after. Mirqab never installs or updates hypopg; when it is missing,
  the report suggests it.
- The one opt-in exception is the staging trial: on a separately configured, non-production database, Mirqab
  creates and drops temporary `mirqab_trial_…` indexes and extended statistics objects to test its candidates, and
  runs `ANALYZE` on a table before and after a statistics test.

Full detail: [Read-only guarantee](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md).

## Set up

![Installing Mirqab, answering mirqab init, then check, snapshot, status, a dry run and schedule](media/setup.gif)

A real run against a throwaway database with invented shop data
([MP4](https://github.com/alialhawas/mirqab/blob/dev/media/setup.mp4),
[how it was recorded](https://github.com/alialhawas/mirqab/blob/dev/media/README.md)).

1. Install Mirqab.\
   `uv tool install mirqab`
2. Run it on its own the first time. It explains the path and offers to start `mirqab init`.\
   `mirqab`
3. Answer the wizard. Choose `postgres` and paste the DSN of a read-only role; `init` prints the SQL that creates
   one. Confirm the application roles it suggests, then choose Slack and an LLM (either can be `none`) and the
   review period. It writes `~/.config/mirqab/config.toml`.
4. Check the connection and the role's privileges.\
   `mirqab check`
5. Store today's counters, then see where you stand.\
   `mirqab snapshot` and `mirqab status`
6. Preview a review. Nothing is sent.\
   `mirqab run --dry-run`
7. Schedule the daily snapshot. This prints a cron line and a GitHub Actions workflow.\
   `mirqab schedule`

The recording answers `none` for Slack and the LLM and skips the staging trial. Every question is explained in
[Set-up](https://github.com/alialhawas/mirqab/blob/dev/docs/setup.md#mirqab-init).

## Quick start

```bash
uv tool install mirqab      # or: pipx install mirqab
mirqab init                 # database, Slack, LLM; writes ~/.config/mirqab/config.toml (0600)
mirqab run --dry-run        # prints the Slack messages, writes the .md report, slides and HTML report; sends nothing
mirqab run                  # collect, analyse, post
mirqab report review.json   # the slides and HTML report again from a saved `mirqab run --json`, no database
mirqab schedule             # prints a crontab and a GitHub Actions workflow
mirqab status               # what is set up, the snapshot history, and what to do next
```

To run without installing, prefix any command with `uvx`, for example `uvx mirqab init`. Run `mirqab` on its own
the first time, in a terminal, and it explains these steps and offers to start `mirqab init`.

The first full review needs `period_days` (14) days of daily snapshots; `mirqab status` shows how many are collected
and the date of the first full review, and exits 1 while anything required is missing.

`mirqab check` tests the connection, read-only access, Slack, LLM and staging trial settings; `mirqab snapshot`
stores the counters and should run daily. See [Set-up](https://github.com/alialhawas/mirqab/blob/dev/docs/setup.md).

## Requirements

- PostgreSQL 13 or newer with `pg_stat_statements`; 16+ gives the best plans.
- `track_io_timing = on` is recommended.
- Python 3.11+.
- A read-only role, or a Metabase API key with native query (SQL) access
  ([role SQL](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md#read-only-check)).

## What a finding says

| Diagnosis | Meaning |
|---|---|
| `lock_wait` | the write waits on locks; an index will not help |
| `repeated_subquery` | the plan runs the same lookup several times; rewrite the query |
| `seq_scan_big_table` | a sequential scan on a big table; candidate index on the filter columns |
| `index_then_filter` | an index scan reads many blocks per row returned; candidate partial or composite index |
| `join_then_filter` | a join filters after a row-by-row lookup; no single-table index resolves it |
| `sort_before_limit` | sorts all matching rows to return a few |
| `high_frequency` | cheap per call but ≥ 50,000 calls/day; reduce the calls |
| `heavy_read` | ≥ 1,000 blocks per call and no pattern matched; run `EXPLAIN (ANALYZE, BUFFERS)` yourself |
| `review_manually` | listed for its share of time only |

With `[review] measure_findings = "unexplained"` (or `"all"`), Mirqab runs that `EXPLAIN (ANALYZE, BUFFERS)` for
you, once per finding with values sampled from production's statistics, and shows where the blocks go
([measured runs](https://github.com/alialhawas/mirqab/blob/dev/docs/how-it-works.md#measured-runs)).

When the fix is a rewrite rather than an index (`repeated_subquery`, and `join_then_filter` when the filter is
selective), check the rewritten query with
[`mirqab compare`](https://github.com/alialhawas/mirqab/blob/dev/docs/compare.md) before it ships.

A candidate index is a candidate: test it before applying. The
[staging trial](https://github.com/alialhawas/mirqab/blob/dev/docs/staging-trial.md) does the first part of that test.
Thresholds and what each candidate touches: [What a finding says](https://github.com/alialhawas/mirqab/blob/dev/docs/how-it-works.md#what-a-finding-says).

## Documentation

- [Set-up](https://github.com/alialhawas/mirqab/blob/dev/docs/setup.md): requirements, `mirqab init`, secrets, settings, Slack, and what is sent to the LLM.
- [Read-only guarantee](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md): the query guard, the read-only check, the reader role and Metabase access.
- [How it works](https://github.com/alialhawas/mirqab/blob/dev/docs/how-it-works.md): the two-week window, application roles, plans, diagnoses, endpoint names and limitations.
- [Staging trial](https://github.com/alialhawas/mirqab/blob/dev/docs/staging-trial.md): testing candidate indexes on a non-production database.
- [Checking a rewrite](https://github.com/alialhawas/mirqab/blob/dev/docs/compare.md): `mirqab compare` checks that a rewritten query gives the same answer, reads less on staging, and how production plans and runs it.
- [Reading and optimizing a slow query](https://github.com/alialhawas/mirqab/blob/dev/docs/optimizing-queries.md): how to read the numbers and the plan, what to change first, and how to verify on production.
- [JSON output and Python library](https://github.com/alialhawas/mirqab/blob/dev/docs/json-and-library.md): `mirqab run --json`, its fields, and `import mirqab`.
- [Development](https://github.com/alialhawas/mirqab/blob/dev/CONTRIBUTING.md): running the tests and regenerating fixtures.

## Use from Java or .NET

The [Java client](https://github.com/alialhawas/mirqab/blob/dev/clients/java/README.md) and the
[.NET client](https://github.com/alialhawas/mirqab/blob/dev/clients/dotnet/README.md) run a review and read its JSON
document. From Python, `import mirqab` gives the same review
([library](https://github.com/alialhawas/mirqab/blob/dev/docs/json-and-library.md#use-as-a-library)).

## License

MIT
