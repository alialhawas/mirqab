import json
import re
from urllib.parse import parse_qs

import httpx
import pytest
from fakes import demo_source

from mirqab import fmt
from mirqab.config import Config
from mirqab.pipeline import build_review
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import SLACK_LIMIT, SlackReport, esc, render_slack, split_message
from mirqab.slack import MAX_PAGES, BotTransport, SlackError, WebhookTransport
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
    report = render_slack(review)
    summary = report.summary_message()
    lines = summary.splitlines()
    assert lines[:4] == [
        "*Mirqab review: shop* · 2026-11-08 to 2026-11-22 (14 days)",
        f"• {len(review.findings)} findings cover 98% of database time.",
        "• No saving can be counted yet: neither the production planner nor staging tested the index; see each "
        "finding. Up to 23% from changes Mirqab cannot test.",
        "• First run: totals since the pg_stat_statements reset."]
    numbered = [i for i, line in enumerate(lines) if re.match(r"\*\d+\. ", line)]
    assert len(numbered) == len(review.findings)
    for i, f in zip(numbered, review.findings, strict=True):
        assert re.fullmatch(r"\*\d+\. .+ · \d[\d.]*%\*", lines[i])
        assert lines[i + 1] == f"• *Problem:* {esc(f.reason)}"
        assert lines[i - 1] == ""
    assert ("*1. UPDATE on CheckoutSessions · 46%*\n"
            "• *Problem:* Index scan reads 507 blocks per call to return 1 row.\n"
            "• *Change:* add a partial index on CheckoutSessions (ConnectionId).\n"
            "• *Expected saving:* not counted: neither the production planner nor staging tested the index.\n\n"
            ) in summary
    assert ("*3. GetCurrentUser · 8.4%*\n• *Problem:* Called 900,000 times a day at 0.6 ms each.\n"
            "• *Change:* code or schema change. Reduce the number of calls: cache the result, poll less often, or "
            "batch.\n• *Expected saving:* up to 8.4% of database time.") in summary
    assert "• *Change:* none: the statement waits on locks, and an index will not help." in summary
    assert "• *Change:* none proposed; needs a manual EXPLAIN (ANALYZE, BUFFERS)." in summary
    assert lines[-8:] == ["*Indexes*", "• Unused: 2 (350.0 MB)", "• Duplicates: 1", "• Invalid: 1",
                          "• Foreign keys without an index: 1", "",
                          "Suggested: install hypopg so the next review can check candidate and drop-candidate "
                          "indexes with the production planner. Details in the thread.",
                          "_Full detail in the thread._"]
    assert len(summary) <= SLACK_LIMIT
    for banned in ("!", "fix", "Fix", "|", "#", "\n "):
        assert banned not in summary
    assert report.thread_messages()[0] == summary
    assert report.details[0].startswith("*Report details*\n")


def test_summary_keeps_every_fact_of_each_finding(review):
    from mirqab.report_slack import saving_text

    summary = render_slack(review).summary
    assert summary.count("• *Problem:* ") == len(review.findings)
    for f in review.findings:
        assert f"{f.rank}. " in summary and f"{fmt.pct(f.share_pct)}*" in summary
        assert esc(f.reason) in summary
        if saving := saving_text(f):
            assert f"• *Expected saving:* {saving}" in summary


def test_attached_summary_points_to_the_file_not_the_thread(review):
    from mirqab.report_slack import ATTACHED_POINTER

    report = render_slack(review)
    attached = report.summary_message(attached=True)
    assert attached.endswith("\n" + ATTACHED_POINTER)
    assert "in the thread" not in attached and "Details in the full report." in attached
    assert len(attached) <= SLACK_LIMIT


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
    assert text.startswith("summary\n_Detail below is shortened; the full report has all of it._\n\ndetail ")
    assert text.endswith("_Full report: mirqab-2026-11-22.md_")
    assert "Details truncated" in text and "in the thread" not in text
    assert report.webhook_message(None).startswith("summary\n_Detail below is shortened._\n\n")


def test_webhook_pointer_says_the_detail_follows_below():
    report = SlackReport("summary", ["*Report details*", "*Finding 1 of 1*"])
    assert report.webhook_message("r.md") == ("summary\n_Full detail below._\n\n*Report details*\n\n"
                                              "*Finding 1 of 1*\n\n_Full report: r.md_")
    assert report.summary_message() == "summary\n_Full detail in the thread._"
    alone = SlackReport("summary")
    assert alone.summary_message() == "summary" and alone.webhook_message(None) == "summary"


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
    assert sent.messages == 3 and not sent.attached and not sent.note
    assert [p["text"] for p in posted] == ["summary\n_Full detail in the thread._", "one", "two"]
    assert "thread_ts" not in posted[0]
    assert all(p["thread_ts"] == "1700000000.000100" for p in posted[1:])
    assert all(p["channel"] == "U024BE7LH" for p in posted)


REPORT = SlackReport("summary", ["*Report details*\none", "*Finding 1 of 1*\ntwo"])


def attachments():
    from mirqab.slack import Attachment

    return [Attachment("mirqab-shop-2026-11-22-slides.html", b"<!DOCTYPE html><title>deck</title>",
                       "Mirqab review slides: shop"),
            Attachment("mirqab-shop-2026-11-22-details.html", b"<!doctype html><title>r</title>",
                       "Mirqab review: shop")]


def test_bot_uploads_the_slides_then_the_report_into_the_summary_thread_instead_of_replies():
    from fakes import UPLOAD_URL, FakeSlack

    slack = FakeSlack()
    bot = BotTransport(TOKEN, "C0123ABCD", transport=slack.transport)
    result = bot.send_report(REPORT, attachments())
    assert result.messages == 1 and result.note == ""
    assert result.attached == ["mirqab-shop-2026-11-22-slides.html", "mirqab-shop-2026-11-22-details.html"]
    assert slack.calls == ["files.getUploadURLExternal", "upload", "files.getUploadURLExternal", "upload",
                           "chat.postMessage", "files.completeUploadExternal"]
    assert slack.upload_requests == [{"filename": "mirqab-shop-2026-11-22-slides.html", "length": "34"},
                                     {"filename": "mirqab-shop-2026-11-22-details.html", "length": "31"}]
    assert slack.uploaded == [b"<!DOCTYPE html><title>deck</title>", b"<!doctype html><title>r</title>"]
    assert [m["text"] for m in slack.messages] == [REPORT.summary_message(attached=True)]
    assert slack.messages[0]["text"].endswith(
        "_In this thread: the slides and the full report, two HTML files to open in a browser._")
    assert "thread_ts" not in slack.messages[0]
    assert slack.completed == [{"files": [{"id": "F0001ABCD", "title": "Mirqab review slides: shop"},
                                          {"id": "F0002ABCD", "title": "Mirqab review: shop"}],
                                "channel_id": "C0123ABCD", "thread_ts": "1700000000.000001"}]
    assert UPLOAD_URL not in result.note


def test_a_failed_second_upload_posts_the_replies_and_shares_nothing():
    from fakes import FakeSlack

    slack = FakeSlack(upload_status={2: 500})
    bot = BotTransport(TOKEN, "C0123ABCD", transport=slack.transport)
    result = bot.send_report(REPORT, attachments())
    assert slack.calls == ["files.getUploadURLExternal", "upload", "files.getUploadURLExternal", "upload",
                           *["chat.postMessage"] * 3]
    assert [m["text"] for m in slack.messages] == REPORT.thread_messages()
    assert slack.completed == [] and result.attached == []
    assert result.note == ("The slides and the HTML report were not attached (the report upload returned HTTP 500); "
                           "the details were posted as thread replies.")


def test_upload_shares_into_the_channel_id_slack_returns_for_a_user_id():
    from fakes import FakeSlack

    slack = FakeSlack(channel_id="D0123ABCD")
    bot = BotTransport(TOKEN, "U024BE7LH", transport=slack.transport)
    bot.send_report(REPORT, attachments())
    assert slack.messages[0]["channel"] == "U024BE7LH"
    assert slack.completed[0]["channel_id"] == "D0123ABCD"


def test_without_files_write_the_bot_posts_the_thread_replies_and_says_how_to_attach():
    from fakes import FakeSlack

    slack = FakeSlack(scopes=("chat:write",))
    bot = BotTransport(TOKEN, "C0123ABCD", transport=slack.transport)
    result = bot.send_report(REPORT, attachments())
    assert slack.calls == ["files.getUploadURLExternal"] + ["chat.postMessage"] * 3
    assert [m["text"] for m in slack.messages] == REPORT.thread_messages()
    assert all(m["thread_ts"] == "1700000000.000001" for m in slack.messages[1:])
    assert result.messages == 3 and result.attached == []
    assert result.note == ("The slides and the HTML report were not attached: the bot token lacks the files:write "
                           "scope, so the details were posted as thread replies. To attach them, add the files:write "
                           "bot scope under OAuth & Permissions in the Slack app, then reinstall the app to the "
                           "workspace.")
    assert TOKEN not in result.note


def test_a_refused_share_still_delivers_the_details_in_the_thread():
    from fakes import FakeSlack

    slack = FakeSlack(complete_error="not_in_channel")
    bot = BotTransport(TOKEN, "C0123ABCD", transport=slack.transport)
    result = bot.send_report(REPORT, attachments())
    texts = [m["text"] for m in slack.messages]
    assert texts[0] == REPORT.summary_message(attached=True)
    assert texts[1].startswith("_The slides and the full report could not be attached (Slack refused the file "
                               "upload: not_in_channel")
    assert texts[2:] == REPORT.detail_messages()
    assert result.messages == len(texts) == 4 and result.attached == []
    assert "not_in_channel" in result.note


def test_a_missing_chat_write_scope_names_the_scope_slack_asked_for():
    bot = BotTransport(TOKEN, "C1", transport=httpx.MockTransport(lambda r: httpx.Response(
        200, json={"ok": False, "error": "missing_scope", "needed": "chat:write"})))
    with pytest.raises(SlackError) as exc:
        bot.post("hi")
    assert str(exc.value) == "Slack refused the message: missing_scope (the bot token needs the chat:write scope)"
    assert exc.value.code == "missing_scope"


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
    result = hook.send_report(SlackReport("summary", ["detail"]), "r.md")
    assert result.messages == 1 and not result.attached
    assert result.note.startswith("The slides and the HTML report were not attached: an incoming webhook cannot "
                                  "upload files.")
    assert len(posted) == 1
    assert posted[0][0] == WEBHOOK
    assert posted[0][1]["text"] == "summary\n_Full detail below._\n\ndetail\n\n_Full report: r.md_"


def test_webhook_error():
    hook = WebhookTransport(WEBHOOK, transport=httpx.MockTransport(lambda r: httpx.Response(404, text="no_service")))
    with pytest.raises(SlackError, match="HTTP 404"):
        hook.post("x")


def test_other_database_users_only_in_the_thread(review):
    report = render_slack(review)
    assert "metabase" not in report.summary and "Other database users" not in report.summary
    detail = next(d for d in report.details if d.startswith("*Other database users*"))
    assert "*metabase* · *2.3%* of database time (52 min) · 2 statements average more than 30 s each\n" in detail
    assert "SELECT * FROM orders WHERE created_at &gt; '2026-01-01'" in detail
    assert "rdsadmin" not in detail
    assert "## Other database users" in render_markdown(review)


def test_join_then_filter_renders_without_a_suggested_index():
    from datetime import UTC, datetime

    from fakes import EVENTS_JOIN

    from mirqab.analyze.statements import Diagnosis, make_finding
    from mirqab.models import PeriodStatement, Review

    stmt = PeriodStatement("app", "9", 70_000, 2_100_000.0, 1_260_000, 822_990_000, 0, 0.0, EVENTS_JOIN, 14.0)
    diag = Diagnosis("join_then_filter", "The plan walks TicketEvents and, for each row, looks up its "
                                         "Tickets row by PK_Tickets.",
                     reason="Filters after a row-by-row join: 11,757 blocks per call for 18 rows.")
    finding = make_finding(1, stmt, diag, 40.0, [], "placeholder plan")
    review = Review(database="db", source_name="s", server_version="17",
                    generated_at=datetime(2026, 11, 22, tzinfo=UTC), period=None, findings=[finding])
    markdown = render_markdown(review)
    assert "- Diagnosis: `join_then_filter` — joins row by row, filters after the join" in markdown
    assert "Suggested index" not in markdown and "Consequences:" not in markdown
    assert ("1. **SELECT on TicketEvents, Tickets** — 40% of database time — Filters after a "
            "row-by-row join: 11,757 blocks per call for 18 rows.") in markdown
    report = render_slack(review)
    assert ("*1. SELECT on TicketEvents, Tickets · 40%*\n"
            "• *Problem:* Filters after a row-by-row join: 11,757 blocks per call for 18 rows.\n"
            "• *Change:* none proposed; needs a manual EXPLAIN (ANALYZE, BUFFERS).") in report.summary
    detail = report.details[1]
    assert detail.startswith("*Finding 1 of 1 · SELECT on TicketEvents, Tickets*\n"
                             "> *Joins row by row, filters after the join*\n")
    assert "*What is wrong*\nThe plan walks TicketEvents" in detail
    assert "What to try" not in detail and "CREATE INDEX" not in detail
    assert "What the change touches" not in detail
    assert detail.endswith("```\n_Plan: placeholder plan_")


def test_create_app_link_has_the_posting_and_listening_scopes():
    from urllib.parse import parse_qs, urlparse

    from mirqab.slack import app_manifest, create_app_url

    url = create_app_url()
    parsed = urlparse(url)
    assert url.startswith("https://api.slack.com/apps?new_app=1&manifest_json=")
    manifest = json.loads(parse_qs(parsed.query)["manifest_json"][0])
    assert manifest == app_manifest()
    assert manifest["display_information"]["name"] == "Mirqab"
    assert manifest["features"]["bot_user"]["display_name"] == "Mirqab"
    assert manifest["oauth_config"]["scopes"] == {"bot": ["chat:write", "files:write", "files:read",
                                                          "channels:history", "groups:history"]}
    assert manifest["settings"]["socket_mode_enabled"] is False
    assert " " not in url and "{" not in url


def auth_test_transport(body, scopes="chat:write,files:write"):
    def handler(request):
        assert request.url.path == "/api/auth.test"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        return httpx.Response(200, json=body, headers={"x-oauth-scopes": scopes})

    return httpx.MockTransport(handler)


def test_check_token_reports_workspace_and_bot():
    from mirqab.slack import check_token

    result = check_token(TOKEN, transport=auth_test_transport({"ok": True, "team": "Acme", "user": "mirqab"}))
    assert (result.team, result.bot, result.scopes, result.warnings) == ("Acme", "mirqab",
                                                                         ["chat:write", "files:write"], [])
    assert result.notes == ["To answer questions in Slack with `mirqab listen` (optional), the token also needs "
                            "files:read and channels:history (public channel) or groups:history (private channel). "
                            "Add them under OAuth & Permissions, then reinstall the app."]
    every = check_token(TOKEN, transport=auth_test_transport(
        {"ok": True, "team": "Acme", "user": "mirqab"}, "chat:write,files:write,files:read,groups:history"))
    assert every.warnings == [] and every.notes == []


def test_check_token_warns_when_the_report_cannot_be_attached():
    from mirqab.slack import check_token

    result = check_token(TOKEN, transport=auth_test_transport({"ok": True, "team": "Acme", "user": "mirqab"},
                                                              "chat:write"))
    assert result.warnings == [
        "The token lacks files:write, so the slides and the HTML report cannot be attached to the summary's thread. "
        "To attach them, add the files:write bot scope under OAuth & Permissions in the Slack app, then reinstall "
        "the app to the workspace."]
    unknown = check_token(TOKEN, transport=auth_test_transport({"ok": True, "team": "Acme", "user": "mirqab"}, ""))
    assert unknown.warnings == []


def test_check_token_warns_about_extra_scopes_and_user_tokens():
    from mirqab.slack import check_token

    transport = auth_test_transport({"ok": True, "team": "Acme", "user": "ali"},
                                    "chat:write,files:write,channels:history,users:read,files:read,im:history")
    result = check_token(TOKEN, transport=transport)
    assert result.warnings == ["The token has 2 more scopes than Mirqab needs (im:history, users:read). Mirqab "
                               "needs chat:write and files:write to post, and files:read with channels:history or "
                               "groups:history to answer in Slack."]
    assert result.notes == []

    def user_handler(request):
        return httpx.Response(200, json={"ok": True, "team": "Acme", "user": "ali"},
                              headers={"x-oauth-scopes": "chat:write,files:write"})

    result = check_token("xoxp-1111-2222-USERTOKEN", transport=httpx.MockTransport(user_handler))
    assert result.warnings and "user token (xoxp-)" in result.warnings[0]


def test_check_token_rejected():
    from mirqab.slack import check_token

    with pytest.raises(SlackError, match="invalid_auth") as exc:
        check_token(TOKEN, transport=auth_test_transport({"ok": False, "error": "invalid_auth"}))
    assert TOKEN not in str(exc.value)


def _finding(query: str, rank: int = 1, flags=None, **kw):
    from mirqab.analyze.statements import Diagnosis, make_finding
    from mirqab.models import PeriodStatement

    stmt = PeriodStatement("app", str(rank), kw.get("calls", 140_000), kw.get("total", 2_100_000.0), 140_000,
                           kw.get("blocks", 1_400_000), 0, kw.get("read_time", 0.0), query, 14.0)
    diag = Diagnosis("review_manually", "No clear pattern.", reason="No known pattern matched: 15 ms and 10 blocks "
                                                                    "per call.")
    return make_finding(rank, stmt, diag, kw.get("share", 7.5), flags or [], "")


def _review(findings, **kw):
    from datetime import UTC, datetime

    from mirqab.models import Review

    return Review(database="db", source_name="s", server_version="17", generated_at=datetime(2026, 11, 22, tzinfo=UTC),
                  period=None, findings=findings, **kw)


def test_summary_shortens_labels_with_more_than_two_tables():
    four = _finding("SELECT * FROM a JOIN b ON a.id = b.id JOIN c ON c.id = b.id JOIN d ON d.id = c.id")
    two = _finding("SELECT * FROM a JOIN b ON a.id = b.id", rank=2)
    report = render_slack(_review([four, two]))
    assert "*1. SELECT on a +3 · 7.5%*\n" in report.summary
    assert "*2. SELECT on a, b · 7.5%*\n" in report.summary
    assert report.details[1].startswith("*Finding 1 of 2 · SELECT on a, b, c, d*")


def test_finding_with_a_candidate_index_shows_what_to_try_and_its_reach(review):
    detail = render_slack(review).details[1]
    assert detail.startswith("*Finding 1 of 7 · UPDATE on CheckoutSessions*\n"
                             "> *Reads many rows through an index to return few*\n\n")
    assert "*46%* of database time (11.6 h) · *83,000* calls/day (1,162,000 in the period) · *36 ms* per call\n" \
           "507 blocks per call · 1 row per call · disk time 5.0%\n" in detail
    assert "\n*What to try* · candidate, test on a copy of the database before applying\n```CREATE INDEX " in detail
    assert ("*What the change touches*\n• Table CheckoutSessions: ~3.1M rows, 1.2 GB, 4 existing indexes\n"
            "• Writes that maintain one more index entry: INSERT 83,000 calls/day\n"
            "• Reads whose plan may change: SELECT on CheckoutSessions 20,000 calls/day (0.6%)\n"
            "• Benefit is at most 46% of database time (this statement's share; an upper bound)") in detail
    for old in ("Why it is slow", "Evidence:", "Consequences", "◦", " — "):
        assert old not in detail


def test_flags_already_shown_in_the_numbers_are_dropped():
    from mirqab.report_slack import remaining_flags

    shown = "*12.5%* of database time · *10,000* calls/day\n10 blocks per call · 1 row per call · disk time 62%"
    flags = ["disk-bound: 62% of its time is reading from disk", "called very often (10,000 calls/day)",
             "reads 1,000 blocks per call", "disk-bound: 6% of its time"]
    assert remaining_flags(flags, shown) == ["reads 1,000 blocks per call", "disk-bound: 6% of its time"]

    f = _finding("SELECT * FROM a", blocks=140_000_000, read_time=1_302_000.0,
                 flags=["disk-bound: 62% of its time is reading from disk", "reads 1,000 blocks per call",
                        "called very often (77 calls/day)"])
    detail = render_slack(_review([f])).details[1]
    assert "disk time 62%" in detail and "disk-bound" not in detail
    assert "1,000 blocks per call · " in detail and "reads 1,000" not in detail
    assert "\n_Also: called very often (77 calls/day)_\n" in detail
    assert detail.count("Also:") == 1


def _index(i, name, table="t", mb=1.0):
    from mirqab.models import IndexInfo

    return IndexInfo(i, 1, "public", table, name, f"CREATE INDEX {name}", int(mb * 2**20), 0, None, False, False,
                     True, False, "btree", None, ["c"], ["int4_ops"], False)


def test_cut_lists_say_how_many_more():
    from mirqab.models import (
        Consequences,
        DuplicateIndex,
        ForeignKeyInfo,
        Hygiene,
        MissingFkIndex,
        StatementRef,
        UnusedIndex,
    )
    from mirqab.report_slack import consequence_bullets, render_hygiene

    hygiene = Hygiene(
        unused=[UnusedIndex(_index(i, f"unused_{i}"), 5) for i in range(11)],
        duplicates=[DuplicateIndex(_index(100 + i, f"dup_{i}"), _index(200 + i, f"wide_{i}")) for i in range(33)],
        invalid=[_index(300 + i, f"bad_{i}") for i in range(12)],
        fk_missing=[MissingFkIndex(ForeignKeyInfo(400 + i, f"fk_{i}", 1, "public", "t", "u", ["u_id"]), 10.0)
                    for i in range(13)],
    )
    text = render_hygiene(_review([], hygiene=hygiene))
    assert "*Unused indexes (11, 11.0 MB)*" in text and "• and 1 more in the full report\n_A low scan" in text
    assert "*Duplicate indexes (33, 33.0 MB)*" in text and "• and 23 more in the full report" in text
    assert "*Invalid indexes (12, 12.0 MB)*" in text and "• and 2 more in the full report" in text
    assert "*Foreign keys without an index (13)*" in text and text.endswith("• and 3 more in the full report")
    assert "• `dup_9` is covered by `wide_9` · 1.0 MB" in text and "dup_10" not in text

    refs = [StatementRef(f"UPDATE on t{'x' if i == 6 else ''}", "UPDATE", 0, 0.1, 1400 * (7 - i), 14.0)
            for i in range(7)]
    lines = consequence_bullets(Consequences("t", 1e6, 2**30, 3, refs, refs, 1, 9.0))
    assert lines[1] == ("• Writes that maintain one more index entry: UPDATE 700 calls/day · UPDATE 600 calls/day · "
                        "UPDATE 500 calls/day · UPDATE 400 calls/day · UPDATE 300 calls/day · and 2 more")
    assert lines[2].startswith("• Reads whose plan may change: UPDATE on t 700 calls/day (0.1%) · ")
    assert lines[2].endswith(" · and 2 more")
    assert lines[3] == "• 1 more statement below the minimum call count also uses this table"


def test_split_messages_stay_valid_under_the_limit(review):
    report = render_slack(review)
    for text in [report.summary, *report.details]:
        for limit in (300, 700, 1500):
            parts = split_message(text, limit=limit)
            assert all(0 < len(p) <= limit for p in parts)
            assert all(p.count("```") % 2 == 0 for p in parts)
            assert all(p.strip() for p in parts)
            assert all(not p.startswith("\n") and not p.endswith("\n") for p in parts)
            kept = "\n".join(parts)
            for line in text.splitlines():
                if not line.startswith("```"):
                    assert line[:200] in kept
    finding = report.details[1]
    parts = split_message(finding, limit=900)
    assert len(parts) > 1
    assert parts[0].startswith("*Finding 1 of 7")
    assert any(p.startswith("*What to try*") for p in parts)


SHOP_FINDINGS = [
    ('SELECT count(*) FROM "ShipmentEvents" w JOIN "ShipmentLabels" a ON a."Id" = w."Id" '
     'JOIN "ShippingZones" s ON s."Id" = w."Id" JOIN "ShippingPartners" b ON b."Id" = w."Id"', 6.6,
     "Index scan reads 17,883 blocks per call to return 0.77 rows."),
    ('SELECT count(*) FROM "SaleItems" c JOIN "Sales" c0 ON c."SaleId" = c0."Id"', 4.4,
     "Filters after a row-by-row join: 11,916 blocks per call for 1 row."),
    ('SELECT count(*) FROM "TicketEvents" c JOIN "Tickets" c0 ON c."TicketId" = c0."Id"', 2.9,
     "Filters after a row-by-row join: 4,732 blocks per call for 1 row."),
    ('SELECT count(*) FROM "Buyers" c WHERE NOT EXISTS (SELECT 1 FROM "BlockedBuyers" b '
     'WHERE b."BuyerId" = c."Id")', 2.5, "Called 84,010 times a day at 44 ms each."),
    ('UPDATE "CheckoutSessions" SET "EndReason" = $1 WHERE "ConnectionId" = $2', 2.5,
     "Index scan reads 527 blocks per call to return 1 row."),
    ('SELECT c."Id" FROM "TicketEvents" c JOIN "Tickets" c0 ON c."TicketId" = c0."Id"', 2.2,
     "Filters after a row-by-row join: 2,689 blocks per call for 21 rows."),
    ('SELECT count(*) FROM "ShipmentEvents" w WHERE w."StoreId" = $1', 2.0,
     "Reads 1,590 blocks per call; no known pattern matched."),
    ('SELECT c."Id" FROM "Buyers" AS c WHERE c."StoreId" = $1', 1.5,
     "Called 213,683 times a day at 11 ms each."),
]


def shop_review(**kw):
    from datetime import UTC, datetime

    from mirqab.analyze.statements import FIRST_RUN_NOTE, Diagnosis, make_finding
    from mirqab.models import (
        DuplicateIndex,
        ForeignKeyInfo,
        Hygiene,
        InactiveStatement,
        MissingFkIndex,
        Period,
        PeriodStatement,
        Review,
        UnusedIndex,
    )

    findings = []
    for rank, (query, share, reason) in enumerate(SHOP_FINDINGS, start=1):
        stmt = PeriodStatement("shop", str(rank), 3_838_838, 168_000_000.0, 3_838_838, 24_000_000_000, 0, 0.0,
                               query, 46.0)
        findings.append(make_finding(rank, stmt, Diagnosis("review_manually", "x", reason=reason), share, [], ""))
    hygiene = Hygiene(
        unused=[UnusedIndex(_index(i, f"IX_Unused_{i}", mb=270.0), 5) for i in range(5)],
        duplicates=[DuplicateIndex(_index(100 + i, f"dup_{i}"), _index(200 + i, f"wide_{i}")) for i in range(33)],
        fk_missing=[MissingFkIndex(ForeignKeyInfo(400 + i, f"fk_{i}", 1, "public", "t", "u", ["u_id"]), 10.0)
                    for i in range(2)])
    inactive = [InactiveStatement("SELECT on TicketEvents, Tickets, Sales", 4.3, 699_016, 46.0, 78_000)
                for _ in range(6)]
    reason = "first run: figures cover 46 days since the statistics were last reset"
    period = Period([], datetime(2026, 10, 9, 21, 13, tzinfo=UTC), datetime(2026, 11, 24, 13, 56, tzinfo=UTC),
                    first_run=True, reason=reason)
    defaults = dict(
        database="Shop", source_name="s", server_version="17", generated_at=datetime(2026, 11, 24, tzinfo=UTC),
        period=period, findings=findings, hygiene=hygiene, inactive=inactive,
        previous_reading=datetime(2026, 11, 24, 0, 15, tzinfo=UTC), app_roles=["shop"],
        ignored_roles={"metabase_user": "this tool's reader role", "postgres": "not listed in app_roles"},
        notes=[f"{reason} (2026-10-10, from pg_stat_statements_info.stats_reset)", FIRST_RUN_NOTE,
               "Plans use placeholder values."])
    defaults.update(kw)
    return Review(**defaults)


def test_summary_of_eight_real_shaped_findings_is_short():
    report = render_slack(shop_review())
    summary = report.summary_message()
    assert len(summary) < 2000
    assert summary.splitlines()[:8] == [
        "*Mirqab review: Shop* · 2026-10-09 to 2026-11-24 (46 days)",
        "• 8 findings cover 25% of database time.",
        "• First run: totals since the pg_stat_statements reset.",
        "• Not ranked: 6 statements that stopped running since the last reading.",
        "",
        "*1. SELECT on ShipmentEvents +3 · 6.6%*",
        "• *Problem:* Index scan reads 17,883 blocks per call to return 0.77 rows.",
        "• *Change:* none proposed; needs a manual EXPLAIN (ANALYZE, BUFFERS).",
    ]
    assert summary.endswith("\n*8. SELECT on Buyers · 1.5%*\n• *Problem:* Called 213,683 times a day at 11 ms "
                            "each.\n• *Change:* none proposed; needs a manual EXPLAIN (ANALYZE, BUFFERS).\n\n"
                            "*Indexes*\n• Unused: 5 (1.3 GB)\n• Duplicates: 33\n• Foreign keys without an index: 2\n"
                            "_Full detail in the thread._")


def test_roles_thresholds_and_first_run_text_move_to_report_details():
    from mirqab.analyze.statements import FIRST_RUN_NOTE
    from mirqab.models import LlmExplanations

    review = shop_review(llm=LlmExplanations(model="m-1", overview="Two joins take most of the time."),
                         roles_auto_selected=True)
    report = render_slack(review)
    summary, details = report.summary, report.details[0]
    moved = ["Reviewed", "Ignored", "metabase_user", "Minimum 1,000 calls", "figures cover", FIRST_RUN_NOTE,
             "No longer running", "Two joins take most", "Explanations written by", "Plans use placeholder",
             "21:13 UTC"]
    for text in moved:
        assert text not in summary
        assert text in details
    assert details == (
        "*Report details*\n\n"
        "*Period*\n"
        "• 2026-10-09 21:13 UTC to 2026-11-24 13:56 UTC · 46 days\n"
        "• First run: figures cover 46 days since the statistics were last reset (2026-10-10, from "
        "pg_stat_statements_info.stats_reset)\n"
        f"• {FIRST_RUN_NOTE}\n\n"
        "*Notes*\n"
        "• Plans use placeholder values.\n\n"
        "*Overview*\nTwo joins take most of the time.\n\n"
        "*Roles*\n"
        "• Reviewed: shop (picked automatically)\n"
        "• Ignored: metabase_user (this tool's reader role) · postgres (not listed in app_roles)\n\n"
        "*Thresholds*\n"
        "• Minimum 1,000 calls and 1.0% of the reviewed roles' time in the period. Percentages are of the "
        "reviewed roles' time.\n\n"
        "*No longer running*\n"
        "6 statements had no calls since the previous reading (2026-11-24 00:15 UTC), where about 468,000 were "
        "expected. They are not ranked: their code was probably changed or removed.\n"
        + "• SELECT on TicketEvents, Tickets, Sales · 4.3% of database time in the period · "
          "15,196 calls/day in the period\n" * 5
        + "• SELECT on TicketEvents, Tickets, Sales · 4.3% of database time in the period · "
          "15,196 calls/day in the period\n\n"
        "_Explanations written by m-1 from the measurements shown. Verify before acting._")
    assert report.details[1].startswith("*Finding 1 of 8 · ")


def test_report_details_states_the_first_run_even_without_notes():
    from mirqab.analyze.statements import FIRST_RUN_NOTE

    details = render_slack(shop_review(notes=[], inactive_unchecked=True)).details[0]
    assert ("*Period*\n• 2026-10-09 21:13 UTC to 2026-11-24 13:56 UTC · 46 days\n"
            "• First run: figures cover 46 days since the statistics were last reset\n"
            f"• {FIRST_RUN_NOTE}\n\n*Roles*") in details


def test_tail_lines_appear_only_when_they_have_something_to_say():
    from mirqab.models import Hygiene, InactiveStatement, IndexInfo

    quiet = render_slack(shop_review(inactive=[], hygiene=Hygiene())).summary
    assert "Not ranked" not in quiet
    assert quiet.endswith("\n\n*Indexes*\n• Nothing to report.")
    invalid = IndexInfo(1, 1, "public", "t", "bad", "CREATE INDEX bad", 2**20, 0, None, False, False, False, False,
                        "btree", None, ["c"], ["int4_ops"], False)
    one = render_slack(shop_review(hygiene=Hygiene(invalid=[invalid]),
                                   inactive=[InactiveStatement("UPDATE on Stages", 4.6, 1, 46.0, 60)])).summary
    assert "\n• Not ranked: 1 statement that stopped running since the last reading.\n" in one
    assert one.endswith("\n\n*Indexes*\n• Invalid: 1")
    assert "unused" not in one and "duplicate" not in one


def test_review_without_findings_still_reports():
    from mirqab.models import Hygiene

    report = render_slack(shop_review(findings=[], inactive=[], hygiene=Hygiene()))
    assert report.summary_message() == (
        "*Mirqab review: Shop* · 2026-10-09 to 2026-11-24 (46 days)\n"
        "• No statement passed the thresholds this period.\n"
        "• First run: totals since the pg_stat_statements reset.\n\n"
        "*Indexes*\n• Nothing to report.\n_Full detail in the thread._")
    assert [d.split("\n", 1)[0] for d in report.details] == ["*Report details*"]


def test_stopped_review_is_the_title_and_the_stop_message():
    from mirqab.pipeline import PSS_HELP

    report = render_slack(shop_review(period=None, findings=[], stopped=PSS_HELP))
    assert report.summary == f"*Mirqab review: Shop*\n\n{esc(PSS_HELP)}"
    assert report.details == []
    assert report.thread_messages() == [report.summary]
    assert report.webhook_message("r.md") == report.summary + "\n\n_Full report: r.md_"


def test_a_long_review_compacts_from_the_last_finding_and_stays_under_the_limit(monkeypatch):
    from mirqab.report_slack import ATTACHED_POINTER

    long_reason = "Reads a great many blocks per call for very few rows, " * 6 + "and so on."
    monkeypatch.setitem(globals(), "SHOP_FINDINGS", [(q, share, long_reason) for q, share, _ in SHOP_FINDINGS * 3])
    review = shop_review()
    report = render_slack(review)
    for text in (report.summary_message(), report.summary_message(attached=True)):
        assert len(text) <= SLACK_LIMIT
    assert re.search(r"• and \d+ more findings in the thread\.", report.summary_message())
    attached = report.summary_message(attached=True)
    assert re.search(r"• and \d+ more findings in the full report\.", attached)
    assert attached.endswith(ATTACHED_POINTER) and "in the thread" not in attached
    assert report.summary.count("• *Problem:* ") < len(review.findings)
    assert "*1. " in report.summary and "*Indexes*" in report.summary


# --- the short style ------------------------------------------------------------------------------------------------


def twelve_findings(**kw):
    from mirqab.models import ProjectionTotal

    findings = SHOP_FINDINGS + SHOP_FINDINGS[:4]
    review = shop_review(**kw)
    extra = shop_review().findings[:4]
    for rank, f in enumerate(extra, start=9):
        f.rank = rank
        f.statement.queryid = str(rank)
    review.findings = review.findings + extra
    assert len(review.findings) == len(findings) == 12
    review.projection = ProjectionTotal(share_saved_pct=7.9, hours_per_day_saved=1.0, ceiling_share_pct=0.0,
                                        ceiling_hours_per_day=0.0, estimated=3, ceilings=0)
    return review


def pr_followup(queryid: str, url: str, label: str = "SELECT on Buyers", tables=(), rank=None):
    from datetime import UTC, datetime

    from mirqab.models import DECISION_PR, FOLLOWUP_IN_PROGRESS, Decision, Followup

    return Followup(label, queryid, "shop", 2, datetime(2026, 11, 10, tzinfo=UTC), FOLLOWUP_IN_PROGRESS,
                    tables=list(tables), current_rank=rank, decision=Decision(DECISION_PR, pr_url=url))


def test_short_summary_spaces_each_top_finding_and_stays_short():
    from mirqab.report_slack import SHORT_ATTACHED_POINTER, STYLE_SHORT

    review = twelve_findings()
    review.findings[0].candidate_index = 'CREATE INDEX "IX_Buyers_StoreId" ON "Buyers" ("StoreId") ' \
                                         'WHERE "IsDeleted" = false'
    report = render_slack(review, STYLE_SHORT)
    text = report.summary_message(attached=True)
    assert len(text) <= 1200
    assert text == "\n".join([
        "*Mirqab review: Shop* · 2026-10-09 to 2026-11-24 (46 days)",
        "12 findings · 41% of database time · expected saving ~7.9% · totals since the statistics reset",
        "",
        "*1. ShipmentEvents +3 · 6.6%*",
        "• *Change:* add a partial index on Buyers (StoreId)",
        "",
        "*2. SaleItems, Sales · 4.4%*",
        "• *Change:* none proposed",
        "",
        "*3. TicketEvents, Tickets · 2.9%*",
        "• *Change:* none proposed",
        "",
        "*4. Buyers, BlockedBuyers · 2.5%*",
        "• *Change:* none proposed",
        "",
        "*5. CheckoutSessions · 2.5%*",
        "• *Change:* none proposed",
        "",
        "_+7 more in the full report_",
        "",
        "*Indexes*",
        "• 5 unused (1.3 GB) · 33 duplicates · 2 foreign keys without an index",
        "",
        SHORT_ATTACHED_POINTER])
    assert SHORT_ATTACHED_POINTER == "_Slides and full report in this thread. Reply here to ask about a finding._"
    assert report.summary_message() == text.removesuffix(f"\n\n{SHORT_ATTACHED_POINTER}") == report.summary
    assert not report.summary.endswith("\n") and "\n\n\n" not in text
    assert report.thread_messages() == [report.summary_message()]
    assert "*Problem:*" not in text and "in the thread" not in report.summary


def test_short_summary_drops_what_does_not_apply():
    from mirqab.models import Hygiene, Period
    from mirqab.report_slack import STYLE_SHORT

    review = shop_review(hygiene=Hygiene())
    review.findings = review.findings[:3]
    review.period = Period([], review.period.start, review.period.end, first_run=False)
    text = render_slack(review, STYLE_SHORT).summary
    assert text.splitlines()[1] == "3 findings · 14% of database time"
    assert "more in the full report" not in text and "Indexes" not in text and "Other pull requests" not in text
    assert text.split("\n\n")[-1] == "*3. TicketEvents, Tickets · 2.9%*\n• *Change:* none proposed"
    assert len(text.split("\n\n")) == 4


def test_short_summary_keeps_the_stopped_and_the_empty_messages():
    from mirqab.models import Hygiene
    from mirqab.pipeline import PSS_HELP
    from mirqab.report_slack import STYLE_SHORT

    stopped = shop_review(period=None, findings=[], stopped=PSS_HELP)
    assert render_slack(stopped, STYLE_SHORT) == render_slack(stopped)
    empty = render_slack(shop_review(findings=[], inactive=[], hygiene=Hygiene()), STYLE_SHORT)
    assert empty.summary_message() == (
        "*Mirqab review: Shop* · 2026-10-09 to 2026-11-24 (46 days)\n"
        "• No statement passed the thresholds this period.\n"
        "• First run: totals since the pg_stat_statements reset.\n\n"
        "*Indexes*\n• Nothing to report.")


def test_a_long_change_is_cut_on_its_own_bullet():
    from mirqab.report_slack import SHORT_CHANGE, STYLE_SHORT

    review = shop_review()
    cols = ", ".join(f'"VeryLongColumnName{i}"' for i in range(20))
    review.findings[0].candidate_index = f'CREATE INDEX ix ON "ShipmentEvents" ({cols})'
    lines = render_slack(review, STYLE_SHORT).summary.split("\n\n")[1].splitlines()
    assert lines[0] == "*1. ShipmentEvents +3 · 6.6%*"
    change = lines[1].removeprefix("• *Change:* ")
    assert len(change) == SHORT_CHANGE and change.endswith("…")
    assert change.startswith("add an index on ShipmentEvents (VeryLongColumnName0, VeryLongColumnName1")


def test_a_recorded_pull_request_is_a_bullet_of_its_finding_and_the_others_get_a_section():
    from mirqab.report_slack import STYLE_SHORT

    review = twelve_findings()
    review.followups = [
        pr_followup("4", "https://github.com/org/repo/pull/12", "SELECT on Buyers, BlockedBuyers"),
        pr_followup("9", "https://github.com/org/repo/pull/15", "SELECT on public.ShipmentEvents", rank=9),
        pr_followup("77", "https://git.example.com/org/repo/merge_requests/new?a=1&b=2", "GetCurrentUser"),
        pr_followup("78", "https://github.com/org/repo/pull/16/", "UPDATE on Stages", ["public.Stages"]),
        pr_followup("79", "https://github.com/org/repo/pull/17", "UPDATE on Stages"),
        pr_followup("79", "https://github.com/org/repo/pull/17", "UPDATE on Stages"),
    ]
    blocks = render_slack(review, STYLE_SHORT).summary.split("\n\n")
    assert blocks[4] == ("*4. Buyers, BlockedBuyers · 2.5%*\n• *Change:* none proposed\n"
                         "• *Pull request:* <https://github.com/org/repo/pull/12|PR #12>")
    assert blocks[6] == "_+7 more in the full report_"
    assert blocks[7] == "\n".join([
        "*Other pull requests*",
        "• <https://github.com/org/repo/pull/15|PR #15> · 9. ShipmentEvents",
        "• <https://git.example.com/org/repo/merge_requests/new?a=1&amp;b=2|pull request> · GetCurrentUser",
        "• <https://github.com/org/repo/pull/16/|PR #16> · Stages",
        "• +1 more"])
    assert blocks[8].startswith("*Indexes*\n• ") and len(blocks) == 9


WORST_TABLES = ["public.ShipmentEvents", "public.TicketEvents"]


def worst_case_review(by: str = "index", url_length: int = 0):
    from datetime import UTC, datetime

    from mirqab.models import DECISION_PR, Attempt, Decision

    review = twelve_findings()
    cols = ", ".join(f'"VeryLongColumnName{i}"' for i in range(20))
    for i, f in enumerate(review.findings[:5]):
        f.candidate_index = f'CREATE INDEX ix ON "ShipmentEvents" ({cols})'
        f.tables = WORST_TABLES
        f.attempts = [Attempt(by, "a <b> & c " + "y" * 290, datetime(2026, 12, 12, tzinfo=UTC))]
        if url_length:
            f.decision = Decision(DECISION_PR, pr_url=f"https://github.com/org/repo/pull/{i + 1}?" + "q" * url_length)
    review.followups = [pr_followup(str(900 + i), f"https://github.com/org/a-long-repository-name/pull/{10000 + i}",
                                    "SELECT on " + ", ".join(WORST_TABLES), rank=10 + i) for i in range(4)]
    return review


def test_the_worst_case_short_summary_fits_one_slack_message():
    from mirqab.report_slack import SHORT_CHANGE, SHORT_REASON, STYLE_SHORT, SUMMARY_LIMIT

    report = render_slack(worst_case_review(), STYLE_SHORT)
    assert len(report.summary) <= SUMMARY_LIMIT
    for text in (report.summary_message(), report.summary_message(attached=True),
                 report.webhook_message("/reports/a-long-path/shop.md")):
        assert len(text) <= SLACK_LIMIT
    assert report.thread_messages() == [report.summary]
    blocks = report.summary.split("\n\n")
    assert [b.split(".", 1)[0] for b in blocks[1:6]] == ["*1", "*2", "*3", "*4", "*5"]
    for block in blocks[1:6]:
        title, change, status = block.splitlines()
        assert len(change.removeprefix("• *Change:* ")) == SHORT_CHANGE
        label, reason = status.split(":* ", 1)
        assert label == "• *Tried 2026-12-12 by index, no pull request"
        assert reason.startswith("a &lt;b&gt; &amp; c y") and len(reason) == SHORT_REASON and reason.endswith("y…")
    assert blocks[6] == "_+7 more in the full report_" and blocks[7].count("\n• ") == 4
    assert blocks[7].endswith("\n• +1 more")


def test_findings_drop_off_from_the_last_one_until_the_short_summary_fits():
    from mirqab.report_slack import STYLE_SHORT, SUMMARY_LIMIT

    report = render_slack(worst_case_review(by="x" * 32, url_length=500), STYLE_SHORT)
    assert len(report.summary) <= SUMMARY_LIMIT and len(report.summary_message(attached=True)) <= SLACK_LIMIT
    blocks = report.summary.split("\n\n")
    shown = [b for b in blocks if re.match(r"\*\d+\. ", b)]
    assert 1 <= len(shown) < 5
    assert all(len(b.splitlines()) == 3 and b.splitlines()[2].startswith("• *Pull request:* <") for b in shown)
    assert f"_+{12 - len(shown)} more in the full report_" in blocks
    assert blocks[-1].startswith("*Indexes*\n• ")


def test_the_short_style_without_files_write_posts_the_summary_and_one_note():
    from fakes import FakeSlack

    from mirqab.report_slack import STYLE_SHORT

    report = render_slack(shop_review(), STYLE_SHORT)
    slack = FakeSlack(scopes=("chat:write",))
    result = BotTransport(TOKEN, "C0123ABCD", transport=slack.transport).send_report(report, attachments())
    note = ("The slides and the HTML report were not attached: the bot token lacks the files:write scope. To attach "
            "them, add the files:write bot scope under OAuth & Permissions in the Slack app, then reinstall the app "
            "to the workspace.")
    assert [m["text"] for m in slack.messages] == [report.summary, f"_{note}_"]
    assert slack.messages[1]["thread_ts"] == "1700000000.000001"
    assert (result.messages, result.note, result.ts, result.channel_id) == (2, note, "1700000000.000001",
                                                                            "C0123ABCD")
    assert "*Report details*" not in "".join(m["text"] for m in slack.messages)

    refused = FakeSlack(complete_error="not_in_channel")
    result = BotTransport(TOKEN, "C0123ABCD", transport=refused.transport).send_report(report, attachments())
    texts = [m["text"] for m in refused.messages]
    assert texts[0] == report.summary_message(attached=True) and len(texts) == 2
    assert texts[1].startswith("_The slides and the HTML report were not attached (Slack refused the file upload: "
                               "not_in_channel")
    assert result.messages == 2 and result.attached == []


def test_the_short_webhook_message_names_the_report_file():
    from mirqab.report_slack import STYLE_SHORT

    posted = []
    hook = WebhookTransport(WEBHOOK, transport=httpx.MockTransport(
        lambda r: posted.append(json.loads(r.content)) or httpx.Response(200, text="ok")))
    report = render_slack(shop_review(), STYLE_SHORT)
    assert hook.send_report(report, "/reports/shop.md").messages == 1
    assert posted[0]["text"] == report.summary + "\n\n_Detail in the full report: /reports/shop.md_"
    assert posted[0]["blocks"] == report.webhook_blocks("/reports/shop.md")
    assert "/reports/shop.md" in posted[0]["blocks"][-1]["elements"][0]["text"]
    assert report.webhook_message(None).endswith("\n\n_Detail in the full report._")


def test_a_rate_limited_call_carries_retry_after():
    bot = BotTransport(TOKEN, "C1", transport=httpx.MockTransport(
        lambda r: httpx.Response(429, headers={"Retry-After": "30"}, json={"ok": False, "error": "ratelimited"})))
    with pytest.raises(SlackError) as exc:
        bot.history(0)
    assert exc.value.code == "ratelimited" and exc.value.retry_after == 30


def paged(pages: list[list[str]], requests: list[dict]) -> BotTransport:
    def handler(request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        requests.append(form)
        at = int(form.get("cursor", 0))
        return httpx.Response(200, json={"ok": True, "messages": [{"ts": t} for t in pages[at % len(pages)]],
                                         "response_metadata": {"next_cursor": str(at + 1)
                                                               if at + 1 < len(pages) or len(pages) == 1 else ""}})

    return BotTransport(TOKEN, "C1", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("read, same", [(lambda b: b.history(5), {"channel": "C1", "oldest": "5.000000"}),
                                        (lambda b: b.replies("1"), {"channel": "C1", "ts": "1"})])
def test_history_and_replies_follow_the_cursor_and_keep_each_message_once(read, same):
    requests = []
    messages = read(paged([["1", "2"], ["1", "3"], ["1", "4"]], requests))
    assert [m["ts"] for m in messages] == ["1", "2", "3", "4"] and messages.complete
    assert [r.get("cursor") for r in requests] == [None, "1", "2"]
    assert all(r.items() >= same.items() for r in requests)


@pytest.mark.parametrize("read", [lambda b, n: b.history(n), lambda b, n: b.replies("1")])
def test_a_rate_limit_on_a_later_page_continues_from_that_page(read):
    requests, limited = [], [True]
    pages = paged([["1", "2"], ["1", "3"], ["1", "4"]], requests)._client._transport

    def handler(request):
        if b"cursor=2" in request.content and limited:
            limited.pop()
            return httpx.Response(429, headers={"Retry-After": "30"}, json={"ok": False, "error": "ratelimited"})
        return pages.handle_request(request)

    bot = BotTransport(TOKEN, "C1", transport=httpx.MockTransport(handler))
    with pytest.raises(SlackError) as exc:
        read(bot, 5)
    assert exc.value.retry_after == 30
    assert [m["ts"] for m in read(bot, 35)] == ["1", "2", "3", "4"]
    assert [q.get("cursor") for q in requests] == [None, "1", "2"]
    read(bot, 40)
    assert [q.get("cursor") for q in requests[3:]] == [None, "1", "2"]


def test_a_refused_cursor_starts_the_read_again():
    requests, answers = [], [httpx.Response(429, json={}),
                             httpx.Response(200, json={"ok": False, "error": "invalid_cursor"})]
    pages = paged([["1"], ["2"]], requests)._client._transport
    bot = BotTransport(TOKEN, "C1", transport=httpx.MockTransport(
        lambda q: answers.pop(0) if b"cursor" in q.content and answers else pages.handle_request(q)))
    for code in ("ratelimited", "invalid_cursor"):
        with pytest.raises(SlackError) as exc:
            bot.history(5)
        assert exc.value.code == code
    assert [m["ts"] for m in bot.history(5)] == ["1", "2"]


def test_reading_pages_stops_at_the_bound_and_says_it_is_incomplete():
    requests = []
    messages = paged([["1"]], requests).replies("1")
    assert len(requests) == MAX_PAGES and not messages.complete


def test_slack_style_setting(tmp_path):
    from mirqab.config import ConfigError, load_config, save_config, to_toml

    path = tmp_path / "c.toml"
    assert load_config(path, env={}).slack_style == "short"
    path.write_text('[slack]\nmethod = "bot"\nstyle = "full"\n')
    assert load_config(path, env={}).slack_style == "full"
    path.write_text('[slack]\nstyle = "long"\n')
    with pytest.raises(ConfigError, match='style .* must be "short" or "full"'):
        load_config(path, env={})
    cfg = Config(slack_method="bot", slack_channel="C1")
    assert "style" not in to_toml(cfg)
    cfg.slack_style = "full"
    save_config(cfg, path)
    assert 'style = "full"' in path.read_text() and load_config(path, env={}).slack_style == "full"


def digest(review):
    from mirqab.api import render_slack

    blocks = render_slack(review).blocks
    return "\n".join(b["elements"][0]["text"] if b["type"] == "context" else b["text"]["text"]
                     for b in blocks if b["type"] != "divider")


def test_digest_highlights_volume_then_actions_without_assuming_rollout():
    from mirqab.models import DECISION_PR, TRIAL_NOT_USED, Decision, TrialResult

    review = twelve_findings()
    first, second, third = review.findings[:3]
    first.caller = "Buyers"
    first.statement.calls = 200_000
    first.statement.days = 2
    first.statement.total_exec_time = 2_400_000
    first.decision = Decision(DECISION_PR, pr_url="https://github.com/demo/app/pull/23")
    second.trial = TrialResult(TRIAL_NOT_USED)
    third.candidate_index = "CREATE INDEX ix ON events (id)"
    text = digest(review)
    assert text.startswith("☕ Buyers called. Again.")
    assert "100,000 calls/day" in text and "12.00 ms" in text and "20 min/day" in text
    assert "expected saving ~7.9%" in text and "+9 more findings" in text
    assert "Watch" in text and "<https://github.com/demo/app/pull/23|PR #23>" in text
    assert "Hold" in text and "staging test" in text and "Test" in text
    assert "merged" not in text and "Improved" not in text
    first.statement.days = 0.5
    text = digest(review)
    assert "200,000 calls in 12 hours" in text and "40 min*" in text and "min/day" not in text


def test_digest_quiet_only_without_findings_or_maintenance_flags():
    from fakes import table_row

    from mirqab.models import Hygiene, TableInfo, VacuumStatus
    from mirqab.report_slack import STYLE_SHORT

    review = shop_review(findings=[], hygiene=Hygiene(), notes=[], inactive=[])
    vacuum = VacuumStatus(TableInfo(**table_row(1, "orders", 1000)), False, "")
    review.hygiene.vacuum.append(vacuum)
    assert "Mirqab in 10 seconds" in digest(review) and "Quiet day" in digest(review)
    vacuum.flagged = True
    assert "1 table flagged" in digest(review) and "Quiet day" not in digest(review)
    vacuum.flagged = False
    review.hygiene.invalid.append(_index(1, "ix"))
    assert "1 invalid" in digest(review) and "Quiet day" not in digest(review)
    assert not render_slack(review).blocks
    review.stopped = "Missing data"
    report = render_slack(review, STYLE_SHORT)
    assert not report.blocks and "Missing data" in report.summary


def test_digest_ranks_regressions_above_improvements_even_without_new_queries():
    from dataclasses import replace

    from mirqab.models import FOLLOWUP_APPLIED, RESULT_IMPROVED, RESULT_WORSE, Hygiene, PerCall

    review = shop_review(findings=[], hygiene=Hygiene(), notes=[], inactive=[])
    fu = pr_followup("1", "https://example.org/pull/42")
    improved = replace(fu, status=FOLLOWUP_APPLIED, result=RESULT_IMPROVED,
                       before=PerCall(80, 3200), after=PerCall(20, 1100))
    review.followups = [improved]
    text = digest(review)
    assert "Quiet day" in text and "Improved" in text and "80 ms → 20 ms" in text and "PR #42" in text
    review.followups = [improved] * 3 + [replace(improved, result=RESULT_WORSE, label="Search",
                                                before=improved.after, after=improved.before)]
    text = digest(review)
    assert "Quiet day" not in text and text.index("Search") < text.index("Improved")
    assert "1,100 → 3,200 blocks" in text and "+1 more follow-up " in text
    review.followups = [replace(improved, writes_slower=True)]
    assert "Quiet day" not in digest(review) and "Writes slowed down" in digest(review)


def test_digest_blocks_are_bounded_and_escape_slack_mentions():
    from mirqab.api import render_slack

    review = worst_case_review(url_length=3200)
    review.database = "<!channel> & " * 300
    review.findings[0].caller = "X" * 1000
    blocks = render_slack(review).attached_blocks()
    assert len(blocks) <= 50 and len(blocks[0]["text"]["text"]) <= 150
    assert "&lt;!channel&gt; &amp;" in blocks[1]["elements"][0]["text"]
    for b in blocks[1:]:
        if b["type"] != "divider":
            content = b["elements"][0] if b["type"] == "context" else b["text"]
            assert content["verbatim"] and 0 < len(content["text"]) <= 3000


def test_bot_sends_blocks_with_the_right_attachment_pointer():
    from fakes import FakeSlack

    from mirqab.api import render_slack

    report = render_slack(shop_review())
    slack = FakeSlack()
    bot = BotTransport(TOKEN, "C0123ABCD", transport=slack.transport)
    bot.send_report(report, attachments())
    bot.send_report(report)
    attached, plain = slack.messages
    assert attached["blocks"] == report.attached_blocks()
    assert "in the thread" in attached["blocks"][-1]["elements"][0]["text"]
    assert plain["blocks"] == report.blocks and "in the thread" not in json.dumps(plain["blocks"])
    assert attached["text"] == report.summary_message(attached=True)


@pytest.mark.parametrize("error", ["invalid_blocks", "ratelimited"])
def test_only_rejected_blocks_get_one_text_retry(error):
    from mirqab.api import render_slack

    posted = []

    def handler(request):
        posted.append(json.loads(request.content))
        if len(posted) == 1:
            return httpx.Response(200, json={"ok": False, "error": error})
        return httpx.Response(200, json={"ok": True, "ts": "1.2"})

    bot = BotTransport(TOKEN, "C123", transport=httpx.MockTransport(handler))
    report = render_slack(shop_review())
    if error == "ratelimited":
        with pytest.raises(SlackError):
            bot.send_report(report)
        assert len(posted) == 1
    else:
        assert bot.send_report(report).ts == "1.2"
        assert len(posted) == 2 and posted[0].pop("blocks") == report.blocks
        assert posted[0] == posted[1]


@pytest.mark.parametrize("position", [0, 6])
def test_index_comparisons_follow_the_pr_inside_and_outside_top_findings(position):
    from mirqab.models import DECISION_PR, Decision, HypotheticalResult, Measurement, TrialResult
    from mirqab.report_slack import render_finding, render_short_summary

    review = twelve_findings()
    f = review.findings[position]
    f.candidate_index = "CREATE INDEX ix ON events (id)"
    f.decision = Decision(DECISION_PR, pr_url="https://github.com/demo/app/pull/23")
    f.hypothetical = HypotheticalResult("would_use", cost_before=3.75, cost_after=3.25, index_bytes=2048)
    f.trial = TrialResult("confirmed", trial_rows=250, production_rows=800000,
                          measured_before=Measurement(40, .060), measured_after=Measurement(5, .025))
    for text in (digest(review), render_short_summary(review), render_finding(f, review)):
        assert "PR #23" in text
        assert text.count("3.75 → 3.25 (13.3% lower)") == 1
        assert text.count("40 → 5 (87.5% lower)") == 1
        assert "250 staging rows vs ~800,000 in production · too small to project savings" in text
        assert "87.5% faster" not in text


def test_missing_or_unusable_index_measurements_do_not_imply_savings():
    from mirqab.index_summary import finding_summary
    from mirqab.models import HypotheticalResult, Measurement, TrialResult

    f = twelve_findings().findings[0]
    f.candidate_index = "CREATE INDEX ix ON events (id)"
    f.hypothetical = HypotheticalResult("would_not_use", cost_before=25, cost_after=10)
    f.trial = TrialResult("confirmed", measured_before=Measurement(35), measured_after=Measurement(2, timed_out=True))
    assert not finding_summary(f)
    f.hypothetical = HypotheticalResult("would_use", cost_before=0, cost_after=10)
    f.trial.measured_after = Measurement(None)
    assert not finding_summary(f)
    f.trial.measured_after = Measurement(35)
    assert "35 → 35 (unchanged)" in finding_summary(f)
    assert "coverage unknown" in finding_summary(f)
    f.trial.measured_before = Measurement(0)
    assert "0 → 35" in finding_summary(f) and "%" not in finding_summary(f)
    f.trial.status = "not_used"
    assert not finding_summary(f)
