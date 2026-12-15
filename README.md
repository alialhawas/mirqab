<p align="center">
  <img src="docs/images/mirqab.png" alt="Mirqab (مرقاب) — a watchtower shining a light over the desert" width="760">
</p>

# Mirqab

**Find the queries that use the most PostgreSQL time.** Mirqab (مرقاب, Arabic for *lookout post*)
shows where the time goes, suggests what to test, and checks the results at the next review.

> **Example** · `GetCurrentUser` takes 0.6 ms per call. At 900,000 calls a day, that’s **9 minutes
> of database time**. Check whether one request looks up the same user twice.

Open the HTML report locally or get a summary in Slack. Mirqab also flags unused or missing indexes
and tables that need vacuuming.

## Try it locally

You’ll need Python 3.11+, PostgreSQL 13+ with `pg_stat_statements`, and
[read-only access](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md#reader-role)
through PostgreSQL or Metabase.

```bash
uv tool install mirqab
mirqab init --slack-method none --llm-provider none
mirqab check
mirqab run --dry-run
```

This reads the database and saves the report and slides locally. To post to Slack, run `mirqab init`
again to connect your channel, then run `mirqab run`. For recurring reviews, `mirqab schedule` prints
cron and GitHub Actions examples.

## What runs on the database?

Mirqab reads statistics and query plans. It never applies changes to the database it reviews.
Optional measurements and [comparisons](https://github.com/alialhawas/mirqab/blob/dev/docs/compare.md)
can run read-only queries. [Staging trials](https://github.com/alialhawas/mirqab/blob/dev/docs/staging-trial.md)
can create and drop test indexes and statistics on a separate database.

[Setup video](https://github.com/alialhawas/mirqab/blob/dev/media/setup.mp4) ·
[Setup guide](https://github.com/alialhawas/mirqab/blob/dev/docs/setup.md) ·
[How it works](https://github.com/alialhawas/mirqab/blob/dev/docs/how-it-works.md) ·
[Read-only safeguards](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md) ·
[Python and JSON](https://github.com/alialhawas/mirqab/blob/dev/docs/json-and-library.md) ·
[MIT license](https://github.com/alialhawas/mirqab/blob/dev/LICENSE)
