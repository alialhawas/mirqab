import httpx

from dbreview.report_slack import SLACK_LIMIT, SlackReport

SLACK_API = "https://slack.com/api"

HINTS = {
    "not_in_channel": "invite the bot to the channel first (/invite @your-bot)",
    "channel_not_found": "check the channel id (it looks like C0123ABCD) or user id (U0123ABCD)",
    "invalid_auth": "the bot token is not valid",
    "not_authed": "no bot token was sent",
    "missing_scope": "the bot token needs the chat:write scope",
    "account_inactive": "the bot token belongs to a deactivated app or user",
}


class SlackError(Exception):
    pass


class BotTransport:
    def __init__(self, token: str, channel: str, *, transport: httpx.BaseTransport | None = None,
                 base_url: str = SLACK_API):
        self.channel = channel
        self._client = httpx.Client(base_url=base_url, timeout=30, transport=transport,
                                    headers={"Authorization": f"Bearer {token}"})

    def post(self, text: str, thread_ts: str | None = None) -> str:
        payload = {"channel": self.channel, "text": text, "mrkdwn": True, "unfurl_links": False,
                   "unfurl_media": False}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        try:
            response = self._client.post("/chat.postMessage", json=payload)
        except httpx.HTTPError as exc:
            raise SlackError(f"could not reach Slack: {type(exc).__name__}") from None
        try:
            body = response.json()
        except ValueError:
            raise SlackError(f"Slack returned HTTP {response.status_code}") from None
        if not body.get("ok"):
            error = body.get("error", f"HTTP {response.status_code}")
            hint = HINTS.get(error)
            raise SlackError(f"Slack refused the message: {error}" + (f" ({hint})" if hint else ""))
        return body.get("ts", "")

    def send_report(self, report: SlackReport) -> int:
        messages = report.thread_messages()
        ts = self.post(messages[0])
        for text in messages[1:]:
            self.post(text, thread_ts=ts)
        return len(messages)

    def close(self) -> None:
        self._client.close()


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

    def send_report(self, report: SlackReport, report_path: str | None = None) -> int:
        self.post(report.webhook_message(report_path))
        return 1

    def close(self) -> None:
        self._client.close()
