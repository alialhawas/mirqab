# Set-up

## Requirements

- PostgreSQL 13 or newer with `pg_stat_statements` in `shared_preload_libraries` and
  `CREATE EXTENSION pg_stat_statements;` run in the reviewed database. Generic plans
  need 16+ (older servers get plans with placeholder values); `stats_since` and `last_idx_scan`
  are used on 16+/17 when present.
- `track_io_timing = on` is recommended; without it the report says "disk time not tracked".
- Optional: the [hypopg](https://github.com/HypoPG/hypopg) extension (1.4+) in the reviewed database, so the
  production planner is asked about each candidate index ([Hypothetical indexes](how-it-works.md#hypothetical-indexes))
  and each duplicate and unused index ([Drop candidates](how-it-works.md#drop-candidates-with-the-index-hidden)).
  Mirqab never installs or updates it; when it is missing, the report, `mirqab check` and `mirqab init` say what it
  would check and how to install it. The server package (for example `postgresql-17-hypopg`) is installed by whoever runs the
  server, then an administrator runs `CREATE EXTENSION hypopg;` in the reviewed database. `shared_preload_libraries`
  and a restart are not needed. The reader role needs nothing extra.
- Python 3.11+.
- A read-only role ([Reader role](read-only.md#reader-role)), or a Metabase API key with native query access
  ([Metabase](read-only.md#metabase)).

## Commands

```bash
uv tool install mirqab      # or: pipx install mirqab
mirqab init                 # database, Slack, LLM; writes ~/.config/mirqab/config.toml (0600)
mirqab run --dry-run        # prints the Slack messages and writes mirqab-YYYY-MM-DD.md; sends nothing
mirqab run                  # collect, analyse, post
mirqab schedule             # prints a crontab and a GitHub Actions workflow
```

Other commands: `mirqab check` (connection, read-only access, privileges, Slack, LLM, hypothetical indexes and
staging trial settings),
`mirqab snapshot` (store counters; run daily), `mirqab compare --queryid <id> --after <file>` (check a rewritten
query; see [Checking a rewrite](compare.md)), `mirqab decide <finding> --declined "reason" | --pr <url> | --clear`
(record what was decided about a finding of the configured database; see [Since the last review](how-it-works.md#since-the-last-review)). Every command runs without prompts when the config
file or the environment provides what it needs; `mirqab init --yes` accepts defaults.

## mirqab init

`mirqab init` walks through three steps and an optional fourth, then asks for the review period.

1. **Database.** Choose `metabase` or `postgres`.
   - Metabase: Mirqab explains where to create the API key and asks for the URL, the key (hidden)
     and the database id (it lists the PostgreSQL databases it can see).
   - Postgres: Mirqab prints the reader-role SQL, then asks for a DSN (hidden). Leave it empty to
     enter host, port (5432), database, user and password one by one; Mirqab builds and URL-encodes
     the DSN.

   Then it tests the connection and runs the [read-only check](read-only.md#read-only-check). If the access can
   change data, `init` prints the problems and the role SQL and exits without writing the config.
   Last, it shows the roles it found and asks which ones are the application
   ([Who is "the application"?](how-it-works.md#who-is-the-application)).
2. **Slack.** Choose `bot` (default), `webhook` or `none`.
   - `bot`: Mirqab prints a link (and opens it unless `--no-browser`) that creates a Slack app named
     Mirqab from a manifest with one bot scope, `chat:write`. Sign in, pick the workspace, Create,
     Install to Workspace, then copy the "Bot User OAuth Token" (`xoxb-…`). Mirqab checks the token
     with `auth.test`, shows the workspace and bot name, and warns when the token is a user token or
     has more scopes than `chat:write`. Then give a channel id (`C…`; run `/invite @Mirqab` there
     first) or a member id (`U…`; profile → ⋮ → Copy member ID) for direct messages.
   - `webhook`: Slack app → Incoming Webhooks → Add New Webhook, then paste the URL.
3. **LLM.** Choose `anthropic` (default), `openai` (any OpenAI-compatible Chat Completions
   endpoint) or `none`.
   - `anthropic`: model `claude-opus-5-5` by default. The API key may be left empty; the Anthropic
     SDK then finds credentials itself (`ANTHROPIC_API_KEY` and the other methods it supports).
   - `openai`: base URL `https://api.openai.com/v1` by default; type the model name your endpoint
     expects. The key may be empty for a local server.
   - Mirqab offers to send one short test request.
4. **Staging trial (optional).** See [Staging trial](staging-trial.md). Default: no.

The last question is whether to store the secrets in the config file. Answer no to supply them by
environment variable instead.

`mirqab init --yes` asks nothing. Without `--llm-provider`, it keeps the configured LLM, or `none`
when there is none, so a non-interactive set-up never starts sending data to an LLM by itself. It
sends no Slack test message and does not call `auth.test`.

| Flag | Meaning |
|---|---|
| `--source`, `--metabase-url`, `--database-id` | database step |
| `--app-roles` | application roles, comma-separated |
| `--slack-method`, `--slack-channel`, `--no-browser` | Slack step |
| `--llm-provider`, `--llm-model`, `--llm-base-url` | LLM step |
| `--trial`, `--no-trial` | staging trial step (with `--yes`, `--trial` needs `MIRQAB_TRIAL_DSN`) |
| `--period-days` | review period |

Secrets have no flags; use the [environment variables](#secrets) below.

## Secrets

The wizard can store secrets in the config file (mode 0600). Environment variables take
precedence and are never written to the file by `init`:

| Variable | Meaning |
|---|---|
| `MIRQAB_POSTGRES_DSN` | direct connection string |
| `MIRQAB_METABASE_API_KEY` | Metabase API key |
| `MIRQAB_SLACK_TOKEN` | Slack bot token (`chat:write` scope) |
| `MIRQAB_SLACK_WEBHOOK_URL` | Slack incoming webhook |
| `MIRQAB_LLM_API_KEY` | LLM API key (Anthropic or OpenAI-compatible) |
| `MIRQAB_TRIAL_DSN` | staging trial database connection string |
| `MIRQAB_CONFIG`, `MIRQAB_STATE` | config and state paths |

Secrets are masked in all output.

## Settings (`[review]` in the config)

| Setting | Default | Meaning |
|---|---|---|
| `period_days` | 14 | review window |
| `app_roles` | `[]` | roles whose statements are reviewed; empty = picked automatically |
| `min_calls` | 1000 | minimum calls in the period |
| `min_time_share_pct` | 1.0 | minimum share of the reviewed roles' time |
| `max_findings` | 8 | findings per report |
| `unused_index_min_mb` | 10 | smallest index reported as unused |
| `unused_index_days` | 30 | on 16+, an index not scanned for this long counts as unused |
| `big_table_rows` | 100000 | "big table" threshold for plan rules |
| `hypothetical_indexes` | `"auto"` | `"auto"` asks the production planner about each candidate index and drop candidate when hypopg is installed; `"off"` never does and suggests nothing. `mirqab run --no-hypothetical` turns it off for one run |

`mirqab check` shows a "Hypothetical indexes" row: "hypopg 1.4.5 installed (schema public); each candidate index and
drop candidate is checked with the production planner", that it is turned off, or why it cannot be used:

- "not installed (hypopg 1.4.5 is available on shop); see the suggestion below"
- "not available on shop; see the suggestion below"
- "hypopg 1.3.1 installed (schema public); each candidate index is checked with the production planner; checking
  drop candidates needs 1.4.0 or later (see the suggestion below)"

The suggestion below the table is the one the report shows after its Summary
([Hypothetical indexes](how-it-works.md#hypothetical-indexes)); `mirqab init` prints it after the database step.

## LLM (`[llm]` in the config)

| Setting | Default | Meaning |
|---|---|---|
| `provider` | none | `anthropic`, `openai` or `none` |
| `model` | `claude-opus-5-5` for anthropic | model id |
| `base_url` | `https://api.openai.com/v1` | OpenAI-compatible endpoint (openai only) |
| `api_key` | empty | stored only if you chose to store secrets; `MIRQAB_LLM_API_KEY` wins |

## Staging trial (`[trial]` in the config)

See [Staging trial](staging-trial.md) for what the trial does and the role it needs.

| Setting | Default | Meaning |
|---|---|---|
| `dsn` | empty | stored only if you chose to store secrets; `MIRQAB_TRIAL_DSN` wins |
| `confirmed_not_production` | false | set by `init` after you confirm; without it no trial runs |
| `runs` | 3 | measured runs per statement, after one warm-up; the median is reported |
| `statement_timeout_ms` | 30000 | limit for each read on the trial database |
| `build_timeout_s` | 600 | limit for building (and dropping) one trial index |

## Rewrite check (`[compare]` in the config)

See [Checking a rewrite](compare.md) for what `mirqab compare` does.

| Setting | Default | Meaning |
|---|---|---|
| `production_analyze` | true | run each plain `SELECT` once on production with `EXPLAIN (ANALYZE, BUFFERS)`; `--no-production-analyze` turns it off for one call |
| `max_production_mean_ms` | 2000 | skip the production run when the original's production mean time is above this |
| `max_cost_ratio` | 10 | skip the production run when the rewrite's production estimated cost is more than this times the original's |
| `min_block_reduction_pct` | 50 | how much staging blocks per call must fall for the verdict `improved` |
| `production_timeout_ms` | 10000 | `statement_timeout` of each production run (direct connection only) |

## Slack

- **Bot token** (`chat:write`): the summary goes to a channel id (`C…`, invite the bot) or a user id
  (`U…`, a direct message). The thread holds the detail: "Report details" (period, notes, roles,
  thresholds, staging trial, statements no longer running), one reply per finding, other database users and
  index clean-up.
- **Incoming webhook**: one message; the detail is appended below the summary up to Slack's size
  limit, followed by the path of the full Markdown report.

The summary has one bold line per finding (label and share of database time) and one sentence that
names the rule and the measured numbers that triggered it, for example "Filters after a row-by-row
join: 11,916 blocks per call for 1 row." The Markdown report's Summary uses the same sentence. When a staging
trial tested the finding, a short clause follows:

- "Trial: confirmed, 5,200 → 24 blocks." (or "cost 7,629 → 8.4" when nothing was measured)
- "Trial: index used, small gain, 5,200 → 3,000 blocks."
- "Trial: index used, no gain, 900 → 1,200 blocks." (unchanged or rising)
- "Trial: index used, already cheap on staging, 1 → 2 blocks." (both under 10 blocks, or under 10 cost units)
- "Trial: staging already has this index."
- "Trial: index not used." or "Trial: could not test."

When the production planner was asked with a [hypothetical index](how-it-works.md#hypothetical-indexes), "Planner:
would use it." or "Planner: would not use it." comes before the trial clause.

Last comes the [production projection](how-it-works.md#production-projection): "Expected ~20% saved." (with
"(low confidence)" when the evidence is thin), "Expected up to 8.4% saved." when only a ceiling is known (a code or
schema change, or new statistics), "Not expected to save time.", or, for an index estimate that is
[not counted](how-it-works.md#candidate-index):

- "Not counted: staging did not use the index." (the production planner was not asked)
- "Not counted: staging measured no gain."
- "Not counted: the row estimate is known to be too low."
- "Not counted: neither the production planner nor staging tested the index."

The line under the summary's first line gives the total: "Expected if all are applied: ~20%, up to 16% more from
options Mirqab cannot test.", or, when nothing counts, "No saving can be counted yet: staging did not use the index;
see each finding. Up to 16% from options Mirqab cannot test." A finding that was not among the previous
review's ends its bold line with " · new".

## What is sent to the LLM

The analysis is deterministic. An LLM is optional: when you choose one, it rewrites the findings in
plain language from the measurements Mirqab already took. With `none`, nothing leaves your network except the
Slack message.

One request per run, covering at most 8 findings. For each finding: the statement text as PostgreSQL
stores it (values are already replaced by `$1`, `$2`…), calls, share of time, mean time, rows and
blocks per call, the diagnosis and Mirqab's own explanation, the plan shape, the candidate index, and
the tables involved with row counts, sizes and existing index names and columns, plus the other
reviewed statements that read or write the candidate's table, and, when a staging trial ran, its status and
the before and after numbers (blocks and time per call, estimated cost), and the name of an equivalent index the
trial database already has; when the production planner was asked with a hypothetical index, its status, reason,
estimated cost before and after, estimated index size and plan node. For each finding of the previous review: its label and rank, status, equivalent
index name, recorded decision (the reason, not the pull request URL), result, per-call numbers before and after,
whether writes got slower, the read time saved and write time added per day, notes, and whether a revert is
suggested (not the statement itself). For the database: its name, version,
the period, the number of findings and the index hygiene counts. Table rows are never sent.

The answer is used only when it is valid JSON. Text for a finding is dropped, and Mirqab's built-in
explanation is kept, when it names an unknown finding or contains `CREATE INDEX` or `DROP INDEX`.
Any failure (key, rate limit, network, refusal, invalid answer, timeout) prints one line, "LLM
explanations skipped: …", and the run continues with the built-in report.

In the report, the LLM text comes first under "In plain words"; Mirqab's measurements and candidate
SQL follow unchanged. The overview goes at the top of the Markdown report and into the Slack
"Report details" reply, with the footer "Explanations written by <model> from the measurements shown. Verify before acting."

Turn it off for one run with `mirqab run --no-llm`, or for good with `provider = "none"`.
`--dry-run` still asks the LLM, because it previews what would be posted.
