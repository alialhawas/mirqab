# Checking a rewrite: `mirqab compare`

Some findings are not fixed by an index. A `repeated_subquery` finding reads the same table once per subquery, and a
`join_then_filter` finding looks up one row per outer row before it can filter. Both are fixed by rewriting the
statement. In the review JSON, such a finding has `rewrite` set ([JSON output](json-and-library.md#json-output)).
`mirqab compare` checks a rewrite before it ships. It answers three questions:

1. Do both statements give the same answer? This runs on the staging trial database with shared sample values.
2. Does the rewrite read less? This is measured on the staging trial database.
3. What does the production planner make of it? It plans both statements and, when allowed, runs each plain `SELECT`
   once.

```bash
mirqab compare --queryid 4011225593 --after rewritten.sql
mirqab compare --queryid 4011225593 --after - --json < rewritten.sql > compare.json
mirqab compare --queryid 4011225593 --after rewritten.sql --before original.sql --output pr.md
mirqab compare --queryid 4011225593 --after rewritten.sql --no-production-analyze
```

| Option | Meaning |
|---|---|
| `--queryid` | the original statement's `queryid` in `pg_stat_statements` (the finding's `queryid`) |
| `--after` | a file with the rewritten statement, or `-` for stdin |
| `--before` | a file with the original statement. By default Mirqab uses its text in `pg_stat_statements`, read through the reviewed source |
| `--json` | print one JSON document ([`docs/compare.schema.json`](compare.schema.json)) to stdout. Progress goes to stderr |
| `--output` | write the Markdown report to this file. Without it, and without `--json`, the report is printed |
| `--production-analyze` / `--no-production-analyze` | run each plain `SELECT` once on production, or never. The default is `[compare] production_analyze`, which is on |
| `--config` | as for every command |

The exit code is 0 when the verdict is `improved`, 2 when it is `not_improved`, `not_equivalent` or `untested`, and
1 on an error. An error is a configuration problem, a connection failure, a failed read-only check, or input that
cannot be compared. With `--json`, an error prints `{"schema": 1, "error": "<message>"}`.

The command runs the same [read-only check](read-only.md#read-only-check) as `mirqab run` before it reads anything.

## Parameters

Statements in `pg_stat_statements` carry `$1`, `$2`, … in place of values. In the rewritten statement, **`$n` means
the same value as `$n` in the original**. The rewrite may leave some numbers out. It may not use a number the
original does not have, and Mirqab refuses it with exit code 1. Mirqab does not renumber parameters, so keep the
original's numbers when you rewrite.

Both statements must be the same kind. Mirqab compares `SELECT` with `SELECT`, `UPDATE` with `UPDATE` and `DELETE`
with `DELETE`. Other kinds are refused.

## Same answer on staging

This step needs the [staging trial](staging-trial.md). Without it, `equivalent` is `null` and the verdict is
`untested`. Mirqab first runs the [same-instance guard](staging-trial.md#same-instance-guard), which refuses the
reviewed database itself. Then:

- **Sample values** come from the trial database's statistics, as in the trial. The first set is the trial's own:
  the most common values, with values taken jointly from one row where columns are compared together. The second
  set is the middle histogram bounds. It is skipped when it gives the same values as the first. Both statements get
  the same value for the same `$n`.
- **Sparse staging data.** When parameters lack statistics or every input returns an empty result, Mirqab can
  recover equality values from up to three public staging tables referenced by the original SQL. Each read
  considers up to 5,000 qualifying rows under the trial statement timeout. Values from the same table stay
  together. At most three distinct additional input sets are compared. The report labels these sets `observed`
  and keeps their values private. This fallback never reads rows from production or inserts rows into staging.
  An empty table or an unsupported parameter can still leave a comparison untested.
- **The comparison** runs both statements in one `READ ONLY` statement on the trial database, under the trial's
  statement timeout, so both see the same snapshot. Each result row is reduced to the md5 of its text form. Mirqab
  then compares the number of rows and the sorted list of those hashes. This compares the results as **multisets**:
  a duplicate row counts as often as it appears, and a NULL is a value like any other (`(1,)` and `(1,"")` differ).
  Columns are compared in order, and their names are not compared.
- **Order** is compared too when the original has a top-level `ORDER BY`. The rows must then come back in the same
  sequence. Rows that tie on the `ORDER BY` columns may legitimately come back in a different order, and Mirqab
  reports that as a difference. Add a tie-breaker to both statements if that happens.
- **An `UPDATE` or `DELETE`** is never executed. Mirqab compares the rows it *would* change: `SELECT DISTINCT
  <target>.tableoid, <target>.ctid FROM … WHERE …`. It does not compare the values an `UPDATE` sets. When the `SET`
  or `RETURNING` lists differ in text, `equivalent` is `null`. A rewrite that changes a different table is not
  equivalent.

`equivalent` is `true` when every set of sample values gave the same result. It is `false` when any set differed,
and the report names the set and how it differed (row counts, or the same count with other rows, or the same rows in
another order). Without a mismatch, any failed comparison, missing inputs, all-empty results or a scalar
`COUNT` that only returns zero leave the verdict untested. Errors are reported by their PostgreSQL condition name only, because the
message can carry a sample value.

This is a test, not a proof. Two statements can agree on every sample and still differ on other values. Compare a
rewrite of a rarely used branch with `--before` and values that reach it.

## Faster on staging

Both statements are measured as in the trial: one warm-up, then `[trial] runs` runs of `EXPLAIN (ANALYZE, BUFFERS)`
with the first equivalent input that produced matches, in `READ ONLY` transactions. The median is reported. An `UPDATE` or `DELETE` is
measured as its `SELECT 1 FROM … WHERE …` form. The report gives blocks and time per call, plus a plan summary: the
top node, each scan with its table and index, and the indexes used.

## Production plan

Both statements are planned through the reviewed source with `EXPLAIN` (no `ANALYZE`), so nothing runs:

- **`generic`**: on PostgreSQL 16 and later, with a direct connection, `EXPLAIN (GENERIC_PLAN)` plans `$n` as
  parameters. Each statement's parameters are renumbered `$1…$n` for this step only.
- **`sample_values`**: otherwise (Metabase cannot send `$n`), the statements are planned with sample values taken
  from production's `pg_stats`. No table rows are read on production. An `UPDATE` or `DELETE` the reader role may not
  plan is planned as its `SELECT` form.
- **`placeholders`**: when production's statistics give no value for a parameter, Mirqab plans with the
  placeholders the review uses.

## Production run (the one statement Mirqab executes on production)

With `production_analyze` on, Mirqab runs `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` **once** for each statement on
the reviewed database, with sample values from production's `pg_stats`. This is
[the one place Mirqab runs a statement on the reviewed database](read-only.md#the-one-place-mirqab-runs-a-statement-on-the-reviewed-database).
It is skipped, with the reason in the report, unless all of these hold, checked in this order:

1. The source is a direct `postgres` connection. Through Metabase the run is always skipped, because Metabase cannot
   limit its run time on the database server ([why](read-only.md#the-one-place-mirqab-runs-a-statement-on-the-reviewed-database)).
   The production plans (plain `EXPLAIN`) still run.
2. Both statements are `SELECT`s. An `UPDATE` or `DELETE` never runs on production, not even as its `SELECT` form.
3. When staging is configured, the comparison must establish equivalent results with at least one match.
4. The original's mean time on production is known (its `queryid` is in `pg_stat_statements`) and is at most
   `max_production_mean_ms` (2,000 ms by default).
5. Both production plans were read, and the rewrite's estimated cost is at most `max_cost_ratio` (10 by default)
   times the original's.
6. Production's statistics give a value for every parameter.
7. Each statement, with its values in place, passes the production guard: exactly one plain `SELECT` and only
   read-only functions ([what the guard allows](read-only.md#the-one-place-mirqab-runs-a-statement-on-the-reviewed-database)).

On a direct connection, each run happens in its own `READ ONLY` transaction with `SET LOCAL statement_timeout`
(`production_timeout_ms`, 10,000 ms by default), and the transaction is rolled back afterwards. A timeout or error
is reported as `failed`. The error message is not reported, because it could carry a sample value.

## Verdict

| Verdict | When |
|---|---|
| `not_equivalent` | `equivalent` is `false` |
| `untested` | `equivalent` is `null`, staging did not measure both statements, or a production plan is missing |
| `improved` | staging blocks per call fall by at least `min_block_reduction_pct` (50% by default), the production estimated cost does not rise, and no measurement shows the rewrite [clearly slower](#clearly-slower). When the original timed out on staging and the rewrite did not, that counts as a fall. When both read under 10 blocks, staging cannot show a difference, and the verdict is not `improved` |
| `not_improved` | anything else; the sentence says which condition failed |

Each verdict comes with one sentence that gives the numbers it rests on.

### Clearly slower

Fewer staging blocks and a lower estimated cost do not make a rewrite `improved` when a measurement contradicts them.
The verdict is `not_improved`, and the sentence names the figure that got worse, when any of these is at least twice
the original's and also higher by a minimum amount:

| Figure | Minimum rise |
|---|---|
| production run, blocks per call | 10 blocks |
| production run, time per call | 10 ms |
| staging, time per call | 10 ms |

The production run outranks staging: when it shows the rewrite clearly slower, the verdict is `not_improved` whatever
staging says. A rewrite that times out on production counts as having taken `production_timeout_ms`. A production run
that is not slower does not make up for a staging time that is. One run is one sample, so a smaller difference is
reported in the table and does not change the verdict. Without a production run, staging and the estimated cost decide.

## Output

The Markdown report is meant for a pull request description. It holds:

- the verdict and its sentence
- the original and rewritten SQL
- a before/after table (staging blocks and time, production estimated cost, production blocks and time of the
  single run)
- the same-answer result for each set of sample values
- the plans, collapsed in `<details>`
- a "Not tested" list of every check that did not run and why

The JSON document has `schema: 1` and `kind: "compare"`, and is described field by field in
[`docs/compare.schema.json`](compare.schema.json):

| Field | Contents |
|---|---|
| `verdict`, `sentence` | as above |
| `before`, `after` | `sql`, `kind`, `origin` (`pg_stat_statements` or `file`), `parameters` (the `$n` numbers used) |
| `production` | the original's `mean_ms` and `calls` in `pg_stat_statements`, or `null` |
| `equivalence` | `equivalent` (`true`, `false`, `null`), `reason`, `compares` (`rows` or `target_rows`), `ordered`, `sets[]` (`kind`, `description`, `equivalent`, `rows_before`, `rows_after`, `order_checked`, `order_matches`, `reason`) |
| `staging` | `measured`, `reason`, `database`, `host`, `runs`, `sample_values` (what kind of values, never the values), `before`, `after` |
| `production_plan` | `method` (`generic`, `sample_values`, `placeholders`), `reason`, `before`, `after` (plans) |
| `production_run` | `status` (`measured`, `skipped`, `failed`, `off`), `reason`, `before`, `after` |
| measurements | `blocks_per_call`, `ms_per_call`, `runs`, `timed_out`, `plan` |
| plans | `top_node`, `cost`, `scans[]` (`node`, `relation`, `index`), `indexes`, `text` (the node tree) |
| `not_tested` | strings |

Neither output prints sample values, DSNs or keys. The plans leave out their conditions, because with sample values
in place those would show them. The SQL is printed as given, with `$n` in place of values.

## Settings (`[compare]` in the config)

Every number must be finite and greater than zero, and `production_timeout_ms` a whole number. Any other value is a
configuration error.

| Setting | Default | Meaning |
|---|---|---|
| `production_analyze` | true | run each plain `SELECT` once on production (direct connection only; Metabase skips it); `--no-production-analyze` turns it off for one call |
| `max_production_mean_ms` | 2000 | skip the production run when the original's production mean time is above this |
| `max_cost_ratio` | 10 | skip the production run when the rewrite's production estimated cost is more than this times the original's |
| `min_block_reduction_pct` | 50 | how much staging blocks per call must fall for `improved` |
| `production_timeout_ms` | 10000 | `statement_timeout` for each production run (direct connection only) |

## Library

```python
import mirqab

config = mirqab.load_config()
comparison = mirqab.run_compare(config, "4011225593", open("rewritten.sql").read(), production_analyze=False)
print(comparison.verdict, comparison.sentence)
document = mirqab.comparison_to_dict(comparison)    # the `--json` document
markdown = mirqab.render_comparison(comparison)     # the Markdown report
```

`run_compare` raises `mirqab.CompareError` for input that cannot be compared. It raises `mirqab.ReadOnlyError`,
`mirqab.ConfigError` and `mirqab.SourceError` as `run_review` does. Pass `before_sql=` to give the original, and
`source=` to use an open source.
