import json
import re

import httpx
import pytest

from mirqab.production_run import MEASURED_PREFIX
from mirqab.sources.base import SourceError, UnsafeQueryError, query_all
from mirqab.sources.metabase import MEASURED_RUN_REFUSAL, MetabaseSource

KEY = "mb_SECRETKEY1234567890"


def make(handler) -> MetabaseSource:
    return MetabaseSource("https://metabase.example.com/", KEY, 7, transport=httpx.MockTransport(handler))


def dataset(cols, rows, status=202):
    return httpx.Response(status, json={"data": {"cols": [{"name": c} for c in cols], "rows": rows},
                                        "row_count": len(rows), "status": "completed"})


def test_success_maps_columns_and_sends_key_and_payload():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-api-key")
        seen["body"] = json.loads(request.content)
        return dataset(["a", "b"], [[1, "x"], [2, "y"]])

    rows = make(handler).query("SELECT 1 AS a, 'x' AS b")
    assert rows == [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]
    assert seen["url"] == "https://metabase.example.com/api/dataset"
    assert seen["key"] == KEY
    assert seen["body"] == {"database": 7, "type": "native", "native": {"query": "SELECT 1 AS a, 'x' AS b"}}


@pytest.mark.parametrize("status", [202, 400])
def test_database_error_raises_with_database_text_only(status):
    def handler(request):
        return httpx.Response(status, json={
            "status": "failed", "error": 'ERROR: relation "nope" does not exist\n  Position: 15',
            "stacktrace": ["clojure.lang...", "metabase.driver..."], "via": [{"type": "java.sql.SQLException"}],
        })

    with pytest.raises(SourceError) as exc:
        make(handler).query("SELECT * FROM nope")
    message = str(exc.value)
    assert message == 'query failed: ERROR: relation "nope" does not exist'
    assert "clojure" not in message and KEY not in message


def test_bad_api_key():
    with pytest.raises(SourceError, match="rejected the API key"):
        make(lambda r: httpx.Response(401, text="Unauthenticated")).query("SELECT 1")


def test_guard_runs_before_any_request():
    calls = []
    source = make(lambda r: calls.append(r) or dataset([], []))
    with pytest.raises(UnsafeQueryError):
        source.query("DELETE FROM t")
    assert calls == []


def test_the_production_run_is_refused_before_any_request_and_plain_explain_still_runs():
    calls = []
    source = make(lambda r: calls.append(json.loads(r.content)) or dataset(["QUERY PLAN"], [["[]"]]))
    with pytest.raises(UnsafeQueryError, match=re.escape(f"refusing to run EXPLAIN ANALYZE: {MEASURED_RUN_REFUSAL}")):
        source.query_measured(MEASURED_PREFIX + "SELECT 1", timeout_ms=1_000)
    assert calls == []
    assert source.query("EXPLAIN (FORMAT JSON) SELECT 1") == [{"QUERY PLAN": "[]"}]
    assert [c["native"]["query"] for c in calls] == ["EXPLAIN (FORMAT JSON) SELECT 1"]


def test_paging_past_2000_rows():
    total = 4500
    data = [[i, f"q{i}"] for i in range(total)]
    sent = []

    def handler(request):
        sql = json.loads(request.content)["native"]["query"]
        sent.append(sql)
        m = re.search(r"ORDER BY queryid LIMIT (\d+) OFFSET (\d+)$", sql)
        limit, offset = int(m.group(1)), int(m.group(2))
        assert limit == 2000
        return dataset(["queryid", "query"], data[offset:offset + limit])

    rows = query_all(make(handler), "/* mirqab:statements */ SELECT queryid, query FROM x", "queryid")
    assert len(rows) == total
    assert rows[-1] == {"queryid": total - 1, "query": f"q{total - 1}"}
    assert len(sent) == 3
    assert all(s.startswith("SELECT * FROM (\n/* mirqab:statements */") for s in sent)


def test_exact_multiple_of_page_size_stops_on_empty_page():
    data = [[i] for i in range(4000)]

    def handler(request):
        sql = json.loads(request.content)["native"]["query"]
        offset = int(re.search(r"OFFSET (\d+)$", sql).group(1))
        return dataset(["id"], data[offset:offset + 2000])

    assert len(query_all(make(handler), "SELECT id FROM x", "id")) == 4000


def test_paging_through_a_row_cap_below_the_page_size():
    total, cap = 2500, 1000
    data = [[i, f"q{i}"] for i in range(total)]
    offsets = []

    def handler(request):
        sql = json.loads(request.content)["native"]["query"]
        m = re.search(r"ORDER BY queryid LIMIT (\d+) OFFSET (\d+)$", sql)
        limit, offset = int(m.group(1)), int(m.group(2))
        offsets.append(offset)
        rows = data[offset:offset + limit]
        body = {"cols": [{"name": "queryid"}, {"name": "query"}], "rows": rows[:cap]}
        if len(rows) > cap:
            body["rows_truncated"] = cap
        return httpx.Response(202, json={"data": body, "row_count": len(body["rows"]), "status": "completed"})

    source = make(handler)
    rows = query_all(source, "/* mirqab:statements */ SELECT queryid, query FROM x", "queryid")
    assert [r["queryid"] for r in rows] == list(range(total))
    assert offsets == [0, 1000, 2000]
    assert source.last_truncated is False
