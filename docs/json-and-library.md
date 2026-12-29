# JSON output and Python library

## JSON output

`mirqab run --json` prints exactly one JSON document to stdout and nothing else; progress, the dry-run preview,
tables and warnings go to stderr. It combines with `--dry-run` (no Slack post), `--trial`/`--no-trial`, `--no-llm`,
`--no-hypothetical`, `--no-slack` and `--output` (the Markdown and HTML reports are still written).

```bash
mirqab run --json --dry-run --no-llm --output /tmp/mirqab.md > review.json
```

Exit codes do not change. When the run fails before a review exists (configuration, connection, read-only check),
stdout carries `{"schema": 1, "error": "<message>"}` and the exit code is not 0. When the review exists but the Slack
post fails, stdout carries the full review with `slack.error` set, and the exit code is 1.

Configured secrets are masked as `****` inside text values. Keys, timestamps, `mirqab_version` and values from a fixed
set (such as `status` and `rule`) are never masked, so the document always follows its schema.

The document never holds secrets, the sample values used on the trial database, or those of a measured run on
production. Numbers are JSON numbers (percentages as 0–100, `disk_share` as 0–1, times in milliseconds), timestamps
are ISO 8601 UTC (`2026-11-22T06:00:00Z`), and absent values are `null`. The schema is
[`docs/review.schema.json`](review.schema.json) (JSON Schema draft 2020-12); example documents are
[`clients/fixtures/review.json`](../clients/fixtures/review.json) and
[`clients/fixtures/review-stopped.json`](../clients/fixtures/review-stopped.json).

| Field | Contents |
|---|---|
| `schema` | `1` |
| `mirqab_version`, `database`, `source`, `server_version` | strings; `source` carries no credentials |
| `generated_at` | when the review was made |
| `stopped` | why the review stopped early (for example `pg_stat_statements` is missing), or `null` |
| `period` | `start`, `end`, `days`, `first_run`; `null` when stopped |
| `covered_share_pct` | the findings' share of the reviewed roles' time |
| `projection` | the [expected saving](how-it-works.md#the-total) if every suggestion is applied: `share_saved_pct`, `hours_per_day_saved` (per finding the largest estimate, added up), `ceiling_share_pct`, `ceiling_hours_per_day` (what the suggestions Mirqab cannot estimate could add at most), `findings_estimated`, `findings_with_ceiling`, `sentence`, `not_counted` (findings whose index estimate is not counted, by `not_counted_reason`; missing in documents of earlier engines); `null` when stopped. Missing in documents of earlier engines |
| `notes` | strings |
| `roles` | `reviewed` (names), `auto_selected`, `ignored` (`role`, `reason`) |
| `thresholds` | `min_calls`, `min_share_pct` |
| `findings[]` | `rank`, `new` (`true` when the statement was not among the previous review's findings; `null` without a previous review; missing in documents of earlier engines), `label`, `kind`, `tables`, `role`, `queryid`, `rule` (the diagnosis code), `headline`, `reason`, `explanation`, `share_pct`, `calls`, `calls_per_day`, `mean_ms`, `blocks_per_call`, `rows_per_call`, `disk_share`, `flags`, `candidate_index`, `plan_note`, `statement`, `explained`, `hypothetical`, `trial`, `statistics`, `index_projection`, `option`, `rewrite`, `measured`, `decision`, `attempts` |
| `findings[].explained` | the LLM's `what_it_does`, `why_slow`, `what_to_try`, `watch_out`, or `null` |
| `findings[].hypothetical` | `null` when the finding has no candidate index; otherwise what the production planner did with it as a [hypothetical index](how-it-works.md#hypothetical-indexes): `status` (`would_use`, `would_not_use`, `untested`, `not_run`), `reason` (with `untested` and `not_run`; with `would_not_use` through Metabase, "through Metabase the session of the plan cannot be proven"; else `null`), `cost_before` and `cost_after` (the planner's estimated total cost without and with the index), `index_bytes` (hypopg's size estimate, with `would_use`), `plan_node` (the node that uses the index, or that reads the table) |
| `findings[].trial` | `null`, or `status`, `sentence`, `reason`, `trial_rows`, `production_rows`, `build_ms`, `index_bytes`, `blocks_before`, `blocks_after`, `ms_before`, `ms_after`, `cost_before`, `cost_after`, `timed_out_before`, `timed_out_after`, `existing_index`, `existing_index_used`, `missing_samples`, `unanalyzed_tables`, `build_wait_s` (seconds of the build spent waiting for other transactions on the trial database; `null` when it could not be polled), `schema_difference`. With `already_present` only the `*_after` numbers are set: they describe the trial database as it is, with its existing index. `build_wait_s` and `schema_difference` are missing in documents of earlier engines |
| `findings[].trial.schema_difference`, `findings[].statistics.trial.schema_difference` | `null` when production's index list or the trial database's could not be read, or how the [staging and production indexes](staging-trial.md#staging-and-production-indexes) of the statement's tables differ: `tables`, `staging_only`, `production_only` (index names), `plan_uses` (the indexes only staging has that a staging plan of the statement used), `sentence` (`null` when they match) |
| `findings[].statistics` | `null`, or a [statistics candidate](how-it-works.md#statistics-candidates): `sql`, `schema`, `table`, `columns`, `estimated_rows` (the production planner's estimate for the driving scan), `other_statements`, `trial` (`null`, or `status` (`confirmed`, `small_gain`, `plan_unchanged`, `not_reproduced`, `untested`), `sentence`, `reason`, `estimate_before`, `estimate_after`, `actual_before`, `actual_after`, `plan_changed`, `blocks_before`, `blocks_after`, `ms_before`, `ms_after`, `timed_out_before`, `timed_out_after`, `trial_rows`, `production_rows`, `missing_samples`, `unanalyzed_tables`, `dependencies` (the degrees `ANALYZE` measured: `columns`, `column`, `degree`), `schema_difference`), `projection`. Missing in documents of earlier engines |
| `findings[].index_projection`, `findings[].statistics.projection` | `null`, or what the suggestion is [expected to save on production](how-it-works.md#production-projection): `kind` (`index`, `statistics`, `option`), `share_saved_pct` (0 to the finding's `share_pct`), `hours_per_day_saved`, `ceiling` (`true`: an upper bound, not an estimate), `basis` (the evidence it rests on), `confidence` (`normal`, `low`), `blocks_per_call_before`, `blocks_per_call_after`, `blocks_per_row` (index), `rows_estimate_before`, `rows_estimate_after` (statistics: the planner's estimate without and with them; index: the rows read through it per call), `reason`, `counted` (`false`: an index estimate left out of `projection` at the top, for `not_counted_reason`), `not_counted_reason` (`null` when counted; otherwise [why](how-it-works.md#candidate-index): `staging_not_used`, `staging_no_gain`, `underestimated_rows`, `untested`; with `underestimated_rows` the blocks per call after lie between `blocks_per_call_after` and `blocks_per_call_before`), `sentence`. `basis` ends with where an index estimate's rows came from (`; rows: production planner`, `; rows: production statistics`, `; rows: production statistics corrected by staging dependencies`). A client that meets a `kind`, `confidence` or `not_counted_reason` it does not know reads it as unknown. Missing in documents of earlier engines |
| `findings[].rewrite` | `null`, or a finding whose fix is a rewrite rather than an index: `reason` (`repeated_lookup`, `start_from_filtered_table`; a client that meets a value it does not know reads it as unknown) and `detail` (one sentence). Check a rewrite with [`mirqab compare`](compare.md). Missing in documents of earlier engines |
| `findings[].measured` | `null` when `[review] measure_findings` is off or did not select the finding; otherwise its [measured run](how-it-works.md#measured-runs): `status` (`measured`, `skipped`, `failed`), `reason` (with `skipped` and `failed`; else `null`), `sample_values` (where the parameter values came from; the values themselves are never exported), `ms`, `blocks` (shared hit and read; `null` when the plan has no buffer counts), `blocks_read` (from outside shared_buffers), `io_ms` (`null` without `track_io_timing`), `rows`, `temp_blocks`, `top_node`, `nodes[]` (the nodes that read the most: `node`, `relation`, `index`, `relationship` (`InitPlan` or `SubPlan` when the node heads one), `loops`, `rows_per_loop`, `rows` (over all loops), `rows_removed_by_filter`, `heap_fetches`, `blocks` (exclusive: the node's own, over all loops; over every node of the plan, not only these, they add up to `blocks`), `blocks_per_loop`, `share_pct`), `observations[]` (`kind`: `repeated_probe`, `filter_after_read`, `spill`, `heap_fetches`, `disk_bound`; `sentence`; `short`), `disagreements[]` (where the measured plan reads a table another way than the generic plan: `table`, `planned`, `measured`, `sentence`), `rule_supported` and `candidate_supported` (`false` when the finding's rule, one of `seq_scan_big_table`, `index_then_filter`, `join_then_filter`, `sort_before_limit`, read its pattern in an access path the measured plan does not use, and then its `candidate_index` is not supported either; `null` for other rules or without a candidate), `summary` (the Slack line), `caveat`. A client that meets a `status` or `kind` it does not know reads it as unknown. Missing in documents of earlier engines |
| `findings[].decision` | the decision recorded for the statement's `queryid` with [`mirqab decide`](how-it-works.md#since-the-last-review), with or without a previous review: `kind` (`declined` or `pr`), `reason` (with `declined`; else `null`), `pr_url` (with `pr`; else `null`), `decided_at`; or `null`. Missing in documents of earlier engines |
| `findings[].attempts` | the [automatic attempts](how-it-works.md#since-the-last-review) recorded with `mirqab attempt` that opened no pull request, oldest first, one per service: `by` (the service's short name), `reason`, `attempted_at`. `[]` when none. Missing in documents of earlier engines |
| `findings[].option` | `null`, or a suggestion that needs a code or schema change: `text` and `projection` (its ceiling, the statement's whole share). Missing in documents of earlier engines |
| `inactive[]` | statements that stopped running: `label`, `share_pct`, `calls_per_day`, `expected_calls` |
| `previous_reading` | the reading the inactive check compared with, or `null` |
| `followups[]` | [since the last review](how-it-works.md#since-the-last-review); `[]` without a previous review: `label`, `queryid`, `previous_rank`, `current_rank` (its rank in this review, `null` when it is no longer among the findings), `previous_review_at`, `status` (`applied`, `declined`, `in_progress`, `stopped`, `open`), `index`, `decision` (`kind` `declined` or `pr`, `reason`, `pr_url`, `decided_at` (missing in documents of earlier engines); or `null`), `result` (`improved`, `worse`, `mixed`, `too_early`, `no_clear_change`, or `null` when the statement stopped; a client that meets a value it does not know reads it as unknown), `before` and `after` (`mean_ms`, `blocks_per_call`; `after` is `null` when stopped), `after_since` (the start of the window `after` covers: the end of the previous review's period, or the start of this one), `writes_slower`, `read_ms_saved_per_day` and `write_ms_added_per_day` (with `applied`; otherwise `null`), `revert_sql` (printed only; Mirqab never runs it), `notes` (strings, for example that an equivalent index already existed at the previous review). `current_rank` and `after_since` are missing in documents of earlier engines |
| `hygiene` | `usage_window`, `unused[]` (`index`, `table`, `schema`, `bytes`, `scans`, `last_scan`, `table_writes`, `hide_check`), `duplicates[]` (`index`, `table`, `schema`, `bytes`, `scans`, `covered_by`, `hide_check`), `invalid[]` (`index`, `table`, `schema`, `bytes`), `fk_missing[]` (`constraint`, `table`, `schema`, `columns`, `referenced_table`, `table_rows`) |
| `hygiene.*[].hide_check` | what the production planner does with the index [hidden](how-it-works.md#drop-candidates-with-the-index-hidden): `status` (`safe_to_drop`, `keep`, `not_used`, `untested`, `not_run`; a client that meets a value it does not know reads it as unknown), `reason` (with `not_used`, `untested`, `not_run`), `statements[]` (the statements whose plan used it: `queryid`, `rolname`, `label`, `outcome` (`switches`, `slower`, `seq_scan`, `unproven`, `untested`), `uses_after`, `node_after`, `cost_before`, `cost_after`, `reason`). Missing in documents of earlier engines |
| `hygiene.usage_window` | how long the [index usage counts cover](how-it-works.md#how-long-the-index-usage-counts-cover): `kind` (`reset`, `lower_bound`, `unknown`), `since`, `days`, `sentence`. Missing in documents of earlier engines |
| `other_users[]` | `role`, `share_pct`, `hours`, `slow_statements`, `heaviest[]` (`statement`, `calls`, `mean_ms`, `blocks_per_call`) |
| `hypopg` | `installed_version`, `available_version` (each `null` when absent), `used` (at least one candidate was created as a hypothetical index), `note` (why it was not used: not installed, not available, turned off, or the detection failed; else `null`), `suggestion` (when hypopg is missing or older than 1.4.0 and not turned off: what it would check and how to install or update it; else `null`; missing in documents of earlier engines); `null` when the review stopped early |
| `llm` | `model`, `overview`, or `null` |
| `trial` | `database`, `host`, `role`, `tested`, `candidates`, `statistics_tested`, `statistics`, `statistics_distinct` (statistics candidates with different SQL; these three are missing in documents of earlier engines), `reason`, `warnings`, or `null` |
| `slack` | `posted`, `messages` (count), `error`; `channel_id` and `thread_ts` (where the summary was posted with a bot token, else `null`), `attached[]` (the file names attached in its thread, in order), `not_attached` (why they were not attached, else `null`). These four are missing in documents of earlier engines |
| `report_path` | the Markdown report this run wrote, or `null` |

`mirqab compare --json` prints a separate document, with `"kind": "compare"`
([`docs/compare.schema.json`](compare.schema.json), fields in [Checking a rewrite](compare.md#output)).

`mirqab report review.json` renders the slides and the HTML report (or, with `--output r.md`, the Markdown report)
from a saved document without a database. The document does not keep plan node names, what each candidate index touches, vacuum
state or the roles table, so those parts are left out of a report rendered from it. `slack.messages` counts the
chat messages; `slack.attached` names the files attached in the thread.

The full HTML report carries this document, with secrets masked, in an inert
`<script type="application/json" id="mirqab-review">` element. `mirqab.review_from_html(page)` reads it back.

The Java and .NET clients read this document: see [`clients/java`](../clients/java/README.md) and
[`clients/dotnet`](../clients/dotnet/README.md).

## Index evidence in JSON

With [`[trial] index_evidence = true`](staging-trial.md#collect-the-evidence), a finding can include
`findings[].index_evidence`. The field is absent when the extra probe is disabled or skipped.
A failed probe can return just `reason`. Check for `pairs` before displaying results, since the probe
can collect catalog information without completing the comparison.

| Field | Meaning |
|---|---|
| `role`, `queryid`, `table`, `candidate` | Identify the statement and proposed index. |
| `overlaps`, `all_visible`, `writes` | Valid indexes sharing the first key, the fraction of all-visible pages (0–1 when known), and inserts plus non-HOT updates and deletes on the reviewed table. |
| `runs`, `pairs[]` | Five measured runs per side for each staging group in order of frequency (`small`, `median`, `p95`, `large`). |
| `pairs[].before`, `pairs[].after` | Matching scan rows (`rows`), median and maximum execution time (`ms`, `max_ms`), and median counts of shared hits plus reads (`blocks`), shared reads alone (`reads`), filtered rows (`removed`) and heap fetches (`heap`). |

The probe exports measurements and catalog facts. The sampled key values stay out of the document.

## Check an index candidate

Pass one **exported finding dictionary** to `mirqab.check_index`. For a Python `Review`, get the
dictionaries from `mirqab.review_to_dict(review)["findings"]`. To preview a saved review without Docker,
run this with the Python environment that has Mirqab installed.

```python
import json
from pathlib import Path

import mirqab

document = json.loads(Path("review.json").read_text(encoding="utf-8"))
for finding in document["findings"]:
    if finding.get("candidate_index"):
        check = mirqab.check_index(finding)
        print(finding["rank"], check.reason or "Ready for the write benchmark")
```

Preview always returns `ready=False`. A `reason` of `None` means the saved evidence passed the
[read checks](staging-trial.md#what-the-pr-check-requires). To benchmark one candidate, choose its
rank from the preview and continue in the same script.

```python
rank = 2  # Replace with a candidate rank from the preview.
finding = next(f for f in document["findings"] if f["rank"] == rank)
check = mirqab.check_index(finding, benchmark=True)
if check.ready:
    print(check.markdown)
else:
    print(check.reason)
```

Only a qualifying finding starts the disposable PostgreSQL 17 Docker container. If Docker fails,
`ready` stays false and `reason` explains the failure. Review the synthetic write timings yourself.
Mirqab applies no write-overhead threshold and makes no changes on GitHub.

## Use as a library

```python
import mirqab

config = mirqab.load_config()                       # or load_config("path/to/config.toml")
review = mirqab.run_review(config, state_path="state.db", llm=False, trial=None,
                           progress=print)          # collects and analyses; never posts
for finding in review.findings:
    print(finding.rank, finding.label, f"{finding.share_pct:.0f}%", finding.candidate_index or "")
markdown = mirqab.render_markdown(review)           # the full report
page = mirqab.render_html(review)                   # the same report as one self-contained HTML page
mirqab.write_html(review, "mirqab-report-details.html")
deck = mirqab.render_deck(review)                   # the Slideify slides
mirqab.write_deck(review, "mirqab-report-slides.html")
document = mirqab.review_to_dict(review)            # the `--json` document
mirqab.post_to_slack(review, config, state_path="state.db")  # returns the number of messages sent
review.delivery.channel_id, review.delivery.thread_ts  # where the summary was posted (bot token), or ""
review.delivery.attached                            # the files attached in the thread, in order, or []
review.delivery.not_attached                        # why they were not attached, or ""

saved = mirqab.load_review("review.json")           # a saved `--json` document (a path or a parsed dict)
print(mirqab.render_html(saved))
same = mirqab.review_from_html(open("mirqab-shop-2026-11-22-details.html", "rb").read())
```

`run_review` applies the same read-only check as the command line and raises `mirqab.ReadOnlyError` (with the
problems in `.report`) for a source that can change data. It raises `mirqab.ConfigError` for an incomplete
configuration and `mirqab.SourceError` when the database cannot be read. `trial=None` runs the staging trial when
it is configured, `True` asks for it, `False` turns it off. `hypothetical=None` follows
`[review] hypothetical_indexes`, `False` turns hypothetical indexes off for this call, as `--no-hypothetical` does.
`render_slack(review, style="short")` returns the Slack messages without sending them; `style="full"` gives the
longer summary and the detail messages. `post_to_slack` uses `[slack] style`. With a bot token it uploads
`render_deck(review)` and then the full HTML report into the summary's thread and needs the `files:write` scope.
Without it, the short style posts one thread reply that says why, the full style posts the details as messages, and
`review.delivery.not_attached` says why. With a webhook only the summary is posted (short) or the summary and the
detail (full). With `state_path`, `post_to_slack` stores the summary's thread for a review that `run_review` stored,
so `mirqab decide --announce` can post in it. `render_html(review, secrets)` and `write_html(review, path, secrets)`
mask those values in the embedded review. `load_review` and `review_from_html` raise
`mirqab.ReviewDocumentError` for a file that is not a saved review (an error document, another schema version, or a
page without the embedded review).

`run_review` saves findings for the next review's "Since the last review" section. Pass `remember=False`
to skip that history. Mirqab still saves a local counter snapshot and runs any configured staging trial.
Use `remember=False, trial=False, llm=False` to match `mirqab run --dry-run --no-llm` with respect to
history, staging and LLM calls. Both paths respect `[review] measure_findings`.
The package ships type hints (`py.typed`).

`mirqab.run_compare(config, queryid, after_sql)` checks a rewrite as `mirqab compare` does and returns a
`mirqab.Comparison`; `mirqab.comparison_to_dict` and `mirqab.render_comparison` give its JSON document and Markdown
report ([Checking a rewrite](compare.md#library)).
