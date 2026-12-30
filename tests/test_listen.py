import json
from urllib.parse import parse_qs

import httpx
import pytest
from fakes import demo_source
from typer.testing import CliRunner

from mirqab import cli
from mirqab import llm as llm_mod
from mirqab.config import Config, save_config
from mirqab.listen import ANSWER_CAP, DETAIL_CHARS, NO_DATA, Listener, help_text
from mirqab.pipeline import build_review
from mirqab.report_html import html_filename, render_html
from mirqab.report_slack import render_finding, split_message
from mirqab.slack import BotTransport
from mirqab.state import StateStore

TOKEN = "xoxb-1111-2222-LISTENSECRET"
BOT_USER, BOT_ID = "UMIRQAB", "BMIRQAB"
NOW = 1_800_000_000.0
ROOT = f"{NOW - 3600:.6f}"
FILE_URL = "https://files.slack.com/files-pri/T1-F1/report.html"


def review():
    return build_review(demo_source(), Config(), StateStore(":memory:"))


def ts(minutes_ago: float) -> str:
    return f"{NOW - minutes_ago * 60:.6f}"


def bot(text: str, at: str, **kw) -> dict:
    return {"type": "message", "user": BOT_USER, "bot_id": BOT_ID, "text": text, "ts": at, **kw}


def human(text: str, at: str, user: str = "UALI", **kw) -> dict:
    return {"type": "message", "user": user, "text": text, "ts": at, **kw}


class FakeChannel:
    """conversations.history, conversations.replies, chat.postMessage and the file download, on a MockTransport."""

    def __init__(self, threads: dict[str, list[dict]], top: list[dict] | None = None, page: bytes | None = None,
                 errors: dict[str, httpx.Response | list[httpx.Response]] | None = None):
        self.threads = threads
        self.top = top or []
        self.page = page
        self.errors = errors or {}
        self.calls: list[str] = []
        self.posted: list[dict] = []
        self.clock = max([NOW] + [float(m["ts"]) for t in threads.values() for m in t])
        self.under_top: dict[str, list[dict]] = {}
        self.fail_posts = False

    def tick(self) -> str:
        self.clock += 1
        return f"{self.clock:.6f}"

    @property
    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if str(request.url) == FILE_URL:
            self.calls.append("download")
            return httpx.Response(200, content=self.page or b"<html>login</html>")
        method = request.url.path.removeprefix("/api/")
        self.calls.append(method)
        if method in self.errors:
            queued = self.errors[method]
            if not isinstance(queued, list):
                return self.errors.pop(method)
            if len(queued) == 1:
                del self.errors[method]
            return queued.pop(0)
        if method == "auth.test":
            return httpx.Response(200, json={"ok": True, "user_id": BOT_USER, "bot_id": BOT_ID})
        if method == "conversations.history":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            assert form["channel"] == "C0123ABCD" and form["limit"] == "100"
            roots = [self._root(t) for t in self.threads] + self.top
            return httpx.Response(200, json={"ok": True, "messages": sorted(roots, key=lambda m: -float(m["ts"]))})
        if method == "conversations.replies":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            messages = self.threads.get(form["ts"]) or self.under_top[form["ts"]]
            return httpx.Response(200, json={"ok": True, "messages": messages})
        if method == "chat.postMessage":
            if self.fail_posts:
                return httpx.Response(200, json={"ok": False, "error": "not_in_channel"})
            body = json.loads(request.content)
            self.posted.append(body)
            at = self.tick()
            thread = body.get("thread_ts")
            if thread in self.threads:
                self.threads[thread].append(bot(body["text"], at, thread_ts=thread))
            else:
                for m in self.top:
                    if m["ts"] == thread:
                        m["reply_count"] = m.get("reply_count", 0) + 1
                        m["reply_users"] = [BOT_USER]
                        m["latest_reply"] = at
                        self.under_top.setdefault(thread, [m]).append(bot(body["text"], at, thread_ts=thread))
            return httpx.Response(200, json={"ok": True, "ts": at, "channel": "C0123ABCD"})
        raise AssertionError(f"unexpected call {method}")

    def _root(self, ts_: str) -> dict:
        messages = self.threads[ts_]
        root = dict(messages[0])
        root["reply_count"] = len(messages) - 1
        root["latest_reply"] = messages[-1]["ts"] if len(messages) > 1 else None
        root["thread_ts"] = ts_
        return root


def report_files(r) -> list[dict]:
    return [{"id": "F1", "name": html_filename(r), "url_private": FILE_URL}]


def review_thread(r, *replies: dict) -> list[dict]:
    return [bot("*Mirqab review: shop*", ROOT), bot("", f"{NOW - 3590:.6f}", files=report_files(r)), *replies]


def listener(channel: FakeChannel, answer=None, logs=None, **kw) -> Listener:
    cfg = Config(slack_method="bot", slack_token=TOKEN, slack_channel="C0123ABCD")
    out = Listener(cfg, BotTransport(TOKEN, "C0123ABCD", transport=channel.transport), answer=answer,
                   now=lambda: NOW, sleep=lambda s: None, log=(logs.append if logs is not None else lambda line: None),
                   **kw)
    out.start()
    return out


def texts(channel: FakeChannel) -> list[str]:
    return [p["text"] for p in channel.posted]


# --- which messages are pending ------------------------------------------------------------------------------------


def test_pending_messages_are_the_recent_human_ones_after_the_bot_addressed_to_it():
    ear = listener(FakeChannel({}))
    answered = human("1", ts(30))
    messages = [bot("summary", ts(50)), answered, bot("answer", ts(29)),
                human("what about finding 2?", ts(10)),
                human("<@UOTHER> can you look at this?", ts(9)),
                human("<@UOTHER> <@UMIRQAB> and this?", ts(8)),
                human("too old", ts(61)),
                {"type": "message", "bot_id": "BOTHER", "user": "UOTHERBOT", "text": "a bot", "ts": ts(7)},
                {"type": "message", "subtype": "channel_join", "user": "UNEW", "text": "joined", "ts": ts(6)},
                {"type": "message", "text": "no user", "ts": ts(5)}]
    pending = ear.pending(messages)
    assert [m["text"] for m in pending] == ["what about finding 2?", "<@UOTHER> <@UMIRQAB> and this?"]
    assert ear.pending(messages + [bot("done", ts(1))]) == []
    assert ear.pending([bot("summary", ts(50)), human("old question", ts(90))]) == []


# --- answers -------------------------------------------------------------------------------------------------------


def test_commands_are_answered_without_the_llm():
    from mirqab.export import review_from_html

    r = review_from_html(render_html(review()))
    calls = []
    channel = FakeChannel({ROOT: review_thread(r, human("finding 2", ts(5)))}, page=render_html(r).encode())
    logs = []
    ear = listener(channel, answer=lambda *a: calls.append(a) or "no", logs=logs)
    ear.step()
    assert texts(channel) == split_message(render_finding(r.findings[1], r))
    assert all(p["thread_ts"] == ROOT for p in channel.posted)
    assert logs == [f"2027-01-15T08:00:00Z answered thread {ROOT}: finding"]
    for question, check in [("sql 3", lambda t: t[0].startswith("*Finding 3 · ") and "```" in t[0]),
                            ("<@UMIRQAB> indexes", lambda t: t[0].startswith("*Index clean-up*")),
                            ("help", lambda t: t == [help_text(True)]),
                            ("finding 42?", lambda t: t == ["There is no finding 42. This review has findings 1 to "
                                                            f"{len(r.findings)}."])]:
        before = len(channel.posted)
        channel.threads[ROOT].append(human(question, channel.tick()))
        ear.step()
        assert check(texts(channel)[before:]), question
    assert calls == [] and channel.calls.count("download") == 1


def test_a_question_goes_to_the_llm_with_the_thread_and_the_answer_is_escaped_and_redacted():
    r = review()
    seen = []

    def answer(rv, turns):
        seen.append((rv, turns))
        return f"Finding 1 reads 507 blocks < 1 row with {TOKEN}"

    thread = review_thread(r, human("3", ts(20)), bot(render_finding(r.findings[2], r), ts(19)),
                           bot("Pull request for finding 3 (orders): https://x/pull/4", ts(18)),
                           human("<@UMIRQAB> why is finding 1 slow?", ts(2)))
    channel = FakeChannel({ROOT: thread}, page=render_html(r).encode())
    ear = listener(channel, answer=answer)
    ear.step()
    assert texts(channel) == ["Finding 1 reads 507 blocks &lt; 1 row with ****"]
    rv, turns = seen[0]
    assert rv.database == r.database and len(rv.findings) == len(r.findings)
    assert turns == [("user", "3"),
                     ("assistant", "Pull request for finding 3 (orders): https://x/pull/4"),
                     ("user", "why is finding 1 slow?")]


def test_without_an_llm_or_when_it_fails_the_reply_is_the_help():
    r = review()
    channel = FakeChannel({ROOT: review_thread(r, human("is this bad?", ts(3)))}, page=render_html(r).encode())
    listener(channel).step()
    assert texts(channel) == [help_text(False)]

    def broken(rv, turns):
        raise llm_mod.LlmError("the Anthropic API rate limit or spend limit was reached (HTTP 429)")

    channel = FakeChannel({ROOT: review_thread(r, human("is this bad?", ts(3)))}, page=render_html(r).encode())
    listener(channel, answer=broken).step()
    assert texts(channel) == [help_text(True) + "\n_The LLM could not answer: the Anthropic API rate limit or spend "
                                                "limit was reached (HTTP 429)._"]


def test_a_thread_without_the_report_is_told_once_what_to_fix():
    channel = FakeChannel({ROOT: [bot("*Mirqab review: shop*", ROOT), human("2", ts(5))]})
    ear = listener(channel)
    ear.step()
    assert texts(channel) == [NO_DATA]
    assert "files:write" in NO_DATA and "files:read" in NO_DATA
    channel.threads[ROOT].append(human("3", channel.tick()))
    ear.step()
    assert texts(channel) == [NO_DATA]
    old = FakeChannel({ROOT: [bot("*Mirqab review: shop*", ROOT), bot("", ts(55), files=report_files(review())),
                              human("2", ts(5))]})
    listener(old).step()
    assert texts(old) == [NO_DATA] and old.calls.count("download") == 1


def test_nothing_new_means_no_thread_read_and_no_answer():
    r = review()
    channel = FakeChannel({ROOT: review_thread(r, human("1", ts(5)))}, page=render_html(r).encode())
    ear = listener(channel)
    ear.step()
    replies = channel.calls.count("conversations.replies")
    ear.step()
    ear.step()
    assert channel.calls.count("conversations.replies") == replies + 1
    assert len(channel.posted) == len(split_message(render_finding(r.findings[0], r)))


def test_a_mention_outside_a_thread_is_answered_from_the_newest_review():
    r = review()
    mention = human("<@UMIRQAB> help", ts(4))
    channel = FakeChannel({ROOT: review_thread(r)}, top=[mention], page=render_html(r).encode())
    ear = listener(channel)
    ear.step()
    assert channel.posted[0]["thread_ts"] == mention["ts"] and texts(channel) == [help_text(False)]
    ear.step()
    assert len(channel.posted) == 1
    chat = FakeChannel({}, top=[human("<@UOTHER> lunch?", ts(3)), human("<@UMIRQAB> 1", ts(2))])
    listener(chat).step()
    assert texts(chat) == ["I cannot find a Mirqab review with its full report in this channel from the last 7 days. "
                           "Ask in the thread of a review."]


def test_answers_stop_at_the_cap_and_say_so_once():
    r = review()
    channel = FakeChannel({ROOT: review_thread(r)}, page=render_html(r).encode())
    ear = listener(channel)
    for _ in range(ANSWER_CAP + 3):
        channel.threads[ROOT].append(human("help", channel.tick()))
        ear.step()
    cap = "I have answered 20 times in this thread in the last hour. Ask again later."
    assert texts(channel).count(help_text(False)) == ANSWER_CAP and texts(channel).count(cap) == 1
    assert texts(channel)[-1] == cap


def test_a_rate_limit_waits_as_slack_asks_and_errors_are_logged_once():
    channel = FakeChannel({}, errors={"conversations.history": httpx.Response(
        429, headers={"Retry-After": "30"}, json={"ok": False, "error": "ratelimited"})})
    logs = []
    ear = listener(channel, logs=logs)
    assert ear.step() == 30
    assert ear.step() == 0
    assert logs == ["2027-01-15T08:00:00Z error: Slack rate-limited the channel history; retry after 30 s"]
    slept = []
    clock = [NOW]

    def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    ear.now, ear.sleep = lambda: clock[0], sleep
    ear.pause(30)
    assert sum(slept) == 30


def test_a_missing_scope_says_which_one_to_add():
    missing = httpx.Response(200, json={"ok": False, "error": "missing_scope", "needed": "channels:history"})
    channel = FakeChannel({}, errors={"conversations.history": missing})
    logs = []
    ear = listener(channel, logs=logs)
    ear.step()
    channel.errors["conversations.history"] = httpx.Response(200, json={"ok": False, "error": "missing_scope",
                                                                         "needed": "channels:history"})
    ear.step()
    assert logs == ["2027-01-15T08:00:00Z error: add the channels:history bot scope and reinstall the app"]


def test_answer_turns_alternate_and_end_with_the_question():
    turns = llm_mod.answer_turns([("assistant", "summary"), ("user", "a"), ("user", "b"), ("assistant", "x"),
                                  ("user", "c"), ("assistant", "")])
    assert turns == [{"role": "user", "content": "a\n\nb"}, {"role": "assistant", "content": "x"},
                     {"role": "user", "content": "c"}]
    with pytest.raises(llm_mod.LlmError):
        llm_mod.answer_turns([("assistant", "only me")])


def test_the_llm_answer_request_sends_the_evidence_and_the_thread_as_explain_does():
    r = review()
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Finding 1 is a lookup."},
                                                      "finish_reason": "stop"}], "model": "m"})

    cfg = Config(llm_provider="openai", llm_model="m", llm_base_url="https://llm.example/v1")
    text = llm_mod.answer(r, [("user", "why?")], cfg, transport=httpx.MockTransport(handler))
    assert text == "Finding 1 is a lookup."
    system = requests[0]["messages"][0]
    assert system["role"] == "system" and system["content"].startswith(llm_mod.ANSWER_PROMPT)
    assert json.loads(system["content"][len(llm_mod.ANSWER_PROMPT):]) == json.loads(
        json.dumps(llm_mod.evidence(r), default=str))
    assert requests[0]["messages"][1:] == [{"role": "user", "content": "why?"}]
    assert "response_format" not in requests[0]


# --- mirqab listen ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("cfg, message", [
    (Config(slack_method="webhook", slack_webhook_url="https://hooks.slack.com/x"), "needs a Slack bot token"),
    (Config(slack_method="bot", slack_channel="#perf"), "set [slack] channel to the channel id"),
    (Config(slack_method="bot", slack_channel="U024BE7LH"), "set [slack] channel to the channel id"),
])
def test_listen_checks_its_settings_first(tmp_path, monkeypatch, cfg, message):
    monkeypatch.setenv("MIRQAB_SLACK_TOKEN", TOKEN)
    path = tmp_path / "c.toml"
    save_config(cfg, path)
    result = CliRunner().invoke(cli.app, ["listen", "--once", "--config", str(path)])
    assert result.exit_code == 2 and message in " ".join(result.output.split())


def refused() -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": "invalid_auth"})


def test_a_failed_start_is_logged_once_and_tried_again_until_it_succeeds():
    rate_limited = httpx.Response(429, headers={"Retry-After": "30"}, json={"ok": False, "error": "ratelimited"})
    channel = FakeChannel({}, errors={"auth.test": [refused(), refused(), rate_limited]})
    logs, slept = [], []
    clock = Clock()

    def sleep(seconds):
        slept.append(seconds)
        clock.t += seconds

    ear = Listener(Config(slack_method="bot", slack_token=TOKEN, slack_channel="C0123ABCD"),
                   BotTransport(TOKEN, "C0123ABCD", transport=channel.transport), now=clock, sleep=sleep,
                   log=logs.append)
    assert ear.start_until_ready() is True
    assert ear.user_id == BOT_USER and channel.calls == ["auth.test"] * 4
    assert sum(slept) == 60 + 60 + 30
    assert [line.split(" ", 1)[1] for line in logs] == [
        "error: could not check the bot token: Slack refused the token check: invalid_auth "
        "(the bot token is not valid); trying again in 60 s",
        "error: could not check the bot token: Slack rate-limited the token check; retry after 30 s; "
        "trying again in 30 s"]


def make_cli_listener(clock, sleep):
    return lambda *a, **kw: Listener(*a, now=clock, sleep=sleep, **kw)


def listen_cli(tmp_path, monkeypatch, channel: FakeChannel, *args: str):
    monkeypatch.setenv("MIRQAB_SLACK_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "BotTransport", lambda token, channel_id: BotTransport(token, channel_id,
                                                                                    transport=channel.transport))
    path = tmp_path / "c.toml"
    save_config(Config(slack_method="bot", slack_channel="C0123ABCD"), path)
    return CliRunner().invoke(cli.app, ["listen", *args, "--config", str(path)])


def test_listen_tries_the_token_again_and_then_listens(tmp_path, monkeypatch):
    import os
    import signal
    import time

    channel = FakeChannel({}, errors={"auth.test": [refused(), refused()]})
    clock = Clock()
    clock.t = time.time()

    def sleep(seconds):
        clock.t += seconds
        if "conversations.history" in channel.calls:
            os.kill(os.getpid(), signal.SIGTERM)

    before = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(cli, "Listener", make_cli_listener(clock, sleep))
    result = listen_cli(tmp_path, monkeypatch, channel)
    assert result.exit_code == 0, result.output
    output = " ".join(result.output.split())
    assert output.count("could not check the bot token") == 1 and "trying again in 60 s" in output
    assert "Listening in C0123ABCD as UMIRQAB" in output
    assert channel.calls == ["auth.test"] * 3 + ["conversations.history"]
    assert signal.getsignal(signal.SIGTERM) is before


def test_listen_once_still_ends_on_a_failed_token_check(tmp_path, monkeypatch):
    channel = FakeChannel({}, errors={"auth.test": refused()})
    result = listen_cli(tmp_path, monkeypatch, channel, "--once")
    assert result.exit_code == 2
    assert "could not check the bot token: Slack refused the token check: invalid_auth" in " ".join(
        result.output.split())
    assert channel.calls == ["auth.test"]


def test_a_stop_while_waiting_to_try_the_token_again_ends_listen(tmp_path, monkeypatch):
    import os
    import signal

    channel = FakeChannel({}, errors={"auth.test": [refused(), refused()]})
    clock, slept = Clock(), []

    def sleep(seconds):
        slept.append(seconds)
        clock.t += seconds
        if len(slept) == 3:
            os.kill(os.getpid(), signal.SIGTERM)

    before = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(cli, "Listener", make_cli_listener(clock, sleep))
    result = listen_cli(tmp_path, monkeypatch, channel)
    assert result.exit_code == 0, result.output
    assert channel.calls == ["auth.test"] and slept == [1.0, 1.0, 1.0]
    assert "Listening in" not in result.output
    assert signal.getsignal(signal.SIGTERM) is before


def test_listen_once_answers_without_a_database_or_state(tmp_path, monkeypatch):
    import time

    r = review()
    now = time.time()
    thread = [bot("*Mirqab review: shop*", f"{now - 600:.6f}"),
              bot("", f"{now - 590:.6f}", files=report_files(r)), human("help", f"{now - 60:.6f}")]
    channel = FakeChannel({thread[0]["ts"]: thread}, page=render_html(r).encode())
    monkeypatch.setenv("MIRQAB_SLACK_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "make_source", lambda cfg: (_ for _ in ()).throw(AssertionError("no database")))
    monkeypatch.setattr(cli, "StateStore", lambda path: (_ for _ in ()).throw(AssertionError("no state")))
    monkeypatch.setattr(cli, "BotTransport", lambda token, channel_id: BotTransport(token, channel_id,
                                                                                    transport=channel.transport))
    path = tmp_path / "c.toml"
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123ABCD"), path)
    result = CliRunner().invoke(cli.app, ["listen", "--once", "--config", str(path)])
    assert result.exit_code == 0, result.output
    assert texts(channel) == [help_text(False)]
    assert "answered thread" in result.output and TOKEN not in result.output


# --- safety -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", ["https://evil.example.com/report.html", "http://files.slack.com/files-pri/T1-F1/r",
                                 "https://files.slack.com.evil.example.com/r", "https://slack.com@evil.example.com/r",
                                 "file:///etc/passwd", "not a url"])
def test_the_token_is_sent_only_to_slack_file_hosts(url):
    from mirqab.slack import SlackError

    requests = []
    bot = BotTransport(TOKEN, "C1", transport=httpx.MockTransport(lambda r: requests.append(r) or httpx.Response(200)))
    with pytest.raises(SlackError):
        bot.download(url)
    assert requests == []
    ok = BotTransport(TOKEN, "C1", transport=httpx.MockTransport(
        lambda r: requests.append(r) or httpx.Response(200, content=b"page")))
    assert ok.download(FILE_URL) == b"page" and requests[0].headers["Authorization"] == f"Bearer {TOKEN}"


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


def test_an_unexpected_error_is_logged_and_the_thread_waits_before_a_retry():
    r = review()
    calls = []

    def broken(rv, turns):
        calls.append(1)
        raise RuntimeError(f"secret detail {TOKEN}")

    channel = FakeChannel({ROOT: review_thread(r, human("why?", ts(3)))}, page=render_html(r).encode())
    logs = []
    ear = listener(channel, answer=broken, logs=logs)
    clock = ear.now = Clock()
    assert ear.step() == 0
    assert logs == [f"2027-01-15T08:00:00Z error: thread {ROOT}: RuntimeError"]
    replies = channel.calls.count("conversations.replies")
    clock.t += 30
    ear.step()
    assert calls == [1] and channel.calls.count("conversations.replies") == replies
    clock.t += 31
    ear.step()
    assert calls == [1, 1] and channel.posted == []
    assert TOKEN not in "".join(logs) and "secret" not in "".join(logs)

    def interrupted(rv, turns):
        raise KeyboardInterrupt

    channel = FakeChannel({ROOT: review_thread(r, human("why?", ts(3)))}, page=render_html(r).encode())
    with pytest.raises(KeyboardInterrupt):
        listener(channel, answer=interrupted).step()


def test_a_failed_post_counts_against_the_cap_and_is_not_retried_at_once():
    r = review()
    calls = []
    channel = FakeChannel({ROOT: review_thread(r, human("why?", ts(3)))}, page=render_html(r).encode())
    channel.fail_posts = True
    logs = []
    ear = listener(channel, answer=lambda rv, turns: calls.append(1) or "an answer", logs=logs)
    clock = ear.now = Clock()
    for _ in range(5):
        ear.step()
        clock.t += 5
    assert calls == [1] and len(ear.threads[ROOT].answers) == 1
    assert len(logs) == 1 and "not_in_channel" in logs[0]
    clock.t += 60
    channel.fail_posts = False
    ear.step()
    assert calls == [1, 1] and texts(channel) == ["an answer"]


def test_a_capped_thread_is_not_read_until_an_answer_leaves_the_window():
    r = review()
    channel = FakeChannel({ROOT: review_thread(r)}, page=render_html(r).encode())
    ear = listener(channel)
    clock = ear.now = Clock()
    for _ in range(ANSWER_CAP + 1):
        channel.threads[ROOT].append(human("help", channel.tick()))
        ear.step()
    assert texts(channel)[-1].startswith("I have answered 20 times")
    reads = channel.calls.count("conversations.replies")
    channel.threads[ROOT].append(human("help", channel.tick()))
    clock.t += 600
    ear.step()
    ear.step()
    assert channel.calls.count("conversations.replies") == reads
    clock.t += 3600
    channel.threads[ROOT][-1]["ts"] = f"{clock.t - 60:.6f}"
    ear.step()
    assert channel.calls.count("conversations.replies") == reads + 1 and texts(channel)[-1] == help_text(False)


# --- pull requests ----------------------------------------------------------------------------------------------------


PR_URL = "https://github.com/example/shop/pull/9"


def test_an_announced_pull_request_reaches_the_llm():
    r = review()
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "PR 9 adds it."},
                                                      "finish_reason": "stop"}], "model": "m"})

    cfg = Config(llm_provider="openai", llm_model="m", llm_base_url="https://llm.example/v1")
    thread = [bot("*Mirqab review: shop*\nthe summary line", ROOT), bot("", ts(59), files=report_files(r)),
              bot(f"Pull request for finding 9 (orders): {PR_URL}", ts(30)), human("is the PR merged yet?", ts(2))]
    channel = FakeChannel({ROOT: thread}, page=render_html(r).encode())
    listener(channel, answer=lambda rv, turns: llm_mod.answer(rv, turns, cfg,
                                                               transport=httpx.MockTransport(handler))).step()
    assert texts(channel) == ["PR 9 adds it."]
    system, *rest = requests[0]["messages"]
    assert system["content"].endswith(f"{llm_mod.EARLIER_HEADING}Pull request for finding 9 (orders): {PR_URL}")
    assert "the summary line" not in system["content"]
    assert rest == [{"role": "user", "content": "is the PR merged yet?"}]


COMMENT = "call Dana on 555-0100"


@pytest.mark.parametrize("asked_first", [False, True])
def test_statement_comments_in_mirqabs_own_replies_do_not_reach_the_llm(asked_first):
    r = review()
    f = r.findings[1]
    f.caller = COMMENT
    f.statement.query += "\n  AND note = $9" * 260 + f" /* {COMMENT} */"
    seen = []
    parts = split_message(f"*Finding {f.rank} · {f.label}*\n```{f.statement.query}```")
    assert len(parts) > 1 and COMMENT in parts[-1] and len(parts[-1]) <= DETAIL_CHARS
    posts = [bot(p, ts(40 - i / 60)) for i, p in enumerate(parts)]
    question = human(f"sql {f.rank}", ts(41))
    if asked_first:
        posts = [question, *posts]
    else:
        posts.insert(-1, human("still loading?", posts[-2]["ts"]))
    thread = review_thread(r, *posts, human("is that a lot?", ts(20)), bot("Yes, half of the time.", ts(19)),
                           bot(f"Pull request for finding {f.rank} ({f.label}): {PR_URL}", ts(18)),
                           human("why?", ts(2)))
    channel = FakeChannel({ROOT: thread}, page=render_html(r).encode())
    listener(channel, answer=lambda rv, turns: seen.append(turns) or "ok").step()
    assert COMMENT not in str(seen[0])
    said = [text for role, text in seen[0] if role == "assistant"]
    assert "Yes, half of the time." in said and any(PR_URL in text for text in said)


def test_prs_lists_the_recorded_and_the_announced_pull_requests():
    from datetime import UTC, datetime

    from mirqab.models import DECISION_PR, FOLLOWUP_IN_PROGRESS, Decision, Followup

    r = review()
    r.followups = [Followup("SELECT on orders", "103", "shop", 5, datetime(2026, 11, 7, tzinfo=UTC),
                            FOLLOWUP_IN_PROGRESS, current_rank=2, tables=["orders"],
                            decision=Decision(DECISION_PR, pr_url="https://github.com/example/shop/pull/42"))]
    other = "https://github.com/example/shop/pull/50"
    thread = review_thread(r, bot("Pull request for finding 2 (orders): https://github.com/example/shop/pull/42",
                                  ts(40)),
                           bot(f"Pull request for finding 4 (events): {other}", ts(39)), human("PRs?", ts(2)))
    channel = FakeChannel({ROOT: thread}, page=render_html(r).encode())
    listener(channel).step()
    assert texts(channel) == ["*Pull requests*\n"
                              "• <https://github.com/example/shop/pull/42|PR #42>: orders (finding 2)\n"
                              f"• finding 4 (events): {other}"]
    empty = FakeChannel({ROOT: review_thread(review(), human("pull requests", ts(2)))},
                        page=render_html(review()).encode())
    listener(empty).step()
    assert texts(empty) == ["No pull request is recorded for this review. Record one with `mirqab decide <finding> "
                            "--pr <url>` (add `--announce` to post it here)."]
    assert "`prs`: the pull requests" in help_text(False)


def test_prs_lists_a_pull_request_recorded_on_a_finding_without_a_followup():
    from mirqab.models import DECISION_PR, Decision

    r = review()
    url = "https://github.com/example/shop/pull/42"
    r.findings[1].decision = Decision(DECISION_PR, pr_url=url)
    assert r.followups == []
    channel = FakeChannel({ROOT: review_thread(r, human("prs", ts(2)))}, page=render_html(r).encode())
    listener(channel).step()
    assert texts(channel) == [f"*Pull requests*\n• <{url}|PR #42>: orders (finding 2)"]


def test_prs_command_preserves_index_comparisons_from_the_review():
    from mirqab.models import DECISION_PR, Decision, HypotheticalResult, Measurement, TrialResult

    r = review()
    f = r.findings[1]
    url = "https://github.com/example/shop/pull/42"
    f.decision = Decision(DECISION_PR, pr_url=url)
    f.hypothetical = HypotheticalResult("would_use", cost_before=3.75, cost_after=3.25, index_bytes=2048)
    f.trial = TrialResult("confirmed", trial_rows=250, production_rows=800000,
                          measured_before=Measurement(40, .060), measured_after=Measurement(5, .025))
    channel = FakeChannel({ROOT: review_thread(r, human("prs", ts(2)))}, page=render_html(r).encode())
    listener(channel).step()
    text, = texts(channel)
    assert "PR #42" in text and "13.3% lower" in text and "87.5% lower" in text
