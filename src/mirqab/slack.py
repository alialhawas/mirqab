import json
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx

from mirqab.report_slack import SLACK_LIMIT, SlackReport, split_message

SLACK_API = "https://slack.com/api"
CREATE_APP_URL = "https://api.slack.com/apps?new_app=1&manifest_json="
POST_SCOPES = ("chat:write", "files:write")
LISTEN_SCOPES = ("files:read", "channels:history", "groups:history")
BOT_SCOPES = POST_SCOPES + LISTEN_SCOPES
FILE_SCOPE = "files:write"
HISTORY_SCOPES = ("channels:history", "groups:history")
MAX_PAGES = 50
PAGE_SIZE = 200

HINTS = {
    "not_in_channel": "invite the bot to the channel first (/invite @your-bot)",
    "channel_not_found": "check the channel id (it looks like C0123ABCD) or user id (U0123ABCD)",
    "invalid_auth": "the bot token is not valid",
    "not_authed": "no bot token was sent",
    "missing_scope": "the bot token needs the chat:write scope",
    "account_inactive": "the bot token belongs to a deactivated app or user",
}

ENABLE_ATTACHMENT = ("add the files:write bot scope under OAuth & Permissions in the Slack app, then reinstall the "
                     "app to the workspace")
WEBHOOK_NOT_ATTACHED = ("The slides and the HTML report were not attached: an incoming webhook cannot upload files. "
                        "To attach them, post with a bot token (method = \"bot\") that has the chat:write and "
                        "files:write scopes.")


class SlackError(Exception):
    """`code`: Slack's error code. `needed`: the scope a missing_scope error names. `retry_after`: seconds to wait
    after HTTP 429."""

    def __init__(self, message: str, code: str = "", needed: str = "", retry_after: float = 0.0):
        super().__init__(message)
        self.code = code
        self.needed = needed
        self.retry_after = retry_after


@dataclass
class Attachment:
    """A file to put in the summary's thread: the slides or the full HTML report."""
    filename: str
    content: bytes
    title: str = ""


@dataclass
class SendResult:
    """messages: chat messages posted. attached: the file names, in order, when the files went into the thread.
    note: why they did not, and how to change that. channel_id and ts: where the summary went (bot only)."""
    messages: int
    attached: list[str] = field(default_factory=list)
    note: str = ""
    channel_id: str = ""
    ts: str = ""


def not_attached_note(error: SlackError, short: bool = False) -> str:
    """Why the files were not attached. `short`: the details were not posted either; they are in the report file."""
    if error.code == "missing_scope":
        if short:
            return ("The slides and the HTML report were not attached: the bot token lacks the files:write scope. "
                    f"To attach them, {ENABLE_ATTACHMENT}.")
        return ("The slides and the HTML report were not attached: the bot token lacks the files:write scope, so "
                f"the details were posted as thread replies. To attach them, {ENABLE_ATTACHMENT}.")
    if short:
        return f"The slides and the HTML report were not attached ({error})."
    return f"The slides and the HTML report were not attached ({error}); the details were posted as thread replies."


class Messages(list):
    """Messages read page by page. `complete`: False when Slack had more after MAX_PAGES pages."""
    complete = True


@dataclass
class PageRead:
    """A message list being read. A rate limit leaves it unfinished, and the next read goes on from `cursor`."""
    data: dict
    messages: Messages = field(default_factory=Messages)
    seen: set = field(default_factory=set)
    cursor: str = ""
    pages: int = 0


class BotTransport:
    def __init__(self, token: str, channel: str, *, transport: httpx.BaseTransport | None = None,
                 base_url: str = SLACK_API):
        self.channel = channel
        self._client = httpx.Client(base_url=base_url, timeout=30, transport=transport,
                                    headers={"Authorization": f"Bearer {token}"})
        self._uploads = httpx.Client(timeout=60, transport=transport)
        self._unfinished: dict[tuple[str, str], PageRead] = {}

    def _call(self, method: str, what: str, *, json: dict | None = None, data: dict | None = None) -> dict:
        try:
            response = self._client.post(f"/{method}", json=json, data=data)
        except httpx.HTTPError as exc:
            raise SlackError(f"could not reach Slack: {type(exc).__name__}") from None
        if response.status_code == 429:
            wait = _retry_after(response.headers.get("Retry-After"))
            raise SlackError(f"Slack rate-limited the {what}; retry after {wait:g} s", code="ratelimited",
                             retry_after=wait)
        try:
            body = response.json()
        except ValueError:
            raise SlackError(f"Slack returned HTTP {response.status_code}") from None
        if not body.get("ok"):
            error = body.get("error", f"HTTP {response.status_code}")
            needed = body.get("needed") or ""
            hint = f"the bot token needs the {needed} scope" if error == "missing_scope" and needed \
                else HINTS.get(error)
            raise SlackError(f"Slack refused the {what}: {error}" + (f" ({hint})" if hint else ""), code=error,
                             needed=needed)
        return body

    def auth_test(self) -> dict:
        return self._call("auth.test", "token check")

    def _pages(self, method: str, what: str, data: dict) -> Messages:
        """Every page of a message list, each message once: Slack repeats a thread's first message on every page.
        After a rate limit the next call for the same list continues the read, with the `data` it began with."""
        key = (method, data.get("ts", ""))
        read = self._unfinished.pop(key, None) or PageRead(data)
        while read.pages < MAX_PAGES:
            try:
                body = self._call(method, what,
                                  data={**read.data, "cursor": read.cursor} if read.cursor else read.data)
            except SlackError as exc:
                if exc.code == "ratelimited" and read.cursor:
                    self._unfinished[key] = read
                raise
            read.pages += 1
            for m in body.get("messages") or []:
                if m.get("ts") not in read.seen:
                    read.seen.add(m.get("ts"))
                    read.messages.append(m)
            read.cursor = (body.get("response_metadata") or {}).get("next_cursor") or ""
            if not read.cursor:
                return read.messages
        read.messages.complete = False
        return read.messages

    def history(self, oldest: float, limit: int = PAGE_SIZE) -> Messages:
        """Top-level messages of the channel since `oldest` (a Unix time), newest first."""
        return self._pages("conversations.history", "channel history",
                           {"channel": self.channel, "oldest": f"{oldest:.6f}", "limit": str(limit)})

    def replies(self, ts: str, limit: int = PAGE_SIZE) -> Messages:
        """A thread, its first message first."""
        return self._pages("conversations.replies", "thread history",
                           {"channel": self.channel, "ts": ts, "limit": str(limit)})

    def thread_root(self, ts: str) -> dict | None:
        """A thread's first message, with its current reply_count and latest_reply; None when it was deleted."""
        try:
            body = self._call("conversations.replies", "thread history",
                              data={"channel": self.channel, "ts": ts, "limit": "1"})
        except SlackError as exc:
            if exc.code == "thread_not_found":
                return None
            raise
        return next((m for m in body.get("messages") or [] if m.get("ts") == ts), None)

    def download(self, url: str) -> bytes:
        """A file's bytes from its url_private (needs files:read). The bot token is sent only to Slack's own https
        hosts; httpx drops it on a redirect to another origin."""
        try:
            target = httpx.URL(url)
        except (httpx.InvalidURL, TypeError):
            raise SlackError("the report link is not a valid URL") from None
        host = (target.host or "").lower()
        if target.scheme != "https" or not (host == "slack.com" or host.endswith(".slack.com")):
            raise SlackError(f"refused to download the report from {target.scheme}://{host}: not a Slack file URL")
        try:
            response = self._client.get(target, follow_redirects=True)
        except httpx.HTTPError as exc:
            raise SlackError(f"could not download the report: {type(exc).__name__}") from None
        if response.status_code == 429:
            wait = _retry_after(response.headers.get("Retry-After"))
            raise SlackError(f"Slack rate-limited the download; retry after {wait:g} s", code="ratelimited",
                             retry_after=wait)
        if response.status_code != 200:
            raise SlackError(f"the report download returned HTTP {response.status_code}")
        return response.content

    def _post(self, text: str, thread_ts: str | None = None, *, blocks: list[dict] | None = None) -> dict:
        payload = {"channel": self.channel, "text": text, "mrkdwn": True, "unfurl_links": False,
                   "unfurl_media": False}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        if blocks:
            payload["blocks"] = blocks
        try:
            return self._call("chat.postMessage", "message", json=payload)
        except SlackError as exc:
            if not blocks or exc.code != "invalid_blocks":
                raise
            del payload["blocks"]
            return self._call("chat.postMessage", "message", json=payload)

    def post(self, text: str, thread_ts: str | None = None) -> str:
        return self._post(text, thread_ts).get("ts", "")

    def upload(self, attachment: Attachment) -> str:
        """Steps 1 and 2 of Slack's external upload: ask for an upload URL, then send the bytes to it. Returns the
        file id that `share` completes."""
        body = self._call("files.getUploadURLExternal", "file upload",
                          data={"filename": attachment.filename, "length": str(len(attachment.content))})
        url, file_id = body.get("upload_url"), body.get("file_id")
        if not url or not file_id:
            raise SlackError("Slack did not return an upload URL")
        try:
            response = self._uploads.post(url, content=attachment.content,
                                          headers={"Content-Type": "application/octet-stream"})
        except httpx.HTTPError as exc:
            raise SlackError(f"could not upload the report: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise SlackError(f"the report upload returned HTTP {response.status_code}")
        return file_id

    def share(self, files: list[tuple[str, str]], channel_id: str, thread_ts: str) -> None:
        """Step 3: complete the uploads, as (file id, title) in order, into the summary's thread in one call."""
        self._call("files.completeUploadExternal", "file upload",
                   json={"files": [{"id": file_id, "title": title} for file_id, title in files],
                         "channel_id": channel_id, "thread_ts": thread_ts})

    def send_report(self, report: SlackReport, attachments: list[Attachment] | None = None) -> SendResult:
        """Post the summary. With attachments, upload them, in order, into the summary's thread instead of posting
        the detail replies; when an upload is refused (for example without files:write), post the replies as before
        and say why in `note`. In the short style the replies are not posted: one reply holds `note`."""
        attachments = attachments or []
        file_ids, note = [], ""
        try:
            file_ids = [self.upload(a) for a in attachments]
        except SlackError as exc:
            file_ids, note = [], not_attached_note(exc, report.short)
        if not file_ids:
            messages = report.thread_messages()
            if report.short and note:
                messages.append(f"_{note}_")
            first = self._post(messages[0], blocks=report.blocks)
            ts, channel_id = first.get("ts", ""), first.get("channel") or self.channel
            for text in messages[1:]:
                self.post(text, thread_ts=ts)
            return SendResult(len(messages), note=note, channel_id=channel_id, ts=ts)
        parts = split_message(report.summary_message(attached=True))
        first = self._post(parts[0], blocks=report.attached_blocks())
        ts, channel_id = first.get("ts", ""), first.get("channel") or self.channel
        for text in parts[1:]:
            self.post(text, thread_ts=ts)
        sent = len(parts)
        try:
            self.share([(file_id, a.title or a.filename) for file_id, a in zip(file_ids, attachments, strict=True)],
                       channel_id, ts)
        except SlackError as exc:
            if report.short:
                note = not_attached_note(exc, short=True)
                self.post(f"_{note}_", thread_ts=ts)
                return SendResult(sent + 1, note=note, channel_id=channel_id, ts=ts)
            replies = [f"_The slides and the full report could not be attached ({exc}); the details follow._",
                       *report.detail_messages()]
            for text in replies:
                self.post(text, thread_ts=ts)
            return SendResult(sent + len(replies), note=f"The slides and the HTML report were not attached ({exc}); "
                                                        "the details were posted as thread replies.",
                              channel_id=channel_id, ts=ts)
        return SendResult(sent, attached=[a.filename for a in attachments], channel_id=channel_id, ts=ts)

    def close(self) -> None:
        self._client.close()
        self._uploads.close()


class WebhookTransport:
    def __init__(self, url: str, *, transport: httpx.BaseTransport | None = None):
        self.url = url
        self._client = httpx.Client(timeout=30, transport=transport)

    def post(self, text: str, *, blocks: list[dict] | None = None) -> None:
        if len(text) > SLACK_LIMIT:
            raise SlackError("message longer than the Slack limit")
        payload = {"text": text, "mrkdwn": True}
        if blocks:
            payload["blocks"] = blocks
        try:
            response = self._client.post(self.url, json=payload)
        except httpx.HTTPError as exc:
            raise SlackError(f"could not reach the Slack webhook: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise SlackError(f"Slack webhook returned HTTP {response.status_code}: {response.text[:100]}")

    def send_report(self, report: SlackReport, report_path: str | None = None) -> SendResult:
        self.post(report.webhook_message(report_path), blocks=report.webhook_blocks(report_path))
        return SendResult(1, note=WEBHOOK_NOT_ATTACHED)

    def close(self) -> None:
        self._client.close()


def _retry_after(value: str | None) -> float:
    try:
        return max(1.0, float(value or 1))
    except ValueError:
        return 1.0


def app_manifest(name: str = "Mirqab") -> dict:
    return {
        "_metadata": {"major_version": 2, "minor_version": 1},
        "display_information": {"name": name,
                                "description": "Posts a read-only PostgreSQL performance review and answers "
                                               "questions about it in its thread."},
        "features": {"bot_user": {"display_name": name, "always_online": False}},
        "oauth_config": {"scopes": {"bot": list(BOT_SCOPES)}},
        "settings": {"org_deploy_enabled": False, "socket_mode_enabled": False, "token_rotation_enabled": False},
    }


def create_app_url(manifest: dict | None = None) -> str:
    text = json.dumps(manifest or app_manifest(), separators=(",", ":"))
    return CREATE_APP_URL + quote(text, safe="")


@dataclass
class TokenCheck:
    team: str
    bot: str
    scopes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def missing_listen_scopes(scopes: list[str]) -> list[str]:
    """The scopes `mirqab listen` needs that the token lacks: files:read, and channels:history or groups:history."""
    missing = [] if "files:read" in scopes else ["files:read"]
    if not any(s in scopes for s in HISTORY_SCOPES):
        missing.append("channels:history (public channel) or groups:history (private channel)")
    return missing


def check_token(token: str, *, transport: httpx.BaseTransport | None = None, base_url: str = SLACK_API) -> TokenCheck:
    try:
        with httpx.Client(base_url=base_url, timeout=30, transport=transport,
                          headers={"Authorization": f"Bearer {token}"}) as client:
            response = client.post("/auth.test")
    except httpx.HTTPError as exc:
        raise SlackError(f"could not reach Slack: {type(exc).__name__}") from None
    try:
        body = response.json()
    except ValueError:
        raise SlackError(f"Slack returned HTTP {response.status_code}") from None
    if not body.get("ok"):
        error = body.get("error", f"HTTP {response.status_code}")
        hint = HINTS.get(error)
        raise SlackError(f"Slack rejected the token: {error}" + (f" ({hint})" if hint else ""))
    scopes = [s.strip() for s in response.headers.get("x-oauth-scopes", "").split(",") if s.strip()]
    warnings = []
    if token.startswith("xoxp-"):
        warnings.append("This is a user token (xoxp-), not a bot token (xoxb-). Messages would be posted as you.")
    extra = sorted(set(scopes) - set(BOT_SCOPES))
    if extra:
        noun = "scope" if len(extra) == 1 else "scopes"
        warnings.append(f"The token has {len(extra)} more {noun} than Mirqab needs ({', '.join(extra)}). "
                        "Mirqab needs chat:write and files:write to post, and files:read with channels:history or "
                        "groups:history to answer in Slack.")
    if scopes and FILE_SCOPE not in scopes:
        warnings.append("The token lacks files:write, so the slides and the HTML report cannot be attached to the "
                        "summary's thread. To attach them, "
                        f"{ENABLE_ATTACHMENT}.")
    notes = []
    if scopes and (missing := missing_listen_scopes(scopes)):
        notes.append(f"To answer questions in Slack with `mirqab listen` (optional), the token also needs "
                     f"{' and '.join(missing)}. Add them under OAuth & Permissions, then reinstall the app.")
    return TokenCheck(team=str(body.get("team") or ""), bot=str(body.get("user") or ""), scopes=scopes,
                      warnings=warnings, notes=notes)
