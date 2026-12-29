import copy
import json

import httpx
import httpx2
import pytest
from fakes import demo_source

from mirqab import llm
from mirqab.analyze.sqltext import extract_caller
from mirqab.config import Config
from mirqab.models import Explanation, Followup, LlmExplanations, StatementRef
from mirqab.pipeline import build_review
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import SLACK_LIMIT, render_slack
from mirqab.state import StateStore

KEY = "sk-ant-test-0000000000"


@pytest.fixture(autouse=True)
def no_retries(monkeypatch):
    monkeypatch.setattr(llm, "MAX_RETRIES", 0)


@pytest.fixture(scope="module")
def review():
    return build_review(demo_source(), Config(source_type="postgres", postgres_dsn="x"), StateStore(":memory:"))


def answer(review, **overrides) -> dict:
    findings = [{"id": f.rank, "what_it_does": f"Statement {f.rank} reads data.",
                 "why_slow": "It reads many blocks per call.", "what_to_try": "Test the candidate on a copy.",
                 "watch_out": "Writes to the table get a little slower."} for f in review.findings]
    return {"overview": "Two statements take most of the database time.", "findings": findings} | overrides


def message(text: str, stop_reason: str = "end_turn") -> dict:
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}] if text else [], "stop_reason": stop_reason,
            "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 10}}


def anthropic_run(review, handler, cfg=None):
    cfg = cfg or Config(llm_provider="anthropic", llm_api_key=KEY)
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    return llm.explain(review, cfg, http_client=client)


def test_evidence_has_the_facts_the_report_shows(review):
    data = llm.evidence(review)
    assert data["finding_count"] == len(review.findings)
    assert len(data["findings"]) <= llm.MAX_FINDINGS
    first = data["findings"][0]
    assert first["id"] == 1 and first["diagnosis"] == "index_then_filter"
    assert first["statement"].startswith('UPDATE "CheckoutSessions"')
    assert 'WHERE "DisconnectedAt" IS NULL' in first["candidate_index"]
    table = first["tables"][0]
    assert table["name"] == "CheckoutSessions" and table["rows"] == 3_100_000
    assert "IX_CheckoutSessions_ConnectionId (ConnectionId)" in table["existing_indexes"]
    assert first["candidate_consequences"]["other_statements_writing_the_table"]
    assert data["index_hygiene"]["unused_indexes"] == len(review.hygiene.unused)


COMMENTED = {
    "leading": "/* user_email='jane@corp.com',session='abc' */ SELECT a FROM t WHERE b = $1",
    "leading line": "-- jane@corp.com\nSELECT a FROM t WHERE b = $1",
    "trailing": "SELECT a FROM t WHERE b = $1 /* user_email='jane@corp.com' */",
    "trailing line": "SELECT a FROM t WHERE b = $1 -- jane@corp.com",
    "inline": "SELECT a /* jane@corp.com */ FROM t -- jane@corp.com\nWHERE b = $1",
    "nested": "SELECT a /* x /* y */ jane@corp.com */ FROM t WHERE b = $1",
}


def with_statement(review, query):
    changed = copy.deepcopy(review)
    f = changed.findings[0]
    f.statement.query, f.caller, f.kind, f.tables = query, extract_caller(query), "SELECT", ["t"]
    return changed


@pytest.mark.parametrize("query", COMMENTED.values(), ids=COMMENTED)
def test_comments_of_a_statement_are_not_sent(review, query):
    changed = with_statement(review, query)
    assert "jane@corp.com" not in llm.user_message(changed)
    assert "jane@corp.com" not in llm.answer_system(changed)
    first = llm.evidence(changed)["findings"][0]
    assert first["statement"] == "SELECT a FROM t WHERE b = $1"
    assert first["label"] == "SELECT on t"


def test_comment_markers_inside_literals_are_kept(review):
    query = """SELECT '--a', '/* b */', E'it\\'s -- c', "d--e", $$ /* f */ $$ FROM t"""
    assert llm.evidence(with_statement(review, query))["findings"][0]["statement"] == query


@pytest.mark.parametrize("label, sent", [
    ("jane@corp.com", False),
    ("user_email=jane@corp.com session=abc", False),
    ("route=/orders jane@corp.com", False),
    ("SELECT on orders; jane@corp.com", False),
    ("route=/api/orders controller=orders action=index", True),
    ("SELECT on orders, public.order_items", True),
])
def test_labels_of_other_statements_carry_no_comment_text(review, label, sent):
    changed = copy.deepcopy(review)
    changed.findings[0].consequences.readers = [StatementRef(label, "SELECT", 10.0, 1.0)]
    changed.followups = [Followup(label=label, queryid="1", rolname="app", previous_rank=1,
                                  previous_review_at=changed.generated_at, status="open", tables=["orders"])]
    data = llm.evidence(changed)
    labels = [data["findings"][0]["candidate_consequences"]["other_statements_reading_the_table"][0]["statement"],
              data["since_last_review"][0]["statement"]]
    if sent:
        assert labels == [label, label]
    else:
        assert "jane@corp.com" not in json.dumps(data)
        assert all(labels)


def test_anthropic_request_is_exactly_as_documented(review):
    seen = {}

    def handler(request: httpx2.Request):
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx2.Response(200, json=message(json.dumps(answer(review))))

    result, reason = anthropic_run(review, handler)
    assert reason == ""
    body = seen["body"]
    assert seen["path"] == "/v1/messages"
    assert KEY in (seen["headers"].get("x-api-key"), seen["headers"].get("authorization", "").removeprefix("Bearer "))
    assert "server-side-fallback-2026-07-01" in seen["headers"]["anthropic-beta"]
    assert body["model"] == "claude-opus-5-5"
    assert body["max_tokens"] == 16000
    assert body["fallbacks"] == "default"
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    schema = body["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False and schema["required"] == ["overview", "findings"]
    assert schema["properties"]["findings"]["items"]["additionalProperties"] is False
    assert "Do not write CREATE INDEX" in body["system"]
    assert [m["role"] for m in body["messages"]] == ["user"]
    for forbidden in ("thinking", "temperature", "top_p", "top_k", "budget_tokens", "cache_control"):
        assert forbidden not in body
    assert result.model == "claude-opus-5-5"
    assert result.overview.startswith("Two statements")
    assert set(result.findings) == {f.rank for f in review.findings}


def test_anthropic_without_a_key_uses_the_sdk_default(monkeypatch, review):
    import anthropic

    made = {}

    class Fake:
        def __init__(self, **kwargs):
            made.update(kwargs)

    monkeypatch.setattr(anthropic, "Anthropic", Fake)
    llm.anthropic_client(Config(llm_provider="anthropic"))
    assert "api_key" not in made
    llm.anthropic_client(Config(llm_provider="anthropic", llm_api_key=KEY))
    assert made["api_key"] == KEY


@pytest.mark.parametrize("status, error_type, expected", [
    (401, "authentication_error", "rejected (HTTP 401)"),
    (403, "permission_error", "HTTP 403"),
    (404, "not_found_error", "model claude-opus-5-5 was not found"),
    (429, "rate_limit_error", "HTTP 429"),
    (400, "invalid_request_error", "HTTP 400"),
])
def test_anthropic_errors_become_one_plain_reason(review, status, error_type, expected):
    def handler(request):
        return httpx2.Response(status, json={"type": "error", "error": {"type": error_type, "message": "x"}})

    result, reason = anthropic_run(review, handler)
    assert result is None
    assert expected in reason
    assert KEY not in reason


def test_anthropic_connection_error(review):
    def handler(request):
        raise httpx2.ConnectError("refused")

    result, reason = anthropic_run(review, handler)
    assert result is None and reason == "could not reach the Anthropic API"


def test_anthropic_without_any_credentials(review, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    result, reason = anthropic_run(review, lambda r: httpx2.Response(500), Config(llm_provider="anthropic"))
    assert result is None and "no Anthropic API key was found" in reason


@pytest.mark.parametrize("stop_reason, expected", [("refusal", "declined"), ("max_tokens", "cut off")])
def test_anthropic_stop_reasons_skip(review, stop_reason, expected):
    result, reason = anthropic_run(review, lambda r: httpx2.Response(200, json=message("", stop_reason)))
    assert result is None and expected in reason


def test_anthropic_invalid_json(review):
    result, reason = anthropic_run(review, lambda r: httpx2.Response(200, json=message("not json")))
    assert result is None and reason == "the answer was not valid JSON"


def test_index_ddl_and_unknown_ids_are_discarded(review):
    data = answer(review)
    data["findings"][0]["what_to_try"] = "Run create  index on orders (customer_id)."
    data["findings"][1]["watch_out"] = "DROP INDEX orders_legacy_ref_idx first."
    data["findings"].append({"id": 99, "what_it_does": "a", "why_slow": "b", "what_to_try": "c", "watch_out": "d"})
    result = llm.parse_answer(json.dumps(data), review, "m")
    assert 1 not in result.findings and 2 not in result.findings and 99 not in result.findings
    assert 3 in result.findings


def test_overview_with_index_ddl_is_dropped(review):
    data = answer(review, overview="CREATE INDEX now.")
    result = llm.parse_answer(json.dumps(data), review, "m")
    assert result.overview == "" and result.findings


def openai_cfg(**kw) -> Config:
    return Config(llm_provider="openai", llm_model="local-model", llm_base_url="http://llm.local/v1", **kw)


def test_openai_compatible_request_and_answer(review):
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"model": "local-model", "choices": [
            {"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(answer(review))}}]})

    result, reason = llm.explain(review, openai_cfg(llm_api_key="sk-test"), transport=httpx.MockTransport(handler))
    assert reason == ""
    assert seen["url"] == "http://llm.local/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-test"
    assert seen["body"]["response_format"] == {"type": "json_object"}
    assert seen["body"]["model"] == "local-model"
    assert '"additionalProperties": false' in seen["body"]["messages"][0]["content"]
    assert result.model == "local-model" and result.findings


def test_openai_without_key_sends_no_authorization(review):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    result, reason = llm.explain(review, openai_cfg(), transport=httpx.MockTransport(handler))
    assert seen["auth"] is None
    assert result is None and reason == "the answer did not have the expected shape"


@pytest.mark.parametrize("response, expected", [
    (httpx.Response(401, json={}), "rejected (HTTP 401)"),
    (httpx.Response(429, json={}), "HTTP 429"),
    (httpx.Response(200, text="<html>"), "did not return JSON"),
    (httpx.Response(200, json={"choices": [{"message": {"content": "{oops"}}]}), "not valid JSON"),
    (httpx.Response(200, json={"choices": [{"message": {"refusal": "no"}}]}), "declined"),
])
def test_openai_failures(review, response, expected):
    result, reason = llm.explain(review, openai_cfg(), transport=httpx.MockTransport(lambda r: response))
    assert result is None and expected in reason


def test_openai_timeout(review):
    def handler(request):
        raise httpx.ReadTimeout("slow")

    result, reason = llm.explain(review, openai_cfg(), transport=httpx.MockTransport(handler))
    assert result is None and "did not answer in time" in reason


def test_ping_reports_success_and_failure():
    ok = httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]}))
    assert llm.ping(openai_cfg(), transport=ok) == ""
    bad = httpx.MockTransport(lambda r: httpx.Response(401, json={}))
    assert "HTTP 401" in llm.ping(openai_cfg(), transport=bad)
    client = httpx2.Client(transport=httpx2.MockTransport(lambda r: httpx2.Response(200, json=message("OK"))))
    assert llm.ping(Config(llm_provider="anthropic", llm_api_key=KEY), http_client=client) == ""


def with_llm(review) -> LlmExplanations:
    text = Explanation("It closes a session.", "It reads 507 blocks per call.", "Test the candidate on a copy.",
                       "Writes to the table get slower.")
    return LlmExplanations(model="claude-opus-5-5", overview="One statement takes 46% of the time.",
                           findings={1: text})


def test_reports_show_llm_text_first_and_keep_the_measurements(review):
    review.llm = with_llm(review)
    try:
        markdown = render_markdown(review)
        slack = render_slack(review)
    finally:
        review.llm = None
    assert markdown.index("## Overview") < markdown.index("## Summary")
    section = markdown[markdown.index("### 1. "):markdown.index("### 2. ")]
    assert section.index("**In plain words:**") < section.index("- Diagnosis:")
    assert "- Why it costs time: It reads 507 blocks per call." in section
    assert "Suggested index (candidate — test before applying)" in section
    assert "Explanations written by claude-opus-5-5 from the measurements shown. Verify before acting." in markdown
    assert "One statement takes 46% of the time." not in slack.summary
    assert "Explanations written by" not in slack.summary
    assert "\n*Overview*\nOne statement takes 46% of the time.\n" in slack.details[0]
    assert slack.details[0].endswith("\n_Explanations written by claude-opus-5-5 from the measurements shown. "
                                     "Verify before acting._")
    first = slack.details[1]
    assert first.index("*In plain words*") < first.index("*What is wrong*")
    assert first.index("> *") < first.index("*In plain words*") < first.index("of database time (")
    assert "• *Why it costs time:* It reads 507 blocks per call." in first
    assert "*What to try* · candidate" in first
    assert "In plain words" not in slack.details[2]
    assert all(len(m) <= SLACK_LIMIT for m in slack.thread_messages())
