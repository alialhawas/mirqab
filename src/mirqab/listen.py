"""`mirqab listen`: answer questions about a review in its Slack thread.

It polls the channel with the bot token and needs no database and no state file. A message counts as answered when
the bot has posted after it in the same thread; nothing else is remembered between restarts."""

import re
import signal
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime

from mirqab import llm as llm_mod
from mirqab.config import Config, redact
from mirqab.export import ReviewDocumentError, review_from_html
from mirqab.models import Finding, Review
from mirqab.report_slack import (
    FENCE,
    esc,
    label_subject,
    pr_link,
    pull_requests,
    render_finding,
    render_hygiene,
    split_message,
)
from mirqab.slack import PAGE_SIZE, BotTransport, Messages, SlackError

CHANNEL_ID = re.compile(r"[CG][A-Z0-9]{2,}")
REPORT_FILE = re.compile(r"^mirqab-.+-\d{4}-\d{2}-\d{2}-details\.html$")
MENTION = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")
FINDING_COMMAND = re.compile(r"(?:finding\s*)?#?(\d+)")
SQL_COMMAND = re.compile(r"(?:sql|query)\s*#?(\d+)")
INDEX_COMMANDS = ("indexes", "index", "indices")
PR_COMMANDS = ("prs", "pr", "pull requests", "pull request")
ANNOUNCEMENT = "Pull request for finding "
ANSWER_CAP = 20
LLM_CAP = 20
CAP_WINDOW_S = 3600
BACKOFF_S = 60
START_RETRY_S = 60
REREAD_MESSAGES = PAGE_SIZE // 2
DETAIL_CHARS = 1500
DETAIL_HEADS = ("*Finding ", "*Report details*", "*Index clean-up*", "*Since the last review*",
                "*Other database users*", "*Pull requests*")
DETAIL_GAP_S = 60
ANNOUNCED_SUBJECT = re.compile(rf"^({ANNOUNCEMENT}\d+) \((.*)\)(?=: <?https?://)", re.DOTALL)

NO_DATA = ("I cannot read this review's data: its thread has no full report that carries the review (the report was "
           "not attached, or an older Mirqab wrote it). Attaching the report needs the files:write bot scope and "
           "reading it needs files:read; add them under OAuth & Permissions and reinstall the app. The next review "
           "will then work.")
NO_REVIEW = ("I cannot find a Mirqab review with its full report in this channel from the last {days}. Ask in the "
             "thread of a review.")
CAPPED = "I have answered {cap} times in this thread in the last hour. Ask again later."
LLM_CAPPED = ("I have asked the LLM {cap} times in this channel in the last hour. Ask again later; the commands in "
              "`help` still work.")
NO_PRS = ("No pull request is recorded for this review. Record one with `mirqab decide <finding> --pr <url>` "
          "(add `--announce` to post it here).")

Answer = Callable[[Review, list[tuple[str, str]]], str]


def help_text(llm: bool) -> str:
    other = ("Any other question is answered from this review's data by the configured LLM." if llm else
             "Other questions need an LLM ([llm] in the config); without one I answer these commands only.")
    return ("I answer questions about this review, from its data only.\n"
            "• `3` or `finding 3`: finding 3 in detail · `sql 3`: its statement · `indexes`: the index clean-up · "
            "`prs`: the pull requests\n"
            f"• {other}")


def _unescape(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _ts(message: dict) -> float:
    try:
        return float(message.get("ts") or 0)
    except ValueError:
        return 0.0


@dataclass
class ThreadState:
    seen: tuple | None = None
    held: tuple | None = None
    answers: deque = field(default_factory=deque)
    capped: bool = False
    retry_at: float = 0.0
    looked_at: int = 0


class Listener:
    """Answers the pending questions in the review threads of one channel. `answer`: the LLM call, or None for the
    commands only."""

    def __init__(self, cfg: Config, slack: BotTransport, *, answer: Answer | None = None, days: int = 7,
                 max_age_minutes: int = 60, now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, log: Callable[[str], None] | None = None):
        self.cfg = cfg
        self.slack = slack
        self.answer = answer
        self.days = days
        self.max_age_s = max_age_minutes * 60
        self.now = now
        self.sleep = sleep
        self.log = log or (lambda line: print(line, file=sys.stderr, flush=True))
        self.user_id = ""
        self.bot_id = ""
        self.threads: dict[str, ThreadState] = {}
        self.reviews: dict[str, Review] = {}
        self.llm_calls: deque = deque()
        self.llm_notice_at: float | None = None
        self.incomplete: set[str] = set()
        self.messages: list[dict] = []
        self.reread_from = 0.0
        self.current: set[str] = set()
        self.looks = 0
        self.stopped = False
        self._last_error = ""
        self._errors = False

    def start(self) -> None:
        body = self.slack.auth_test()
        self.user_id, self.bot_id = str(body.get("user_id") or ""), str(body.get("bot_id") or "")
        if not self.user_id:
            raise SlackError("Slack did not say which bot user the token belongs to")

    def start_until_ready(self) -> bool:
        """`start`, tried again after a SlackError (in START_RETRY_S, or as long as Slack asks) until it succeeds or
        the listener is stopped. A reason that repeats is logged once. False when it was stopped first."""
        with self._stoppable():
            while not self.stopped:
                try:
                    self.start()
                except SlackError as exc:
                    wait = exc.retry_after or START_RETRY_S
                    self._log_error(f"could not check the bot token: {self._reason(exc)}",
                                    f"; trying again in {wait:g} s")
                    self.pause(wait)
                else:
                    self._last_error = ""
                    return True
        return False

    def is_self(self, m: dict) -> bool:
        return bool(self.bot_id and m.get("bot_id") == self.bot_id) or m.get("user") == self.user_id

    def is_human(self, m: dict) -> bool:
        return not m.get("bot_id") and not m.get("subtype") and bool(m.get("user")) and m.get("user") != self.user_id

    def addressed(self, m: dict) -> bool:
        """False when the message mentions someone else and not the bot: people talking to each other."""
        mentions = MENTION.findall(m.get("text") or "")
        return not mentions or self.user_id in mentions

    def mentions_bot(self, m: dict) -> bool:
        return self.user_id in MENTION.findall(m.get("text") or "")

    def fresh(self, m: dict) -> bool:
        return _ts(m) >= self.now() - self.max_age_s

    def pending(self, messages: list[dict]) -> list[dict]:
        """The human messages after the bot's last message in the thread that are addressed to it and recent."""
        messages = sorted(messages, key=_ts)
        last = max((i for i, m in enumerate(messages) if self.is_self(m)), default=-1)
        return [m for m in messages[last + 1:] if self.is_human(m) and self.addressed(m) and self.fresh(m)]

    def question(self, m: dict) -> str:
        return " ".join(_unescape(re.sub(rf"<@{re.escape(self.user_id)}(?:\|[^>]*)?>", "", m.get("text") or ""))
                        .split())

    def run(self, poll_seconds: float = 5, once: bool = False) -> None:
        with nullcontext() if once else self._stoppable():
            while not self.stopped:
                wait = max(poll_seconds, self.step())
                if once:
                    return
                self.pause(wait)

    @contextmanager
    def _stoppable(self) -> Iterator[None]:
        """Ctrl-C and SIGTERM set `stopped` instead of interrupting."""
        previous = {signum: signal.signal(signum, self._stop) for signum in (signal.SIGINT, signal.SIGTERM)}
        try:
            yield
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def _stop(self, signum, frame) -> None:
        self.stopped = True

    def pause(self, seconds: float) -> None:
        deadline = self.now() + seconds
        while not self.stopped and (left := deadline - self.now()) > 0:
            self.sleep(min(1.0, left))

    def step(self) -> float:
        """One pass over the channel. Returns how long Slack asked to wait (0 when it did not)."""
        self._errors = False
        try:
            self.run_pass()
        except SlackError as exc:
            self.report(exc)
            return exc.retry_after
        except Exception as exc:
            self._log_error(f"{type(exc).__name__} while reading the channel")
        if not self._errors:
            self._last_error = ""
        return 0.0

    def report(self, exc: SlackError) -> None:
        self._log_error(self._reason(exc))

    def _reason(self, exc: SlackError) -> str:
        if exc.code == "missing_scope":
            text = f"add the {exc.needed or 'missing'} bot scope and reinstall the app"
        else:
            text = str(exc)
        return redact(text, self.cfg.secrets())

    def _log_error(self, text: str, detail: str = "") -> None:
        """Logs `text` and `detail` unless `text` was the last error logged."""
        self._errors = True
        if text != self._last_error:
            self.log(f"{self._stamp()} error: {text}{detail}")
            self._last_error = text

    def _stamp(self) -> str:
        return datetime.fromtimestamp(self.now(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def run_pass(self) -> None:
        self.read_channel()
        self.look_at_older_thread()
        roots = [m for m in self.messages if self.watched(m)]
        reviews = [m for m in reversed(roots) if self.is_self(m)]
        for root in roots:
            if self.stopped:
                return
            mention = not self.is_self(root)
            try:
                self.serve(root, reviews if mention else None)
            except SlackError as exc:
                if exc.code == "ratelimited":
                    raise
                self.report(exc)
                self.back_off(root["ts"])
            except Exception as exc:
                self._log_error(f"thread {root['ts']}: {type(exc).__name__}")
                self.back_off(root["ts"])

    def watched(self, m: dict) -> bool:
        """A top-level message whose thread is served: the bot's own, or a person's that mentions the bot."""
        top = not m.get("thread_ts") or m.get("thread_ts") == m.get("ts")
        return top and (self.is_self(m) or (self.is_human(m) and self.mentions_bot(m)))

    def read_channel(self) -> None:
        """Bring `messages` up to date: the whole --days window at first, then only the newest REREAD_MESSAGES again
        and what came after them. Older messages are kept from earlier passes when their thread is served."""
        window = self.now() - self.days * 86400
        history = self.slack.history(max(window, self.reread_from))
        if not self.reread_from or not history.complete:
            self.check_complete(history, f"channel {self.slack.channel}", "threads of older reviews are not answered")
        self.current = {m["ts"] for m in history}
        kept = [m for m in self.messages if m["ts"] not in self.current
                and (_ts(m) <= self.reread_from or not history.complete)]
        messages = sorted((m for m in [*kept, *history] if _ts(m) >= window), key=_ts)
        if len(messages) > REREAD_MESSAGES:
            self.reread_from = max(self.reread_from, _ts(messages[-REREAD_MESSAGES - 1]))
        self.messages = [m for m in messages if _ts(m) > self.reread_from or self.watched(m)]

    def look_at_older_thread(self) -> None:
        """Refresh the reply count of one thread that the last channel read did not cover, each in turn."""
        older = [m["ts"] for m in self.messages if m["ts"] not in self.current and self.watched(m)]
        if not older:
            return
        ts = min(older, key=lambda t: self.threads.setdefault(t, ThreadState()).looked_at)
        try:
            root = self.slack.thread_root(ts)
        except SlackError as exc:
            if exc.code == "ratelimited":
                raise
            self.report(exc)
            root = next(m for m in self.messages if m["ts"] == ts)
        self.looks += 1
        self.threads[ts].looked_at = self.looks
        self.messages = [m if m["ts"] != ts else root for m in self.messages if m["ts"] != ts or root]

    def check_complete(self, messages: Messages, name: str, effect: str) -> bool:
        """Whether all of `messages` was read; when not, that is logged once until it is read whole again."""
        if messages.complete:
            self.incomplete.discard(name)
        elif name not in self.incomplete:
            self.incomplete.add(name)
            self.log(f"{self._stamp()} warning: {name} has more messages than Mirqab reads ({len(messages)}); {effect}")
        return messages.complete

    def llm_capped(self) -> bool:
        """LLM_CAP calls were made in the last hour, over all threads."""
        while self.llm_calls and self.llm_calls[0] <= self.now() - CAP_WINDOW_S:
            self.llm_calls.popleft()
        return len(self.llm_calls) >= LLM_CAP

    def llm_notice_due(self) -> bool:
        return self.llm_notice_at is None or self.llm_notice_at <= self.now() - CAP_WINDOW_S

    def back_off(self, ts: str) -> None:
        """After a failure the thread is left alone for a while, so a failing post or a bug does not repeat (and
        call the LLM again) on every pass."""
        self.threads.setdefault(ts, ThreadState()).retry_at = self.now() + BACKOFF_S

    def serve(self, root: dict, reviews: list[dict] | None) -> None:
        """Answer one thread. `reviews`: for a mention outside a review thread, the bot's threads, newest first."""
        ts = root["ts"]
        state = self.threads.setdefault(ts, ThreadState())
        count = int(root.get("reply_count") or 0)
        key = (count, root.get("latest_reply"))
        now = self.now()
        if (reviews is None and count == 0) or state.seen == key or now < state.retry_at:
            return
        while state.answers and state.answers[0] <= now - CAP_WINDOW_S:
            state.answers.popleft()
        if state.capped and len(state.answers) >= ANSWER_CAP:
            return
        if state.held == key and self.llm_capped():
            return
        messages = [root]
        if count or ts not in self.current:
            messages = self.slack.replies(ts)
            if not self.check_complete(messages, f"thread {ts} in channel {self.slack.channel}",
                                       "its questions are not answered"):
                state.seen = key
                return
        messages = sorted(messages, key=_ts)
        pending = self.pending(messages)
        if not pending:
            state.seen = key
            return
        if len(state.answers) >= ANSWER_CAP:
            state.capped = True
            self.post(ts, [CAPPED.format(cap=ANSWER_CAP)], "cap")
            return
        state.capped = False
        review, problem = self.newest_review(reviews) if reviews is not None else self.review_for(ts, messages)
        if review is None:
            if any(self.is_self(m) and (m.get("text") or "").startswith(problem[:30]) for m in messages):
                state.seen = key
                return
            state.answers.append(now)
            self.post(ts, [problem], "no review data")
        else:
            state.answers.append(now)
            parts, kind = self.reply(review, messages, pending, ts)
            if not parts:
                state.answers.pop()
                state.held = key
                return
            self.post(ts, parts, kind)

    def post(self, ts: str, parts: list[str], kind: str) -> None:
        for text in parts:
            self.slack.post(redact(text, self.cfg.secrets()), thread_ts=ts)
        self.log(f"{self._stamp()} answered thread {ts}: {kind}")

    def review_for(self, ts: str, messages: list[dict]) -> tuple[Review | None, str]:
        if ts in self.reviews:
            return self.reviews[ts], ""
        files = [f for m in messages if self.is_self(m) for f in m.get("files") or []
                 if REPORT_FILE.match(str(f.get("name") or ""))]
        url = (files[-1].get("url_private") or files[-1].get("url_private_download")) if files else None
        if not url:
            return None, NO_DATA
        try:
            review = review_from_html(self.slack.download(url))
        except ReviewDocumentError:
            return None, NO_DATA
        self.reviews[ts] = review
        return review, ""

    def newest_review(self, roots: list[dict]) -> tuple[Review | None, str]:
        for root in roots:
            ts = root["ts"]
            if ts in self.reviews:
                return self.reviews[ts], ""
            if not int(root.get("reply_count") or 0):
                continue
            review, _ = self.review_for(ts, self.slack.replies(ts))
            if review is not None:
                return review, ""
        return None, NO_REVIEW.format(days=f"{self.days} day" + ("" if self.days == 1 else "s"))

    def command(self, review: Review, question: str, messages: list[dict] = ()) -> tuple[list[str], str] | None:
        """The answer to a command, without the LLM; None when the question is not one."""
        q = " ".join(question.strip().lower().rstrip("?.! ").split())
        if q == "help":
            return [help_text(self.answer is not None)], "help"
        if q in PR_COMMANDS:
            return split_message(self.pull_requests(review, messages)), "prs"
        if q in INDEX_COMMANDS:
            return split_message(render_hygiene(review) or "This review has no index clean-up to report."), "indexes"
        if match := SQL_COMMAND.fullmatch(q):
            f = _finding(review, int(match.group(1)))
            if f is None:
                return [_no_finding(review, int(match.group(1)))], "unknown finding"
            text = f"*Finding {f.rank} · {esc(f.label)}*\n{FENCE}{esc(f.statement.query.strip())}{FENCE}"
            return split_message(text), "sql"
        if match := FINDING_COMMAND.fullmatch(q):
            f = _finding(review, int(match.group(1)))
            if f is None:
                return [_no_finding(review, int(match.group(1)))], "unknown finding"
            return split_message(render_finding(f, review)), "finding"
        return None

    def pull_requests(self, review: Review, messages: list[dict]) -> str:
        """The review's recorded pull requests, and those announced in the thread."""
        recorded = pull_requests(review)
        urls = {p.url for p in recorded}
        lines = [f"• {pr_link(p.url)}: {esc(p.subject)}" + (f" (finding {p.rank})" if p.rank else "")
                 + ("\n" + esc(p.evidence) if p.evidence else "") for p in recorded]
        for m in messages:
            text = m.get("text") or ""
            if self.is_self(m) and text.startswith(ANNOUNCEMENT):
                if not any(url in _unescape(text) for url in urls):
                    lines.append(f"• {text.removeprefix('Pull request for ')}")
        if not lines:
            return NO_PRS
        return "*Pull requests*\n" + "\n".join(dict.fromkeys(lines))

    def reply(self, review: Review, messages: list[dict], pending: list[dict], ts: str = "") -> tuple[list[str], str]:
        """The posts that answer `pending`, and their kind. No posts when the LLM cap is reached and its notice was
        posted in the last hour: the question waits."""
        commands = [self.command(review, self.question(m), messages) for m in pending]
        known = [c for c in commands if c is not None]
        if len(known) == len(commands):
            return [p for parts, _ in known for p in parts], " + ".join(dict.fromkeys(kind for _, kind in known))
        if self.answer is None:
            return [p for parts, _ in known for p in parts] + [help_text(False)], "help (no LLM)"
        if self.llm_capped():
            if not known and not self.llm_notice_due():
                return [], ""
            self.llm_notice_at = self.now()
            return [p for parts, _ in known for p in parts] + [LLM_CAPPED.format(cap=LLM_CAP)], "LLM cap"
        self.llm_calls.append(self.now())
        try:
            text = self.answer(review, self.turns(review, messages, ts))
        except llm_mod.LlmError as exc:
            return [f"{help_text(True)}\n_The LLM could not answer: {esc(str(exc))}._"], "help (LLM failed)"
        return split_message(esc(text)), "llm"

    def turns(self, review: Review, messages: list[dict], root_ts: str = "") -> list[tuple[str, str]]:
        """The thread for the LLM: people as user turns, the bot's short messages as assistant turns. The review
        summary (the review data covers it) and the detail replies are left out, with every message that continues
        one: they can hold the text of a comment in a statement."""
        out = []
        in_detail, asked, last = True, False, 0.0
        for m in messages:
            text = m.get("text") or ""
            if self.is_self(m):
                if text.startswith(ANNOUNCEMENT):
                    if announced := _announced(review, text):
                        out.append(("assistant", announced))
                    continue
                if asked and _ts(m) - last > DETAIL_GAP_S:
                    in_detail = False
                in_detail = in_detail or m.get("ts") == root_ts or text.startswith(DETAIL_HEADS)
                asked, last = False, _ts(m)
                if text and len(text) <= DETAIL_CHARS and not in_detail:
                    out.append(("assistant", _unescape(text)))
            elif self.is_human(m):
                asked = True
                if self.addressed(m):
                    out.append(("user", self.question(m)))
        return out


def _announced(review: Review, text: str) -> str:
    """An announcement for the LLM, without its subject unless that is one the LLM may see."""
    match = ANNOUNCED_SUBJECT.match(text)
    if match is None:
        return ""
    subjects = {label_subject(llm_mod.sendable_label(f), f.tables) for f in review.findings}
    if _unescape(match.group(2)) in subjects:
        return _unescape(text)
    return _unescape(match.group(1) + text[match.end():])


def _finding(review: Review, rank: int) -> Finding | None:
    return next((f for f in review.findings if f.rank == rank), None)


def _no_finding(review: Review, rank: int) -> str:
    if not review.findings:
        return f"There is no finding {rank}: this review has no findings."
    ranks = sorted(f.rank for f in review.findings)
    which = f"finding {ranks[0]}" if len(ranks) == 1 else f"findings {ranks[0]} to {ranks[-1]}"
    return f"There is no finding {rank}. This review has {which}."


def llm_answer(cfg: Config) -> Answer | None:
    if not cfg.llm_enabled():
        return None
    return lambda review, turns: llm_mod.answer(review, turns, cfg)
