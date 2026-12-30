import json

import httpx
import pytest
from fakes import FakeSlack, FakeTrialDatabase, demo_source, readonly_row

import mirqab
from mirqab import api
from mirqab import trial as T
from mirqab.config import Config, TrialSettings, save_config
from mirqab.models import TRIAL_CONFIRMED
from mirqab.slack import BotTransport, WebhookTransport

DSN = "postgresql://reader:hunter2hunter2@db.internal:5432/shop"
TRIAL_DSN = "postgresql://mirqab_trial:stagingSECRET99@staging.internal:5432/staging"


@pytest.fixture
def source(monkeypatch):
    made = []

    def factory(cfg):
        made.append(demo_source())
        return made[-1]

    monkeypatch.setattr(api, "make_source", factory)
    return made


def cfg(**kw) -> Config:
    return Config(source_type="postgres", postgres_dsn=DSN, **kw)


def test_public_api_is_exported():
    assert mirqab.__version__ == "0.10.0"
    for name in ("load_config", "run_review", "post_to_slack", "render_markdown", "render_slack", "review_to_dict",
                 "render_html", "write_html", "render_deck", "write_deck", "load_review", "ReadOnlyError",
                 "ReviewDocumentError", "Config", "Review", "SlackReport"):
        assert name in mirqab.__all__ and getattr(mirqab, name) is not None
    assert mirqab.run_review is api.run_review


def test_load_config_accepts_a_string_path(tmp_path, monkeypatch):
    monkeypatch.delenv("MIRQAB_POSTGRES_DSN", raising=False)
    path = save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C1"), tmp_path / "c.toml")
    loaded = mirqab.load_config(str(path))
    assert loaded.source_type == "postgres" and loaded.slack_channel == "C1"


def test_run_review_collects_and_renders_without_posting(source, tmp_path):
    review = mirqab.run_review(cfg(), state_path=tmp_path / "s.db")
    assert review.database == "shop" and len(review.findings) == 7 and review.trial is None
    assert not review.delivery.posted and review.delivery.report_path is None
    assert len(source) == 1 and (tmp_path / "s.db").exists()
    assert mirqab.render_markdown(review).startswith("# Mirqab review: shop")
    assert mirqab.render_slack(review).summary.startswith("*Mirqab review: shop*")
    doc = mirqab.review_to_dict(review)
    assert doc["schema"] == 1 and doc["findings"][0]["rule"] == "index_then_filter"
    assert json.loads(json.dumps(doc)) == doc


def test_run_review_refuses_a_source_that_can_change_data(monkeypatch, tmp_path):
    bad = demo_source()
    bad.responses["readonly"] = [readonly_row(role="app_owner", writable_count=3, writable='["Orders"]')]
    monkeypatch.setattr(api, "make_source", lambda c: bad)
    with pytest.raises(mirqab.ReadOnlyError) as info:
        mirqab.run_review(cfg(), state_path=tmp_path / "s.db")
    assert info.value.report.problems and not info.value.report.ok
    assert str(info.value) == "refusing to continue: Mirqab needs access that cannot change data."
    assert not (tmp_path / "s.db").exists()
    assert not any("/* mirqab:statements" in q for q in bad.queries)
    with pytest.raises(mirqab.ReadOnlyError):
        mirqab.run_review(cfg(), state_path=tmp_path / "s.db", source=bad)


def test_run_review_reports_config_and_source_errors(tmp_path):
    with pytest.raises(mirqab.ConfigError):
        mirqab.run_review(Config(), state_path=tmp_path / "s.db")


def test_run_review_trial_switch_and_progress(source, tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr(T, "open_trial", lambda dsn, settings: made.append(FakeTrialDatabase(settings=settings))
                        or made[-1])
    config = cfg(trial_dsn=TRIAL_DSN, trial=TrialSettings(confirmed_not_production=True))
    messages: list[str] = []
    review = mirqab.run_review(config, state_path=tmp_path / "s.db", progress=messages.append)
    assert len(made) == 1 and review.findings[0].trial.status == TRIAL_CONFIRMED
    assert messages == [api.TRIAL_TESTING, "Tested 2 of 2 candidate indexes on staging."]
    review = mirqab.run_review(config, state_path=tmp_path / "s.db", trial=False)
    assert len(made) == 1 and review.trial.reason == "turned off"
    review = mirqab.run_review(cfg(), state_path=tmp_path / "s.db", trial=True)
    assert review.trial.reason == "not configured"


def test_run_review_llm_switch(source, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(api.llm_mod, "explain", lambda review, c: calls.append(1) or (None, "HTTP 401"))
    messages: list[str] = []
    mirqab.run_review(cfg(llm_provider="anthropic"), state_path=tmp_path / "s.db", llm=False)
    assert calls == []
    mirqab.run_review(cfg(llm_provider="anthropic"), state_path=tmp_path / "s.db", progress=messages.append)
    assert calls == [1] and messages == ["LLM explanations skipped: HTTP 401"]


def test_post_to_slack_bot_and_webhook(source, tmp_path, monkeypatch):
    review = mirqab.run_review(cfg(), state_path=tmp_path / "s.db")
    with pytest.raises(mirqab.ConfigError):
        mirqab.post_to_slack(review, cfg())
    slack = FakeSlack()
    monkeypatch.setattr(api, "BotTransport", lambda token, channel: BotTransport(
        token, channel, transport=slack.transport))
    page = mirqab.render_html(review)
    sent = mirqab.post_to_slack(review, cfg(slack_method="bot", slack_token="xoxb-1", slack_channel="C1"))
    assert sent == len(slack.messages) == 1
    assert slack.messages[0]["text"] == mirqab.render_slack(review).summary_message(attached=True)
    assert slack.uploaded == [mirqab.render_deck(review).encode(), page.encode()]
    assert (review.delivery.channel_id, review.delivery.thread_ts) == ("C0123ABCD", "1700000000.000001")
    names = ["mirqab-shop-2026-11-22-slides.html", "mirqab-shop-2026-11-22-details.html"]
    assert [r["filename"] for r in slack.upload_requests] == names
    assert [f["title"] for f in slack.completed[0]["files"]] == ["Mirqab review slides: shop", "Mirqab review: shop"]
    assert review.delivery.posted and review.delivery.messages == sent
    assert review.delivery.attached == names and review.delivery.not_attached == ""
    slack = FakeSlack(scopes=("chat:write",))
    sent = mirqab.post_to_slack(review, cfg(slack_method="bot", slack_token="xoxb-1", slack_channel="C1"))
    assert sent == len(slack.messages) == len(mirqab.render_slack(review).thread_messages()) + 1 == 2
    assert review.delivery.attached == [] and "files:write" in review.delivery.not_attached
    assert slack.messages[1]["text"] == f"_{review.delivery.not_attached}_"
    hooks = []
    monkeypatch.setattr(api, "WebhookTransport", lambda url: WebhookTransport(
        url, transport=httpx.MockTransport(lambda r: hooks.append(json.loads(r.content)) or httpx.Response(200))))
    review.delivery.report_path = "/reports/shop.md"
    assert mirqab.post_to_slack(review, cfg(slack_method="webhook", slack_webhook_url="https://hooks.example/x")) == 1
    assert hooks[0]["text"].endswith("_Detail in the full report: /reports/shop.md_")
    assert review.delivery.attached == [] and "webhook cannot upload files" in review.delivery.not_attached
    with pytest.raises(mirqab.SlackError):
        monkeypatch.setattr(api, "WebhookTransport", lambda url: WebhookTransport(
            url, transport=httpx.MockTransport(lambda r: httpx.Response(404, text="no_service"))))
        mirqab.post_to_slack(review, cfg(slack_method="webhook", slack_webhook_url="https://hooks.example/x"))


def test_html_report_and_a_saved_review(source, tmp_path):
    review = mirqab.run_review(cfg(), state_path=tmp_path / "s.db")
    page = mirqab.render_html(review)
    assert page.startswith("<!doctype html>") and "Mirqab review: shop" in page
    assert mirqab.write_html(review, tmp_path / "out" / "r.html").read_text(encoding="utf-8") == page
    saved = tmp_path / "review.json"
    saved.write_text(json.dumps(mirqab.review_to_dict(review)))
    loaded = mirqab.load_review(str(saved))
    assert [f.label for f in loaded.findings] == [f.label for f in review.findings]
    assert mirqab.review_to_dict(loaded)["findings"] == mirqab.review_to_dict(review)["findings"]
    saved.write_text('{"schema": 1, "error": "could not connect"}')
    with pytest.raises(mirqab.ReviewDocumentError):
        mirqab.load_review(saved)


def test_saved_index_summary_includes_finished_trial_and_is_scoped_to_the_review(source, tmp_path, monkeypatch):
    from contextlib import closing

    from mirqab.state import StateStore

    monkeypatch.setattr(T, "open_trial", lambda dsn, settings: FakeTrialDatabase(settings=settings))
    config = cfg(trial_dsn=TRIAL_DSN, trial=TrialSettings(confirmed_not_production=True))
    path = tmp_path / "s.db"
    tested = mirqab.run_review(config, state_path=path)
    skipped = mirqab.run_review(config, state_path=path, trial=False)
    with closing(StateStore(path)) as store:
        f = store.load_review(tested.stored_id).findings[0]
        assert "Measured staging blocks/call" in store.index_summary(tested.stored_id, f)
        assert "Measured staging blocks/call" not in store.index_summary(skipped.stored_id, f)
        f.rolname = "other"
        assert not store.index_summary(tested.stored_id, f)
