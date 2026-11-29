"""The machine-readable review: one JSON document, described by docs/review.schema.json."""

import json
from datetime import UTC, datetime
from typing import Any

from mirqab import __version__
from mirqab.models import (
    Finding,
    Followup,
    HideCheck,
    Hygiene,
    HypopgSummary,
    HypotheticalResult,
    InactiveStatement,
    LlmExplanations,
    OtherUser,
    PerCall,
    Period,
    Projection,
    ProjectionTotal,
    Review,
    SchemaDifference,
    StatisticsCandidate,
    TrialResult,
    TrialSummary,
    UsageWindow,
)
from mirqab.report_markdown import (
    projection_sentence,
    projection_total_text,
    schema_difference_sentence,
    statistics_result_sentence,
    trial_result_sentence,
    usage_window_text,
)

SCHEMA_VERSION = 1


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _num(value: float | int | None, digits: int = 3) -> float | None:
    return None if value is None else round(float(value), digits)


def _int(value: float | None) -> int | None:
    return None if value is None else int(round(value))


def _period(p: Period | None) -> dict | None:
    if p is None:
        return None
    return {"start": _iso(p.start), "end": _iso(p.end), "days": _num(p.days), "first_run": p.first_run}


def _trial(t: TrialResult | None) -> dict | None:
    if t is None:
        return None
    before, after = t.measured_before, t.measured_after
    return {
        "status": t.status,
        "sentence": trial_result_sentence(t),
        "reason": t.reason or None,
        "trial_rows": _int(t.trial_rows),
        "production_rows": _int(t.production_rows),
        "build_ms": _num(t.build_seconds * 1000 if t.build_seconds is not None else None),
        "build_wait_s": _num(t.build_wait_seconds, 1),
        "index_bytes": t.index_bytes,
        "blocks_before": _num(before.blocks) if before else None,
        "blocks_after": _num(after.blocks) if after else None,
        "ms_before": _num(before.ms) if before and before.blocks is not None else None,
        "ms_after": _num(after.ms) if after and after.blocks is not None else None,
        "cost_before": _num(t.plan_before.cost) if t.plan_before else None,
        "cost_after": _num(t.plan_after.cost) if t.plan_after else None,
        "timed_out_before": bool(before and before.timed_out),
        "timed_out_after": bool(after and after.timed_out),
        "existing_index": t.existing_index,
        "existing_index_used": t.existing_used,
        "missing_samples": list(t.missing_samples),
        "unanalyzed_tables": list(t.unanalyzed_tables),
        "schema_difference": _schema_difference(t.schema_difference),
    }


def _schema_difference(d: SchemaDifference | None) -> dict | None:
    if d is None:
        return None
    return {"tables": list(d.tables), "staging_only": list(d.staging_only), "production_only": list(d.production_only),
            "plan_uses": list(d.plan_uses), "sentence": schema_difference_sentence(d) or None}


def _projection(p: Projection | None) -> dict | None:
    if p is None:
        return None
    return {"kind": p.kind, "share_saved_pct": _num(p.share_saved_pct),
            "hours_per_day_saved": _num(p.hours_per_day_saved), "ceiling": p.ceiling, "basis": p.basis,
            "confidence": p.confidence,
            "blocks_per_call_before": _num(p.blocks_per_call_before),
            "blocks_per_call_after": _num(p.blocks_per_call_after), "blocks_per_row": _num(p.blocks_per_row, 4),
            "rows_estimate_before": _num(p.rows_estimate_before), "rows_estimate_after": _num(p.rows_estimate_after),
            "reason": p.reason or None, "counted": p.counted,
            "not_counted_reason": None if p.counted else p.not_counted_reason, "sentence": projection_sentence(p)}


def _projection_total(t: ProjectionTotal | None) -> dict | None:
    if t is None:
        return None
    return {"share_saved_pct": _num(t.share_saved_pct), "hours_per_day_saved": _num(t.hours_per_day_saved),
            "ceiling_share_pct": _num(t.ceiling_share_pct), "ceiling_hours_per_day": _num(t.ceiling_hours_per_day),
            "findings_estimated": t.estimated, "findings_with_ceiling": t.ceilings,
            "not_counted": dict(t.not_counted),
            "sentence": projection_total_text(t) or None}


def _statistics(c: StatisticsCandidate | None) -> dict | None:
    if c is None:
        return None
    t = c.trial
    trial = None
    if t is not None:
        before, after = t.measured_before, t.measured_after
        trial = {
            "status": t.status,
            "sentence": statistics_result_sentence(c, t),
            "reason": t.reason or None,
            "estimate_before": _num(t.estimate_before),
            "estimate_after": _num(t.estimate_after),
            "actual_before": _num(t.actual_before),
            "actual_after": _num(t.actual_after),
            "plan_changed": t.plan_changed,
            "blocks_before": _num(before.blocks) if before else None,
            "blocks_after": _num(after.blocks) if after else None,
            "ms_before": _num(before.ms) if before and before.blocks is not None else None,
            "ms_after": _num(after.ms) if after and after.blocks is not None else None,
            "timed_out_before": bool(before and before.timed_out),
            "timed_out_after": bool(after and after.timed_out),
            "trial_rows": _int(t.trial_rows),
            "production_rows": _int(t.production_rows),
            "missing_samples": list(t.missing_samples),
            "unanalyzed_tables": list(t.unanalyzed_tables),
            "schema_difference": _schema_difference(t.schema_difference),
            "dependencies": [{"columns": list(d.determinants), "column": d.dependent, "degree": _num(d.degree, 4)}
                             for d in t.dependencies],
        }
    return {"sql": c.sql, "schema": c.schema, "table": c.table, "columns": list(c.columns),
            "estimated_rows": _num(c.estimated_rows), "other_statements": c.readers, "trial": trial,
            "projection": _projection(c.projection)}


def _usage_window(w: UsageWindow | None) -> dict | None:
    if w is None:
        return None
    return {"kind": w.kind, "since": _iso(w.since), "days": _num(w.days),
            "sentence": usage_window_text(w, w.required_days)}


def _hypothetical(h: HypotheticalResult | None) -> dict | None:
    if h is None:
        return None
    return {"status": h.status, "reason": h.reason or None, "cost_before": _num(h.cost_before),
            "cost_after": _num(h.cost_after), "index_bytes": h.index_bytes, "plan_node": h.plan_node}


def _hypopg(s: HypopgSummary | None) -> dict | None:
    if s is None:
        return None
    return {"installed_version": s.installed_version, "available_version": s.available_version, "used": s.used,
            "note": s.note or None, "suggestion": s.suggestion or None}


def _hide_check(c: HideCheck | None) -> dict | None:
    if c is None:
        return None
    return {"status": c.status, "reason": c.reason or None,
            "statements": [{"queryid": s.queryid, "rolname": s.rolname, "label": s.label, "outcome": s.outcome,
                            "uses_after": s.uses_after, "node_after": s.node_after,
                            "cost_before": _num(s.cost_before), "cost_after": _num(s.cost_after),
                            "reason": s.reason or None} for s in c.statements]}


def _explained(llm: LlmExplanations | None, rank: int) -> dict | None:
    if llm is None or rank not in llm.findings:
        return None
    e = llm.findings[rank]
    return {"what_it_does": e.what_it_does, "why_slow": e.why_slow, "what_to_try": e.what_to_try,
            "watch_out": e.watch_out}


def _finding(f: Finding, review: Review) -> dict:
    s = f.statement
    disk = s.disk_share
    return {
        "rank": f.rank,
        "new": f.new,
        "label": f.label,
        "kind": f.kind,
        "tables": list(f.tables),
        "role": s.rolname,
        "queryid": s.queryid,
        "rule": f.diagnosis,
        "headline": f.headline,
        "reason": f.reason,
        "explanation": f.explanation,
        "share_pct": _num(f.share_pct),
        "calls": s.calls,
        "calls_per_day": _num(s.calls_per_day),
        "mean_ms": _num(s.mean_ms),
        "blocks_per_call": _num(s.blocks_per_call),
        "rows_per_call": _num(s.rows_per_call),
        "disk_share": _num(disk, 4),
        "flags": list(f.flags),
        "candidate_index": f.candidate_index,
        "statistics": _statistics(f.statistics),
        "plan_note": f.plan_note,
        "statement": s.query,
        "explained": _explained(review.llm, f.rank),
        "hypothetical": _hypothetical(f.hypothetical),
        "trial": _trial(f.trial),
        "index_projection": _projection(f.index_projection),
        "option": {"text": f.option, "projection": _projection(f.option_projection)} if f.option else None,
        "rewrite": {"reason": f.rewrite.reason, "detail": f.rewrite.detail} if f.rewrite else None,
    }


def _inactive(s: InactiveStatement) -> dict:
    return {"label": s.label, "share_pct": _num(s.share_pct),
            "calls_per_day": _num(s.calls / s.days if s.days > 0 else s.calls),
            "expected_calls": _num(s.expected_calls, 1)}


def _hygiene(h: Hygiene) -> dict:
    return {
        "usage_window": _usage_window(h.usage_window),
        "unused": [{"index": u.index.name, "table": u.index.table_name, "schema": u.index.schema,
                    "bytes": u.index.bytes, "scans": u.index.idx_scan, "last_scan": _iso(u.index.last_idx_scan),
                    "table_writes": u.table_writes, "hide_check": _hide_check(u.hide_check)} for u in h.unused],
        "duplicates": [{"index": d.redundant.name, "table": d.redundant.table_name, "schema": d.redundant.schema,
                        "bytes": d.redundant.bytes, "scans": d.redundant.idx_scan, "covered_by": d.covered_by.name,
                        "hide_check": _hide_check(d.hide_check)}
                       for d in h.duplicates],
        "invalid": [{"index": ix.name, "table": ix.table_name, "schema": ix.schema, "bytes": ix.bytes}
                    for ix in h.invalid],
        "fk_missing": [{"constraint": m.fk.name, "table": m.fk.table_name, "schema": m.fk.schema,
                        "columns": list(m.fk.columns), "referenced_table": m.fk.referenced_table,
                        "table_rows": _int(m.reltuples)} for m in h.fk_missing],
    }


def _other_user(u: OtherUser) -> dict:
    return {"role": u.rolname, "share_pct": _num(u.share_pct), "hours": _num(u.hours),
            "slow_statements": u.slow_statements,
            "heaviest": [{"statement": s.query, "calls": s.calls, "mean_ms": _num(s.mean_ms),
                          "blocks_per_call": _num(s.blocks_per_call)} for s in u.heaviest]}


def _per_call(p: PerCall | None) -> dict | None:
    return None if p is None else {"mean_ms": _num(p.mean_ms), "blocks_per_call": _num(p.blocks_per_call)}


def _followup(fu: Followup) -> dict:
    d = fu.decision
    return {
        "label": fu.label,
        "queryid": fu.queryid,
        "previous_rank": fu.previous_rank,
        "previous_review_at": _iso(fu.previous_review_at),
        "current_rank": fu.current_rank,
        "status": fu.status,
        "index": fu.index,
        "decision": None if d is None else {"kind": d.kind, "reason": d.reason or None, "pr_url": d.pr_url or None},
        "result": fu.result,
        "before": _per_call(fu.before),
        "after": _per_call(fu.after),
        "after_since": _iso(fu.after_since),
        "writes_slower": fu.writes_slower,
        "read_ms_saved_per_day": _num(fu.read_ms_saved_per_day, 1),
        "write_ms_added_per_day": _num(fu.write_ms_added_per_day, 1),
        "revert_sql": fu.revert_sql,
        "notes": list(fu.notes),
    }


def _trial_summary(t: TrialSummary | None) -> dict | None:
    if t is None:
        return None
    return {"database": t.database or None, "host": t.host or None, "role": t.role or None, "tested": t.tested,
            "candidates": t.candidates, "statistics_tested": t.statistics_tested, "statistics": t.statistics,
            "statistics_distinct": t.statistics_distinct,
            "reason": t.reason or None, "warnings": list(t.warnings)}


def review_to_dict(review: Review) -> dict[str, Any]:
    """The review as plain JSON types. It holds no secrets and no sample values from the trial database."""
    return {
        "schema": SCHEMA_VERSION,
        "mirqab_version": __version__,
        "database": review.database,
        "source": review.source_name,
        "server_version": review.server_version,
        "generated_at": _iso(review.generated_at),
        "stopped": review.stopped or None,
        "period": _period(review.period),
        "covered_share_pct": _num(review.covered_share_pct),
        "projection": _projection_total(review.projection),
        "notes": list(review.notes),
        "roles": {"reviewed": list(review.app_roles), "auto_selected": review.roles_auto_selected,
                  "ignored": [{"role": r, "reason": why} for r, why in review.ignored_roles.items()]},
        "thresholds": {"min_calls": review.min_calls, "min_share_pct": _num(review.min_share_pct)},
        "findings": [_finding(f, review) for f in review.findings],
        "inactive": [_inactive(s) for s in review.inactive],
        "previous_reading": _iso(review.previous_reading),
        "followups": [_followup(fu) for fu in review.followups],
        "hygiene": _hygiene(review.hygiene),
        "other_users": [_other_user(u) for u in review.other_users],
        "hypopg": _hypopg(review.hypopg),
        "llm": {"model": review.llm.model, "overview": review.llm.overview or None} if review.llm else None,
        "trial": _trial_summary(review.trial),
        "slack": {"posted": review.delivery.posted, "messages": review.delivery.messages,
                  "error": review.delivery.error or None},
        "report_path": review.delivery.report_path,
    }


def error_to_dict(message: str) -> dict[str, Any]:
    return {"schema": SCHEMA_VERSION, "error": message}


def dumps(document: dict[str, Any]) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False)
