"""Where a set-up stands: the checklist of `mirqab status` and of the end of `mirqab init`, and the first-run text."""

import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from rich.markup import escape
from rich.table import Table

from mirqab import collect, fmt, readonly
from mirqab import hypothetical as hypo_mod
from mirqab import llm as llm_mod
from mirqab.config import (
    ENV_SECRETS,
    MEASURE_ALL,
    MEASURE_OFF,
    TRIAL_RECONFIRM,
    Config,
    ConfigError,
    ReviewSettings,
    redact,
)
from mirqab.models import HypopgSummary, ServerInfo, StoredReview
from mirqab.readonly import ReadOnlyReport
from mirqab.sources import make_source, source_name
from mirqab.sources.base import Source, SourceError
from mirqab.state import SnapshotMeta, StateStore, pick_baseline
from mirqab.trial import describe_host

OK, FAIL, OPTIONAL = "ok", "fail", "optional"
MARKS = {OK: "[green]✓[/green]", FAIL: "[red]✗[/red]", OPTIONAL: "[dim]○[/dim]"}
STALE_AFTER = timedelta(days=2)
SCHEMA_VERSION = 1

WELCOME = """[bold]Welcome to Mirqab.[/bold]
Mirqab finds the statements that cost your PostgreSQL database the most time,
explains why in plain sentences, and posts a review with what to try to Slack.
Read-only: it never changes the database it reviews.

The path:
  1. mirqab init            connect a read-only role, Slack and an optional LLM
  2. mirqab check           test the connection and privileges
  3. mirqab run --dry-run   preview a review; nothing is posted to Slack
                            (a configured LLM is still used; --no-llm turns it off)
  4. mirqab snapshot        daily; `mirqab schedule` prints a cron line
  5. first full review      after {period} days of snapshots; `mirqab status` tracks it
"""

NOT_SET_UP_HINT = ("Run `mirqab init` for a guided set-up, or set MIRQAB_POSTGRES_DSN to a read-only connection "
                   "string (and MIRQAB_SLACK_WEBHOOK_URL to post to Slack). `mirqab status` shows what is missing.")

NEXT_COMMANDS = [
    ("mirqab run --dry-run", "preview the first review; nothing is posted to Slack (a configured LLM is still used "
                               "unless you add --no-llm)"),
    ("mirqab snapshot", "store today's counters; then daily"),
    ("mirqab schedule", "print a cron line and a GitHub Actions workflow for the daily snapshot"),
    ("mirqab status", "see where you stand at any time"),
]


def configured(path: Path, env: Mapping[str, str] | None = None) -> bool:
    """A config file exists, or the environment carries some of Mirqab's settings."""
    env = os.environ if env is None else env
    return path.exists() or any(env.get(var) for var in ENV_SECRETS.values())


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


@dataclass
class Probe:
    """What one connection to the reviewed database found; empty when it could not connect."""
    info: ServerInfo | None = None
    access: ReadOnlyReport | None = None
    hypopg: HypopgSummary | None = None
    source_name: str = ""
    error: str = ""
    not_configured: bool = False


def probe(cfg: Config, connect: Callable[[Config], Source] = make_source) -> Probe:
    try:
        with connect(cfg) as source:
            info = collect.server_info(source)
            access = readonly.assess(source)
            try:
                hypopg = hypo_mod.detect(source)
            except SourceError:
                hypopg = None
            return Probe(info, access, hypopg, source.name)
    except ConfigError as exc:
        return Probe(error=str(exc), not_configured=True)
    except SourceError as exc:
        return Probe(error=redact(str(exc), cfg.secrets()))


@dataclass
class History:
    source_key: str
    period_days: int
    count: int = 0
    ignored: int = 0
    oldest: datetime | None = None
    newest: datetime | None = None
    days_collected: int = 0
    full_review_at: datetime | None = None
    baseline: datetime | None = None
    stale: bool = False


def history(metas: list[SnapshotMeta], now: datetime, period_days: int, *, source_key: str = "",
            stats_reset: datetime | None = None) -> History:
    """The snapshot history against the rule `mirqab run` uses (`state.pick_baseline`): a review compares with the
    stored snapshot closest to `period_days` old, accepting half to twice the period, and ignores snapshots taken
    before the latest statistics reset."""
    out = History(source_key, period_days, count=len(metas))
    period = timedelta(days=period_days)
    if metas:
        newest = max(metas, key=lambda m: m.taken_at)
        out.oldest, out.newest = min(m.taken_at for m in metas), newest.taken_at
        out.stale = now - newest.taken_at > STALE_AFTER
        stats_reset = stats_reset or newest.stats_reset
    usable = [m for m in metas if not (stats_reset and m.taken_at < stats_reset)]
    out.ignored = len(metas) - len(usable)
    ages = [now - m.taken_at for m in usable if now - m.taken_at <= 2 * period]
    out.days_collected = min(period_days, int(max(ages, default=timedelta(0)).total_seconds() // 86400))
    starts = [max(now, m.taken_at + period) for m in usable if max(now, m.taken_at + period) <= m.taken_at + 2 * period]
    out.full_review_at = min(starts, default=now + period)
    base = pick_baseline(usable, now, period_days, stats_reset=stats_reset)
    out.baseline = base.taken_at if base else None
    return out


@dataclass
class Item:
    key: str
    label: str
    mark: str
    text: str
    next: str = ""


@dataclass
class Status:
    config_path: Path
    items: list[Item] = field(default_factory=list)
    history: History | None = None
    last_review: StoredReview | None = None

    @property
    def ok(self) -> bool:
        return all(i.mark != FAIL for i in self.items)


def build(config_path: Path, state_path: Path, cfg: Config | None, found: Probe, *,
          config_error: str = "", now: datetime | None = None, env: Mapping[str, str] | None = None) -> Status:
    """The checklist. Reads the config, the state file and what `found` holds; connects to nothing."""
    now = now or (found.info.now if found.info and found.info.now else None) or datetime.now(UTC)
    status = Status(config_path)
    items = status.items
    if config_error:
        items.append(Item("config", "Config file", FAIL, config_error, "fix the file, or run `mirqab init`"))
        return status
    if config_path.exists():
        items.append(Item("config", "Config file", OK, str(config_path)))
    elif configured(config_path, env):
        items.append(Item("config", "Config file", OPTIONAL, f"none at {config_path}; using MIRQAB_* environment "
                                                             "variables"))
    else:
        items.append(Item("config", "Config file", FAIL, f"none at {config_path}", "run `mirqab init`"))
    items += _database_items(found)
    items += [_slack_item(cfg), _llm_item(cfg), _trial_item(cfg)]
    status.history, status.last_review = _read_state(state_path, cfg, found, now)
    items += _history_items(status.history, now)
    items.append(_review_item(status.last_review, status.history))
    hidden = cfg.secrets()
    for item in items:
        item.text, item.next = redact(item.text, hidden), redact(item.next, hidden)
    return status


def _database_items(found: Probe) -> list[Item]:
    if found.not_configured:
        text = "not configured" if found.error.startswith("no database configured") else found.error
        db = Item("database", "Database", FAIL, text, "run `mirqab init`, or set MIRQAB_POSTGRES_DSN")
    elif found.info is None:
        name = f"{found.source_name}: " if found.source_name else ""
        db = Item("database", "Database", FAIL, f"{name}{found.error}",
                  "check the connection settings and the network, then run `mirqab check`")
    else:
        info = found.info
        db = Item("database", "Database", OK, f"{found.source_name}, database {info.database} as {info.reader}, "
                                              f"PostgreSQL {info.version}")
    if found.info is None:
        unchecked = "not checked: no connection"
        return [db, Item("readonly", "Read-only access", OPTIONAL, unchecked),
                Item("pg_stat_statements", "pg_stat_statements", OPTIONAL, unchecked),
                Item("hypopg", "hypopg (optional)", OPTIONAL, unchecked)]
    access, info = found.access, found.info
    if access is not None and access.ok:
        ro = Item("readonly", "Read-only access", OK, f"role {access.role} cannot change data")
    else:
        role = access.role if access else info.reader
        problems = fmt.plural(len(access.problems), "problem") if access else "not checked"
        ro = Item("readonly", "Read-only access", FAIL, f"role {role}: {problems}",
                  "run `mirqab check` for the problems and the SQL for a read-only role")
    if info.has_pss:
        pss = Item("pg_stat_statements", "pg_stat_statements", OK, f"installed ({info.pss_version})")
    else:
        pss = Item("pg_stat_statements", "pg_stat_statements", FAIL, "not installed",
                   "add pg_stat_statements to shared_preload_libraries, restart, then run "
                   "CREATE EXTENSION pg_stat_statements;")
    return [db, ro, pss, _hypopg_item(found.hypopg, info.database)]


def _hypopg_item(summary: HypopgSummary | None, database: str) -> Item:
    label = "hypopg (optional)"
    if summary is None:
        return Item("hypopg", label, OPTIONAL, "could not check whether hypopg is installed")
    if not summary.enabled:
        return Item("hypopg", label, OPTIONAL, hypo_mod.check_text(summary, database, False))
    if not summary.installed_version:
        return Item("hypopg", label, OPTIONAL, hypo_mod.availability_note(summary, database),
                    "`mirqab check` says what it would check")
    if not hypo_mod.can_hide(summary.installed_version):
        return Item("hypopg", label, OPTIONAL, f"hypopg {summary.installed_version} installed; checking drop "
                                               "candidates needs 1.4.0 or later", "ALTER EXTENSION hypopg UPDATE;")
    return Item("hypopg", label, OK, f"hypopg {summary.installed_version} installed")


def measure_text(review: ReviewSettings) -> str:
    """What [review] measure_findings runs on the reviewed database, in a few words."""
    if review.measure_findings == MEASURE_OFF:
        return 'off (set [review] measure_findings to "unexplained" or "all")'
    which = "every finding" if review.measure_findings == MEASURE_ALL else "findings no rule explains"
    return (f"on for {which}: one EXPLAIN (ANALYZE, BUFFERS) of each SELECT, timeout "
            f"{review.measure_timeout_ms:,} ms, skipped above {fmt.ms(review.measure_max_mean_ms)} per call")


def slack_text(cfg: Config) -> str:
    if cfg.slack_method == "bot":
        return f"bot → {cfg.slack_channel}" if cfg.slack_channel else "bot, no channel"
    if cfg.slack_method == "webhook":
        return "incoming webhook"
    return "none"


def _slack_item(cfg: Config) -> Item:
    if cfg.slack_configured():
        return Item("slack", "Slack", OK, slack_text(cfg))
    if cfg.slack_method == "bot":
        missing = " and ".join(w for w, v in (("token (MIRQAB_SLACK_TOKEN)", cfg.slack_token),
                                               ("channel", cfg.slack_channel)) if not v)
        return Item("slack", "Slack", FAIL, f"bot, but no {missing}", "run `mirqab init`")
    if cfg.slack_method == "webhook":
        return Item("slack", "Slack", FAIL, "webhook, but no URL", "set MIRQAB_SLACK_WEBHOOK_URL or run `mirqab init`")
    return Item("slack", "Slack", OPTIONAL, "not configured; `mirqab run` needs --no-slack or --dry-run",
                "run `mirqab init` to add a bot or a webhook")


def llm_text(cfg: Config) -> str:
    if not cfg.llm_enabled():
        return "none (built-in explanations only)"
    if cfg.llm_provider == "anthropic":
        key = "API key set" if cfg.llm_api_key else "credentials from the Anthropic SDK"
        return f"anthropic, model {cfg.llm_model or llm_mod.DEFAULT_ANTHROPIC_MODEL}, {key}"
    key = "API key set" if cfg.llm_api_key else "no API key"
    return (f"openai-compatible {cfg.llm_base_url or llm_mod.DEFAULT_OPENAI_BASE_URL}, "
            f"model {cfg.llm_model or '(none)'}, {key}")


def _llm_item(cfg: Config) -> Item:
    return Item("llm", "LLM (optional)", OK if cfg.llm_enabled() else OPTIONAL, llm_text(cfg))


def trial_text(cfg: Config) -> str:
    if cfg.trial_configured():
        return f"on: staging database at {describe_host(cfg.trial_dsn)}"
    if refusal := cfg.trial_refusal():
        return f"not run: {refusal}"
    if cfg.trial.confirmed_not_production:
        return "turned on, but no DSN"
    return "off"


def _trial_item(cfg: Config) -> Item:
    text = trial_text(cfg)
    if cfg.trial_configured():
        return Item("trial", "Staging trial (optional)", OK, text, "`mirqab check` tests the staging database")
    if mismatch := cfg.trial_mismatch():
        return Item("trial", "Staging trial (optional)", OPTIONAL, f"not run: {mismatch}", TRIAL_RECONFIRM)
    if cfg.trial.confirmed_not_production:
        return Item("trial", "Staging trial (optional)", OPTIONAL, text, "set MIRQAB_TRIAL_DSN")
    return Item("trial", "Staging trial (optional)", OPTIONAL, text)


def _read_state(state_path: Path, cfg: Config, found: Probe, now: datetime) -> tuple[History | None,
                                                                                       StoredReview | None]:
    if found.info is not None:
        prefix, exact = "", f"{found.source_name}#{found.info.database}"
    else:
        try:
            prefix, exact = source_name(cfg) + "#", ""
        except ConfigError:
            return None, None
    period = cfg.review.period_days
    if not state_path.exists():
        return history([], now, period, source_key=exact), None
    store = StateStore(state_path)
    try:
        keys = [exact] if exact else [k for k in store.source_keys() if k.startswith(prefix)]
        lists = {k: store.list(k) for k in keys}
        key = max(keys, key=lambda k: max((m.taken_at for m in lists[k]), default=now - timedelta(days=36500)),
                  default="")
        stats_reset = found.info.stats_reset if found.info else None
        hist = history(lists.get(key, []), now, period, source_key=key, stats_reset=stats_reset)
        review = store.latest_review(key) if key else None
    finally:
        store.close()
    return hist, review


def _history_items(hist: History | None, now: datetime) -> list[Item]:
    if hist is None:
        return [Item("snapshots", "Snapshots", OPTIONAL, "not available until a database is configured")]
    if not hist.count:
        snaps = Item("snapshots", "Snapshots", OPTIONAL, "none yet",
                     "run `mirqab snapshot` now, then daily (`mirqab schedule` prints a cron line)")
    else:
        verb = "is" if hist.ignored == 1 else "are"
        ignored = f" ({hist.ignored} taken before the last statistics reset {verb} ignored)" if hist.ignored else ""
        text = (f"{fmt.plural(hist.count, 'snapshot')} from {fmt.day(hist.oldest)} to {fmt.day(hist.newest)}"
                f"{ignored}; the newest is {fmt.duration(_days(now - hist.newest))} old")
        if hist.stale:
            snaps = Item("snapshots", "Snapshots", FAIL, text,
                         "schedule `mirqab snapshot` daily (`mirqab schedule` prints a cron line)")
        else:
            snaps = Item("snapshots", "Snapshots", OK, text)
    collected = f"{hist.days_collected} of {hist.period_days} days collected"
    full = (f"first full review around {fmt.day(hist.full_review_at)}" if hist.full_review_at > now
            else "a full review is ready")
    if hist.baseline is not None:
        window = Item("window", "Review window", OK, f"{collected}; {full}. A review now covers "
                                                    f"{fmt.duration(_days(now - hist.baseline))}")
    else:
        window = Item("window", "Review window", OPTIONAL, f"{collected}; {full}",
                      "until then `mirqab run` reports totals since the statistics were last reset")
    return [snaps, window]


def _review_item(review: StoredReview | None, hist: History | None) -> Item:
    if review is None:
        return Item("last_review", "Last review", OPTIONAL, "none stored yet",
                    "`mirqab run` stores one (a dry run does not)" if hist is not None else "")
    return Item("last_review", "Last review", OK,
                f"{fmt.day(review.generated_at)}, {fmt.plural(len(review.findings), 'finding')}, covering "
                f"{fmt.day(review.period_start)} to {fmt.day(review.period_end)}")


def _days(delta: timedelta) -> float:
    return delta.total_seconds() / 86400


def table(status: Status) -> Table:
    out = Table(show_header=False, box=None, pad_edge=False)
    out.add_column()
    out.add_column(style="bold", no_wrap=True)
    out.add_column(overflow="fold")
    for item in status.items:
        text = escape(item.text) + (f"\n[dim]→ {escape(item.next)}[/dim]" if item.next else "")
        out.add_row(MARKS[item.mark], escape(item.label), text)
    return out


def summary_rows(cfg: Config) -> list[tuple[str, str]]:
    """What `mirqab init` configured, without secrets."""
    try:
        source = f"{cfg.source_type}: {source_name(cfg)}"
    except ConfigError:
        source = cfg.source_type or "none"
    roles = ", ".join(cfg.review.app_roles) or "picked automatically in each review"
    return [("Source", source), ("Application roles", roles), ("Slack", slack_text(cfg)), ("LLM", llm_text(cfg)),
            ("Staging trial", trial_text(cfg)), ("Measured runs", measure_text(cfg.review)),
            ("Review period", fmt.plural(cfg.review.period_days, "day"))]


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z") if value else None


def to_dict(status: Status) -> dict[str, Any]:
    hist, review = status.history, status.last_review
    return {
        "schema": SCHEMA_VERSION,
        "ok": status.ok,
        "config_path": str(status.config_path),
        "checks": [{"name": i.key, "label": i.label, "status": i.mark, "text": i.text, "next": i.next or None}
                   for i in status.items],
        "snapshots": None if hist is None else {
            "source_key": hist.source_key or None, "count": hist.count, "ignored": hist.ignored,
            "oldest": _iso(hist.oldest), "newest": _iso(hist.newest), "stale": hist.stale,
            "period_days": hist.period_days, "days_collected": hist.days_collected,
            "full_review_at": _iso(hist.full_review_at), "baseline": _iso(hist.baseline),
        },
        "last_review": None if review is None else {
            "generated_at": _iso(review.generated_at), "period_start": _iso(review.period_start),
            "period_end": _iso(review.period_end), "findings": len(review.findings),
        },
    }


def welcome() -> str:
    return WELCOME.format(period=ReviewSettings().period_days)
