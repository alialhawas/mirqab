# <img src="assets/mirqab-database.svg" alt="" width="34" height="35" align="absmiddle"> Mirqab · مرقاب

**Which PostgreSQL queries cost the most time, and did the last change help?**
Mirqab reviews your database in read-only mode and shows the results in a local HTML report, slides or Slack.
It works without an LLM.

In Arabic, **مرقاب** means *lookout post*. The trailer follows three ways to reduce database work.
A search runs once for both the list and its total, a report checks each sender once, and a test index skips deleted records.

[![Watch Mirqab compare three changes. Caching cut weekly lookups by 52%, a query rewrite cut blocks read per report by 83.9%, and an index test cut block accesses per count by 94.3%.](media/mirqab.webp)](media/mirqab.mp4?raw=true)

[**Watch the trailer (33s)**](media/mirqab.mp4?raw=true) ·
[Results](media/README.md#trailer) ·
[Walkthrough (81s)](media/walkthrough.mp4) ·
[Terminal setup](media/setup.mp4) ·
[Sample slides](#did-the-change-help) ·
[Slack preview](#connect-to-slack) ·
[Setup guide](docs/setup.md)

## Try the sample without a database

From the repository root, use [uv](https://docs.astral.sh/uv/) to turn the bundled shop review into two HTML files.
You can skip configuration, database access and Slack.

```bash
uv run mirqab report clients/fixtures/review.json --output shop
```

Open `shop-slides.html` for the overview or `shop-details.html` for the SQL and measurements.
Start with finding 2 to see the [open orders example](#would-an-index-help).

## Try it on your database

Use Python 3.11+, PostgreSQL 13+ with `pg_stat_statements`, and a
[read-only role](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md#reader-role).
Connect directly or through Metabase.

```bash
uv tool install mirqab
mirqab init --slack-method none --llm-provider none --no-trial
mirqab check
mirqab run --dry-run --no-llm --output review.md
```

Open `review-slides.html` or `review-details.html`. **Dry runs still query the database**
and save a local snapshot of counters and SQL text. Keep `measure_findings = "off"` under `[review]`
for a first look (the default). To save the findings for follow-up, run `mirqab run --no-slack --no-llm`.

<details>
<summary>Watch the terminal setup with a local demo database</summary>

[![Setup recording showing installation, the connection check and a local report](media/setup.gif)](media/setup.mp4)

[Open the setup recording (MP4)](media/setup.mp4)

</details>

## Connect to Slack

Mirqab posts a summary in your channel and attaches the slides and full report in the thread.
In this fictional shop, the orders query got faster and the checkout query got slower.

<img src="docs/images/slack-review.png" width="558" alt="Sample Slack review. CheckoutSessions rose from 12 to 36 ms per call. Orders fell from 600 to 40 ms per call.">

1. Run `mirqab init --slack-method bot` and follow the wizard to [install the Slack app](docs/setup.md#mirqab-init).
2. In your channel, type `/invite @Mirqab`, then give the wizard the channel ID.
3. Run `mirqab run --no-llm` to post a review.

With [`mirqab listen`](docs/setup.md#answering-in-slack-mirqab-listen) running, reply `prs` in the thread
to list tracked pull requests. The bot reads the attached report without querying the database or using an LLM.

## How Mirqab finds slow queries

```mermaid
flowchart TD
    A["PostgreSQL query counters"] --> B["Rank by total time"]
    B --> C["Inspect EXPLAIN plans"]
    D["Table and index statistics"] --> C
    C --> E["Diagnose and test"]
    E --> F["Built-in explanations"]
    E -.-> G["Optional LLM explanation"]
    F --> H["HTML, slides or Slack"]
    G --> H
    classDef main fill:#16263D,color:#F4F1EA,stroke:#16263D
    classDef optional fill:#FFF3D9,color:#16263D,stroke:#D58910
    class C,E,H main
    class G optional
```

1. **Rank the workload.** Mirqab compares `pg_stat_statements` snapshots for selected application
   roles. The first review uses totals since the last reset. By default it shows up to eight queries
   with at least 1,000 calls and 1% of database time each. A 0.6 ms query called 900,000 times a day consumes 9 minutes.
2. **Inspect the plan.** Plain `EXPLAIN` estimates how PostgreSQL would run a query without executing it.
   Mirqab looks for large sequential scans, index scans that discard most rows, and repeated lookups.
   It also checks for invalid, duplicate and unused indexes.
3. **Explain the findings.** With `--no-llm`, built-in rules write the report. If enabled, an
   [LLM receives SQL text, schema details and measurements](https://github.com/alialhawas/mirqab/blob/dev/docs/setup.md#what-is-sent-to-the-llm)
   after analysis to explain the findings. The model has no database access. Mirqab picks the queries and runs the checks.

## Would an index help?

In the [sample shop review](clients/fixtures/review.json), a query looks up open orders by customer.
Mirqab proposes a partial index on `orders (customer_id)` where `status = 'open'`.

```mermaid
flowchart TD
    Q["Open orders query"] --> M["Measure the existing scan"]
    Q --> H["Simulate with HypoPG"]
    Q --> S["Test a real index on staging"]
    M --> R["1,999,989 rows filtered out<br/>12 returned"]
    H --> P["Estimated cost<br/>61,231 → 8.4"]
    S --> T["Measured blocks per call<br/>5,200 → 24"]
    classDef main fill:#16263D,color:#F4F1EA,stroke:#16263D
    classDef estimate fill:#FFF3D9,color:#16263D,stroke:#D58910
    class Q,R,T main
    class P estimate
```

| Optional check | What the evidence means |
| --- | --- |
| [Measured scan](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md#measured-runs-in-a-review) | `EXPLAIN (ANALYZE, BUFFERS)` **executes** an eligible read-only `SELECT` once with sample parameters. Check time, rows returned and filtered, loops and buffer activity. |
| [HypoPG](https://github.com/alialhawas/mirqab/blob/dev/docs/how-it-works.md#hypothetical-indexes) | When installed, HypoPG lets the planner consider a session-only index without building it. The planner estimates cost in its own units. Measure runtime separately. |
| [Staging trial](https://github.com/alialhawas/mirqab/blob/dev/docs/staging-trial.md) | Mirqab can create and drop a test index on a separate database. Fewer blocks mean fewer pages touched per call. Production savings still need verification. |
| [Before an index PR](docs/staging-trial.md#evidence-before-an-index-pull-request) | Enable `[trial] index_evidence` to compare four groups of staging keys. Use [`mirqab.check_index`](docs/json-and-library.md#check-an-index-candidate) to check the evidence and benchmark writes in a disposable Docker container. |

**Reading the Slack comparison.** The shop query touched 5,200 shared blocks per call before the
staging index and 24 after it, a 99.5% reduction. These counts include cache hits and reads.
The [Slack summary](docs/setup.md#index-comparisons-in-slack) shows the available planner and staging
results even with `index_evidence` off. Check the next production review to see how much time the change saved.

## Did the change help?

The **Since the last review** section compares time and blocks per call for matching queries and flags slower writes.
With less than three days of follow-up data, Mirqab marks the result as too early to judge.
In the sample, one orders query improved from **600 to 40 ms** while a session update slowed from
**12 to 36 ms**. The full report includes recorded PRs, declined changes and prior attempts.

<details>
<summary><strong>View all 14 sample slides and the follow-up report</strong></summary>

These screenshots come from the bundled shop example. Select a slide to see it at full size.

**01 · Review scope and time window**

![Review scope and time window](docs/images/slides/01.png)

**02 · Six queries account for 91% of database time**

![Six queries account for 91% of database time](docs/images/slides/02.png)

**03 · Guide to findings, indexes and next steps**

![Guide to findings, indexes and next steps](docs/images/slides/03.png)

**04 · Checkout session updates read many rows through an existing index**

![Checkout session updates read many rows through an existing index](docs/images/slides/04.png)

**05 · Open orders scan and partial index test**

![Open orders scan and partial index test](docs/images/slides/05.png)

**06 · Frequent user lookups add up to nine minutes a day**

![Frequent user lookups add up to nine minutes a day](docs/images/slides/06.png)

**07 · Repeated orders lookup and the previous index attempt**

![Repeated orders lookup and the previous index attempt](docs/images/slides/07.png)

**08 · Ledger reads need a closer look at the plan**

![Ledger reads need a closer look at the plan](docs/images/slides/08.png)

**09 · Stage updates wait on locks**

![Stage updates wait on locks](docs/images/slides/09.png)

**10 · Index health and an invalid index**

![Index health and an invalid index](docs/images/slides/10.png)

**11 · Indexes to investigate first**

![Indexes to investigate first](docs/images/slides/11.png)

**12 · Which changes have the strongest evidence**

![Which changes have the strongest evidence](docs/images/slides/12.png)

**13 · Workload from other database users**

![Workload from other database users](docs/images/slides/13.png)

**14 · Where to find the full SQL and plans**

![Where to find the full SQL and plans](docs/images/slides/14.png)

**Full report · Before and after**

![The sample report shows a slower session update and an improved orders query](docs/images/slides/followups.png)

</details>

[How it works](https://github.com/alialhawas/mirqab/blob/dev/docs/how-it-works.md) ·
[Check a query rewrite](docs/compare.md) ·
[Read-only safeguards](https://github.com/alialhawas/mirqab/blob/dev/docs/read-only.md) ·
[Python and JSON](https://github.com/alialhawas/mirqab/blob/dev/docs/json-and-library.md) ·
[MIT license](https://github.com/alialhawas/mirqab/blob/dev/LICENSE)
