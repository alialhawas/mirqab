import json

import httpx
import pytest
from fakes import demo_source

from mirqab.config import Config
from mirqab.pipeline import build_review
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import SLACK_LIMIT, SlackReport, esc, render_slack, split_message
from mirqab.slack import BotTransport, SlackError, WebhookTransport
from mirqab.state import StateStore

TOKEN = "xoxb-1111-2222-SECRETSECRET"
WEBHOOK = "https://hooks.slack.com/services/T000/B000/SECRETSECRETSECRET"


@pytest.fixture
def review():
    cfg = Config(source_type="postgres", postgres_dsn="postgresql://u:hunter2@db/app", slack_method="bot",
                 slack_token=TOKEN, slack_channel="C0123")
    return build_review(demo_source(), cfg, StateStore(":memory:"))


def test_messages_are_under_the_limit_and_contain_no_secrets(review):
    report = render_slack(review)
    messages = report.thread_messages()
    assert len(messages) >= 2
    for text in messages + [report.webhook_message("/tmp/report.md")]:
        assert len(text) <= SLACK_LIMIT
        for secret in (TOKEN, WEBHOOK, "hunter2"):
            assert secret not in text
    markdown = render_markdown(review)
    for secret in (TOKEN, WEBHOOK, "hunter2"):
        assert secret not in markdown


def test_summary_is_short_and_numbered(review):
    summary = render_slack(review).summary
    lines = summary.splitlines()
    assert lines[0].startswith("*Database review: shop — 14 days")
    assert "findings cover" in summary
    numbered = [line for line in lines if line[:2].rstrip(".").isdigit()]
    assert len(numbered) == len(review.findings)
    assert all(" calls/day — " in line and "% of database time — " in line for line in numbered)
    assert "Unused indexes: 2, 350.0 MB in total." in summary
    assert "Ignored: " in summary and "rdsadmin (managed-service monitoring)" in summary


def test_split_long_message_keeps_code_blocks_closed():
    text = "*title*\n```" + "\n".join(f"line {i} " + "x" * 80 for i in range(120)) + "```\nend"
    parts = split_message(text, limit=1000)
    assert len(parts) > 1
    assert all(len(p) <= 1000 for p in parts)
    assert all(p.count("```") % 2 == 0 for p in parts)
    assert "".join(parts).count("line 119") == 1


def test_webhook_message_truncates_and_points_to_report():
    report = SlackReport("summary", ["detail " + "y" * 3000, "more " + "z" * 3000])
    text = report.webhook_message("mirqab-2026-11-22.md")
    assert len(text) <= SLACK_LIMIT
    assert text.endswith("_Full report: mirqab-2026-11-22.md_")
    assert "Details truncated" in text


def test_mrkdwn_is_escaped(review):
    assert esc("a < b & c > d") == "a &lt; b &amp; c &gt; d"
    details = "\n".join(render_slack(review).details)
    assert "created_at &gt; $1" in details


def test_bot_transport_posts_summary_then_thread_replies():
    posted = []

    def handler(request: httpx.Request):
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.url.path == "/api/chat.postMessage"
        body = json.loads(request.content)
        posted.append(body)
        return httpx.Response(200, json={"ok": True, "ts": "1700000000.000100", "channel": body["channel"]})

    bot = BotTransport(TOKEN, "U024BE7LH", transport=httpx.MockTransport(handler))
    sent = bot.send_report(SlackReport("summary", ["one", "two"]))
    assert sent == 3
    assert [p["text"] for p in posted] == ["summary", "one", "two"]
    assert "thread_ts" not in posted[0]
    assert all(p["thread_ts"] == "1700000000.000100" for p in posted[1:])
    assert all(p["channel"] == "U024BE7LH" for p in posted)


def test_bot_transport_error_has_hint_and_no_token():
    bot = BotTransport(TOKEN, "C1", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": False, "error": "not_in_channel"})))
    with pytest.raises(SlackError) as exc:
        bot.post("hi")
    assert "invite the bot" in str(exc.value)
    assert TOKEN not in str(exc.value)


def test_webhook_transport_single_post():
    posted = []

    def handler(request):
        posted.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, text="ok")

    hook = WebhookTransport(WEBHOOK, transport=httpx.MockTransport(handler))
    assert hook.send_report(SlackReport("summary", ["detail"]), "r.md") == 1
    assert len(posted) == 1
    assert posted[0][0] == WEBHOOK
    assert posted[0][1]["text"].startswith("summary\n\ndetail")


def test_webhook_error():
    hook = WebhookTransport(WEBHOOK, transport=httpx.MockTransport(lambda r: httpx.Response(404, text="no_service")))
    with pytest.raises(SlackError, match="HTTP 404"):
        hook.post("x")


def test_other_database_users_in_summary_and_thread(review):
    report = render_slack(review)
    assert "Other database users: `metabase` used" in report.summary
    detail = next(d for d in report.details if d.startswith("*Other database users*"))
    assert "SELECT * FROM orders WHERE created_at &gt; '2026-01-01'" in detail
    assert "rdsadmin" not in detail
    assert "## Other database users" in render_markdown(review)


def test_join_then_filter_renders_without_a_suggested_index():
    from datetime import UTC, datetime

    from fakes import EVENTS_JOIN

    from mirqab.analyze.statements import Diagnosis, make_finding
    from mirqab.models import PeriodStatement, Review

    stmt = PeriodStatement("app", "9", 70_000, 2_100_000.0, 1_260_000, 822_990_000, 0, 0.0, EVENTS_JOIN, 14.0)
    diag = Diagnosis("join_then_filter", "The plan walks ConversationEvents and, for each row, looks up its "
                                         "Conversations row by PK_Conversations.")
    finding = make_finding(1, stmt, diag, 40.0, [], "placeholder plan")
    review = Review(database="db", source_name="s", server_version="17",
                    generated_at=datetime(2026, 11, 22, tzinfo=UTC), period=None, findings=[finding])
    markdown = render_markdown(review)
    assert "- Diagnosis: `join_then_filter` — joins row by row, filters after the join" in markdown
    assert "Suggested index" not in markdown and "Consequences:" not in markdown
    detail = render_slack(review).details[0]
    assert "_joins row by row, filters after the join_" in detail
    assert "Suggested index" not in detail and "CREATE INDEX" not in detail


def test_create_app_link_has_only_chat_write():
    from urllib.parse import parse_qs, urlparse

    from mirqab.slack import app_manifest, create_app_url

    url = create_app_url()
    parsed = urlparse(url)
    assert url.startswith("https://api.slack.com/apps?new_app=1&manifest_json=")
    manifest = json.loads(parse_qs(parsed.query)["manifest_json"][0])
    assert manifest == app_manifest()
    assert manifest["display_information"]["name"] == "Mirqab"
    assert manifest["features"]["bot_user"]["display_name"] == "Mirqab"
    assert manifest["oauth_config"]["scopes"] == {"bot": ["chat:write"]}
    assert manifest["settings"]["socket_mode_enabled"] is False
    assert " " not in url and "{" not in url


def auth_test_transport(body, scopes="chat:write"):
    def handler(request):
        assert request.url.path == "/api/auth.test"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        return httpx.Response(200, json=body, headers={"x-oauth-scopes": scopes})

    return httpx.MockTransport(handler)


def test_check_token_reports_workspace_and_bot():
    from mirqab.slack import check_token

    result = check_token(TOKEN, transport=auth_test_transport({"ok": True, "team": "Acme", "user": "mirqab"}))
    assert (result.team, result.bot, result.scopes, result.warnings) == ("Acme", "mirqab", ["chat:write"], [])


def test_check_token_warns_about_extra_scopes_and_user_tokens():
    from mirqab.slack import check_token

    transport = auth_test_transport({"ok": True, "team": "Acme", "user": "ali"},
                                    "chat:write,channels:history,users:read")
    result = check_token(TOKEN, transport=transport)
    assert result.warnings == ["The token has 2 more scopes than Mirqab needs (channels:history, users:read). "
                               "Mirqab only needs chat:write."]

    def user_handler(request):
        return httpx.Response(200, json={"ok": True, "team": "Acme", "user": "ali"},
                              headers={"x-oauth-scopes": "chat:write"})

    result = check_token("xoxp-1111-2222-USERTOKEN", transport=httpx.MockTransport(user_handler))
    assert result.warnings and "user token (xoxp-)" in result.warnings[0]


def test_check_token_rejected():
    from mirqab.slack import check_token

    with pytest.raises(SlackError, match="invalid_auth") as exc:
        check_token(TOKEN, transport=auth_test_transport({"ok": False, "error": "invalid_auth"}))
    assert TOKEN not in str(exc.value)
