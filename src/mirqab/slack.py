import json
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx

from mirqab.report_slack import SLACK_LIMIT, SlackReport, split_message

SLACK_API = "https://slack.com/api"
CREATE_APP_URL = "https://api.slack.com/apps?new_app=1&manifest_json="
BOT_SCOPES = ("chat:write", "files:write")
FILE_SCOPE = "files:write"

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
    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


@dataclass
class Attachment:
    """A file to put in the summary's thread: the slides or the full HTML report."""
    filename: str
    content: bytes
    title: str = ""


@dataclass
class SendResult:
    """messages: chat messages posted. attached: the file names, in order, when the files went into the thread.
    note: why they did not, and how to change that."""
    messages: int
    attached: list[str] = field(default_factory=list)
    note: str = ""


def not_attached_note(error: SlackError) -> str:
    if error.code == "missing_scope":
        return ("The slides and the HTML report were not attached: the bot token lacks the files:write scope, so "
                f"the details were posted as thread replies. To attach them, {ENABLE_ATTACHMENT}.")
    return f"The slides and the HTML report were not attached ({error}); the details were posted as thread replies."


class BotTransport:
    def __init__(self, token: str, channel: str, *, transport: httpx.BaseTransport | None = None,
                 base_url: str = SLACK_API):
        self.channel = channel
        self._client = httpx.Client(base_url=base_url, timeout=30, transport=transport,
                                    headers={"Authorization": f"Bearer {token}"})
        self._uploads = httpx.Client(timeout=60, transport=transport)

    def _call(self, method: str, what: str, *, json: dict | None = None, data: dict | None = None) -> dict:
        try:
            response = self._client.post(f"/{method}", json=json, data=data)
        except httpx.HTTPError as exc:
            raise SlackError(f"could not reach Slack: {type(exc).__name__}") from None
        try:
            body = response.json()
        except ValueError:
            raise SlackError(f"Slack returned HTTP {response.status_code}") from None
        if not body.get("ok"):
            error = body.get("error", f"HTTP {response.status_code}")
            needed = body.get("needed")
            hint = f"the bot token needs the {needed} scope" if error == "missing_scope" and needed \
                else HINTS.get(error)
            raise SlackError(f"Slack refused the {what}: {error}" + (f" ({hint})" if hint else ""), code=error)
        return body

    def _post(self, text: str, thread_ts: str | None = None) -> dict:
        payload = {"channel": self.channel, "text": text, "mrkdwn": True, "unfurl_links": False,
                   "unfurl_media": False}
        if thread_ts:
            payload["thread_ts"] = thread_ts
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
        and say why in `note`."""
        attachments = attachments or []
        file_ids, note = [], ""
        try:
            file_ids = [self.upload(a) for a in attachments]
        except SlackError as exc:
            file_ids, note = [], not_attached_note(exc)
        if not file_ids:
            messages = report.thread_messages()
            ts = self.post(messages[0])
            for text in messages[1:]:
                self.post(text, thread_ts=ts)
            return SendResult(len(messages), note=note)
        parts = split_message(report.summary_message(attached=True))
        first = self._post(parts[0])
        ts, channel_id = first.get("ts", ""), first.get("channel") or self.channel
        for text in parts[1:]:
            self.post(text, thread_ts=ts)
        sent = len(parts)
        try:
            self.share([(file_id, a.title or a.filename) for file_id, a in zip(file_ids, attachments, strict=True)],
                       channel_id, ts)
        except SlackError as exc:
            replies = [f"_The slides and the full report could not be attached ({exc}); the details follow._",
                       *report.detail_messages()]
            for text in replies:
                self.post(text, thread_ts=ts)
            return SendResult(sent + len(replies), note=f"The slides and the HTML report were not attached ({exc}); "
                                                        "the details were posted as thread replies.")
        return SendResult(sent, attached=[a.filename for a in attachments])

    def close(self) -> None:
        self._client.close()
        self._uploads.close()


class WebhookTransport:
    def __init__(self, url: str, *, transport: httpx.BaseTransport | None = None):
        self.url = url
        self._client = httpx.Client(timeout=30, transport=transport)

    def post(self, text: str) -> None:
        if len(text) > SLACK_LIMIT:
            raise SlackError("message longer than the Slack limit")
        try:
            response = self._client.post(self.url, json={"text": text, "mrkdwn": True})
        except httpx.HTTPError as exc:
            raise SlackError(f"could not reach the Slack webhook: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise SlackError(f"Slack webhook returned HTTP {response.status_code}: {response.text[:100]}")

    def send_report(self, report: SlackReport, report_path: str | None = None) -> SendResult:
        self.post(report.webhook_message(report_path))
        return SendResult(1, note=WEBHOOK_NOT_ATTACHED)

    def close(self) -> None:
        self._client.close()


def app_manifest(name: str = "Mirqab") -> dict:
    return {
        "_metadata": {"major_version": 2, "minor_version": 1},
        "display_information": {"name": name,
                                "description": "Posts a read-only PostgreSQL performance review every two weeks."},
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
                        "Mirqab only needs chat:write and files:write.")
    if scopes and FILE_SCOPE not in scopes:
        warnings.append("The token lacks files:write, so the slides and the HTML report cannot be attached to the "
                        "summary's thread and the details are posted as thread replies instead. To attach them, "
                        f"{ENABLE_ATTACHMENT}.")
    return TokenCheck(team=str(body.get("team") or ""), bot=str(body.get("user") or ""), scopes=scopes,
                      warnings=warnings)
