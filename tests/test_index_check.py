import json
import time
from unittest.mock import Mock, patch

import jsonschema
import pytest
from test_export import SCHEMA

from mirqab import check_index, index_evidence, load_review, review_to_dict, trial, write_probe
from mirqab.analyze.plans import candidate_index_sql
from mirqab.config import ConfigError, load_config

CANDIDATE = candidate_index_sql("orders", ["owner"], "NOT deleted")
WRITE = {"baseline": [1.0, 2.0], "candidate": [1.1, 2.1]}


def eligible():
    pairs = []
    for group, rows in zip(index_evidence.BUCKETS, (1, 31, 200, 400), strict=True):
        before = dict(rows=rows, ms=1.0, max_ms=1.5, blocks=600, reads=0, removed=10, heap=0)
        pairs.append(dict(group=group, before=before, after=dict(before, ms=.3, blocks=30)))
    return dict(candidate_index=CANDIDATE, role="app", queryid="123", calls=1000, calls_per_day=100,
                mean_ms=2.5, blocks_per_call=590,
                measured=dict(status="measured", candidate_supported=True, ms=2.1, blocks=600, rows=1,
                              nodes=[dict(node="Index Scan", relation="orders", rows=31, loops=1)]),
                hypothetical=dict(status="would_use", cost_before=50, cost_after=25, index_bytes=2048),
                trial=dict(status="confirmed", production_rows=900000, trial_rows=90000, ms_before=2, ms_after=1,
                           blocks_before=600, blocks_after=30, missing_samples=[], unanalyzed_tables=[],
                           timed_out_before=False, timed_out_after=False),
                index_projection=dict(kind="index", confidence="normal", counted=True),
                index_evidence=dict(table="orders", candidate=CANDIDATE, overlaps=["ix_owner"], role="app",
                                    queryid="123", runs=5, writes=100, all_visible=.90, pairs=pairs))


@pytest.mark.parametrize(("path", "value"), [
    ("decision", {"kind": "declined"}), ("candidate_index", "DROP INDEX ix"), ("measured", None),
    ("measured.candidate_supported", None), ("measured.nodes.0.rows", 0), ("measured.blocks", 3),
    ("hypothetical.cost_after", 51), ("hypothetical.index_bytes", None), ("trial.trial_rows", 167),
    ("trial.production_rows", None), ("trial.timed_out_after", True), ("trial.ms_after", 4),
    ("trial.schema_difference", {"production_only": ["ix"]}), ("index_evidence", None),
    ("index_evidence.pairs", []), ("index_evidence.candidate", "wrong"), ("index_evidence.writes", None),
    ("index_evidence.pairs.2.after.rows", 42), ("index_evidence.pairs.3.after.ms", float("nan")),
    ("index_evidence.pairs.0.after.blocks", 700), ("index_evidence.queryid", "other"),
    ("index_evidence.role", "other"), ("index_projection.confidence", "low"),
])
def test_rejections_do_not_start_docker(path, value):
    f = eligible()
    dest = f
    *keys, key = path.split(".")
    for k in keys:
        dest = dest[int(k) if k.isdigit() else k]
    dest[key] = value
    with patch.object(write_probe, "measure") as measure:
        check = check_index(f, benchmark=True)
        assert check.reason and not check.ready
        measure.assert_not_called()


def test_preview_cannot_publish_and_cached_writes_do_not_bypass_benchmark():
    f = eligible()
    f["index_evidence"]["write_probe"] = WRITE
    with patch.object(write_probe, "measure", side_effect=OSError("private")) as measure:
        preview = check_index(f)
        assert not preview.ready and preview.reason is None
        measure.assert_not_called()
        blocked = check_index(f, benchmark=True)
        assert not blocked.ready and "unavailable" in blocked.reason and "private" not in blocked.reason
        measure.assert_called_once()


def test_benchmark_only_receives_a_synthetic_shape():
    with patch.object(write_probe.subprocess, "run", return_value=Mock(stdout=json.dumps(WRITE))) as proc:
        check = check_index(eligible(), benchmark=True)
    assert check.ready
    for label in ("1,000 production calls", "90.0%", "ix_owner", "| p95 | 200", "Indexed-key update"):
        assert label in check.markdown
    assert "none" in proc.call_args.args[0]
    assert "orders" not in proc.call_args.kwargs["input"]
    assert "WHERE active" in proc.call_args.kwargs["input"]


def test_probe_suppresses_bound_sql_and_rejects_other_plans():
    db = Mock()
    probe = index_evidence.Probe(db, trial.parse_candidate(CANDIDATE), index_evidence.Budget())
    probe.cases = [("small", "secret", {})]
    db.explain.side_effect = ValueError("private bound SQL")
    probe.finish("trial_index")
    assert probe.evidence == {"reason": "staging comparison unavailable (ValueError)"}
    db.explain.side_effect = None
    db.explain.return_value = {"Plan": {"Relation Name": "orders", "Actual Loops": 1, "Index Name": "old"}}
    with pytest.raises(ValueError, match="candidate not used"):
        index_evidence.profile(db, "", "orders", "new", time.monotonic() + 5)
    probe.budget.remaining = 0
    probe.finish("trial_index")
    assert "budget exhausted" in probe.evidence["reason"]


def test_document_round_trip():
    from pathlib import Path

    raw = json.loads((Path(__file__).resolve().parents[1] / "clients/fixtures/review.json").read_text())
    raw["findings"][0]["index_evidence"] = eligible()["index_evidence"]
    doc = review_to_dict(load_review(raw))
    jsonschema.validate(doc, SCHEMA)
    assert doc["findings"][0]["index_evidence"] == raw["findings"][0]["index_evidence"]


def test_evidence_setting_is_explicit(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[trial]\nindex_evidence = "false"')
    with pytest.raises(ConfigError, match="index_evidence"):
        load_config(cfg)


def test_index_markdown_distinguishes_cost_blocks_and_small_group_regression():
    f = eligible()
    f["index_evidence"]["pairs"][0]["after"]["blocks"] = 624
    with patch.object(write_probe, "measure", return_value=WRITE):
        check = check_index(f, benchmark=True)
    assert check.ready
    assert "HypoPG estimated planner cost · 50 → 25 (50.0% lower)" in check.markdown
    assert "Measured staging blocks/call · 600 → 30 (95.0% lower)" in check.markdown
    assert "90,000 staging rows vs ~900,000 in production" in check.markdown
    assert "600 → 624 (4.0% higher)" in check.markdown
    assert "Production runtime savings remain unverified" in check.markdown
