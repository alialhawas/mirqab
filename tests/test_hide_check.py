import json
from datetime import UTC, datetime

import pytest
from fakes import FakeHypopg, demo_source, hypopg_row
from typer.testing import CliRunner

from mirqab import cli, export
from mirqab import hide_check as D
from mirqab import hypothetical as H
from mirqab.collect import PlanResult
from mirqab.config import Config
from mirqab.models import (
    HIDE_KEEP,
    HIDE_NOT_RUN,
    HIDE_NOT_USED,
    HIDE_SAFE,
    HIDE_UNTESTED,
    NOT_PLANNED,
    SEQ_SCAN,
    SLOWER,
    SWITCHES,
    UNPROVEN,
    HiddenStatement,
    HideCheck,
    Hygiene,
    HypopgSummary,
    IndexInfo,
    PeriodStatement,
    Review,
    ServerInfo,
    TableInfo,
    UnusedIndex,
)
from mirqab.pipeline import build_review
from mirqab.report_markdown import hide_check_text, render_markdown
from mirqab.report_slack import index_bullets, render_slack
from mirqab.sources.base import SourceError, UnsafeQueryError, check_read_only
from mirqab.state import StateStore

NEEDLE = '"UserId" = $1 AND "DisconnectedAt"'
DUPLICATE = "IX_UserPresenceSessions_UserId"


def review_with(hypopg: FakeHypopg | None = None, row: dict | None = None, cfg: Config | None = None, *,
                one_session: bool = True, **kw):
    source = demo_source()
    source.one_session = one_session
    source.responses["hypopg"] = [row or hypopg_row("1.4.5")]
    source.hypopg = hypopg
    review = build_review(source, cfg or Config(), StateStore(":memory:"), **kw)
    for sql in source.queries:
        assert "hypopg_unhide_all_indexes" not in sql and "hypopg_reset" not in sql
    return review, source


def checks(review):
    out = {d.redundant.name: d.hide_check for d in review.hygiene.duplicates}
    out.update({u.index.name: u.hide_check for u in review.hygiene.unused})
    return out


def plan(node: str, cost: float, index: str | None = None, relation: str = "UserPresenceSessions") -> dict:
    data = {"Node Type": node, "Relation Name": relation, "Total Cost": cost}
    if index:
        data["Index Name"] = index
    return {"Plan": data}


def without(result) -> dict:
    return {13: [(NEEDLE, result)]}


def hide_statements(source):
    return [q for q in source.queries if "hide_index(" in q]


# --- each status through the pipeline ---------------------------------------------------------------------------


def test_a_duplicate_whose_readers_switch_to_the_covering_index_is_safe_to_drop():
    review, source = review_with(FakeHypopg())
    c = checks(review)[DUPLICATE]
    assert c == HideCheck(HIDE_SAFE, statements=[HiddenStatement(
        "108", "app", "SELECT on UserPresenceSessions", SWITCHES,
        uses_after="IX_UserPresenceSessions_UserId_ConnectedAt", node_after="Index Scan", cost_before=12.46,
        cost_after=12.88)])
    assert hide_statements(source) == [
        'SELECT pg_backend_pid() AS pid, "public".hypopg_hide_index(13) AS hidden',
        'SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = 4242 THEN "public".hypopg_unhide_index(13) '
        "END AS unhidden"]
    assert source.hypopg.hidden == {}
    assert all("ANALYZE" not in q for q in source.queries if q.startswith("EXPLAIN"))
    assert hide_check_text(c, "UserPresenceSessions") == (
        "safe to drop: SELECT on UserPresenceSessions switches to IX_UserPresenceSessions_UserId_ConnectedAt, "
        "cost 12.5 → 12.9")


def test_a_fall_back_to_a_seq_scan_keeps_the_index():
    review, _ = review_with(FakeHypopg(without=without(plan("Seq Scan", 81234.0))))
    c = checks(review)[DUPLICATE]
    assert c.status == HIDE_KEEP and c.statements[0].outcome == SEQ_SCAN
    assert c.statements[0].uses_after is None and c.statements[0].node_after == "Seq Scan"
    assert hide_check_text(c, "UserPresenceSessions") == (
        "keep: SELECT on UserPresenceSessions falls back to a Seq Scan, cost 12.5 → 81,234")


def test_a_cost_that_rises_by_more_than_a_quarter_keeps_the_index():
    review, _ = review_with(FakeHypopg(without=without(plan("Index Scan", 15.7, "IX_UserPresenceSessions_UserId_"
                                                                                "ConnectedAt"))))
    c = checks(review)[DUPLICATE]
    assert c.status == HIDE_KEEP and c.statements[0].outcome == SLOWER
    assert hide_check_text(c, "UserPresenceSessions") == (
        "keep: SELECT on UserPresenceSessions switches to IX_UserPresenceSessions_UserId_ConnectedAt but its cost "
        "rises 12.5 → 15.7")
    review, _ = review_with(FakeHypopg(without=without(plan("Index Scan", 15.5, "IX_UserPresenceSessions_UserId_"
                                                                                "ConnectedAt"))))
    assert checks(review)[DUPLICATE].status == HIDE_SAFE


def test_indexes_no_busy_statement_uses_are_not_used_and_never_hidden():
    review, source = review_with(FakeHypopg())
    c = checks(review)
    assert c["orders_legacy_ref_idx"] == HideCheck(HIDE_NOT_USED, reason="not used by the busiest statements on orders")
    assert c["events_payload_idx"].status == HIDE_NOT_USED
    assert {int(q.split("hide_index(")[1].split(")")[0]) for q in hide_statements(source)} == {13}
    assert hide_check_text(c["orders_legacy_ref_idx"], "orders") == "not used by the busiest statements on orders"


def test_each_statement_is_planned_once_without_the_index_however_many_candidates_share_its_table():
    _, source = review_with(FakeHypopg())
    explains = [q for q in source.queries if q.startswith("EXPLAIN") and NEEDLE in q]
    assert len(explains) == 2


@pytest.mark.parametrize(("row", "cfg_off", "reason"), [
    (hypopg_row(available="1.4.5"), False, "hypopg is not installed"),
    (hypopg_row("1.3.1", available="1.4.5"), False, "hypopg 1.3.1 cannot hide indexes (1.4.0 or later is needed)"),
    (hypopg_row("1.4.5"), True, "turned off"),
    (SourceError("permission denied"), False, "could not check whether hypopg is installed"),
])
def test_not_run_without_hypopg_too_old_turned_off_or_unknown(row, cfg_off, reason):
    source = demo_source()
    source.responses["hypopg"] = row if isinstance(row, Exception) else [row]
    source.hypopg = FakeHypopg()
    cfg = Config()
    if cfg_off:
        cfg.review.hypothetical_indexes = "off"
    review = build_review(source, cfg, StateStore(":memory:"))
    assert {c.status for c in checks(review).values()} == {HIDE_NOT_RUN}
    assert {c.reason for c in checks(review).values()} == {reason}
    assert hide_statements(source) == []
    markdown = render_markdown(review)
    assert "Planner without it" not in markdown
    assert not any("Production planner" in line for line in index_bullets(review))


# --- session proof through Metabase -----------------------------------------------------------------------------


def test_through_metabase_a_plan_that_still_uses_the_index_is_unproven():
    review, source = review_with(FakeHypopg(hidden_visible=False), one_session=False)
    c = checks(review)[DUPLICATE]
    assert c.status == HIDE_UNTESTED and c.reason == D.OTHER_SESSION
    assert c.statements[0].outcome == UNPROVEN and c.statements[0].uses_after == DUPLICATE
    assert source.hypopg.hidden == {}
    assert hide_check_text(c, "UserPresenceSessions") == f"could not check: {D.OTHER_SESSION}"


def test_through_metabase_a_plan_without_the_index_proves_the_hide():
    review, _ = review_with(FakeHypopg(), one_session=False)
    assert checks(review)[DUPLICATE].status == HIDE_SAFE


def stmt(queryid: str, query: str = "SELECT * FROM t WHERE a = $1") -> PeriodStatement:
    return PeriodStatement("app", queryid, 100, 1000.0, 100, 10, 0, 0.0, query, 14.0)


def test_verdict_counts_unproven_and_unplanned_statements_as_not_safe():
    before = PlanResult(plan={"Node Type": "Index Scan", "Index Name": "t_a", "Relation Name": "t",
                              "Total Cost": 8.0})
    switched = D.classify_statement(stmt("1"), before, PlanResult(plan={
        "Node Type": "Index Scan", "Index Name": "t_ab", "Relation Name": "t", "Total Cost": 8.5}), "t_a", "t",
        {"t_ab"})
    unproven = D.classify_statement(stmt("2"), before, before, "t_a", "t", {"t_ab"})
    failed = D.classify_statement(stmt("3"), before, PlanResult(error="timeout"), "t_a", "t", {"t_ab"})
    hypothetical = D.classify_statement(stmt("4"), before, PlanResult(plan={
        "Node Type": "Index Scan", "Index Name": "<13630>btree_t_a", "Relation Name": "t", "Total Cost": 1.0}),
        "t_a", "t", {"t_ab"})
    assert (switched.outcome, unproven.outcome, failed.outcome, hypothetical.outcome) == (
        SWITCHES, UNPROVEN, NOT_PLANNED, NOT_PLANNED)
    assert failed.reason == "the statement could not be planned (timeout)"
    assert hypothetical.reason == "the plan used a hypothetical index of that database session"
    assert D.verdict([switched]).status == HIDE_SAFE
    mixed = D.verdict([switched, unproven])
    assert mixed.status == HIDE_UNTESTED
    assert mixed.reason == f"1 of 2 statements that use it could not be checked: {D.OTHER_SESSION}"
    assert D.verdict([switched, failed]).reason.startswith("1 of 2 statements that use it could not be checked: the "
                                                           "statement could not be planned")
    seq = D.classify_statement(stmt("5"), before, PlanResult(plan={
        "Node Type": "Seq Scan", "Relation Name": "t", "Total Cost": 9.0}), "t_a", "t", {"t_ab"})
    assert D.verdict([unproven, seq]).status == HIDE_KEEP


def test_a_seq_scan_already_in_the_plan_before_is_not_a_fall_back():
    tree = {"Node Type": "Nested Loop", "Total Cost": 20.0, "Plans": [
        {"Node Type": "Seq Scan", "Relation Name": "t", "Total Cost": 5.0},
        {"Node Type": "Index Scan", "Index Name": "t_a", "Relation Name": "t", "Total Cost": 8.0}]}
    after = {"Node Type": "Nested Loop", "Total Cost": 21.0, "Plans": [
        {"Node Type": "Seq Scan", "Relation Name": "t", "Total Cost": 5.0},
        {"Node Type": "Index Scan", "Index Name": "t_ab", "Relation Name": "t", "Total Cost": 8.4}]}
    result = D.classify_statement(stmt("1"), PlanResult(plan=tree), PlanResult(plan=after), "t_a", "t", {"t_ab"})
    assert result.outcome == SWITCHES and result.uses_after == "t_ab"


# --- hide and unhide failures -----------------------------------------------------------------------------------


def test_an_index_that_cannot_be_unhidden_is_noted_and_stops_further_hide_checks():
    hypopg = FakeHypopg(unhide_pids=[9] * D.UNHIDE_ATTEMPTS)
    review, source = review_with(hypopg, one_session=False)
    assert checks(review)[DUPLICATE].status == HIDE_SAFE
    assert sum("hypopg_unhide_index(" in q for q in source.queries) == D.UNHIDE_ATTEMPTS
    assert hypopg.hidden == {13: 4242}
    note = next(n for n in review.notes if "could not unhide" in n)
    assert note == (f"Mirqab could not unhide {DUPLICATE} in database session 4242. Until that session ends, a plain "
                    "EXPLAIN there plans without it; real queries still use it. Mirqab stopped hiding indexes for "
                    "this review.")
    assert checks(review)["events_payload_idx"] == HideCheck(HIDE_UNTESTED, reason=D.LINGERING)


def test_an_unhide_that_lands_in_another_session_first_is_retried_until_it_reaches_the_right_one():
    hypopg = FakeHypopg(unhide_pids=[9, 9, 4242])
    review, source = review_with(hypopg, one_session=False)
    assert checks(review)[DUPLICATE].status == HIDE_SAFE and hypopg.hidden == {}
    assert sum("hypopg_unhide_index(" in q for q in source.queries) == 3
    assert not any("could not unhide" in n for n in review.notes)


def test_an_unhide_error_is_noted_with_the_error():
    hypopg = FakeHypopg()
    real = hypopg.execute

    def execute(sql):
        if "hypopg_unhide_index(" in sql:
            raise SourceError("HTTP 502")
        return real(sql)

    hypopg.execute = execute
    review, _ = review_with(hypopg)
    assert any(n.startswith(f"Mirqab could not unhide {DUPLICATE} in database session 4242 (HTTP 502).")
               for n in review.notes)


def test_an_index_already_hidden_in_that_session_is_untested_and_left_alone():
    hypopg = FakeHypopg(hidden_visible=False)
    hypopg.hidden[13] = 4242
    review, source = review_with(hypopg)
    assert checks(review)[DUPLICATE] == HideCheck(
        HIDE_UNTESTED, reason="hypopg did not hide the index (it was already hidden in that database session)")
    assert not any("hypopg_unhide_index(" in q for q in source.queries)
    assert hypopg.hidden == {13: 4242}


def test_a_failed_hide_is_untested():
    review, source = review_with(FakeHypopg(fail={"hide": SourceError("function hypopg_hide_index does not exist")}))
    assert checks(review)[DUPLICATE].reason == ("hypopg could not hide the index (function hypopg_hide_index does "
                                                "not exist)")
    assert not any("hypopg_unhide_index(" in q for q in source.queries)


# --- limits -----------------------------------------------------------------------------------------------------


def index(i: int, table_id: int = 1, mb: int = 1) -> IndexInfo:
    return IndexInfo(i, table_id, "public", "t", f"ix_{i}", f"CREATE INDEX ix_{i} ON t (a)", mb * 2**20, 0, None,
                     False, False, True, False, "btree", None, ["a"], ["int4_ops"], False)


class Unreachable:
    one_session = True
    supports_generic_plan = True

    def query(self, sql):
        raise AssertionError(sql)

    query_hypothetical = query


def test_at_most_twenty_indexes_largest_first_and_ten_statements_each(monkeypatch):
    review = Review("shop", "fake", "17", datetime(2026, 11, 22, tzinfo=UTC), None,
                    hypopg=HypopgSummary(installed_version="1.4.5", schema="public"))
    review.hygiene = Hygiene(unused=[UnusedIndex(index(i, mb=i), 0) for i in range(1, 25)])
    table = TableInfo(1, "public", "t", 1e6, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0)
    statements = [stmt(str(n)) for n in range(15)]
    seen = []
    monkeypatch.setattr(D, "check_index", lambda source, info, ix, names, readers, *a: (
        seen.append((ix.index_id, len(readers), len(names))) or HideCheck(HIDE_NOT_USED), None))
    info = ServerInfo(170000, "17", "shop", "mirqab", True)
    D.run(review, Unreachable(), info, statements, {1: table}, {1: [index(99)]}, {})
    assert [i for i, _, _ in seen] == list(range(24, 4, -1))
    assert {n for _, n, _ in seen} == {D.STATEMENTS_PER_INDEX} and {n for _, _, n in seen} == {1}
    limited = [u.hide_check for u in review.hygiene.unused if u.index.index_id <= 4]
    assert limited == [HideCheck(HIDE_UNTESTED, reason=D.LIMIT_REASON)] * 4
    assert D.LIMIT_REASON == "only the 20 largest drop candidates are checked in each review"


def test_inserts_into_the_table_are_not_readers_but_updates_and_deletes_are():
    from mirqab.analyze.statements import statements_reading

    table = TableInfo(1, "public", "t", 1e6, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0)
    rows = [stmt("1", "INSERT INTO t (a) VALUES ($1)"), stmt("2", "UPDATE t SET b = 1 WHERE a = $1"),
            stmt("3", "DELETE FROM t WHERE a = $1"), stmt("4", "INSERT INTO u SELECT * FROM t WHERE a = $1"),
            stmt("5", "SELECT * FROM u WHERE a = $1")]
    rows[2].total_exec_time = 5000.0
    assert [s.queryid for s in statements_reading(table, rows)] == ["3", "2", "4"]


# --- the guard --------------------------------------------------------------------------------------------------

BUILT = [H.hide_sql("public", 16411), H.unhide_sql("public", 85, 16411), H.hide_sql("Ext Tools", 4_294_967_295),
         H.unhide_sql("Ext Tools", 1, 1)]

REFUSED = [
    "SELECT hypopg_hide_index(16411)",
    "SELECT public.hypopg_hide_index(16411)",
    "SELECT hypopg_unhide_index(16411)",
    "SELECT hypopg_unhide_all_indexes()",
    'SELECT "public".hypopg_unhide_all_indexes()',
    "SELECT * FROM hypopg_hidden_indexes()",
    "SELECT hypopg_reset()",
    BUILT[0].replace("16411", "'t_a'::regclass"),
    BUILT[0].replace("16411", "16411 + 1"),
    BUILT[0].replace("16411", "0"),
    BUILT[0].replace("hypopg_hide_index", "hypopg_unhide_all_indexes"),
    BUILT[0].replace("hypopg_hide_index(16411)", "hypopg_reset()"),
    BUILT[0] + "; SELECT public.hypopg_reset()",
    BUILT[0] + ", public.hypopg_unhide_all_indexes()",
    BUILT[1].replace("= 85", "= pg_backend_pid()"),
    BUILT[1].replace("= 85", "= '85'"),
    BUILT[1].replace("(16411)", "((SELECT 16411))"),
    BUILT[1].replace("hypopg_unhide_index", "hypopg_unhide_all_indexes"),
    BUILT[1].replace("END AS unhidden", "ELSE public.hypopg_unhide_all_indexes() END AS unhidden"),
    BUILT[1].replace("CASE WHEN pg_backend_pid() = 85 THEN ", "").replace(" END AS", " AS"),
    BUILT[1] + ";",
]


@pytest.mark.parametrize("sql", BUILT)
def test_hide_and_unhide_pass_only_the_dedicated_check(sql):
    H.check_statement(sql)
    with pytest.raises(UnsafeQueryError, match="hypopg"):
        check_read_only(sql)


@pytest.mark.parametrize("sql", REFUSED)
def test_every_other_hide_shape_is_refused(sql):
    with pytest.raises(UnsafeQueryError):
        H.check_statement(sql)
    source = demo_source()
    with pytest.raises(UnsafeQueryError):
        source.query_hypothetical(sql)
    with pytest.raises(UnsafeQueryError):
        source.query(sql)
    assert source.queries == []


@pytest.mark.parametrize(("pid", "oid"), [(0, 1), (1, 0), (-1, 1), (1, 10**10)])
def test_hide_pids_and_oids_must_be_positive_integers(pid, oid):
    with pytest.raises(UnsafeQueryError):
        H.unhide_sql("public", pid, oid)
    if oid != 1:
        with pytest.raises(UnsafeQueryError):
            H.hide_sql("public", oid)
    with pytest.raises(ValueError):
        H.hide_sql("public", "16411) + (1")


# --- rendering ----------------------------------------------------------------------------------------------------


def test_markdown_slack_and_json_show_the_hide_check():
    review, _ = review_with(FakeHypopg())
    markdown = render_markdown(review)
    assert "| Index | Table | Size | Scans | Last scan | Table writes | Planner without it |" in markdown
    assert ("| `orders_legacy_ref_idx` | orders | 310.0 MB | 0 | never | 2,400,000 | not used by the busiest "
            "statements on orders |") in markdown
    assert ("`. Planner without it: safe to drop: SELECT on UserPresenceSessions switches to "
            "IX_UserPresenceSessions_UserId_ConnectedAt, cost 12.5 → 12.9.") in markdown
    assert index_bullets(review)[-1] == "• Production planner check: 1 of 3 drop candidates safe to drop"
    report = render_slack(review)
    hygiene = report.details[-1]
    assert "· planner without it: safe to drop: SELECT on UserPresenceSessions switches to" in hygiene
    assert "plain EXPLAIN only" in hygiene
    doc = json.loads(export.dumps(export.review_to_dict(review)))
    assert doc["hygiene"]["duplicates"][0]["hide_check"]["statements"][0] == {
        "queryid": "108", "rolname": "app", "label": "SELECT on UserPresenceSessions", "outcome": "switches",
        "uses_after": "IX_UserPresenceSessions_UserId_ConnectedAt", "node_after": "Index Scan", "cost_before": 12.46,
        "cost_after": 12.88, "reason": None}


def test_several_statements_name_every_index_they_switch_to_and_the_largest_change():
    statements = [HiddenStatement("1", "app", "A", SWITCHES, "ix_b", "Index Scan", 8.1, 8.3),
                  HiddenStatement("2", "app", "B", SWITCHES, "ix_c", "Index Scan", 4.0, 7.5),
                  HiddenStatement("3", "app", "C", SWITCHES, "ix_b", "Index Scan", 3.0, 3.0)]
    assert hide_check_text(HideCheck(HIDE_SAFE, statements=statements), "Contacts") == (
        "safe to drop: 3 statements on Contacts switch to ix_b, ix_c, largest cost change 4.0 → 7.5")
    keep = [statements[0], HiddenStatement("4", "app", "D", SEQ_SCAN, None, "Seq Scan", 8.0, 5000.0),
            HiddenStatement("5", "app", "E", SLOWER, "ix_b", "Index Scan", 8.0, 50.0)]
    assert hide_check_text(HideCheck(HIDE_KEEP, statements=keep), "Contacts") == (
        "keep: D falls back to a Seq Scan, cost 8.0 → 5,000; 1 more statement also slow down")
    assert hide_check_text(HideCheck(HIDE_NOT_RUN, reason="turned off"), "Contacts") == ""
    assert hide_check_text(None, "Contacts") == ""


def test_documents_without_the_new_fields_still_validate():
    import jsonschema

    from mirqab.export import review_to_dict

    review, _ = review_with(FakeHypopg())
    doc = review_to_dict(review)
    del doc["hypopg"]["suggestion"]
    for entry in doc["hygiene"]["unused"] + doc["hygiene"]["duplicates"]:
        del entry["hide_check"]
    schema = json.loads((__import__("pathlib").Path(__file__).parent.parent / "docs" / "review.schema.json")
                        .read_text())
    jsonschema.Draft202012Validator(schema).validate(doc)


# --- Feature A: the suggestion ------------------------------------------------------------------------------------


def summary(installed=None, available=None, **kw) -> HypopgSummary:
    return HypopgSummary(installed_version=installed, available_version=available,
                         schema="public" if installed else None, **kw)


SESSION = ("Nothing is created or dropped: hypothetical indexes and hidden indexes exist only in Mirqab's own session "
           "and only for plain EXPLAIN.")


def test_suggestion_when_hypopg_is_available_but_not_installed():
    text = H.suggestion(summary(available="1.4.1"), "Voxa", "17", (1, 33, 13))
    assert text == (
        "Mirqab would ask the production planner whether it would use the 1 candidate index in this review, and "
        "whether the 33 duplicate and 13 unused indexes (the 20 largest in each review) can be dropped without "
        f"slowing the statements that read their tables. {SESSION}\n\n"
        "An administrator runs once on Voxa: `CREATE EXTENSION hypopg;` (hypopg 1.4.1 is available on the server). "
        "It adds functions only; it changes no table. Mirqab never installs or updates it.")
    assert H.suggestion_title(summary(available="1.4.1")) == "Suggested: install hypopg"


def test_suggestion_when_hypopg_is_not_available_at_all():
    text = H.suggestion(summary(), "shop", "16", (0, 1, 0))
    assert text == (
        "Mirqab would ask the production planner whether the 1 duplicate index can be dropped without slowing the "
        f"statements that read its table. {SESSION}\n\n"
        "hypopg is not available on this server: install the hypopg package for PostgreSQL 16 (on a managed "
        "service, check its list of supported extensions), then run `CREATE EXTENSION hypopg;`. Mirqab never "
        "installs or updates it.")


def test_suggestion_when_hypopg_is_too_old_to_hide():
    old = summary("1.3.1", "1.4.5")
    assert H.suggestion_title(old) == "Suggested: update hypopg"
    assert H.suggestion(old, "shop", "17", (2, 1, 2)) == (
        "hypopg 1.3.1 is installed, but hiding an index needs hypopg 1.4.0 or later. After an update, Mirqab would "
        "ask the production planner whether the 1 duplicate and 2 unused indexes can be dropped without slowing the "
        f"statements that read their tables. {SESSION}\n\n"
        "An administrator runs once on shop: `ALTER EXTENSION hypopg UPDATE;` (hypopg 1.4.5 is available on the "
        "server). Mirqab never installs or updates it.")
    assert H.suggestion(summary("1.3.1", "1.3.1"), "shop", "13", (0, 0, 0)) == (
        "hypopg 1.3.1 is installed, but hiding an index needs hypopg 1.4.0 or later. After an update, Mirqab would "
        "ask the production planner whether duplicate and unused indexes can be dropped; this review has none. "
        f"{SESSION}\n\n"
        "The server has no newer hypopg: install the hypopg package (1.4.0 or later) for PostgreSQL 13, then run "
        "`ALTER EXTENSION hypopg UPDATE;`. Mirqab never installs or updates it.")


def test_no_suggestion_when_installed_turned_off_or_unknown():
    assert H.suggestion(summary("1.4.0", "1.4.5"), "shop", "17") == ""
    assert H.suggestion(summary(available="1.4.5", enabled=False), "shop", "17") == ""
    assert H.suggestion(summary(checked=False), "shop", "17") == ""


def test_suggestion_without_counts_and_with_an_old_available_package():
    assert H.suggestion(summary(available="1.3.1"), "shop", "12") == (
        "Mirqab would ask the production planner whether it would use each candidate index, and whether duplicate "
        f"and unused indexes can be dropped without slowing the statements that read their tables. {SESSION}\n\n"
        "An administrator runs once on shop: `CREATE EXTENSION hypopg;` (hypopg 1.3.1 is available on the server). "
        "It adds functions only; it changes no table. hypopg 1.3.1 checks candidate indexes only; hiding an index "
        "needs 1.4.0 or later. Mirqab never installs or updates it.")
    assert H.suggestion(summary(available="1.4.5"), "shop", "17", (0, 0, 0)).startswith(
        "Mirqab would ask the production planner whether it would use each candidate index and whether duplicate "
        "and unused indexes can be dropped; this review has neither.")


def test_version_helpers():
    assert H.can_hide("1.4.0") and H.can_hide("1.4.5") and H.can_hide("2.0.0beta")
    assert not H.can_hide("1.3.1") and not H.can_hide(None) and not H.can_hide("")
    assert H.server_major(170002) == "17" and H.server_major(90624) == "9.6"


def test_markdown_section_follows_the_summary_and_replaces_the_note():
    review, _ = review_with(None, row=hypopg_row(available="1.4.5"))
    markdown = render_markdown(review)
    assert markdown.index("## Summary") < markdown.index("## Suggested: install hypopg") < markdown.index(
        "## Findings")
    assert "- Note: hypopg" not in markdown
    assert "whether it would use the 2 candidate indexes in this review" in markdown


def test_slack_summary_line_and_thread_text():
    review, _ = review_with(None, row=hypopg_row(available="1.4.5"))
    report = render_slack(review)
    lines = report.summary.splitlines()
    assert lines[-1] == ("Suggested: install hypopg so the next review can check candidate and drop-candidate "
                         "indexes with the production planner. Details in the thread.")
    assert f"*Suggested: install hypopg*\n{review.hypopg.suggestion.split(chr(10))[0]}" in report.details[0]
    assert "Details below." in report.webhook_message(None) and "Details in the thread." not in \
        report.webhook_message(None)
    review, _ = review_with(None, row=hypopg_row("1.3.1"))
    assert render_slack(review).summary.splitlines()[-1] == (
        "Suggested: update hypopg so the next review can check drop-candidate indexes with the production planner. "
        "Details in the thread.")


def test_no_suggestion_when_turned_off():
    cfg = Config()
    cfg.review.hypothetical_indexes = "off"
    review, _ = review_with(None, row=hypopg_row(available="1.4.5"), cfg=cfg)
    assert review.hypopg.suggestion == ""
    assert "Suggested: " not in render_markdown(review) and "Suggested: " not in render_slack(review).summary
    review, _ = review_with(None, row=hypopg_row(available="1.4.5"), hypothetical=False)
    assert review.hypopg.suggestion == ""


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    from mirqab.config import save_config

    save_config(Config(source_type="postgres"), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", "postgresql://reader:pw@db.internal:5432/shop")

    def make(cfg):
        source = demo_source()
        source.responses["hypopg"] = [hypopg_row(available="1.4.5")]
        return source

    monkeypatch.setattr(cli, "make_source", make)
    return tmp_path, config


def test_check_and_init_print_the_suggestion(cli_env):
    tmp, config = cli_env
    runner = CliRunner(env={"COLUMNS": "400"})
    result = runner.invoke(cli.app, ["check", "--config", str(config), "--state", str(tmp / "s.db")])
    assert result.exit_code == 0, result.output
    assert "Suggested: install hypopg\n\nMirqab would ask the production planner whether it would use each " \
           "candidate index" in result.output
    assert "An administrator runs once on shop: `CREATE EXTENSION hypopg;`" in result.output
    path = tmp / "new.toml"
    result = runner.invoke(cli.app, ["init", "--yes", "--config", str(path), "--source", "postgres",
                                     "--slack-method", "none", "--llm-provider", "none", "--no-trial"])
    assert result.exit_code == 0, result.output
    assert result.output.index("Read-only access") < result.output.index("Suggested: install hypopg") < \
        result.output.index("2/5 Slack")
