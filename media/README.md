# Mirqab videos

## Trailer

[Watch Mirqab · مرقاب (33 seconds)](mirqab.mp4?raw=true) · [Animated preview](mirqab.webp)

This silent trailer follows three PostgreSQL findings. Mirqab tells the story in the first person.
In this setup, a separate workflow turned findings into code changes for review.
Running a standard Mirqab review does not deploy changes.

| Start | What changed | Before | After | Result |
|---|---|---:|---:|---|
| 0:02 | The database answered the same question twice. Caching lets the list and its total share one search per request. | 2,619,563 | 1,257,890 | 52% fewer lookups per week |
| 0:11 | The report checked the same people for every message. The rewritten query checks each sender once. | 124,997 | 20,102 | 83.9% fewer database blocks read per report |
| 0:19 | A count excluded deleted records. A test index left them out from the start. | 35 | 2 | 94.3% fewer database block accesses per count |

The six messages in the animation illustrate how the rewrite works. When two people send three messages each through the same channel, six checks become two.

The search comparison covers one week before and one week after deployment. The report returned
the same totals for the same 30 days of data. The index comparison measured a staging test.
The percentages describe database work. They do not measure endpoint response time.

## Walkthrough

[Watch the narrated demo](walkthrough.mp4) · [English captions (WebVTT)](walkthrough.vtt) · [Walkthrough preview](walkthrough.gif)

Why did a query scan 2,000,001 rows to return 12 orders? Follow finding 2 in the
[sample shop review](../clients/fixtures/review.json). The video includes on-screen captions.

| Start | Chapter |
|---|---|
| 0:00 | See the scan and run a local review |
| 0:14 | Find the query by its share of database time |
| 0:22 | Inspect the SQL and rows removed by the filter |
| 0:31 | Check a partial index with HypoPG |
| 0:39 | Compare shared blocks before and after a staging build |
| 0:48 | Share the result in Slack and ask for `sql 2` |
| 1:04 | Check production time per call while the PR is open |
| 1:13 | [Run the shop demo without a database](../README.md#try-the-sample-without-a-database) |

The terminal and Slack scenes are simulations. The Slack example condenses the 0.9.1 summary.
The [measured scan](../docs/read-only.md#measured-runs-in-a-review) and
[staging trial](../docs/staging-trial.md) are optional. The README's first dry run skips both
with the default settings.

## Terminal setup

`setup.gif` and `setup.mp4` show a real run of the set-up in the main README against a throwaway database. This
directory is not part of the PyPI package.

| File | What it is |
|---|---|
| `setup.tape` | the [vhs](https://github.com/charmbracelet/vhs) script: every command and every answer to `mirqab init` |
| `demo-db.sh` | starts (`up`) or removes (`down`) the PostgreSQL 16 container `mirqab-demo-pg` on port 55432 |
| `demo-schema.sql` | invented shop data: customers, products, orders, order_items, the `shop_app` and `mirqab_reader` roles |
| `workload/*.sql` | the pgbench scripts `demo-db.sh` runs as `shop_app`, so there is something to find |
| `record.sh` | records `setup.mp4` with vhs in a throwaway home directory, then makes `setup.gif` from it |

### Re-record

Needs Docker, uv, vhs (`brew install vhs`) and ffmpeg.

```bash
media/demo-db.sh up     # about one minute: loads the data and runs the workload
media/record.sh         # about two minutes; writes media/setup.mp4 and media/setup.gif
media/demo-db.sh down   # removes the container and its volume
```

`record.sh` runs everything with `env -i` and `HOME=/tmp/demo` (set `DEMO_HOME` to change it), so Mirqab cannot
read or write your own config, state or keys, and `uv tool install` installs into that directory only. The path
appears in the recording. Delete the directory afterwards.

The recording uses the default `[review]` settings. In `mirqab init` it chooses `postgres`, the `mirqab_reader`
DSN, the suggested application role `shop_app`, Slack `none`, LLM `none`, no staging trial, a 14-day period, and
stores the DSN in the config file. Nothing is sent to Slack or to an LLM.

Two things happen off camera: the shell prompt is set to `$ `, and `mirqab version` runs once after the install,
so Python compiles the new package before the welcome screen instead of during it.

The frame is 1280x720 with 14 px Menlo and 10 px padding, which gives a 154-column terminal. At that width the
longest lines Mirqab prints in this session (the hypopg suggestion and the prompt about storing secrets) break
only at spaces. The off-camera set-up also writes `tput cols` to `~/.columns` and `record.sh` prints it, so you can
check the width after changing the font or padding. The crontab lines from `mirqab schedule` are longer than any
reasonable width, so the recording trims them with `cut -c 1-154`.
