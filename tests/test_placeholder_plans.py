import copy
import json
import re

import httpx
from fakes import NOW, PRESENCE_UPDATE, FakeSource, demo_explains, demo_responses, plan_fixture
from test_classify import run, stmt

from mirqab import collect
from mirqab.analyze.params import substitute_params
from mirqab.analyze.plans import build_tree, limit_sorts, normalize_plan, plan_shape, repeated_lookups
from mirqab.config import Config
from mirqab.models import PLACEHOLDER_PLAN, PlanResult, ServerInfo
from mirqab.pipeline import build_review
from mirqab.sources.base import SourceError
from mirqab.sources.metabase import MetabaseSource
from mirqab.sqllex import mask_sql
from mirqab.state import StateStore

DOLLAR_PARAM = re.compile(r"(?<![\w$])\$\d")


def info(version_num=170002) -> ServerInfo:
    return ServerInfo(version_num=version_num, version="17.2", database="shop", reader="mirqab", has_pss=True)


def placeholder_plan() -> PlanResult:
    return PlanResult(plan=normalize_plan(plan_fixture("presence_update_placeholders.json")),
                      method=PLACEHOLDER_PLAN)


def test_real_placeholder_plan_classifies_like_the_generic_plan():
    s = stmt(PRESENCE_UPDATE, 83_000, 36.0, 507)
    d = run(PRESENCE_UPDATE, s, placeholder_plan())
    assert d.code == "index_then_filter"
    assert 'ON "CheckoutSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in d.candidate_index
    assert "InitPlan" not in d.explanation and "col1" not in d.explanation
    assert '"ConnectionId" = a parameter' in d.explanation


def test_plan_shape_ignores_parameter_initplans():
    shape = plan_shape(build_tree(placeholder_plan().plan))
    assert shape == ["ModifyTable on CheckoutSessions", "Bitmap Heap Scan on CheckoutSessions",
                     "Bitmap Index Scan using IX_CheckoutSessions_ConnectionId"]


def test_initplan_results_are_not_repeated_subqueries():
    assert repeated_lookups(build_tree(placeholder_plan().plan)) is None


def test_repeated_lookup_matches_across_different_initplan_numbers():
    data = normalize_plan(plan_fixture("orders_repeated_subplans.json"))
    for i, sub in enumerate(data["Plans"], start=1):
        sub["Plans"][0]["Index Cond"] = f"(order_id = (InitPlan {i}).col1)"
    data["Plans"] += [{"Node Type": "Result", "Parent Relationship": "InitPlan", "Subplan Name": f"InitPlan {i}"}
                      for i in (1, 2, 3)]
    found = repeated_lookups(build_tree(data))
    assert found is not None and found[0] == 3


def test_sort_under_limit_found_when_an_initplan_comes_first():
    data = normalize_plan(plan_fixture("events_sort_limit.json"))
    data["Plans"].insert(0, {"Node Type": "Result", "Parent Relationship": "InitPlan", "Subplan Name": "InitPlan 1"})
    assert len(limit_sorts(build_tree(data))) == 1


def test_planner_substitutes_when_the_source_cannot_send_parameters():
    source = FakeSource({}, [('"CheckoutSessions" AS u SET', plan_fixture("presence_update_placeholders.json"))],
                        supports_generic_plan=False)
    types = {("CheckoutSessions", "ConnectionId"): "text", ("CheckoutSessions", "EndReason"): "text",
             ("CheckoutSessions", "DisconnectedAt"): "timestamp without time zone"}
    result = collect.plan_statement(source, info(), PRESENCE_UPDATE, types, 1.0)
    assert result.plan is not None and result.method == PLACEHOLDER_PLAN
    assert source.queries[0].startswith("EXPLAIN (FORMAT JSON) UPDATE")
    assert "GENERIC_PLAN" not in source.queries[0]
    assert not DOLLAR_PARAM.search(mask_sql(source.queries[0]))


def test_substitution_is_used_on_old_servers_even_for_direct_connections():
    source = FakeSource({}, [("FROM t", plan_fixture("users_pk.json"))])
    result = collect.plan_statement(source, info(150004), "SELECT * FROM t WHERE id = $1", {("t", "id"): "int"})
    assert result.method == PLACEHOLDER_PLAN
    assert source.queries == ["EXPLAIN (FORMAT JSON) SELECT * FROM t WHERE id = (SELECT NULL::int)"]


def test_a_domain_column_keeps_its_declared_type_in_a_placeholder():
    columns = [("id", "bigint", None), ("status", "order_status", "text")]
    rows = [{"schema": "public", "table_name": "orders", "position": i, "column_name": c, "data_type": t,
             "base_type": b} for i, (c, t, b) in enumerate(columns)]
    types = collect.columns(FakeSource({"columns": rows}), ["orders"])
    assert types == {("orders", "id"): "bigint", ("orders", "status"): "order_status"}
    assert types[("orders", "status")].base == "text"
    sub = substitute_params("SELECT id FROM orders WHERE status = $1", types)
    assert sub.sql == "SELECT id FROM orders WHERE status = (SELECT NULL::order_status)"


def test_permission_fallback_to_select_also_substitutes():
    source = FakeSource({}, [("EXPLAIN (FORMAT JSON) UPDATE", SourceError("permission denied for table T")),
                             ("SELECT 1 FROM", plan_fixture("users_pk.json"))], supports_generic_plan=False)
    sql = 'UPDATE "T" AS t SET "A" = $1 WHERE t."Id" = $2'
    result = collect.plan_statement(source, info(), sql, {("T", "A"): "text", ("T", "Id"): "uuid"})
    assert result.plan is not None
    assert "equivalent SELECT" in result.note
    assert source.queries[-1] == 'EXPLAIN (FORMAT JSON) SELECT 1 FROM "T" AS t WHERE t."Id" = (SELECT NULL::uuid)'


def test_untyped_parameter_failure_is_reported():
    source = FakeSource({}, [("FROM t", SourceError("operator does not exist: uuid = text"))],
                        supports_generic_plan=False)
    result = collect.plan_statement(source, info(), "SELECT * FROM t WHERE f(id) = $1", {})
    assert result.plan is None
    assert result.error.startswith("could not infer the type of $1")


def test_metabase_refuses_dollar_parameters_before_sending():
    sent = []
    source = MetabaseSource("https://mb", "key", 1, transport=httpx.MockTransport(lambda r: sent.append(r)))
    try:
        source.query("EXPLAIN (FORMAT JSON) SELECT * FROM t WHERE id = $1")
    except SourceError as exc:
        assert "$n" in str(exc)
    else:
        raise AssertionError("expected a SourceError")
    assert sent == []


def _jsonable(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def test_metabase_pipeline_never_sends_dollar_parameters_and_still_plans():
    fake = FakeSource(demo_responses(NOW), demo_explains())
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sql = json.loads(request.content)["native"]["query"]
        sent.append(sql)
        try:
            rows = fake._execute(sql)
        except SourceError as exc:
            return httpx.Response(202, json={"status": "failed", "error": f"ERROR: {exc}"})
        if sql.startswith("EXPLAIN"):
            rows = [{"QUERY PLAN": json.dumps(copy.deepcopy(r["QUERY PLAN"]))} for r in rows]
        cols = list(rows[0]) if rows else []
        return httpx.Response(202, json={"data": {"cols": [{"name": c} for c in cols],
                                                  "rows": [[_jsonable(r[c]) for c in cols] for r in rows]}})

    source = MetabaseSource("https://mb.example.com", "mb_key_123456789", 2, transport=httpx.MockTransport(handler))
    review = build_review(source, Config(source_type="metabase"), StateStore(":memory:"))
    explains = [s for s in sent if s.startswith("EXPLAIN")]
    assert explains and all(s.startswith("EXPLAIN (FORMAT JSON) ") for s in explains)
    assert not [s for s in sent if DOLLAR_PARAM.search(mask_sql(s))]
    assert any("/* mirqab:columns */" in s for s in sent)
    top = review.findings[0]
    assert top.diagnosis == "index_then_filter"
    assert top.plan_note == PLACEHOLDER_PLAN
    assert 'WHERE "DisconnectedAt" IS NULL' in top.candidate_index
    assert any("placeholder values" in n for n in review.notes)
