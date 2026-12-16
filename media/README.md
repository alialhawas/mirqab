# Mirqab videos

[From a slow query to a Slack thread](walkthrough.mp4) is a narrated walkthrough with captions.
[The preview](walkthrough.gif) links to it in the main README.

The terminal and Slack screens are simulations. The workload, plan measurements, index trials and
follow-ups come from the [shop fixture](../clients/fixtures/review.json). The Slack mockup uses
the short summary from `render_slack` and the listener’s response to `sql 2` with the LLM off.
The example uses a separate measured run and staging trial to illustrate optional checks.
A fresh install with the README’s preview settings skips those checks.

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
