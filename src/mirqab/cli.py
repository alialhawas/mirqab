import os
import re
import shutil
import signal
import threading
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from mirqab import __version__, api, export, fmt, onboarding, readonly
from mirqab import collect as collect_mod
from mirqab import hypothetical as hypo_mod
from mirqab import llm as llm_mod
from mirqab import trial as trial_mod
from mirqab.analyze import statements as S
from mirqab.analyze.sqltext import short_query
from mirqab.compare import CompareError
from mirqab.compare_report import write_comparison
from mirqab.config import (
    ENV_SECRETS,
    LLM_PROVIDERS,
    MEASURE_OFF,
    Config,
    ConfigError,
    default_config_path,
    default_state_path,
    dsn_password,
    load_config,
    mask,
    redact,
    redact_document,
    save_config,
    to_toml,
)
from mirqab.listen import CHANNEL_ID, Listener, llm_answer
from mirqab.models import (
    COMPARE_IMPROVED,
    DECISION_DECLINED,
    DECISION_PR,
    Attempt,
    Comparison,
    Decision,
    HypopgSummary,
    Review,
)
from mirqab.pipeline import source_key, take_snapshot
from mirqab.readonly import ReadOnlyReport
from mirqab.report_deck import deck_filename, write_deck
from mirqab.report_html import html_filename, write_html
from mirqab.report_markdown import write_markdown
from mirqab.report_slack import esc, label_subject
from mirqab.slack import (
    WEBHOOK_NOT_ATTACHED,
    BotTransport,
    SlackError,
    WebhookTransport,
    check_token,
    create_app_url,
    not_attached_note,
)
from mirqab.sources import make_source, source_name
from mirqab.sources.base import Source, SourceError
from mirqab.sources.postgres import build_dsn
from mirqab.state import StateStore

app = typer.Typer(add_completion=False, help="Read-only PostgreSQL performance review, posted to Slack.")
console = Console(highlight=False)
err = Console(stderr=True, highlight=False)

ConfigOpt = Annotated[Path | None, typer.Option("--config", envvar="MIRQAB_CONFIG",
                                                help="Config file (default ~/.config/mirqab/config.toml).")]
StateOpt = Annotated[Path | None, typer.Option("--state", envvar="MIRQAB_STATE",
                                               help="State database (default ~/.local/state/mirqab/state.db).")]


class _Failure(typer.Exit):
    def __init__(self, code: int, message: str):
        super().__init__(code)
        self.message = message


def _fail(message: str, cfg: Config | None = None, code: int = 1) -> None:
    text = redact(message, cfg.secrets()) if cfg else message
    err.print(f"[red]error:[/red] {escape(text)}", soft_wrap=True)
    raise _Failure(code, text)


@contextmanager
def exit_on_sigterm() -> Iterator[None]:
    """Turn SIGTERM into SystemExit(143), so `finally` blocks drop a trial index before the process ends. Further
    SIGTERMs are ignored while that happens."""
    if not hasattr(signal, "SIGTERM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(143)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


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


def _assess(source: Source, cfg: Config) -> ReadOnlyReport:
    try:
        return readonly.assess(source)
    except SourceError as exc:
        _fail(f"could not check the privileges of the database role: {exc}", cfg)


def _print_guidance(report: ReadOnlyReport, cfg: Config) -> None:
    err.print(escape(redact(readonly.guidance(report, cfg.source_type), cfg.secrets())), soft_wrap=True)


def _require_setup(config: Path | None, code: int = 1, prompt: bool = True) -> None:
    path = config or default_config_path()
    if onboarding.configured(path):
        return
    message = f"Mirqab is not set up: there is no config file at {path} and no MIRQAB_* environment variable."
    err.print(f"[red]error:[/red] {escape(message)}", soft_wrap=True)
    err.print(escape(onboarding.NOT_SET_UP_HINT), soft_wrap=True)
    if prompt and onboarding.interactive() and typer.confirm("Run `mirqab init` now?", default=True):
        init(config=config)
        raise typer.Exit(0)
    raise _Failure(code, message)


def _require_read_only(source: Source, cfg: Config) -> ReadOnlyReport:
    report = _assess(source, cfg)
    if not report.ok:
        _print_guidance(report, cfg)
        _fail("refusing to continue: Mirqab needs access that cannot change data.", cfg)
    return report


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is not None:
        return
    path = default_config_path()
    if not onboarding.configured(path) and onboarding.interactive():
        console.print(onboarding.welcome())
        if typer.confirm("Start set-up now?", default=True):
            init()
        else:
            console.print("Run `mirqab init` when you are ready.")
        return
    typer.echo(ctx.get_help(), nl=False)
    if onboarding.configured(path):
        console.print("Run `mirqab status` to see where you stand.")
    raise typer.Exit(2)


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command()
def check(config: ConfigOpt = None, state: StateOpt = None) -> None:
    """Test the database connection, privileges and Slack settings."""
    _require_setup(config)
    cfg = _load(config)
    with _source(cfg) as source:
        try:
            info = collect_mod.server_info(source)
            hidden = None
            if info.has_pss:
                _, hidden = collect_mod.statements(source, info)
        except SourceError as exc:
            _fail(str(exc), cfg)
        access = _assess(source, cfg)
        hypo_text, hypo_suggestion, _ = _hypothetical_status(cfg, source, info)
        trial_text, trial_warnings = _trial_status(cfg, source)
    store = _store(state)
    snapshots = len(store.list(source_key(source, info)))
    store.close()
    table = _check_table(source, info, hidden, cfg, snapshots, access)
    table.add_row("Hypothetical indexes", hypo_text)
    table.add_row("Staging trial", trial_text)
    table.add_row("Measured runs", onboarding.measure_text(cfg.review))
    console.print(table)
    _print_suggestion(hypo_suggestion)
    for warning in trial_warnings:
        err.print(f"[yellow]warning:[/yellow] {escape(warning)}", soft_wrap=True)
    if not access.ok:
        _print_guidance(access, cfg)
        raise typer.Exit(1)
    if not info.has_pss:
        err.print("pg_stat_statements is missing; `mirqab run` will explain how to enable it.")
        raise typer.Exit(1)


def _check_table(source: Source, info, hidden: int | None, cfg: Config | None, snapshots: int | None,
                 access: ReadOnlyReport | None = None) -> Table:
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
    if access is not None:
        table.add_row("Read-only access", f"yes (role {escape(access.role)} cannot change data)" if access.ok
                      else f"[red]no[/red]: {fmt.plural(len(access.problems), 'problem')}, see below")
    if snapshots is not None:
        table.add_row("Snapshots stored", str(snapshots))
    if cfg is not None:
        if cfg.slack_method == "bot":
            table.add_row("Slack", f"bot token {mask(cfg.slack_token)} → {cfg.slack_channel or '(no channel)'}")
        elif cfg.slack_method == "webhook":
            table.add_row("Slack", f"incoming webhook {mask(cfg.slack_webhook_url)}")
        else:
            table.add_row("Slack", "not configured")
        table.add_row("LLM", escape(_llm_text(cfg)))
    return table


def _hypothetical_status(cfg: Config, source: Source, info) -> tuple[str, str, HypopgSummary | None]:
    """The `mirqab check` row, the suggestion to install (or update) hypopg, if any, and what was detected."""
    enabled = cfg.review.hypothetical_enabled()
    try:
        summary = hypo_mod.detect(source)
    except SourceError as exc:
        return f"[yellow]could not check whether hypopg is installed[/yellow]: {escape(str(exc))}", "", None
    summary.enabled = enabled
    text = hypo_mod.suggestion(summary, info.database, hypo_mod.server_major(info.version_num))
    block = f"{hypo_mod.suggestion_title(summary)}\n\n{text}" if text else ""
    return escape(hypo_mod.check_text(summary, info.database, enabled)), block, summary


def _print_suggestion(block: str) -> None:
    if block:
        console.print()
        console.print(escape(block), soft_wrap=True)


def _inspect_trial(dsn: str, cfg: Config, source: Source) -> trial_mod.TrialCheck:
    hidden = cfg.secrets() + [dsn, dsn_password(dsn)]
    try:
        with trial_mod.open_trial(dsn, cfg.trial) as db:
            return trial_mod.inspect(db, source)
    except (trial_mod.TrialError, SourceError) as exc:
        return trial_mod.TrialCheck(host=trial_mod.describe_host(dsn), problem=redact(str(exc), hidden))


def _trial_status(cfg: Config, source: Source) -> tuple[str, list[str]]:
    if refusal := cfg.trial_refusal():
        return f"[yellow]not run[/yellow]: {escape(redact(refusal, cfg.secrets()))}", []
    if not cfg.trial_configured():
        if cfg.trial.confirmed_not_production:
            return "[yellow]confirmed, but no DSN: set MIRQAB_TRIAL_DSN[/yellow]", []
        return "not configured", []
    check = _inspect_trial(cfg.trial_dsn, cfg, source)
    if check.problem:
        return f"[red]problem[/red]: {escape(check.problem)}", check.warnings
    return escape(f"ready: database {check.database} at {check.host} as {check.role}, can index "
                  f"{check.indexable:,} of {check.tables:,} tables"), check.warnings


def _llm_text(cfg: Config) -> str:
    if not cfg.llm_enabled():
        return "none (built-in explanations only)"
    if cfg.llm_provider == "anthropic":
        key = f"API key {mask(cfg.llm_api_key)}" if cfg.llm_api_key else "credentials from the Anthropic SDK"
        return f"anthropic, model {cfg.llm_model or llm_mod.DEFAULT_ANTHROPIC_MODEL}, {key}"
    key = f"API key {mask(cfg.llm_api_key)}" if cfg.llm_api_key else "no API key"
    base = cfg.llm_base_url or llm_mod.DEFAULT_OPENAI_BASE_URL
    return f"openai-compatible {base}, model {cfg.llm_model or '(none)'}, {key}"


@app.command()
def status(
    json_out: Annotated[bool, typer.Option("--json", help="Print one JSON document to stdout.")] = False,
    config: ConfigOpt = None,
    state: StateOpt = None,
) -> None:
    """Show what is set up and what to do next. Exit status 0 when nothing is marked ✗, 1 otherwise."""
    path = config or default_config_path()
    try:
        cfg, problem = load_config(path), ""
    except ConfigError as exc:
        cfg, problem = None, str(exc)
    found = onboarding.probe(cfg, make_source) if cfg else onboarding.Probe()
    result = onboarding.build(path, state or default_state_path(), cfg, found, config_error=problem)
    if json_out:
        typer.echo(export.dumps(onboarding.to_dict(result)))
    else:
        console.print(onboarding.table(result))
    raise typer.Exit(0 if result.ok else 1)


@app.command()
def snapshot(config: ConfigOpt = None, state: StateOpt = None) -> None:
    """Store a snapshot of pg_stat_statements counters (run daily)."""
    _require_setup(config)
    cfg = _load(config)
    store = _store(state)
    with _source(cfg) as source:
        _require_read_only(source, cfg)
        try:
            info = collect_mod.server_info(source)
            if not info.has_pss:
                _fail("pg_stat_statements is not installed; run `mirqab check`.", cfg)
            snap, _ = take_snapshot(source, info, store)
        except SourceError as exc:
            _fail(str(exc), cfg)
    store.close()
    typer.echo(f"Stored snapshot of {len(snap.statements):,} statements at {fmt.when(snap.taken_at)}.")


@app.command()
def run(
    dry_run: Annotated[bool, typer.Option(
        "--dry-run", help="Print the Slack messages and post nothing to Slack. A configured LLM is still used; add "
                          "--no-llm to turn it off.")] = False,
    period_days: Annotated[int | None, typer.Option("--period-days", min=1, help="Review window in days.")] = None,
    output: Annotated[Path | None, typer.Option(
        "--output", help="Report path. Its name, without a .md, .html or .htm extension, names three files side "
                         "by side: <name>.md, <name>-slides.html and <name>-details.html.")] = None,
    no_slack: Annotated[bool, typer.Option("--no-slack", help="Write the reports only.")] = False,
    no_llm: Annotated[bool, typer.Option("--no-llm", help="Use the built-in explanations only.")] = False,
    trial: Annotated[bool | None, typer.Option(
        "--trial/--no-trial", help="Test candidate indexes on the staging trial database. Default: on when it is "
                                   "configured, off in --dry-run.")] = None,
    json_out: Annotated[bool, typer.Option(
        "--json", help="Print one JSON document to stdout (docs/review.schema.json); everything else goes to "
                       "stderr.")] = False,
    no_hypothetical: Annotated[bool, typer.Option(
        "--no-hypothetical", help="Do not ask the reviewed database's planner about candidate indexes with "
                                  "hypopg in this run.")] = False,
    config: ConfigOpt = None,
    state: StateOpt = None,
) -> None:
    """Collect statistics, analyse them, write the Markdown and HTML reports and post to Slack."""
    try:
        with exit_on_sigterm():
            _run(dry_run, period_days, output, no_slack, no_llm, trial, json_out, config, state,
                 False if no_hypothetical else None)
    except _Failure as exc:
        if json_out:
            typer.echo(export.dumps(export.error_to_dict(exc.message)))
        raise


DRY_RUN_TRIAL = "skipped in a dry run (add --trial to include it)"


def _run(dry_run: bool, period_days: int | None, output: Path | None, no_slack: bool, no_llm: bool,
         trial: bool | None, json_out: bool, config: Path | None, state: Path | None,
         hypothetical: bool | None = None) -> None:
    def say(text: str) -> None:
        typer.echo(text, err=json_out)

    def progress(text: str) -> None:
        err.print(escape(text), soft_wrap=True)

    _require_setup(config, code=1 if dry_run or no_slack else 2, prompt=not json_out)
    cfg = _load(config)
    if not (dry_run or no_slack) and not cfg.slack_configured():
        _fail("Slack is not configured: run `mirqab init`, set MIRQAB_SLACK_TOKEN and a channel, "
              "or use --dry-run / --no-slack.", cfg, code=2)
    requested, trial_reason = trial, ""
    if trial is False and cfg.trial_configured():
        trial_reason = "turned off with --no-trial"
    elif trial is None and dry_run and cfg.trial_configured():
        say("Staging trial skipped in a dry run; add --trial to include it.")
        requested, trial_reason = False, DRY_RUN_TRIAL
    elif trial and not cfg.trial_configured() and not cfg.trial_refusal():
        err.print("Staging trial skipped: it is not configured. Run `mirqab init` to set it up.")
    if dry_run and cfg.review.measure_findings != MEASURE_OFF:
        say(f"Measured runs on production run in a dry run too: {onboarding.measure_text(cfg.review)}.")
    with _source(cfg) as source:
        try:
            review = api.run_review(cfg, state_path=state or default_state_path(), period_days=period_days,
                                    trial=requested, llm=not no_llm, progress=progress, source=source,
                                    remember=not dry_run, hypothetical=hypothetical)
        except api.ReadOnlyError as exc:
            _print_guidance(exc.report, cfg)
            _fail(str(exc), cfg)
        except (ConfigError, SourceError) as exc:
            _fail(str(exc), cfg)
    if trial_reason and review.trial is not None:
        review.trial.reason = trial_reason
    path, slides_path, html_path = report_paths(output or Path(f"mirqab-{datetime.now(UTC):%Y-%m-%d}.md"))
    review.delivery.report_path = str(path)
    write_markdown(review, path)
    write_deck(review, slides_path)
    write_html(review, html_path, cfg.secrets())
    if dry_run:
        _print_dry_run(review, cfg, path, say)
    else:
        say(f"Reports written to {path}, {slides_path} and {html_path}")
    if not (dry_run or no_slack):
        try:
            sent = api.post_to_slack(review, cfg, state_path=state or default_state_path())
        except SlackError as exc:
            review.delivery.error = redact(str(exc), cfg.secrets())
            if json_out:
                _emit(review, cfg)
            err.print(f"[red]error:[/red] {escape(review.delivery.error)}", soft_wrap=True)
            raise typer.Exit(1) from None
        say(f"Posted {sent} Slack message(s).")
        if review.delivery.attached:
            say(f"Attached {attached_text(review.delivery.attached)} in the summary's thread.")
        elif review.delivery.not_attached:
            err.print(f"[yellow]note:[/yellow] {escape(review.delivery.not_attached)}", soft_wrap=True)
    if json_out:
        _emit(review, cfg)


HTML_SUFFIXES = (".html", ".htm")
REPORT_SUFFIXES = (".md", *HTML_SUFFIXES)


def report_stem(output: Path) -> Path:
    """`output` without a .md, .html or .htm extension."""
    return output.with_suffix("") if output.suffix.lower() in REPORT_SUFFIXES else output


def report_paths(output: Path) -> tuple[Path, Path, Path]:
    """The Markdown report, the slides and the full HTML report for `--output`: <name>.md, <name>-slides.html and
    <name>-details.html."""
    stem = report_stem(output)
    return (stem.with_name(stem.name + ".md"), stem.with_name(stem.name + "-slides.html"),
            stem.with_name(stem.name + "-details.html"))


def attached_text(names: list[str]) -> str:
    if len(names) == 2:
        return f"the slides ({names[0]}) and the full report ({names[1]})"
    return fmt.and_(names)


def _emit(review: Review, cfg: Config) -> None:
    typer.echo(export.dumps(redact_document(api.review_to_dict(review), cfg.secrets())))


def _print_dry_run(review: Review, cfg: Config, path: Path, say) -> None:
    report = api.render_slack(review, cfg.slack_style)
    say(f"----- Slack style: {cfg.slack_style} ([slack] style is \"short\" or \"full\") -----")
    if report.blocks:
        preview = report.webhook_blocks(str(path)) if cfg.slack_method == "webhook" else report.attached_blocks()
        say("----- Slack Block Kit preview -----")
        for block in preview:
            if block["type"] == "divider":
                say("-----")
            elif block["type"] == "context":
                say(" ".join(item["text"] for item in block["elements"]))
            else:
                say(block["text"]["text"])
        say("----- Notification text and delivery details -----")
    if cfg.slack_method == "webhook":
        text = report.webhook_message(str(path))
        what = "summary" if report.short else "summary, then detail"
        say(f"----- Slack message 1 of 1 (webhook: {what}, {len(text)} chars) -----")
        say(text)
        say(f"----- {WEBHOOK_NOT_ATTACHED} -----")
    elif report.short:
        summary = report.summary_message(attached=True)
        say(f"----- Slack message 1 of 1 (summary, {len(summary)} chars) -----")
        say(summary)
        say(f"----- Attached in its thread: the slides ({deck_filename(review)}), then the full report "
            f"({html_filename(review)}) -----")
        fallback = [*report.thread_messages(), f"_{not_attached_note(SlackError('', code='missing_scope'), True)}_"]
        say("----- Without the files:write scope the report is not attached; the summary and one thread reply are "
            "posted instead -----")
        for i, text in enumerate(fallback):
            label = "summary" if i == 0 else "thread reply"
            say(f"----- Slack message {i + 1} of {len(fallback)} ({label}, {len(text)} chars) -----")
            say(text)
    else:
        summary = report.summary_message(attached=True)
        say(f"----- Slack message 1 of 1 (summary, {len(summary)} chars) -----")
        say(summary)
        say(f"----- Attached in its thread: the slides ({deck_filename(review)}), then the full report "
            f"({html_filename(review)}) -----")
        fallback = report.thread_messages()
        say(f"----- Without the files:write scope the report is not attached; these {len(fallback)} messages are "
            "posted instead -----")
        for i, text in enumerate(fallback):
            label = "summary" if i == 0 else f"thread reply {i}, detail"
            say(f"----- Slack message {i + 1} of {len(fallback)} ({label}, {len(text)} chars) -----")
            say(text)
    llm = f"; the findings were sent to the configured LLM ({cfg.llm_provider})" if review.llm is not None else ""
    say(f"----- end of dry run; nothing was posted to Slack{llm}. Report: {path} -----")


@app.command()
def report(
    review_json: Annotated[Path, typer.Argument(help="A review saved with `mirqab run --json > review.json`.")],
    output: Annotated[Path | None, typer.Option(
        "--output", help="A .md path writes the Markdown report there. Any other path names the slides and the full "
                         "HTML report: <name>-slides.html and <name>-details.html, without a .html or .htm "
                         "extension. Default: mirqab-<database>-<date>-slides.html and -details.html.")] = None,
) -> None:
    """Render the slides and the full HTML report, or the Markdown report, from a saved review, without a database
    or Slack."""
    try:
        review = api.load_review(review_json)
    except OSError as exc:
        _fail(f"could not read {review_json}: {exc.strerror or exc}")
    except export.ReviewDocumentError as exc:
        _fail(str(exc))
    if output is not None and output.suffix.lower() == ".md":
        write_markdown(review, output)
        typer.echo(f"Report written to {output}")
        return
    if output is None:
        slides_path, html_path = Path(deck_filename(review)), Path(html_filename(review))
    else:
        _, slides_path, html_path = report_paths(output)
    write_deck(review, slides_path)
    write_html(review, html_path)
    typer.echo(f"Reports written to {slides_path} and {html_path}")


@app.command()
def compare(
    queryid: Annotated[str, typer.Option("--queryid", help="pg_stat_statements queryid of the original statement.")],
    after: Annotated[str, typer.Option(
        "--after", help="File with the rewritten SQL, or - for stdin. Same $n numbers as the original.")],
    before: Annotated[Path | None, typer.Option(
        "--before", help="File with the original SQL (default: its text in pg_stat_statements).")] = None,
    json_out: Annotated[bool, typer.Option(
        "--json", help="Print one JSON document to stdout (docs/compare.schema.json); everything else goes to "
                       "stderr.")] = False,
    output: Annotated[Path | None, typer.Option("--output", help="Write the Markdown report to this file.")] = None,
    production_analyze: Annotated[bool | None, typer.Option(
        "--production-analyze/--no-production-analyze",
        help="Run each plain SELECT once on production with EXPLAIN (ANALYZE, BUFFERS). Default: [compare] "
             "production_analyze (on).")] = None,
    config: ConfigOpt = None,
) -> None:
    """Check a rewritten statement: same answer and fewer blocks on staging, production plan and one production run.
    Exit status 0 when improved, 2 when not improved, not equivalent or untested, 1 on error."""
    try:
        with exit_on_sigterm():
            comparison, cfg = _compare(queryid, after, before, production_analyze, config, json_out)
    except _Failure as exc:
        if json_out:
            typer.echo(export.dumps(export.error_to_dict(exc.message)))
        raise
    if output is not None:
        comparison.report_path = str(output)
        write_comparison(comparison, output)
    hidden = cfg.secrets()
    if json_out:
        typer.echo(export.dumps(redact_document(api.comparison_to_dict(comparison), hidden)))
    elif output is None:
        typer.echo(redact(api.render_comparison(comparison), hidden))
    else:
        typer.echo(redact(comparison.sentence, hidden))
        typer.echo(f"Report written to {output}")
    raise typer.Exit(0 if comparison.verdict == COMPARE_IMPROVED else 2)


def _read_sql(value: str, what: str) -> str:
    if value == "-":
        return typer.get_text_stream("stdin").read()
    try:
        return Path(value).read_text()
    except OSError as exc:
        _fail(f"could not read the {what} SQL from {value}: {exc.strerror or exc}")


def _compare(queryid: str, after: str, before: Path | None, production_analyze: bool | None,
             config: Path | None, json_out: bool = False) -> tuple[Comparison, Config]:
    _require_setup(config, prompt=not json_out)
    after_sql = _read_sql(after, "rewritten")
    before_sql = _read_sql(str(before), "original") if before is not None else None
    cfg = _load(config)

    def progress(text: str) -> None:
        err.print(escape(redact(text, cfg.secrets())), soft_wrap=True)

    if refusal := cfg.trial_refusal():
        progress(f"Staging trial did not run: {refusal}")
    with _source(cfg) as source:
        try:
            comparison = api.run_compare(cfg, queryid, after_sql, before_sql=before_sql,
                                         production_analyze=production_analyze, progress=progress, source=source)
        except api.ReadOnlyError as exc:
            _print_guidance(exc.report, cfg)
            _fail(str(exc), cfg)
        except (CompareError, ConfigError, SourceError) as exc:
            _fail(str(exc), cfg)
    return comparison, cfg


@app.command()
def decide(
    finding: Annotated[str, typer.Argument(
        help="The finding's rank in the latest stored review of the configured database, or its queryid.")],
    declined: Annotated[str | None, typer.Option("--declined", help="It will not be changed; give the reason.")]
    = None,
    pr: Annotated[str | None, typer.Option("--pr", help="URL of the pull request that makes the change.")] = None,
    clear: Annotated[bool, typer.Option("--clear", help="Remove the recorded decision.")] = False,
    announce: Annotated[bool, typer.Option(
        "--announce", help="With --pr: also post the pull request in the Slack thread of the review that holds the "
                           "finding (bot token only).")] = False,
    config: ConfigOpt = None,
    state: StateOpt = None,
) -> None:
    """Record what was decided about a finding; later reviews show it on the finding and under "Since the last
    review"."""
    if sum((declined is not None, pr is not None, clear)) != 1:
        _fail("give exactly one of --declined \"reason\", --pr <url> or --clear", code=2)
    if announce and pr is None:
        _fail("--announce goes with --pr", code=2)
    if (declined is not None and not declined.strip()) or (pr is not None and not pr.strip()):
        _fail("--declined needs a reason and --pr a pull request URL", code=2)
    cfg = _load(config)
    name = _source_name(cfg)
    store = _store(state)
    try:
        stored, f, where = _stored_finding(cfg, store, name, finding)
        if clear:
            if store.clear_decision(stored.source_key, f.queryid):
                typer.echo(f"Cleared the decision for {where}.")
            else:
                typer.echo(f"No decision was recorded for {where}.")
            return
        decision = (Decision(DECISION_DECLINED, reason=declined.strip()) if declined is not None
                    else Decision(DECISION_PR, pr_url=pr.strip()))
        store.set_decision(stored.source_key, f.queryid, decision)
        what = (f"declined ({decision.reason})" if decision.kind == DECISION_DECLINED
                else f"change in progress ({decision.pr_url})")
        typer.echo(f"Recorded for {where}: {what}. It applies to later reviews until "
                   f"`mirqab decide {f.queryid} --clear`.")
        if announce:
            _announce(cfg, store, stored, f, decision.pr_url)
    finally:
        store.close()


def _source_name(cfg: Config) -> str:
    try:
        return source_name(cfg)
    except ConfigError as exc:
        _fail(str(exc), cfg)


def _stored_finding(cfg: Config, store: StateStore, name: str, finding: str):
    """The stored review and finding that `finding` names, and a description of it for the output."""
    found = store.find_finding(name, finding)
    if found is None:
        _fail(f"no stored review of {name} has finding {finding}. Reviews are stored by `mirqab run` (not by a "
              "dry run); use a rank from the latest review or a queryid.", cfg)
    stored, f = found
    where = (f"finding {f.rank} of the review of {fmt.day(stored.generated_at)} ({f.label}, queryid {f.queryid}, "
             f"database {stored.source_key.rsplit('#', 1)[-1]})")
    return stored, f, where


ATTEMPT_BY = re.compile(r"[a-z0-9-]{1,32}")
ATTEMPT_REASON_CHARS = 300
ATTEMPT_FUTURE_SLACK = timedelta(minutes=5)


def _attempted_at(value: str) -> datetime:
    """An ISO 8601 date-time in UTC; one without a zone is taken to be UTC."""
    try:
        at = datetime.fromisoformat(value.strip())
    except ValueError:
        _fail(f"--at {value!r} is not an ISO 8601 date-time, for example 2026-12-09T14:30:00Z", code=2)
    at = fmt.utc(at)
    if at > datetime.now(UTC) + ATTEMPT_FUTURE_SLACK:
        _fail(f"--at {value!r} is in the future; give when the attempt was made", code=2)
    return at


@app.command()
def attempt(
    finding: Annotated[str, typer.Argument(
        help="The finding's rank in the latest stored review of the configured database, or its queryid.")],
    by: Annotated[str | None, typer.Option(
        "--by", help="Short name of the service that tried, such as index or rewrite: lower-case letters, digits and "
                     "hyphens, at most 32 characters. Recording again for the same name replaces its attempt.")]
    = None,
    reason: Annotated[str | None, typer.Option("--reason", help="Why it opened no pull request.")] = None,
    at: Annotated[str | None, typer.Option(
        "--at", help="When the attempt was made (ISO 8601, UTC when no zone is given); the default is now.")] = None,
    clear: Annotated[bool, typer.Option(
        "--clear", help="Remove the recorded attempts, or only those of --by.")] = False,
    config: ConfigOpt = None,
    state: StateOpt = None,
) -> None:
    """Record that an automatic attempt opened no pull request for a finding, and why; later reviews show it on the
    finding."""
    if by is not None and not ATTEMPT_BY.fullmatch(by):
        _fail("--by takes lower-case letters, digits and hyphens, 1 to 32 characters", code=2)
    if clear and (reason is not None or at is not None):
        _fail("--clear takes no --reason or --at", code=2)
    text = " ".join((reason or "").split())
    if not clear and (by is None or not text):
        _fail("give --by <name> and --reason \"why\", or --clear", code=2)
    if len(text) > ATTEMPT_REASON_CHARS:
        text = text[:ATTEMPT_REASON_CHARS - 1].rstrip() + "…"
    attempted_at = _attempted_at(at) if at is not None else None
    cfg = _load(config)
    name = _source_name(cfg)
    store = _store(state)
    try:
        stored, f, where = _stored_finding(cfg, store, name, finding)
        if clear:
            removed = store.clear_attempts(stored.source_key, f.queryid, by)
            whose = f" by {by}" if by is not None else ""
            if removed:
                typer.echo(f"Cleared {fmt.plural(removed, 'attempt')}{whose} for {where}.")
            else:
                typer.echo(f"No attempt{whose} was recorded for {where}.")
            return
        store.set_attempt(stored.source_key, f.queryid, Attempt(by, text, attempted_at))
        when = f" on {fmt.day(attempted_at)}" if attempted_at is not None else ""
        typer.echo(f"Recorded for {where}: tried{when} by {by}, no pull request ({text}). Later reviews show it until "
                   f"`mirqab attempt {f.queryid} --by {by} --clear`.")
    finally:
        store.close()


def _announce(cfg: Config, store: StateStore, stored, f, url: str) -> None:
    """Post the pull request in the review's thread. Every refusal is a note: the decision is recorded either way."""
    def note(text: str) -> None:
        err.print(f"[yellow]note:[/yellow] {escape(redact(text, cfg.secrets()))}", soft_wrap=True)

    if cfg.slack_method != "bot" or not cfg.slack_configured():
        return note("not announced in Slack: posting in a thread needs [slack] method = \"bot\" with a token.")
    thread = store.thread(stored.id)
    if thread is None:
        return note(f"not announced in Slack: the review of {fmt.day(stored.generated_at)} has no stored Slack thread "
                    "(it was not posted with a bot token by this version of Mirqab).")
    if store.announced(stored.id, f.queryid, url):
        return note("not announced again: this pull request was already posted in the review's thread.")
    channel_id, thread_ts = thread
    text = f"Pull request for finding {f.rank} ({esc(label_subject(f.label, f.tables))}): {esc(url)}"
    if evidence := store.index_summary(stored.id, f):
        text += "\n" + esc(evidence)
    bot = BotTransport(cfg.slack_token, channel_id)
    try:
        bot.post(text, thread_ts=thread_ts)
    except SlackError as exc:
        return note(f"not announced in Slack: {exc}")
    finally:
        bot.close()
    store.save_announcement(stored.id, f.queryid, url)
    typer.echo("Posted it in the review's Slack thread.")


@app.command()
def listen(
    poll_seconds: Annotated[float, typer.Option("--poll-seconds", min=2, help="Seconds between two looks at the "
                                                                              "channel.")] = 5,
    days: Annotated[int, typer.Option("--days", min=1, help="How far back review threads are watched.")] = 7,
    max_age_minutes: Annotated[int, typer.Option(
        "--max-age-minutes", min=1, help="Messages older than this are never answered, so a restart does not answer "
                                         "old messages.")] = 60,
    once: Annotated[bool, typer.Option("--once", help="Look once, answer, and exit.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Answer questions in the threads of the reviews in the Slack channel. Needs [slack] with a bot token and,
    optionally, [llm]; no database and no state file. Runs until stopped (Ctrl-C or SIGTERM). When the start-up token
    check fails it says why and tries again a minute later; with --once it exits with status 2."""
    cfg = _load(config)
    if cfg.slack_method != "bot" or not cfg.slack_token:
        _fail("listening needs a Slack bot token: set [slack] method = \"bot\" and MIRQAB_SLACK_TOKEN", cfg, code=2)
    if not CHANNEL_ID.fullmatch(cfg.slack_channel):
        _fail("set [slack] channel to the channel id (C… or G…); a name or a member id cannot be read", cfg, code=2)
    bot = BotTransport(cfg.slack_token, cfg.slack_channel)
    listener = Listener(cfg, bot, answer=llm_answer(cfg), days=days, max_age_minutes=max_age_minutes)
    try:
        if once:
            try:
                listener.start()
            except SlackError as exc:
                _fail(f"could not check the bot token: {exc}", cfg, code=2)
        elif not listener.start_until_ready():
            return
        answers = "with the LLM" if cfg.llm_enabled() else "commands only (no LLM configured)"
        err.print(escape(f"Listening in {cfg.slack_channel} as {listener.user_id}, {answers}. Threads from the last "
                         f"{fmt.plural(days, 'day')}; messages older than {max_age_minutes} min are not answered."),
                  soft_wrap=True)
        listener.run(poll_seconds, once=once)
    finally:
        bot.close()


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
      MIRQAB_LLM_API_KEY: ${{{{ secrets.MIRQAB_LLM_API_KEY }}}}
      MIRQAB_TRIAL_DSN: ${{{{ secrets.MIRQAB_TRIAL_DSN }}}}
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
          path: |
            mirqab-report.md
            mirqab-report-slides.html
            mirqab-report-details.html
          if-no-files-found: ignore

# --- .github/mirqab.toml (commit this; secrets come from repository secrets) ---""")
    typer.echo(to_toml(cfg, include_secrets=False).rstrip())


METABASE_HOWTO = """Mirqab reads through Metabase's API with a native (SQL) query.
- Metabase URL: the address you open in the browser, for example https://metabase.example.com.
- API key: Admin → Settings → Authentication → API keys → Create API key.
  Put the key in a group that has native query (SQL) permission on the database. Do not use the Administrators group.
- The database connection inside Metabase runs the queries, so it must use a read-only role.
  This SQL creates one (run it as an administrator; replace the database, schema and password):"""

POSTGRES_HOWTO = """Mirqab connects directly with a role that cannot change data. To create one, run this as an
administrator (replace the database, schema and password):"""

SLACK_WEBHOOK_HOWTO = """Create an incoming webhook: open your Slack app at https://api.slack.com/apps →
Incoming Webhooks → turn them on → Add New Webhook → pick the channel → copy the webhook URL.
A webhook posts one message per review and cannot attach the HTML report; details that do not fit are left in the
Markdown report."""

SLACK_BOT_STEPS = """1. Sign in and pick the workspace.
2. Check the summary and click Create. The bot scopes: chat:write to post, files:write to attach the reports, and,
   for answering questions in Slack (`mirqab listen`, optional), files:read with channels:history or groups:history.
3. Click Install to Workspace and allow it.
4. Open OAuth & Permissions and copy the "Bot User OAuth Token" (it starts with xoxb-)."""

SLACK_TARGET_HOWTO = """Where should Mirqab post?
- A channel: use the channel id (C…, at the bottom of the channel details). Run /invite @Mirqab in that channel first.
- A direct message to one person: use their member id (U…): open their profile → ⋮ → Copy member ID."""

LLM_EXPLAINER = """An LLM can rewrite each finding in plain language for engineers who are not database specialists.
Mirqab sends the statement texts as PostgreSQL stores them (values already replaced by placeholders), table,
column and index names, sizes, counters and plan shapes. It never sends table rows. Choose none to keep everything
local; the report then uses the built-in explanations."""


TRIAL_EXPLAINER = """Mirqab can test each suggested index on a staging database and report whether the planner uses it
and how much less the statement reads. For each suggested index it creates one temporary index on that database,
runs the slow statement there as a read-only SELECT before and after, and drops the index again. Only one
temporary index exists at a time. The sample values for the statement come from that database's own statistics
(pg_stats); no table rows are read.
Use a staging or test database, never production. The role must own the tables (or be a member of the owner role)
and have CREATE on their schema, because only a table owner can create an index. For example, on the staging server
as an administrator:"""

TRIAL_ROLE_SQL = """CREATE ROLE mirqab_trial LOGIN PASSWORD '<choose a password>';
GRANT "<role that owns the tables>" TO mirqab_trial;
GRANT CREATE ON SCHEMA "<schema>" TO mirqab_trial;   -- only if the owner role does not have it already"""


def _step(title: str) -> None:
    console.print()
    console.rule(f"[bold]{escape(title)}[/bold]", align="left")


@app.command()
def init(
    config: ConfigOpt = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Accept defaults; no prompts.")] = False,
    source_type: Annotated[str | None, typer.Option("--source", help="metabase or postgres")] = None,
    metabase_url: Annotated[str | None, typer.Option("--metabase-url")] = None,
    database_id: Annotated[int | None, typer.Option("--database-id")] = None,
    slack_method: Annotated[str | None, typer.Option("--slack-method", help="bot, webhook or none")] = None,
    slack_channel: Annotated[str | None, typer.Option("--slack-channel", help="Channel id or user id")] = None,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Do not open the Slack app page.")] = False,
    llm_provider: Annotated[str | None, typer.Option("--llm-provider", help="anthropic, openai or none")] = None,
    llm_model: Annotated[str | None, typer.Option("--llm-model", help="Model id")] = None,
    llm_base_url: Annotated[str | None, typer.Option("--llm-base-url",
                                                     help="OpenAI-compatible base URL")] = None,
    app_roles: Annotated[str | None, typer.Option("--app-roles", help="Comma-separated role names")] = None,
    period_days: Annotated[int | None, typer.Option("--period-days", min=1)] = None,
    trial: Annotated[bool | None, typer.Option(
        "--trial/--no-trial", help="Turn the staging trial on (with --yes: uses MIRQAB_TRIAL_DSN and counts as the "
                                   "confirmation that it is not production) or off.")] = None,
) -> None:
    """Guided set-up: database (read-only), Slack, LLM, optional staging trial. Writes the config file (mode 0600)."""
    path = config or default_config_path()
    cfg = _load(path)
    if yes and trial and not os.environ.get(ENV_SECRETS["trial_dsn"]):
        _fail(f"--yes --trial needs {ENV_SECRETS['trial_dsn']} in the environment", cfg, code=2)

    def ask(text: str, default=None, hide: bool = False, type_=str):
        if yes:
            if default in (None, ""):
                _fail(f"--yes needs a value for: {text}", cfg, code=2)
            return default
        return typer.prompt(text, default=default, hide_input=hide, type=type_,
                            show_default=not hide)

    def ask_optional(text: str, default: str = "", hide: bool = True) -> str:
        if yes:
            return default
        return typer.prompt(text, default=default, hide_input=hide, show_default=False)

    def confirm(text: str, default: bool) -> bool:
        return default if yes else typer.confirm(text, default=default)

    def offer(text: str) -> bool:
        return not yes and typer.confirm(text, default=True)

    _step("1/5 Database")
    cfg.source_type = source_type or ask("Read the database through [metabase] or a direct [postgres] "
                                         "connection?", default=cfg.source_type or "postgres")
    if cfg.source_type not in ("metabase", "postgres"):
        _fail("source must be metabase or postgres", cfg, code=2)
    if cfg.source_type == "metabase":
        if not yes:
            console.print(escape(METABASE_HOWTO), soft_wrap=True)
            console.print(escape(readonly.reader_role_sql()), soft_wrap=True, style="cyan")
        cfg.metabase_url = metabase_url or ask("Metabase URL", default=cfg.metabase_url or None)
        cfg.metabase_api_key = ask("Metabase API key (hidden)", default=cfg.metabase_api_key or None, hide=True)
        if not database_id and not yes and not cfg.metabase_database_id:
            _print_metabase_databases(cfg)
        cfg.metabase_database_id = database_id or ask("Metabase database id",
                                                      default=cfg.metabase_database_id or None, type_=int)
    else:
        if not yes:
            console.print(escape(POSTGRES_HOWTO), soft_wrap=True)
            console.print(escape(readonly.reader_role_sql()), soft_wrap=True, style="cyan")
        if yes:
            cfg.postgres_dsn = ask("PostgreSQL DSN", default=cfg.postgres_dsn or None, hide=True)
        else:
            dsn = typer.prompt("PostgreSQL DSN, e.g. postgresql://mirqab_reader@host:5432/app (hidden). "
                               "Leave empty to enter the parts one by one", default=cfg.postgres_dsn or "",
                               hide_input=True, show_default=False)
            if not dsn:
                dsn = build_dsn(typer.prompt("Host"), typer.prompt("Port", default=5432, type=int),
                                typer.prompt("Database"), typer.prompt("User", default=readonly.READER_ROLE),
                                typer.prompt("Password (hidden)", default="", hide_input=True, show_default=False))
            cfg.postgres_dsn = dsn

    console.print("\nTesting the database connection…")
    with _source(cfg) as source:
        try:
            info = collect_mod.server_info(source)
            stmts, hidden = collect_mod.statements(source, info) if info.has_pss else ([], None)
        except SourceError as exc:
            _fail(str(exc), cfg)
        access = _assess(source, cfg)
        _, hypo_suggestion, hypo_summary = _hypothetical_status(cfg, source, info)
    found = onboarding.Probe(info, access, hypo_summary, source.name)
    console.print(_check_table(source, info, hidden, None, None, access))
    if not access.ok:
        _print_guidance(access, cfg)
        _fail("refusing to continue: Mirqab needs access that cannot change data. No config was written.", cfg)
    _print_suggestion(hypo_suggestion)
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

    _step("2/5 Slack")
    method = slack_method or ask("Post to Slack with a [bot] token, an incoming [webhook], or [none]?",
                                 default=cfg.slack_method or "bot")
    cfg.slack_method = "" if method == "none" else method
    if cfg.slack_method == "bot":
        if not yes:
            _slack_app_guide(no_browser)
        cfg.slack_token = _ask_slack_token(cfg, ask, yes)
        if not yes and not slack_channel:
            console.print(escape(SLACK_TARGET_HOWTO), soft_wrap=True)
        cfg.slack_channel = slack_channel or ask("Channel id (C…) or member id (U…)",
                                                 default=cfg.slack_channel or None)
    elif cfg.slack_method == "webhook":
        if not yes:
            console.print(escape(SLACK_WEBHOOK_HOWTO), soft_wrap=True)
        cfg.slack_webhook_url = ask("Incoming webhook URL (hidden)", default=cfg.slack_webhook_url or None,
                                    hide=True)
    elif cfg.slack_method:
        _fail("Slack method must be bot, webhook or none", cfg, code=2)
    if cfg.slack_method and offer("Send a test message now?"):
        _send_test(cfg)

    _step("3/5 LLM")
    if not yes:
        console.print(escape(LLM_EXPLAINER), soft_wrap=True)
    previous = cfg.llm_provider
    provider = llm_provider or ask("Explain findings with [anthropic], [openai] (any OpenAI-compatible Chat "
                                   "Completions endpoint) or [none]?",
                                   default=previous or ("none" if yes else "anthropic"))
    if provider not in LLM_PROVIDERS:
        _fail("LLM provider must be anthropic, openai or none", cfg, code=2)
    same = provider == previous
    key_default = cfg.llm_api_key if same or os.environ.get(ENV_SECRETS["llm_api_key"]) else ""
    cfg.llm_provider = provider
    if provider == "anthropic":
        cfg.llm_base_url = ""
        cfg.llm_model = llm_model or ask("Model", default=(cfg.llm_model if same else "")
                                         or llm_mod.DEFAULT_ANTHROPIC_MODEL)
        cfg.llm_api_key = ask_optional("Anthropic API key (hidden). Leave empty to let the Anthropic SDK find "
                                       "credentials (ANTHROPIC_API_KEY)", key_default)
    elif provider == "openai":
        cfg.llm_base_url = llm_base_url or ask("Base URL", default=(cfg.llm_base_url if same else "")
                                               or llm_mod.DEFAULT_OPENAI_BASE_URL)
        cfg.llm_model = llm_model or ask("Model name (as your endpoint expects it)",
                                         default=(cfg.llm_model if same else "") or None)
        cfg.llm_api_key = ask_optional("API key (hidden). Leave empty for a local server without keys",
                                       key_default)
    else:
        cfg.llm_model = cfg.llm_base_url = cfg.llm_api_key = ""
    if cfg.llm_enabled() and offer("Test the LLM now?"):
        console.print("Sending one short request…")
        reason = llm_mod.ping(cfg)
        if reason:
            err.print(f"[yellow]LLM test failed:[/yellow] {escape(redact(reason, cfg.secrets()))}")
        else:
            console.print("The LLM answered.")

    _step("4/5 Staging trial (optional)")
    trial_problem = _trial_step(cfg, yes, trial)

    _step("5/5 Review period")
    cfg.review.period_days = period_days or ask("Review period in days", default=cfg.review.period_days,
                                                type_=int)
    keep_secret = confirm("Store the secrets (database, Slack, LLM key, staging DSN) in the config file "
                          "(mode 0600)? Answer no to supply them by environment variable instead", True)
    file_cfg = load_config(path, env={})
    to_write = Config(**{**cfg.__dict__})
    from_env = []
    for attr, var in ENV_SECRETS.items():
        if os.environ.get(var) and getattr(cfg, attr) == os.environ[var]:
            setattr(to_write, attr, getattr(file_cfg, attr))
            from_env.append(var)
    needed = []
    if not keep_secret:
        for attr, var in ENV_SECRETS.items():
            if getattr(to_write, attr):
                setattr(to_write, attr, "")
                needed.append(var)
    saved = save_config(to_write, path)
    console.print(f"\nWrote {saved} (mode 0600).")
    for var in from_env:
        console.print(f"{var} is read from the environment and was not written to the file.")
    for var in needed:
        console.print(f"Set {var} in the environment that runs mirqab.")
    _print_setup_summary(cfg, saved, found)
    if trial_problem:
        _fail(f"the staging trial was not saved: {trial_problem}", cfg)


def _print_setup_summary(cfg: Config, path: Path, found: onboarding.Probe) -> None:
    _step("Summary")
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column(style="bold")
    table.add_column()
    for label, text in onboarding.summary_rows(cfg):
        table.add_row(escape(label), escape(redact(text, cfg.secrets())))
    console.print(table)
    _step("Where you stand")
    console.print(onboarding.table(onboarding.build(path, default_state_path(), cfg, found)))
    console.print("\n[bold]Next[/bold]")
    width = max(len(command) for command, _ in onboarding.NEXT_COMMANDS)
    for command, what in onboarding.NEXT_COMMANDS:
        console.print(f"  {command:<{width}}  {escape(what)}")


def _trial_step(cfg: Config, yes: bool, requested: bool | None) -> str:
    """Returns a problem only when --yes --trial asked for a trial that could not be set up."""
    if requested is False:
        cfg.clear_trial()
        console.print("Staging trial: off.")
        return ""
    if yes:
        if not requested:
            if refusal := cfg.trial_refusal():
                console.print(escape(redact(f"Staging trial: kept, but it does not run: {refusal}.", cfg.secrets())))
            else:
                console.print("Staging trial: " + ("kept as configured." if cfg.trial_configured()
                                                   else "not configured."))
            return ""
        dsn = os.environ[ENV_SECRETS["trial_dsn"]]
        check = _print_trial_check(dsn, cfg)
        if not check.ok:
            cfg.clear_trial()
            return check.problem
        cfg.confirm_trial(dsn)
        console.print(escape(f"Staging trial on: database {check.database} at {check.host} "
                             "(confirmed by --trial)."))
        return ""
    console.print(escape(TRIAL_EXPLAINER), soft_wrap=True)
    console.print(escape(TRIAL_ROLE_SQL), soft_wrap=True, style="cyan")
    refusal = cfg.trial_refusal()
    if refusal:
        console.print(escape(redact(f"The configured staging trial does not run: {refusal}.", cfg.secrets())))
    configured = cfg.trial_configured() or bool(refusal)
    if not requested and not typer.confirm("Test suggested indexes on a staging database?", default=configured):
        if configured:
            console.print("The staging trial is turned off.")
        cfg.clear_trial()
        return ""
    dsn = typer.prompt("Staging DSN, e.g. postgresql://mirqab_trial@staging-host:5432/app (hidden). Leave empty to "
                       "enter the parts one by one", default=cfg.trial_dsn or "", hide_input=True,
                       show_default=False)
    if not dsn:
        dsn = build_dsn(typer.prompt("Staging endpoint (host)"), typer.prompt("Port", default=5432, type=int),
                        typer.prompt("Database"), typer.prompt("User", default="mirqab_trial"),
                        typer.prompt("Password or token (hidden)", default="", hide_input=True, show_default=False))
    check = _print_trial_check(dsn, cfg)
    if not check.ok:
        err.print(escape(f"The staging trial was not saved: {check.problem}."), soft_wrap=True)
        cfg.clear_trial()
        return ""
    if not typer.confirm(f"Mirqab will create and drop temporary indexes on database {check.database} at "
                         f"{check.host}. Confirm this is not a production database", default=False):
        console.print("The staging trial was not saved.")
        cfg.clear_trial()
        return ""
    cfg.confirm_trial(dsn)
    console.print("Staging trial on.")
    return ""


def _print_trial_check(dsn: str, cfg: Config) -> trial_mod.TrialCheck:
    console.print("\nChecking the staging database…")
    with _source(cfg) as source:
        check = _inspect_trial(dsn, cfg, source)
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column(style="bold")
    table.add_column()
    if not check.rows:
        table.add_row("Connection", f"[red]no[/red]: {escape(check.problem)}")
    for label, text in check.rows:
        table.add_row(escape(label), f"[red]{escape(text)}[/red]" if text.startswith(("no:", "none:"))
                      else escape(text))
    console.print(table)
    for warning in check.warnings:
        err.print(f"[yellow]warning:[/yellow] {escape(warning)}", soft_wrap=True)
    return check


def _slack_app_guide(no_browser: bool) -> None:
    url = create_app_url()
    console.print("Create a Slack app for Mirqab from this link. It is prefilled with its bot scopes: chat:write and "
                  "files:write to post, files:read, channels:history and groups:history to answer questions:")
    console.print(url, soft_wrap=True, markup=False)
    if not no_browser:
        try:
            webbrowser.open(url)
        except webbrowser.Error:
            pass
    console.print(escape(SLACK_BOT_STEPS), soft_wrap=True)


def _ask_slack_token(cfg: Config, ask, yes: bool) -> str:
    default = cfg.slack_token or None
    while True:
        token = ask("Bot User OAuth Token xoxb-… (hidden)", default=default, hide=True)
        if yes:
            return token
        try:
            result = check_token(token)
        except SlackError as exc:
            err.print(f"[yellow]{escape(redact(str(exc), [token]))}[/yellow]")
            if not typer.confirm("Enter the token again?", default=True):
                _fail("Slack bot token not accepted. No config was written.", cfg)
            default = None
            continue
        console.print(f"Token works: workspace {escape(result.team)}, bot {escape(result.bot)}.")
        for warning in result.warnings:
            err.print(f"[yellow]warning:[/yellow] {escape(warning)}")
        for note in result.notes:
            console.print(escape(note), soft_wrap=True)
        return token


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
        console.print(f"  {escape(r.rolname)}: {escape(short_query(r.heaviest_query, 70) or 'no statement to show')}")


def _send_test(cfg: Config) -> None:
    text = "Mirqab is connected. Database reviews will be posted here."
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
