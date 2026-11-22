import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from mirqab import __version__, fmt
from mirqab import collect as collect_mod
from mirqab.analyze import statements as S
from mirqab.analyze.sqltext import short_query
from mirqab.config import (
    ENV_SECRETS,
    Config,
    ConfigError,
    default_config_path,
    default_state_path,
    load_config,
    mask,
    redact,
    save_config,
    to_toml,
)
from mirqab.pipeline import build_review, source_key, take_snapshot
from mirqab.report_markdown import write_markdown
from mirqab.report_slack import render_slack
from mirqab.slack import BotTransport, SlackError, WebhookTransport
from mirqab.sources import make_source
from mirqab.sources.base import Source, SourceError
from mirqab.state import StateStore

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Read-only PostgreSQL performance review, posted to Slack.")
console = Console(highlight=False)
err = Console(stderr=True, highlight=False)

ConfigOpt = Annotated[Path | None, typer.Option("--config", envvar="MIRQAB_CONFIG",
                                                help="Config file (default ~/.config/mirqab/config.toml).")]
StateOpt = Annotated[Path | None, typer.Option("--state", envvar="MIRQAB_STATE",
                                               help="State database (default ~/.local/state/mirqab/state.db).")]


def _fail(message: str, cfg: Config | None = None, code: int = 1) -> None:
    text = redact(message, cfg.secrets()) if cfg else message
    err.print(f"[red]error:[/red] {escape(text)}")
    raise typer.Exit(code)


def _load(config: Path | None) -> Config:
    try:
        return load_config(config)
    except ConfigError as exc:
        _fail(str(exc))


def _source(cfg: Config) -> Source:
    try:
        return make_source(cfg)
    except (ConfigError, SourceError) as exc:
        _fail(str(exc), cfg)


def _store(state: Path | None) -> StateStore:
    return StateStore(state or default_state_path())


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command()
def check(config: ConfigOpt = None, state: StateOpt = None) -> None:
    """Test the database connection, privileges and Slack settings."""
    cfg = _load(config)
    with _source(cfg) as source:
        try:
            info = collect_mod.server_info(source)
            hidden = None
            if info.has_pss:
                _, hidden = collect_mod.statements(source, info)
        except SourceError as exc:
            _fail(str(exc), cfg)
    store = _store(state)
    snapshots = len(store.list(source_key(source, info)))
    store.close()
    console.print(_check_table(source, info, hidden, cfg, snapshots))
    if not info.has_pss:
        err.print("pg_stat_statements is missing; `mirqab run` will explain how to enable it.")
        raise typer.Exit(1)


def _check_table(source: Source, info, hidden: int | None, cfg: Config | None, snapshots: int | None) -> Table:
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column(style="bold")
    table.add_column()
    table.add_row("Source", escape(source.name))
    table.add_row("Database", escape(f"{info.database} (as {info.reader})"))
    table.add_row("Server version", f"PostgreSQL {info.version}")
    table.add_row("pg_stat_statements", f"installed ({info.pss_version}, schema {info.pss_schema})"
                  if info.has_pss else "[red]not installed[/red]")
    if info.stats_reset and info.now:
        days = (info.now - info.stats_reset).total_seconds() / 86400
        table.add_row("Statistics window", f"{fmt.duration(days)} since {fmt.day(info.stats_reset)} "
                      f"({info.stats_reset_source})")
    if info.can_read_all_stats:
        detail = "yes (pg_read_all_stats)"
    elif hidden:
        detail = f"[yellow]no[/yellow]: {hidden} entries hidden; GRANT pg_read_all_stats TO {escape(info.reader)}"
    elif hidden == 0:
        detail = "probably: nothing hidden, but the role is not a member of pg_read_all_stats"
    else:
        detail = "unknown"
    table.add_row("Other roles' query text", detail)
    table.add_row("track_io_timing", "on" if info.track_io_timing else "off (disk time not tracked)")
    if collect_mod.uses_generic_plan(source, info):
        plans = "generic plans (EXPLAIN GENERIC_PLAN)"
    elif not info.supports_generic_plan:
        plans = "placeholder values (PostgreSQL < 16 has no GENERIC_PLAN)"
    else:
        plans = "placeholder values (this source cannot send $n parameters)"
    table.add_row("Plans", escape(plans))
    if snapshots is not None:
        table.add_row("Snapshots stored", str(snapshots))
    if cfg is not None:
        if cfg.slack_method == "bot":
            table.add_row("Slack", f"bot token {mask(cfg.slack_token)} → {cfg.slack_channel or '(no channel)'}")
        elif cfg.slack_method == "webhook":
            table.add_row("Slack", f"incoming webhook {mask(cfg.slack_webhook_url)}")
        else:
            table.add_row("Slack", "not configured")
    return table


@app.command()
def snapshot(config: ConfigOpt = None, state: StateOpt = None) -> None:
    """Store a snapshot of pg_stat_statements counters (run daily)."""
    cfg = _load(config)
    store = _store(state)
    with _source(cfg) as source:
        try:
            info = collect_mod.server_info(source)
            if not info.has_pss:
                _fail("pg_stat_statements is not installed; run `mirqab check`.", cfg)
            snap, _ = take_snapshot(source, info, store)
        except SourceError as exc:
            _fail(str(exc), cfg)
    store.close()
    typer.echo(f"Stored snapshot of {len(snap.statements):,} statements at {snap.taken_at:%Y-%m-%d %H:%M} UTC.")


@app.command()
def run(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the Slack messages; send nothing.")] = False,
    period_days: Annotated[int | None, typer.Option("--period-days", min=1, help="Review window in days.")] = None,
    output: Annotated[Path | None, typer.Option("--output", help="Markdown report path.")] = None,
    no_slack: Annotated[bool, typer.Option("--no-slack", help="Write the report only.")] = False,
    config: ConfigOpt = None,
    state: StateOpt = None,
) -> None:
    """Collect statistics, analyse them, write the Markdown report and post to Slack."""
    cfg = _load(config)
    if not (dry_run or no_slack) and not cfg.slack_configured():
        _fail("Slack is not configured: run `mirqab init`, set MIRQAB_SLACK_TOKEN and a channel, "
              "or use --dry-run / --no-slack.", cfg, code=2)
    store = _store(state)
    with _source(cfg) as source:
        try:
            review = build_review(source, cfg, store, period_days=period_days)
        except SourceError as exc:
            _fail(str(exc), cfg)
    store.close()
    report = render_slack(review)
    path = output or Path(f"mirqab-{datetime.now(UTC):%Y-%m-%d}.md")
    write_markdown(review, path)
    if dry_run:
        if cfg.slack_method == "webhook":
            messages = [report.webhook_message(str(path))]
        else:
            messages = report.thread_messages()
        for i, text in enumerate(messages):
            label = "summary" if i == 0 else f"thread reply {i}"
            typer.echo(f"----- Slack message {i + 1} of {len(messages)} ({label}, {len(text)} chars) -----")
            typer.echo(text)
        typer.echo(f"----- end of dry run; nothing was sent. Report: {path} -----")
        return
    typer.echo(f"Report written to {path}")
    if no_slack:
        return
    try:
        if cfg.slack_method == "bot":
            transport = BotTransport(cfg.slack_token, cfg.slack_channel)
            sent = transport.send_report(report)
        else:
            transport = WebhookTransport(cfg.slack_webhook_url)
            sent = transport.send_report(report, str(path))
        transport.close()
    except SlackError as exc:
        _fail(str(exc), cfg)
    typer.echo(f"Posted {sent} Slack message(s).")


@app.command()
def schedule(config: ConfigOpt = None) -> None:
    """Print a cron line and a GitHub Actions workflow."""
    cfg = _load(config)
    exe = shutil.which("mirqab") or "mirqab"
    cfg_path = config or default_config_path()
    log = default_state_path().parent / "cron.log"
    typer.echo(f"""# --- crontab (crontab -e) -------------------------------------------------
# Daily snapshot at 06:00; full review every other Monday at 06:30 (every 14 days).
# Secrets can live in the config file ({cfg_path}) or in the environment of the cron job.
0 6 * * * {exe} snapshot --config {cfg_path} >> {log} 2>&1
30 6 * * 1 [ $(( $(date +\\%s) / 604800 \\% 2 )) -eq 0 ] && {exe} run --config {cfg_path} --output \
{log.parent}/mirqab-latest.md >> {log} 2>&1
# Simpler alternative (1st and 15th of each month):
# 30 6 1,15 * * {exe} run --config {cfg_path} >> {log} 2>&1

# --- .github/workflows/mirqab.yml ----------------------------------------
name: mirqab
on:
  schedule:
    - cron: "0 6 * * *"
  workflow_dispatch:
    inputs:
      review:
        description: "Run the full review now"
        type: boolean
        default: false
jobs:
  mirqab:
    runs-on: ubuntu-latest  # use a self-hosted runner if the database is not reachable from GitHub
    env:
      MIRQAB_CONFIG: .github/mirqab.toml
      MIRQAB_STATE: .mirqab/state.db
      MIRQAB_POSTGRES_DSN: ${{{{ secrets.MIRQAB_POSTGRES_DSN }}}}
      MIRQAB_METABASE_API_KEY: ${{{{ secrets.MIRQAB_METABASE_API_KEY }}}}
      MIRQAB_SLACK_TOKEN: ${{{{ secrets.MIRQAB_SLACK_TOKEN }}}}
      MIRQAB_SLACK_WEBHOOK_URL: ${{{{ secrets.MIRQAB_SLACK_WEBHOOK_URL }}}}
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - name: Restore snapshots
        uses: actions/cache@v4
        with:
          path: .mirqab
          key: mirqab-state-${{{{ github.run_id }}}}
          restore-keys: mirqab-state-
      - run: uv tool install mirqab
      - name: Snapshot, and review every 14 days
        run: |
          if [ "${{{{ inputs.review }}}}" = "true" ] || [ $(( $(date +%s) / 86400 % 14 )) -eq 0 ]; then
            mirqab run --output mirqab-report.md
          else
            mirqab snapshot
          fi
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: mirqab-report
          path: mirqab-report.md
          if-no-files-found: ignore

# --- .github/mirqab.toml (commit this; secrets come from repository secrets) ---""")
    typer.echo(to_toml(cfg, include_secrets=False).rstrip())


@app.command()
def init(
    config: ConfigOpt = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Accept defaults; no prompts.")] = False,
    source_type: Annotated[str | None, typer.Option("--source", help="metabase or postgres")] = None,
    metabase_url: Annotated[str | None, typer.Option("--metabase-url")] = None,
    database_id: Annotated[int | None, typer.Option("--database-id")] = None,
    slack_method: Annotated[str | None, typer.Option("--slack-method", help="bot, webhook or none")] = None,
    slack_channel: Annotated[str | None, typer.Option("--slack-channel", help="Channel id or user id")] = None,
    app_roles: Annotated[str | None, typer.Option("--app-roles", help="Comma-separated role names")] = None,
    period_days: Annotated[int | None, typer.Option("--period-days", min=1)] = None,
) -> None:
    """Interactive set-up: database, application roles, Slack. Writes the config file (mode 0600)."""
    path = config or default_config_path()
    cfg = _load(path)

    def ask(text: str, default=None, hide: bool = False, type_=str):
        if yes:
            if default in (None, ""):
                _fail(f"--yes needs a value for: {text}", cfg, code=2)
            return default
        return typer.prompt(text, default=default, hide_input=hide, type=type_,
                            show_default=not hide)

    def confirm(text: str, default: bool) -> bool:
        return default if yes else typer.confirm(text, default=default)

    cfg.source_type = source_type or ask("Read the database through [metabase] or a direct [postgres] "
                                         "connection?", default=cfg.source_type or "postgres")
    if cfg.source_type not in ("metabase", "postgres"):
        _fail("source must be metabase or postgres", cfg, code=2)
    if cfg.source_type == "metabase":
        cfg.metabase_url = metabase_url or ask("Metabase URL", default=cfg.metabase_url or None)
        cfg.metabase_api_key = ask("Metabase API key (hidden)", default=cfg.metabase_api_key or None, hide=True)
        if not database_id and not yes and not cfg.metabase_database_id:
            _print_metabase_databases(cfg)
        cfg.metabase_database_id = database_id or ask("Metabase database id",
                                                      default=cfg.metabase_database_id or None, type_=int)
    else:
        cfg.postgres_dsn = ask("PostgreSQL DSN, e.g. postgresql://mirqab@host:5432/app (hidden)",
                               default=cfg.postgres_dsn or None, hide=True)
    keep_secret = confirm("Store the database secret in the config file (mode 0600)? "
                          "Answer no to supply it by environment variable instead", True)

    console.print("\nTesting the database connection…")
    with _source(cfg) as source:
        try:
            info = collect_mod.server_info(source)
            stmts, hidden = collect_mod.statements(source, info) if info.has_pss else ([], None)
        except SourceError as exc:
            _fail(str(exc), cfg)
    console.print(_check_table(source, info, hidden, None, None))
    if not info.has_pss:
        console.print("[yellow]pg_stat_statements is not installed; reviews will explain how to enable it."
                      "[/yellow]")

    roles = S.preselect_roles(S.role_overview(stmts, cfg.review.min_calls))
    if roles:
        _print_roles(roles, cfg.review.min_calls)
    suggested = ",".join(r.rolname for r in roles if r.preselected)
    chosen = app_roles if app_roles is not None else ask(
        "Application roles to review (comma-separated)", default=",".join(cfg.review.app_roles) or suggested
        or None)
    cfg.review.app_roles = [r.strip() for r in (chosen or "").split(",") if r.strip()]

    method = slack_method or ask("Post to Slack with a [bot] token, an incoming [webhook], or [none]?",
                                 default=cfg.slack_method or "bot")
    cfg.slack_method = "" if method == "none" else method
    if cfg.slack_method == "bot":
        cfg.slack_token = ask("Slack bot token xoxb-… (hidden)", default=cfg.slack_token or None, hide=True)
        cfg.slack_channel = slack_channel or ask("Channel id (C…) or user id (U…) for direct messages",
                                                 default=cfg.slack_channel or None)
    elif cfg.slack_method == "webhook":
        cfg.slack_webhook_url = ask("Incoming webhook URL (hidden)", default=cfg.slack_webhook_url or None,
                                    hide=True)
    elif cfg.slack_method:
        _fail("Slack method must be bot, webhook or none", cfg, code=2)
    if cfg.slack_method and confirm("Send a test message now?", False):
        _send_test(cfg)

    cfg.review.period_days = period_days or ask("Review period in days", default=cfg.review.period_days,
                                                type_=int)
    file_cfg = load_config(path, env={})
    to_write = Config(**{**cfg.__dict__})
    from_env = []
    for attr, var in ENV_SECRETS.items():
        if os.environ.get(var) and getattr(cfg, attr) == os.environ[var]:
            setattr(to_write, attr, getattr(file_cfg, attr))
            from_env.append(var)
    if not keep_secret:
        to_write.metabase_api_key = to_write.postgres_dsn = ""
    saved = save_config(to_write, path)
    console.print(f"\nWrote {saved} (mode 0600).")
    for var in from_env:
        console.print(f"{var} is read from the environment and was not written to the file.")
    if not keep_secret:
        var = "MIRQAB_METABASE_API_KEY" if cfg.source_type == "metabase" else "MIRQAB_POSTGRES_DSN"
        console.print(f"Set {var} in the environment that runs mirqab.")
    console.print("Next: `mirqab run --dry-run`, then `mirqab schedule`.")


def _print_metabase_databases(cfg: Config) -> None:
    from mirqab.sources.metabase import MetabaseSource

    probe = MetabaseSource(cfg.metabase_url, cfg.metabase_api_key, 0)
    dbs = [d for d in probe.list_databases() if d.get("engine") == "postgres"]
    probe.close()
    if dbs:
        table = Table("id", "name", title="PostgreSQL databases in Metabase")
        for d in dbs:
            table.add_row(str(d["id"]), str(d["name"]))
        console.print(table)


def _roles_table(roles, min_calls: int) -> Table:
    short = {"managed-service monitoring": "monitoring", "mostly ad-hoc queries by people or BI tools": "ad-hoc"}
    table = Table("role", "calls", "time", "share", f"in <{min_calls:,} calls", "review?",
                  title="Roles (totals since the statistics reset)", caption="heaviest statement per role below")
    for r in roles:
        verdict = "yes" if r.preselected else f"no ({short.get(r.reason, r.reason)})"
        table.add_row(escape(r.rolname), f"{r.calls:,}", fmt.hours(r.hours), fmt.pct(r.share_pct),
                      fmt.hours(r.low_volume_hours), verdict)
    return table


def _print_roles(roles, min_calls: int) -> None:
    console.print(_roles_table(roles, min_calls))
    for r in roles:
        console.print(f"  {escape(r.rolname)}: {escape(short_query(r.heaviest_query, 70))}")


def _send_test(cfg: Config) -> None:
    text = "mirqab is connected. Database reviews will be posted here."
    try:
        if cfg.slack_method == "bot":
            BotTransport(cfg.slack_token, cfg.slack_channel).post(text)
        else:
            WebhookTransport(cfg.slack_webhook_url).post(text)
        console.print("Test message sent.")
    except SlackError as exc:
        err.print(f"[yellow]Slack test failed:[/yellow] {redact(str(exc), cfg.secrets())}")


if __name__ == "__main__":
    app()
