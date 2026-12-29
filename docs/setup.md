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
mirqab run --dry-run --no-llm  # preview Slack locally and write the reports without calling an LLM
mirqab run                  # collect, analyse, post
mirqab report review.json   # the slides and HTML report again from a saved `mirqab run --json`, no database
mirqab schedule             # prints a crontab and a GitHub Actions workflow
mirqab status               # what is set up, the snapshot history, and what to do next
mirqab listen               # answer questions in the review threads in Slack (optional; bot token)
```

**What a dry run does.** It queries the reviewed database, saves a [local snapshot of counters and SQL text](how-it-works.md#how-the-two-week-window-works)
and writes the reports. It skips posting to Slack and leaves the findings out of follow-up history. A configured
staging trial runs only if you add `--trial`. [Measured runs](read-only.md#measured-runs-in-a-review)
still execute eligible queries when enabled. Use `--no-llm` to skip a configured LLM.

Other commands: `mirqab check` (connection, read-only access, privileges, Slack, LLM, hypothetical indexes and
staging trial settings),
`mirqab snapshot` (store counters; run daily), `mirqab compare --queryid <id> --after <file>` (check a rewritten
query; see [Checking a rewrite](compare.md)), `mirqab decide <finding> --declined "reason" | --pr <url> | --clear`
(record what was decided about a finding of the configured database; see [Since the last review](how-it-works.md#since-the-last-review);
with `--pr <url> --announce` it also posts the pull request in the review's Slack thread),
`mirqab attempt <finding> --by <name> --reason "why" [--at <time>] | --clear [--by <name>]` (record that an automatic
attempt opened no pull request for a finding, and why; `--at` dates an attempt recorded after it happened, ISO 8601,
UTC when no zone is given). Every command runs without prompts when the config
file or the environment provides what it needs; `mirqab init --yes` accepts defaults.

### Before set-up

`mirqab` on its own, in a terminal and with no config, prints a short welcome (what Mirqab does, the read-only
promise and the path from `init` to the first full review) and asks `Start set-up now? [Y/n]`, which runs
`mirqab init`. With a config file, or when stdin or stdout is not a terminal, it prints the help (exit status 2, as
before), followed by a pointer to `mirqab status` when a config exists.

`mirqab check`, `snapshot`, `run` and `compare` with no config file and no `MIRQAB_*` secret variable say what is
missing and how to fix it (`mirqab init`, or `MIRQAB_POSTGRES_DSN`). In a terminal they offer to run `mirqab init`;
otherwise they exit with the same status as before. A set-up that comes from a config file, from the environment
variables, or from both (GitHub Actions, Kubernetes) behaves exactly as before.

## mirqab status

`mirqab status` is a checklist. Each line is ✓ (ready), ✗ (needs fixing) or ○ (not set up yet, or optional), with
the next action under it:

- config file; database connection; read-only access (the [read-only check](read-only.md#read-only-check));
  `pg_stat_statements`; hypopg (optional);
- Slack, LLM and staging trial settings (nothing is sent, and the staging database is not contacted;
  `mirqab check` tests it);
- snapshots: how many are stored, the oldest and newest, and the newest one's age. ✗ when the newest is more than
  2 days old: schedule `mirqab snapshot` daily;
- review window: "N of M days collected, first full review around <date>", using the rule `mirqab run` uses
  ([How the two-week window works](how-it-works.md#how-the-two-week-window-works)). A review compares with a
  stored snapshot from half to twice `period_days` old, so with the default 14 days a shorter comparison is possible
  after 7 days of snapshots and a full one after 14;
- the last stored review.

The exit status is 0 when no line is ✗ and 1 otherwise, so it can run from a script. `--json` prints the same as
one JSON document. `status` only reads: it runs some of the catalog queries `mirqab check` runs on the reviewed database.
When the database cannot be reached, the connection line is ✗ and the snapshot history still comes from the
state file.

## mirqab init

`mirqab init` walks through five numbered steps (`1/5 Database` … `5/5 Review period`); the staging trial is
optional.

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
     Mirqab from a manifest with five bot scopes: `chat:write` to post, `files:write` to attach the slides
     and the HTML report, and `files:read`, `channels:history` and `groups:history` to
     [answer questions in Slack](#answering-in-slack-mirqab-listen). Sign in, pick the workspace, Create, Install to
     Workspace, then copy the "Bot User OAuth Token" (`xoxb-…`). Mirqab checks the token with `auth.test`, shows the
     workspace and bot name, and warns when the token is a user token, lacks `files:write`, or has scopes Mirqab does
     not use. When only the scopes for answering are missing, it says so as information. An app created earlier has
     fewer scopes; see [Adding scopes to an existing app](#adding-scopes-to-an-existing-app). Then give a channel id
     (`C…`; run `/invite @Mirqab` there first) or a member id (`U…`; profile → ⋮ → Copy member ID) for direct
     messages.
   - `webhook`: Slack app → Incoming Webhooks → Add New Webhook, then paste the URL.
3. **LLM.** Choose `anthropic` (default), `openai` (any OpenAI-compatible Chat Completions
   endpoint) or `none`.
   - `anthropic`: model `claude-opus-5-5` by default. The API key may be left empty; the Anthropic
     SDK then finds credentials itself (`ANTHROPIC_API_KEY` and the other methods it supports).
   - `openai`: base URL `https://api.openai.com/v1` by default; type the model name your endpoint
     expects. The key may be empty for a local server.
   - Mirqab offers to send one short test request.
4. **Staging trial (optional).** See [Staging trial](staging-trial.md). Default: no.

5. **Review period.** `period_days`, 14 by default.

The last question is whether to store the secrets in the config file. Answer no to supply them by
environment variable instead.

At the end, `init` prints a summary of what it configured (source, application roles, Slack target, LLM, staging
trial and review period; never a secret), the `mirqab status` checklist without connecting again, and the next
commands: `mirqab run --dry-run`, `mirqab snapshot`, `mirqab schedule` and `mirqab status`.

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
| `MIRQAB_SLACK_TOKEN` | Slack bot token (`chat:write` and `files:write`; `files:read` and `channels:history` or `groups:history` for `mirqab listen`) |
| `MIRQAB_SLACK_WEBHOOK_URL` | Slack incoming webhook |
| `MIRQAB_LLM_API_KEY` | LLM API key (Anthropic or OpenAI-compatible) |
| `MIRQAB_TRIAL_DSN` | staging trial database connection string |
| `MIRQAB_CONFIG`, `MIRQAB_STATE` | config and state paths |

Secrets are masked in all output.

## Settings (`[review]` in the config)

| Setting | Default | Meaning |
|---|---|---|
| `period_days` | 14 | review window; with 0 no stored snapshot matches, so every review covers the time since the statistics reset |
| `app_roles` | `[]` | roles whose statements are reviewed; empty = picked automatically |
| `min_calls` | 1000 | minimum calls in the period; 0 = no minimum |
| `min_time_share_pct` | 1.0 | minimum share of the reviewed roles' time; 0 = no minimum |
| `max_findings` | 8 | findings per report; 0 = none |
| `unused_index_min_mb` | 10 | smallest index reported as unused; 0 = any size |
| `unused_index_days` | 30 | on 16+, an index not scanned for this long counts as unused; 0 = every index whose last scan is in the past |
| `big_table_rows` | 100000 | "big table" threshold for plan rules; 0 = every table |
| `hypothetical_indexes` | `"auto"` | `"auto"` asks the production planner about each candidate index and drop candidate when hypopg is installed; `"off"` never does and suggests nothing. `mirqab run --no-hypothetical` turns it off for one run |
| `measure_findings` | `"off"` | `"unexplained"` runs `EXPLAIN (ANALYZE, BUFFERS)` once on the reviewed database for each finding no rule explains (`heavy_read`, `review_manually`), with parameter values sampled from production's `pg_stats`; `"all"` does it for every finding; `"off"` never does. Only a plain `SELECT` runs ([details](read-only.md#measured-runs-in-a-review)). `mirqab run --dry-run` runs it too |
| `measure_timeout_ms` | 10000 | `statement_timeout` of each measured run; a run that takes longer is cancelled and marked failed; must be above 0 |
| `measure_max_mean_ms` | 2000 | a finding whose mean time on production is above this is not measured (skipped, with the reason); must be above 0 |

`mirqab check` and the summary of `mirqab init` show a "Measured runs" row: "off (set [review] measure_findings to
"unexplained" or "all")", or for example "on for findings no rule explains: one EXPLAIN (ANALYZE, BUFFERS) of each
SELECT, timeout 10,000 ms, skipped above 2.0 s per call". `mirqab run --dry-run` prints the same line when it is on.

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
| `confirmed_target` | empty | set by `init`: the `host:port/dbname` you confirmed, without role or password (with a service, `service=<name>/dbname`). A trial runs only when the connection string in use points there. Without it (a config from an earlier version), only the `dsn` stored in this file is accepted, not a different `MIRQAB_TRIAL_DSN`; run `mirqab init --trial` to confirm that one |
| `runs` | 3 | measured runs per statement, after one warm-up; the median is reported; 0 counts as 1 |
| `statement_timeout_ms` | 30000 | limit for each read on the trial database; must be above 0 |
| `build_timeout_s` | 600 | limit for building (and dropping) one trial index; must be above 0 |
| `index_evidence` | `false` | Set to `true` to [test four groups of staging keys](staging-trial.md#evidence-before-an-index-pull-request) for eligible index candidates. Each group uses five measured runs per side regardless of `runs`. Production measurements have a separate setting. |

## Rewrite check (`[compare]` in the config)

See [Checking a rewrite](compare.md) for what `mirqab compare` does.

| Setting | Default | Meaning |
|---|---|---|
| `production_analyze` | true | run each plain `SELECT` once on production with `EXPLAIN (ANALYZE, BUFFERS)` (direct connection only; Metabase skips it); `--no-production-analyze` turns it off for one call |
| `max_production_mean_ms` | 2000 | skip the production run when the original's production mean time is above this |
| `max_cost_ratio` | 10 | skip the production run when the rewrite's production estimated cost is more than this times the original's |
| `min_block_reduction_pct` | 50 | how much staging blocks per call must fall for the verdict `improved`; 0 = they must not rise |
| `production_timeout_ms` | 10000 | `statement_timeout` of each production run (direct connection only); must be above 0 |

In `[review]`, `[trial]` and `[compare]`, a number must be finite and not negative. Days, counts, rows and timeouts must
be whole; `14.0` and `1e3` count as whole.

**Upgrading.** A config with a zero timeout, a NaN or infinite threshold, or `production_analyze` written as a string
now stops with an error that names the key. Earlier versions loaded it, which removed the limit or made the check
meaningless.

## Slack

`[slack] style` chooses the summary: `"short"` (default) or `"full"`. `mirqab run --dry-run` prints the style it
uses.

```toml
[slack]
method = "bot"
channel = "C0123ABCD"
style = "short"
```

- **Bot token** (`chat:write`, `files:write`): the summary goes to a channel id (`C…`, invite the bot) or a user id
  (`U…`, a direct message), and two HTML files go into its thread, in this order:
  [the slides](#the-slides) (`mirqab-<database>-<date>-slides.html`) and [the full report](#the-html-report)
  (`mirqab-<database>-<date>-details.html`). Mirqab uploads each file with Slack's `files.getUploadURLExternal`
  and sends the bytes to the URL it returns, posts the summary with `chat.postMessage`, and completes both uploads
  into the summary's thread with one `files.completeUploadExternal` call, using the channel id and `ts` that
  `chat.postMessage` returned.
- **Bot token without `files:write`**: in the short style the summary is posted with one thread reply that says the
  files were not attached and how to add the scope. In the full style the thread holds the detail as
  messages: "Report details" (period, notes, roles, thresholds, staging trial, statements no longer running), one
  reply per finding, other database users and index clean-up. `mirqab run` prints one note that the files were not
  attached and how to add the scope; the exit status stays 0. The same happens, with the reason, if Slack refuses
  either upload for another reason: no file is shared unless both uploaded.
- **Incoming webhook**: one message. In the short style it is the summary and the path of the full Markdown report.
  In the full style the detail is appended below the summary up to Slack's size limit, followed by that path. A
  webhook cannot upload files, and `mirqab run` says so.

"Posted N Slack message(s)." counts the chat messages; the attached files are reported on their own line.

### The short summary

The default short style sends a Block Kit message through the bot or webhook. Mirqab picks the layout
each time it runs.

- On days with findings, the headline highlights the top query. Up to three findings show a next step,
  the share of database time and a link when a pull request is recorded. A recorded link alone only
  means the change is being tracked. Estimated savings remain labelled as estimates.
- Index warnings, flagged vacuum checks, open findings and regressions get attention even when no
  new query meets the thresholds. Up to three follow-ups show results, with problems first.
- A quiet day gets a short recap. Stopped reviews keep the error message.

This fictional shop shows the summary used in Slack notifications and text-only clients. If Slack rejects the
bot's blocks with `invalid_blocks`, Mirqab retries the message once as text.

```
*Mirqab review: Shop* · 2026-01-01 to 2026-01-15 (14 days)
12 findings · 23% of database time · expected saving ~7.5%

*1. Buyers · 4.0%*
• *Change:* add a partial index on Buyers (StoreId)
• *Pull request:* PR #42

*2. ShipmentEvents, TicketEvents · 2.4%*
• *Change:* add a partial index on ShipmentEvents (StoreId, CreatedAt)
• *Tried 2026-01-12 by index, no pull request:* staging trial: not used, and staging is too small to confirm

*3. Stores +9 · 2.1%*
• *Change:* none proposed

*4. Signups, TicketEvents · 2.0%*
• *Change:* none proposed

*5. Sales, ShipmentEvents · 1.7%*
• *Change:* none proposed

_+7 more in the full report_

*Other pull requests*
• PR #41 · 7. ShipmentEvents +3

*Indexes*
• 3 unused (80 MB) · 2 duplicates · 1 invalid · 2 foreign keys without an index

_Slides and full report in this thread. Reply here to ask about a finding._
```

- The second line leaves out the parts that do not apply. On a first run it ends with "totals since the statistics
  reset".
- A block for each of the top five findings: rank, the tables and the share of database time in bold, then the
  change in a few words (cut to about 200 characters) and what was recorded for the finding's statement: the pull
  request from `mirqab decide <finding> --pr <url>` as a link, "Declined" with its reason, or the newest automatic
  attempt from `mirqab attempt` ("Tried 2026-12-09 by index, no pull request" with its reason). A decision is shown
  instead of the attempts. A reason that starts with the name of the service that tried it ("index: …") loses that
  prefix. A long reason is cut to about 220 characters; a link never is.
- "Other pull requests" lists up to three recorded pull requests for statements without a block (findings below the
  top five, and statements followed up from the previous review), with the finding's rank when it is one.
- "Indexes" has only the counts that are not zero.
- The last line points to the attached files. Without them it is left out (bot) or names the Markdown report
  (webhook).
- When the message would not fit one Slack message, findings drop off from the fifth up and count in the "more"
  line.

A stopped review and a review without findings keep the messages of the full style.

### The full summary

The summary is a list a reader can take in at a glance:

- The first line names the database and the period, for example
  "*Mirqab review: shop* · 2026-11-08 to 2026-11-22 (14 days)".
- Bullets for coverage ("7 findings cover 98% of database time."), the expected saving, the first-run note and the
  statements that stopped running. The saving is "Expected saving if all are applied: ~20% of database time, plus
  up to 16% from changes Mirqab cannot test.", or, when nothing counts, "No saving can be counted yet: staging did
  not use the index; see each finding. Up to 16% from changes Mirqab cannot test."
- One block per finding: a bold title (rank, label, share of database time, and " · new" when it was not among the
  previous review's findings), then labelled bullets.
  - **Problem:** the rule and the measured numbers that triggered it, for example "Filters after a row-by-row join:
    11,916 blocks per call for 1 row." The Markdown report's Summary uses the same sentence.
  - **Change:** the candidate index in words ("add a partial index on orders (customer_id)."), a code or schema
    change, extended statistics, "none: the statement waits on locks…" or "none proposed; needs a manual EXPLAIN
    (ANALYZE, BUFFERS)." (for a measured finding: "none proposed; no known pattern matched. See what the run on
    production measured."). A candidate index the measured plan does not support ends with "Not supported by the
    measured plan."
  - **Tests:** what was tested, in plain words. The
    [production planner](how-it-works.md#hypothetical-indexes) "would use it", "would not use it" or "could not
    ask"; [staging](staging-trial.md) "used, and it helps (5,200 → 24 blocks per call)", "used, small gain (…)",
    "used, no gain (…)", "used, but the statement is already cheap there (…)", "already has this index", "not used"
    or "could not test" (the numbers are estimated costs when nothing was measured); statistics on staging "they
    help", "small gain", "no change" or "inconclusive". Left out when nothing was tested.
  - **Expected saving:** the [production projection](how-it-works.md#production-projection): "~20% of database
    time" (with "(low confidence)" when the evidence is thin), "up to 8.4% of database time" when only a ceiling is
    known, "none expected", or, for an index estimate that is [not counted](how-it-works.md#candidate-index),
    "not counted: staging did not use the index", "…staging measured no gain", "…the row estimate is known to be
    too low" or "…neither the production planner nor staging tested the index".
  - **Measured:** with `measure_findings` on, one line on the [measured run](how-it-works.md#measured-runs): the
    strongest thing it showed ("87% of blocks are an Index Scan on ShippingPartners run 12,000 times."),
    a plan that does not support the diagnosis, "One run read 484 blocks in 3.2 ms; no pattern stood out.", or why
    it did not run ("skipped (takes 3.4 s per call, above the 2.0 s ceiling of measure_max_mean_ms).").
  - **Pull request:** the recorded pull request as a link, or **Declined:** the reason, or, without a decision, one
    **Tried 2026-12-09 by index, no pull request:** bullet per automatic attempt with its reason.
- "Since the last review", when there was one.
- An **Indexes** block: unused (with their size), duplicates, invalid, foreign keys without an index, and how many
  drop candidates the production planner found safe to drop.
- The last line points to the two attached files ("In this thread: the slides and the full report…"), or to the
  thread.

When the summary would pass Slack's size limit, the last findings lose their Tests bullet, then their Change and
Measured bullets, and then move to the report ("and 2 more findings in the full report.").

### Index comparisons in Slack

For a proposed index, the summary and finding details show whichever comparisons the review collected.
Here is an example with both checks available.

```text
HypoPG estimated planner cost · 3.75 → 3.25 (13.3% lower)
Measured staging blocks/call · 40 → 5 (87.5% lower)
90,000 staging rows vs ~900,000 in production
```

- **Planner cost** appears when HypoPG shows that the planner would use the index. Cost is in planner units.
- **Staging blocks** count shared buffer hits and reads per call. This line needs a `confirmed` or
  `used_small_gain` trial with measurements on both sides and no timeout.
- **Table size** gives context for the block counts. Slack flags staging tables with fewer than 10,000 rows
  or less than 10% of production's rows. Missing row estimates show as `Staging coverage unknown`.

These comparisons work with `index_evidence` and `measure_findings` off. To check production runtime,
use [Since the last review](how-it-works.md#since-the-last-review) after deployment.

### Announcing a pull request

After opening a PR, run `mirqab decide 3 --pr <url> --announce` with the same state file used to post
the review. Replace `3` with a rank from the latest stored review or a query ID. Mirqab records the
decision and posts the URL with any saved index comparison in the original Slack thread. It reuses the
stored results without querying the database again.

The announcement needs a bot token and a stored thread. A review run with `--no-slack` has no thread.
If the announcement fails, the decision remains recorded and the command prints a note and exits 0.
Mirqab skips duplicate announcements for the same review, query ID and URL.

## Answering in Slack (`mirqab listen`)

`mirqab listen` answers questions in the threads of Mirqab's reviews. It reads the review from the full report
attached in the thread, so it needs no database and no state file: only the config, the Slack bot token and, for
free-form questions, the LLM key.

- **What it answers.** A message from a person in a review thread, sent after the bot's last message there. It also
  answers a message that mentions the bot outside a thread, from the newest review in the channel. It skips bots,
  joins and other system messages, messages that mention someone else but not the bot, and messages older than
  `--max-age-minutes`. Each pending question gets one reply in the thread.
- **Commands** (no LLM): `3` or `finding 3` posts finding 3 in detail, `sql 3` its statement, `indexes` the index
  clean-up, `prs` (or `pull requests`) the recorded pull requests with their links (those of the review's findings
  and of the statements followed up from the previous review) and those announced in the thread, `help` the list.
  The `prs` reply includes [index comparisons](#index-comparisons-in-slack) when available.
  An unknown number names the findings that exist.
- **Other questions** go to the configured LLM with the review's data and the thread so far. It answers from that
  data only, in plain text. Without an LLM, or when the call fails, the reply is the help text (with one line saying
  why the LLM did not answer).
- **Limits.** At most 20 answers per thread per hour; the 21st question gets one note, and the thread is not read
  again until an answer leaves the hour. The LLM is called at most 20 times per hour over all threads and mentions
  together, failed calls included. Past that, one note is posted for the whole channel, in the thread of the first
  question refused, at most once an hour. Questions in other threads wait and are answered when a call leaves the
  hour, unless they are older than `--max-age-minutes` by then; commands still work. Both counts are kept in memory,
  so they start again with the process (and with every `--once` run). After a failure in a thread (Slack refuses the
  reply, or an unexpected error) the thread is left alone for 60 seconds. Every reply is redacted like the rest of
  Mirqab's output.
- **When the thread has no report** (the review was posted without `files:write`, or by an older Mirqab), it replies
  once that it cannot read the review and which scopes to add.

### What the listener sends to the LLM

For a question that is not a command, the listener sends the same review evidence that the
[explanations](#what-is-sent-to-the-llm) send, read from the full report in the thread, plus the messages of that
thread: the people's questions and Mirqab's earlier short replies, including announced pull requests. The long
detail replies and the summary are left out. Nothing comes from the database: the listener has no database access.
The evidence holds no pull-request URL; `prs` gives the links without the LLM.

### Running it

```bash
mirqab listen                     # poll the channel every 5 s until stopped
mirqab listen --once              # one pass, then exit (for a test or a cron job)
mirqab listen --poll-seconds 10 --days 14 --max-age-minutes 120
```

| Option | Default | Meaning |
|---|---|---|
| `--poll-seconds` | 5 | seconds between two looks at the channel (at least 2) |
| `--days` | 7 | how far back to look for review threads |
| `--max-age-minutes` | 60 | questions older than this are left unanswered |
| `--once` | off | one pass, then exit |

It needs `[slack] method = "bot"` and `channel` set to the channel id (`C…` or `G…`); a direct-message target does
not work. Either problem ends it at once with exit status 2 and one line saying what to fix. It then checks the token
with `auth.test`. When that fails (Slack is down, or refuses the token) it prints the reason and tries again 60 s later
(or as long as Slack asks after a rate limit) until the check succeeds or it is stopped; the same reason is printed
once, not on every try. With `--once` a failed check ends it with exit status 2 instead. While it runs it prints one line per answer (the thread `ts` and the kind of answer, never the
text) and one line per error, and keeps going. It waits as long as Slack asks after a rate limit. Ctrl-C or SIGTERM
stops it cleanly.

The listener polls `conversations.history` and `conversations.replies` with the bot token. It needs no public URL,
no Events API and no Socket Mode. The first pass reads the channel's last `--days` days, 200 messages per call. After
that a poll costs one `conversations.history` call however long the history is: it reads the newest 100 messages again,
with their reply counts, and whatever came after them (a second call only when more than 100 messages arrived between
two polls). A thread is read only when it has new replies. Threads that start before those 100 messages are checked one
per poll, in turn, with one small `conversations.replies` call, so a question there can wait up to `--poll-seconds`
times the number of such threads. After a rate limit a read goes on from the page it had reached.

A read stops at 50 pages (10,000 messages) of a channel or of a thread. Past that it logs a warning once: threads of
older reviews in that channel, or the questions in that thread, are not answered.

### Adding scopes to an existing app

An app created by an older Mirqab has `chat:write` (and maybe `files:write`) only. To let it answer:

1. Open the app at <https://api.slack.com/apps> → OAuth & Permissions → Scopes → Bot Token Scopes.
2. Add `files:read`, and `channels:history` for a public channel or `groups:history` for a private one. Add
   `files:write` too if it is missing: without it the report is not attached and there is nothing to read.
3. Click "reinstall your app" in the banner and allow it. The token stays the same.
4. Run `mirqab check` to see the scopes the token has.

When a scope is missing, `mirqab listen` logs "add the <scope> bot scope and reinstall the app".

### Running it on Kubernetes

Run one replica. Two would answer every question twice. It keeps no data, so it needs no volume. A failed token
check at start does not crash-loop the pod: the listener keeps trying, and its log says why.

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: mirqab-listen
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels: {app: mirqab-listen}
  template:
    metadata:
      labels: {app: mirqab-listen}
    spec:
      containers:
        - name: mirqab
          image: ghcr.io/your-org/mirqab:latest   # an image with `uv tool install mirqab`
          args: ["listen"]
          env:
            - {name: MIRQAB_CONFIG, value: /etc/mirqab/config.toml}
            - name: MIRQAB_SLACK_TOKEN
              valueFrom: {secretKeyRef: {name: mirqab, key: slack-token}}
            - name: MIRQAB_LLM_API_KEY
              valueFrom: {secretKeyRef: {name: mirqab, key: llm-api-key}}
          volumeMounts:
            - {name: config, mountPath: /etc/mirqab, readOnly: true}
          resources:
            requests: {cpu: 10m, memory: 96Mi}
            limits: {memory: 256Mi}
      volumes:
        - name: config
          configMap: {name: mirqab-config}
```

The config map holds `config.toml` with `[slack]` (`method = "bot"`, `channel`) and `[llm]`. No database setting
or DSN is needed.

## Report files

`mirqab run` writes three files side by side. `--output` names them, with or without a `.md`, `.html` or `.htm`
extension: `--output r.md` (or `r`, or `r.html`) writes `r.md`, `r-slides.html` and `r-details.html`. Without
`--output` the name is `mirqab-<date>`.

## The slides

The slides are a [Slideify](#where-the-slides-come-from) deck drawn as a transit map: each section is a line and
each slide a station, with a strip map at the top and a NEXT sign at the bottom. Arrow keys, space, swipe or a click
on a station move between slides; `#N` in the address opens slide N; print to PDF gives one page per slide.

- **The review:** the cover, where the time goes (each finding's share of database time and its expected saving,
  drawn to scale), and the route map of the deck.
- **Findings:** one slide per finding in rank order, at most six per line. The rail says the problem, the change
  and the expected saving. The diagram shows the blocks read per call now and expected after the change, or, with
  no estimate, the blocks read against the rows returned, both to scale (a value too small to see is drawn at the
  smallest visible size and labelled with its true number), and the route the evidence took: production planner,
  staging trial, verdict. A deck keeps to 20 slides: findings that do not fit share one table slide.
- **Indexes:** the hygiene counts to scale, then a table of what to fix first (invalid indexes, then the largest
  unused ones).
- **Next:** the findings in order of work, strongest evidence first (both tests back the index, the planner only,
  staging only, neither, code or schema changes, manual review), other database users' share of database time, and
  the report details.

A section with nothing to show is left out, so a review with few findings gives a short deck. The full SQL, plans and
every index stay in the full report.

### Where the slides come from

The deck is Slideify's `template.html`, copied unchanged into the package as `mirqab/templates/slideify.html`: its
styles, colours, fonts, diagram markers and navigation script are Slideify's. Mirqab fills in only the slides and
the title, and draws diagrams with the template's `dg-*` classes. Unlike the full report, the slides load their
fonts from Google Fonts and run the template's navigation script.

## The HTML report

The full report (`…-details.html`) is self-contained: inline styles, no script that runs, no fonts or
images from elsewhere, light and dark following the system setting, tables that scroll sideways on a phone, and a
print stylesheet for a clean PDF. It has a summary and a table of contents, then one section per finding (what is
wrong, the numbers, the proposed change with copyable DDL, what the tests showed, the expected saving, the
statement and its plan), index hygiene as tables (unused, duplicates, invalid, foreign keys without an index, the
drop candidates the production planner checked, vacuum state), other database users, statements no longer
running and the report details.

To render it again from a saved review, without a database or Slack:

```bash
mirqab run --json > review.json          # or keep the JSON a scheduled run printed
mirqab report review.json                # writes mirqab-<database>-<date>-slides.html and -details.html
mirqab report review.json --output r     # writes r-slides.html and r-details.html
mirqab report review.json --output r.md  # the Markdown report instead
```

A saved review does not keep plan node names, what each candidate index touches, vacuum state or the roles table,
so a report rendered from one leaves those parts out.

The page also carries the review itself as JSON, in an inert `<script type="application/json" id="mirqab-review">`
element that the browser does not run. It is the same document as `mirqab run --json`, with secrets masked.
`mirqab listen` reads it, and `mirqab.review_from_html()` returns it as a `Review`. The slides do not carry it.

## What is sent to the LLM

The analysis is deterministic. An LLM is optional: when you choose one, it rewrites the findings in
plain language from the measurements Mirqab already took. With `none`, nothing leaves your network except the
Slack message and the report attached to it.

One request per run, covering at most 8 findings. For each finding: the statement text as PostgreSQL
stores it (values are already replaced by `$1`, `$2`…), calls, share of time, mean time, rows and
blocks per call, the diagnosis and Mirqab's own explanation, the plan shape, the candidate index, and
the tables involved with row counts, sizes and existing index names and columns, plus the other
reviewed statements that read or write the candidate's table, and, when a staging trial ran, its status and
the before and after numbers (blocks and time per call, estimated cost), and the name of an equivalent index the
trial database already has; when the production planner was asked with a hypothetical index, its status, reason,
estimated cost before and after, estimated index size and plan node; when a [measured run](how-it-works.md#measured-runs)
ran, its status or skip reason, its totals (time, blocks, blocks from disk, I/O time, rows), its top nodes (node type,
table, index, loops, rows per loop, exclusive blocks, rows removed by a filter, heap fetches), its observations and
where its plan differs from the generic plan. The sampled parameter values, and the conditions and filters of the
measured plan, are never sent. A finding's recorded decision is sent as "declined: <reason>" or "pull request
recorded" (not the URL), and its automatic attempts with their service, day and reason. For each finding of the
previous review: its label and rank, status, equivalent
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
