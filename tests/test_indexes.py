import json
from datetime import timedelta

import pytest
from fakes import NOW, FakeSource, demo_responses, index_row, table_row

from mirqab.analyze.indexes import build_hygiene, covers, duplicate_indexes
from mirqab.collect import indexes, server_info, to_list
from mirqab.config import ReviewSettings
from mirqab.models import ForeignKeyInfo, IndexInfo, TableInfo

SETTINGS = ReviewSettings()


def ix(*args, **kw) -> IndexInfo:
    row = index_row(*args, **kw)
    row["columns"] = to_list(row["columns"])
    row["opclasses"] = to_list(row["opclasses"])
    return IndexInfo(**row)


def fk(cid, table_id, table, columns):
    return ForeignKeyInfo(cid, f"fk_{cid}", table_id, "public", table, "parent", columns)


TABLES = [TableInfo(**table_row(1, "orders", 2_000_000, n_tup_upd=500, n_tup_hot_upd=100)),
          TableInfo(**table_row(2, "small", 1_000))]


def hygiene(indexes, fks=(), has_last=True):
    return build_hygiene(list(indexes), TABLES, list(fks), SETTINGS, NOW, has_last, TABLES)


def test_unused_index_rules():
    indexes = [
        ix(1, 1, "orders", "never_used", ["legacy_ref"], mb=50, scans=0),
        ix(2, 1, "orders", "too_small", ["note"], mb=2, scans=0),
        ix(3, 1, "orders", "used", ["customer_id"], mb=50, scans=10, last_scan=NOW - timedelta(days=1)),
        ix(4, 1, "orders", "stale_last_scan", ["region"], mb=50, scans=7, last_scan=NOW - timedelta(days=45)),
        ix(5, 1, "orders", "orders_pkey", ["id"], mb=80, scans=0, unique=True, primary=True, constraint=True),
        ix(6, 1, "orders", "uq_external", ["external_id"], mb=80, scans=0, unique=True),
        ix(7, 1, "orders", "excl_constraint", ["period"], mb=80, scans=0, constraint=True),
        ix(8, 1, "orders", "fk_cover", ["customer_ref", "created_at"], mb=80, scans=0),
        ix(9, 1, "orders", "broken", ["x"], mb=80, scans=0, valid=False),
    ]
    h = hygiene(indexes, [fk(1, 1, "orders", ["customer_ref"])])
    names = [u.index.name for u in h.unused]
    assert names == ["never_used", "stale_last_scan"]
    assert h.unused[0].table_writes == 2_000_000 + 400
    assert [i.name for i in h.invalid] == ["broken"]


def test_constraint_backing_and_fk_covering_indexes_are_never_unused():
    indexes = [ix(5, 1, "orders", "orders_pkey", ["id"], mb=500, scans=0, unique=True, primary=True,
                  constraint=True),
               ix(8, 1, "orders", "fk_cover", ["customer_ref"], mb=500, scans=0)]
    h = hygiene(indexes, [fk(1, 1, "orders", ["customer_ref"])])
    assert h.unused == []


def test_last_idx_scan_ignored_before_pg16():
    indexes = [ix(4, 1, "orders", "stale_last_scan", ["region"], mb=50, scans=7,
                  last_scan=NOW - timedelta(days=45))]
    assert hygiene(indexes, has_last=False).unused == []


def test_duplicate_prefix_index():
    a = ix(1, 1, "orders", "ix_customer", ["customer_id"])
    b = ix(2, 1, "orders", "ix_customer_created", ["customer_id", "created_at"])
    c = ix(3, 1, "orders", "ix_created_customer", ["created_at", "customer_id"])
    dups = duplicate_indexes([a, b, c])
    assert [(d.redundant.name, d.covered_by.name) for d in dups] == [("ix_customer", "ix_customer_created")]


def test_duplicate_never_flags_unique_side_and_respects_predicate_and_opclass():
    uniq = ix(1, 1, "orders", "uq_customer", ["customer_id"], unique=True, constraint=True)
    wider = ix(2, 1, "orders", "ix_customer_created", ["customer_id", "created_at"])
    partial = ix(3, 1, "orders", "ix_customer_open", ["customer_id"], predicate="(status = 'open'::text)")
    pattern = ix(4, 1, "orders", "ix_customer_pattern", ["customer_id"], opclasses=["text_pattern_ops"])
    assert duplicate_indexes([uniq, wider, partial, pattern]) == []


DESC, NULLS_FIRST = 1, 2
DEFAULT, C = "pg_catalog.default", "pg_catalog.C"


@pytest.mark.parametrize("narrow, wide, covered", [
    (dict(sort_options=[0, DESC | NULLS_FIRST]), dict(sort_options=[0, 0, 0]), False),
    (dict(sort_options=[0, NULLS_FIRST]), dict(sort_options=[0, 0, 0]), False),
    (dict(sort_options=[DESC, DESC]), dict(sort_options=[0, 0, 0]), False),
    (dict(collations=[DEFAULT, ""]), dict(collations=[C, "", ""]), False),
    (dict(sort_options=[0, DESC], collations=[C, ""]), dict(sort_options=[0, DESC, 0], collations=[C, "", ""]), True),
    (dict(sort_options=[0, 0]), dict(sort_options=[0, 0, DESC]), True),
    (dict(collations=[DEFAULT, ""]), dict(collations=[DEFAULT, "", C]), True),
], ids=["DESC against ASC", "NULLS FIRST against NULLS LAST", "fully reversed", "other collation",
        "same order and collation", "only a later column is DESC", "only a later column has another collation"])
def test_a_duplicate_has_the_same_order_and_collation_on_every_shared_column(narrow, wide, covered):
    a = ix(1, 1, "orders", "narrow", ["ref", "created_at"], **narrow)
    b = ix(2, 1, "orders", "wide", ["ref", "created_at", "status"], **wide)
    assert [(d.redundant.name, d.covered_by.name) for d in duplicate_indexes([a, b])] == \
        ([("narrow", "wide")] if covered else [])


def test_collected_index_order_and_collation_reach_the_duplicate_check():
    responses = demo_responses()
    responses["indexes"] = [
        index_row(1, 1, "orders", "newest", ["ref", "created_at"], sort_options="[0, 3]",
                  collations=json.dumps([C, ""])),
        index_row(2, 1, "orders", "plain", ["ref", "created_at", "id"], sort_options="[0, 0, 0]",
                  collations=json.dumps([C, "", ""])),
    ]
    source = FakeSource(responses)
    found = indexes(source, server_info(source))
    assert (found[0].sort_options, found[0].collations) == ([0, 3], [C, ""])
    assert duplicate_indexes(found) == []


def test_exact_duplicate_reports_one_side():
    a = ix(1, 1, "orders", "ix_a", ["customer_id"])
    b = ix(2, 1, "orders", "ix_a_copy", ["customer_id"])
    dups = duplicate_indexes([a, b])
    assert len(dups) == 1 and dups[0].redundant.name == "ix_a_copy"


def test_fk_without_index_only_on_big_tables():
    indexes = [ix(1, 1, "orders", "ix_tenant", ["tenant_id", "customer_ref"])]
    fks = [fk(1, 1, "orders", ["customer_ref"]), fk(2, 1, "orders", ["customer_ref", "tenant_id"]),
           fk(3, 2, "small", ["parent_id"])]
    h = hygiene(indexes, fks)
    assert [m.fk.constraint_id for m in h.fk_missing] == [1]


def test_covers_uses_leading_columns_in_any_order():
    index = ix(1, 1, "orders", "i", ["b", "a", "c"])
    assert covers(index, ["a", "b"])
    assert not covers(index, ["a", "c"])
    partial = ix(2, 1, "orders", "p", ["a"], predicate="(a IS NOT NULL)")
    assert not covers(partial, ["a"])


def test_vacuum_status_flags_dead_rows_and_low_visibility():
    bloated = TableInfo(**table_row(3, "bloated", 1_000_000, n_dead_tup=400_000, relallvisible=100))
    h = build_hygiene([], [bloated], [], SETTINGS, NOW, True, [bloated])
    assert h.vacuum[0].flagged
    assert "dead rows" in h.vacuum[0].reason and "all-visible" in h.vacuum[0].reason


def test_index_row_columns_are_json():
    assert json.loads(index_row(1, 1, "t", "n", ["a"])["columns"]) == ["a"]


def test_vacuum_threshold_and_dead_row_share_in_the_table():
    from mirqab.report_markdown import VACUUM_RULE, dead_rows_text, render_markdown

    big = TableInfo(**table_row(3, "big", 34_000_000))
    tiny = TableInfo(**table_row(4, "ShippingZones", 2, n_dead_tup=19))
    over = TableInfo(**table_row(5, "churned", 5_000, n_live_tup=1_000, n_dead_tup=3_000))
    plain = TableInfo(**table_row(6, "plain", 50_000, n_dead_tup=5_000))
    h = build_hygiene([], [big, tiny, over, plain], [], SETTINGS, NOW, True, [big, tiny, over, plain])
    status = {v.table.name: v for v in h.vacuum}
    assert status["big"].dead_threshold == 6_800_000 and status["ShippingZones"].dead_threshold == 100_000
    assert not any(v.flagged for v in h.vacuum)
    assert (dead_rows_text(tiny), dead_rows_text(over), dead_rows_text(plain)) == ("19", "3,000", "5,000 (10%)")
    from client_fixtures import full_review

    review = full_review()
    review.hygiene = h
    markdown = render_markdown(review)
    assert VACUUM_RULE in markdown
    assert "| big | 34.0M | 0 (0%) | 100% | " in markdown and "| ok: under 6.8M dead rows |" in markdown
    assert "| ShippingZones | 2 | 19 | " in markdown and "| ok: under 100k dead rows |" in markdown
