"""Mirqab as a Python library.

    import mirqab

    config = mirqab.load_config()
    review = mirqab.run_review(config, llm=False)
    print(mirqab.render_markdown(review))

`run_review` applies the same read-only check as the command line and refuses a source that can change data.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from mirqab import compare as compare_mod
from mirqab import config as config_mod
from mirqab import fmt, readonly
from mirqab import llm as llm_mod
from mirqab import trial as trial_mod
from mirqab.compare_report import comparison_to_dict as _comparison_to_dict
from mirqab.compare_report import render_comparison as _render_comparison
from mirqab.config import Config, ConfigError, default_state_path, redact
from mirqab.export import load_review as _load_review
from mirqab.export import review_from_html as _review_from_html
from mirqab.export import review_to_dict as _review_to_dict
from mirqab.models import Comparison, Review, TrialSummary
from mirqab.pipeline import build_review
from mirqab.readonly import ReadOnlyReport
from mirqab.report_deck import deck_filename
from mirqab.report_deck import render_deck as _render_deck
from mirqab.report_deck import write_deck as _write_deck
from mirqab.report_html import html_filename
from mirqab.report_html import render_html as _render_html
from mirqab.report_html import write_html as _write_html
from mirqab.report_markdown import render_markdown as _render_markdown
from mirqab.report_slack import STYLE_SHORT, SlackReport
from mirqab.report_slack import render_slack as _render_slack
from mirqab.slack import Attachment, BotTransport, WebhookTransport
from mirqab.sources import make_source
from mirqab.sources.base import Source, SourceError
from mirqab.state import StateStore

Progress = Callable[[str], None]

TRIAL_TESTING = "Testing candidate indexes on the trial database, one at a time…"


class ReadOnlyError(Exception):
    """The database role can change data, so Mirqab refuses to read with it. `report.problems` says why."""

    def __init__(self, report: ReadOnlyReport):
        super().__init__("refusing to continue: Mirqab needs access that cannot change data.")
        self.report = report


def load_config(path: str | Path | None = None) -> Config:
    """Read the config file (default ~/.config/mirqab/config.toml, or MIRQAB_CONFIG); secrets from the environment
    take precedence."""
    return config_mod.load_config(Path(path) if path is not None else None)


def check_read_only(source: Source) -> ReadOnlyReport:
    try:
        return readonly.assess(source)
    except SourceError as exc:
        raise SourceError(f"could not check the privileges of the database role: {exc}") from None


def run_review(config: Config, *, state_path: str | Path | None = None, period_days: int | None = None,
               trial: bool | None = None, llm: bool = True, progress: Progress | None = None,
               source: Source | None = None, remember: bool = True, hypothetical: bool | None = None) -> Review:
    """Collect, analyse and explain one review. Nothing is posted.

    state_path: the snapshot database (default ~/.local/state/mirqab/state.db, or MIRQAB_STATE).
    trial: None runs the staging trial when it is configured, True asks for it, False turns it off.
    llm: False keeps the built-in explanations even when an LLM is configured.
    progress: receives one-line progress and warning messages.
    source: an open source to read instead of the configured one; the caller closes it.
    remember: False keeps this review out of the history that the next review's "Since the last review" follows up
    (`mirqab run --dry-run` passes False).
    hypothetical: None follows `[review] hypothetical_indexes`, False does not ask the planner with hypopg
    (`--no-hypothetical`), True asks whenever hypopg is installed.

    Raises ConfigError for an incomplete config, SourceError when the database cannot be read and ReadOnlyError
    when the database role can change data.
    """
    if source is None:
        with make_source(config) as opened:
            return run_review(config, state_path=state_path, period_days=period_days, trial=trial, llm=llm,
                              progress=progress, source=opened, remember=remember, hypothetical=hypothetical)
    say = progress or (lambda message: None)
    report = check_read_only(source)
    if not report.ok:
        raise ReadOnlyError(report)
    store = StateStore(state_path if state_path is not None else default_state_path())
    try:
        review = build_review(source, config, store, period_days=period_days, remember=remember,
                              hypothetical=hypothetical)
        _run_trials(review, config, source, trial, say)
        if review.stored_id is not None:
            store.save_index_summaries(review)
    finally:
        store.close()
    if llm and config.llm_enabled() and review.findings and not review.stopped:
        review.llm, reason = llm_mod.explain(review, config)
        if review.llm is None:
            say(redact(f"LLM explanations skipped: {reason}", config.secrets()))
    return review


def _run_trials(review: Review, cfg: Config, source: Source, requested: bool | None, say: Progress) -> None:
    if review.stopped:
        return
    if requested is False:
        if cfg.trial_configured():
            review.trial = TrialSummary(host=trial_mod.describe_host(cfg.trial_dsn), reason="turned off")
        return
    if not cfg.trial_configured() and not cfg.trial_refusal():
        if requested:
            review.trial = TrialSummary(reason="not configured")
        return
    if cfg.trial_configured():
        say(TRIAL_TESTING)
    summary = trial_mod.run_trials(review, cfg, source)
    if summary.reason:
        say(redact(f"Staging trial did not run: {summary.reason}", cfg.secrets()))
    else:
        tested = fmt.plural(summary.candidates, "candidate index", "candidate indexes")
        say(f"Tested {summary.tested} of {tested} on {summary.database}.")


def post_to_slack(review: Review, config: Config, *, state_path: str | Path | None = None) -> int:
    """Post the review to the configured Slack bot or webhook and return the number of messages sent.

    The bot posts the summary and uploads two files into its thread, the slides and then the full HTML report (this
    needs the files:write scope). `[slack] style` "short" (the default) posts a block per top finding; when an upload is
    refused one thread reply says why. "full" posts a block per finding and, when an upload is refused, the details as
    thread replies. A webhook posts one message, which names `review.delivery.report_path` when it is set.
    `review.delivery.attached` lists the attached file names, `review.delivery.not_attached` says why they were not
    attached, and `channel_id` and `thread_ts` say where the bot's summary went.

    state_path: the state database `run_review` stored the review in; when given, the summary's thread is stored
    with the review so `mirqab decide --announce` can reply in it."""
    if not config.slack_configured():
        raise ConfigError("Slack is not configured: run `mirqab init`, or set MIRQAB_SLACK_TOKEN and a channel")
    report = _render_slack(review, config.slack_style)
    if config.slack_method == "bot":
        attachments = [Attachment(deck_filename(review), _render_deck(review).encode(),
                                  f"Mirqab review slides: {review.database}"),
                       Attachment(html_filename(review), _render_html(review, config.secrets()).encode(),
                                  f"Mirqab review: {review.database}")]
        bot = BotTransport(config.slack_token, config.slack_channel)
        try:
            result = bot.send_report(report, attachments)
        finally:
            bot.close()
    else:
        hook = WebhookTransport(config.slack_webhook_url)
        try:
            result = hook.send_report(report, review.delivery.report_path)
        finally:
            hook.close()
    review.delivery.posted, review.delivery.messages = True, result.messages
    review.delivery.attached, review.delivery.not_attached = result.attached, result.note
    review.delivery.channel_id, review.delivery.thread_ts = result.channel_id, result.ts
    if state_path is not None and review.stored_id is not None and result.ts:
        store = StateStore(state_path)
        try:
            store.save_thread(review.stored_id, result.channel_id, result.ts)
        finally:
            store.close()
    return result.messages


def render_markdown(review: Review) -> str:
    """The full Markdown report."""
    return _render_markdown(review)


def render_html(review: Review, secrets: list[str] | None = None) -> str:
    """The full report as one self-contained HTML page: inline styles, no external requests, and no script that runs.
    It carries the review document (`review_to_dict`, with `secrets` redacted) in an inert JSON data element, which
    `review_from_html` reads back."""
    return _render_html(review, secrets)


def write_html(review: Review, path: str | Path, secrets: list[str] | None = None) -> Path:
    """Write `render_html(review, secrets)` to `path` and return it."""
    return _write_html(review, Path(path), secrets)


def review_from_html(content: bytes | str) -> Review:
    """The review a full HTML report carries. Raises mirqab.ReviewDocumentError when the page carries none."""
    return _review_from_html(content)


def render_deck(review: Review) -> str:
    """The review as a Slideify slide deck: one HTML page that loads its fonts from Google Fonts and navigates with
    its own script."""
    return _render_deck(review)


def write_deck(review: Review, path: str | Path) -> Path:
    """Write `render_deck(review)` to `path` and return it."""
    return _write_deck(review, Path(path))


def load_review(path: str | Path | dict[str, Any]) -> Review:
    """Read a review saved by `mirqab run --json` (docs/review.schema.json), or that document already parsed into a
    dict, to render it again without a database.
    A saved review has no plan node names, consequences, vacuum details or role table, so those parts are left out.
    Raises mirqab.ReviewDocumentError when the file is not a saved review."""
    return _load_review(path if isinstance(path, dict) else Path(path))


def render_slack(review: Review, style: str = STYLE_SHORT) -> SlackReport:
    """The Slack summary and thread messages, without sending them. `style`: "short" (the `[slack] style` default) or
    "full"."""
    return _render_slack(review, style)


def review_to_dict(review: Review) -> dict[str, Any]:
    """The review as the JSON document `mirqab run --json` prints (docs/review.schema.json)."""
    return _review_to_dict(review)


def run_compare(config: Config, queryid: str, after_sql: str, *, before_sql: str | None = None,
                production_analyze: bool | None = None, progress: Progress | None = None,
                source: Source | None = None) -> Comparison:
    """Check a rewrite of the statement `queryid` names: the same answer on the staging trial database, blocks per
    call there, the production planner's estimate, and (unless turned off) one EXPLAIN (ANALYZE, BUFFERS) of each
    plain SELECT on production. See docs/compare.md.

    after_sql: the rewritten statement, with the original's $n numbers (it may use fewer of them).
    before_sql: the original instead of its text in pg_stat_statements.
    production_analyze: None follows `[compare] production_analyze`; False never runs a statement on production.
    source: an open source to read instead of the configured one; the caller closes it.

    Raises ConfigError, SourceError, ReadOnlyError as `run_review` does, and mirqab.CompareError when the input
    cannot be compared.
    """
    if source is None:
        with make_source(config) as opened:
            return run_compare(config, queryid, after_sql, before_sql=before_sql,
                               production_analyze=production_analyze, progress=progress, source=opened)
    report = check_read_only(source)
    if not report.ok:
        raise ReadOnlyError(report)
    return compare_mod.compare(config, source, queryid, after_sql, before_sql,
                               production_analyze=production_analyze, progress=progress)


def comparison_to_dict(comparison: Comparison) -> dict[str, Any]:
    """The comparison as the JSON document `mirqab compare --json` prints (docs/compare.schema.json)."""
    return _comparison_to_dict(comparison)


def render_comparison(comparison: Comparison) -> str:
    """The comparison as Markdown for a pull request description."""
    return _render_comparison(comparison)
