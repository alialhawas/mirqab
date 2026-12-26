# Mirqab · مرقاب

Mirqab helps you find the PostgreSQL queries that take the most time and check whether a change helped.
It reads PostgreSQL statistics and turns them into a local HTML report, slides or a Slack summary.
You can run a review without an LLM, a Slack account or an external monitoring service.

## Run a local review

Use Python 3.11 or later and PostgreSQL 13 or later with `pg_stat_statements` enabled.
Connect directly with a read-only role or use a Metabase connection backed by a read-only role.

```bash
uv tool install mirqab
mirqab init --slack-method none --llm-provider none --no-trial
mirqab check
mirqab run --dry-run --no-llm --output review.md
```

Open `review-details.html` for query plans and measurements, or `review-slides.html` for an overview.
A dry run still reads the database and stores a local snapshot of SQL text and counters.
Keep the reports and local state private. Leave measured queries and staging trials disabled for a first review.

## Check the result of a change

Run `mirqab run --no-slack --no-llm` to save a review for follow-up. Compare calls, time per call and
database block activity across reviews. A change in block activity alone does not tell you how much
faster an endpoint became.

Run `mirqab --help` for available commands. The source distribution contains the setup guide,
read-only role instructions and staging trial documentation under `docs/`.

## License

MIT
