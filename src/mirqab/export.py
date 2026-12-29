"""The machine-readable review: one JSON document, described by docs/review.schema.json."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mirqab import __version__
from mirqab.config import redact_document
from mirqab.models import (
    CONFIDENCE_NORMAL,
    Attempt,
    Decision,
    Delivery,
    Dependency,
    DuplicateIndex,
    Explanation,
    Finding,
    Followup,
    ForeignKeyInfo,
    HiddenStatement,
    HideCheck,
    Hygiene,
    HypopgSummary,
    HypotheticalResult,
    InactiveStatement,
    IndexInfo,
    LlmExplanations,
    MeasuredNode,
    MeasuredRun,
    Measurement,
    MissingFkIndex,
    Observation,
    OtherUser,
    PerCall,
    Period,
    PeriodStatement,
    PlanDisagreement,
    PlanSummary,
    Projection,
    ProjectionTotal,
    Review,
    RewriteCandidate,
    SchemaDifference,
    StatisticsCandidate,
    StatisticsTrial,
    TrialResult,
    TrialSummary,
    UnusedIndex,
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


def _measured(m: MeasuredRun | None) -> dict | None:
    if m is None:
        return None
    return {
        "status": m.status, "reason": m.reason or None, "sample_values": m.sample_values or None,
        "ms": _num(m.ms), "blocks": _num(m.blocks), "blocks_read": _num(m.blocks_read), "io_ms": _num(m.io_ms),
        "rows": _num(m.rows), "temp_blocks": _num(m.temp_blocks), "top_node": m.top_node,
        "nodes": [{"node": n.node, "relation": n.relation, "index": n.index, "relationship": n.relationship,
                   "loops": _num(n.loops), "rows_per_loop": _num(n.rows_per_loop), "rows": _num(n.rows),
                   "rows_removed_by_filter": _num(n.rows_removed_by_filter), "heap_fetches": _num(n.heap_fetches),
                   "blocks": _num(n.blocks), "blocks_per_loop": _num(n.blocks_per_loop), "share_pct": _num(n.share_pct)}
                  for n in m.nodes],
        "observations": [{"kind": o.kind, "sentence": o.sentence, "short": o.short} for o in m.observations],
        "disagreements": [{"table": d.table, "planned": d.planned, "measured": d.measured, "sentence": d.sentence}
                          for d in m.disagreements],
        "rule_supported": m.rule_supported, "candidate_supported": m.candidate_supported,
        "summary": m.summary or None, "caveat": m.caveat or None,
    }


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


def _decision(d: Decision | None) -> dict | None:
    if d is None:
        return None
    return {"kind": d.kind, "reason": d.reason or None, "pr_url": d.pr_url or None, "decided_at": _iso(d.decided_at)}


def _attempt(a: Attempt) -> dict:
    return {"by": a.by, "reason": a.reason, "attempted_at": _iso(a.attempted_at)}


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
        **({"index_evidence": f.index_evidence} if f.index_evidence is not None else {}),
        "index_projection": _projection(f.index_projection),
        "option": {"text": f.option, "projection": _projection(f.option_projection)} if f.option else None,
        "rewrite": {"reason": f.rewrite.reason, "detail": f.rewrite.detail} if f.rewrite else None,
        "measured": _measured(f.measured),
        "decision": _decision(f.decision),
        "attempts": [_attempt(a) for a in f.attempts],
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
    return {
        "label": fu.label,
        "queryid": fu.queryid,
        "previous_rank": fu.previous_rank,
        "previous_review_at": _iso(fu.previous_review_at),
        "current_rank": fu.current_rank,
        "status": fu.status,
        "index": fu.index,
        "decision": _decision(fu.decision),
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
                  "error": review.delivery.error or None, "channel_id": review.delivery.channel_id or None,
                  "thread_ts": review.delivery.thread_ts or None, "attached": list(review.delivery.attached),
                  "not_attached": review.delivery.not_attached or None},
        "report_path": review.delivery.report_path,
    }


class ReviewDocumentError(ValueError):
    """The document is not a review that `mirqab run --json` printed."""


def _time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value.replace("Z", "+00:00"))


def _measurement(blocks: float | None, ms: float | None, timed_out: bool) -> Measurement | None:
    if blocks is None and ms is None and not timed_out:
        return None
    return Measurement(blocks=blocks, ms=ms, timed_out=timed_out)


def _plan(cost: float | None) -> PlanSummary | None:
    return None if cost is None else PlanSummary(node="", index=None, cost=cost)


def _difference_from(d: dict | None) -> SchemaDifference | None:
    if d is None:
        return None
    return SchemaDifference(tables=list(d["tables"]), staging_only=list(d["staging_only"]),
                            production_only=list(d["production_only"]), plan_uses=list(d["plan_uses"]))


def _projection_from(d: dict | None) -> Projection | None:
    if d is None:
        return None
    return Projection(kind=d["kind"], share_saved_pct=d["share_saved_pct"],
                      hours_per_day_saved=d["hours_per_day_saved"], basis=d["basis"], ceiling=d["ceiling"],
                      confidence=d.get("confidence") or CONFIDENCE_NORMAL,
                      blocks_per_call_before=d.get("blocks_per_call_before"),
                      blocks_per_call_after=d.get("blocks_per_call_after"), blocks_per_row=d.get("blocks_per_row"),
                      rows_estimate_before=d.get("rows_estimate_before"),
                      rows_estimate_after=d.get("rows_estimate_after"), reason=d.get("reason") or "",
                      counted=d.get("counted", True), not_counted_reason=d.get("not_counted_reason"))


def _trial_from(d: dict | None, database: str) -> TrialResult | None:
    if d is None:
        return None
    return TrialResult(
        status=d["status"], reason=d.get("reason") or "", database=database, trial_rows=d.get("trial_rows"),
        production_rows=d.get("production_rows"),
        build_seconds=d["build_ms"] / 1000 if d.get("build_ms") is not None else None,
        index_bytes=d.get("index_bytes"), plan_before=_plan(d.get("cost_before")),
        plan_after=_plan(d.get("cost_after")),
        measured_before=_measurement(d.get("blocks_before"), d.get("ms_before"), d.get("timed_out_before", False)),
        measured_after=_measurement(d.get("blocks_after"), d.get("ms_after"), d.get("timed_out_after", False)),
        missing_samples=list(d.get("missing_samples") or []),
        unanalyzed_tables=list(d.get("unanalyzed_tables") or []), existing_index=d.get("existing_index"),
        existing_used=d.get("existing_index_used"), build_wait_seconds=d.get("build_wait_s"),
        schema_difference=_difference_from(d.get("schema_difference")))


def _statistics_from(d: dict | None, database: str) -> StatisticsCandidate | None:
    if d is None:
        return None
    t, trial = d.get("trial"), None
    if t is not None:
        trial = StatisticsTrial(
            status=t["status"], reason=t.get("reason") or "", database=database,
            estimate_before=t.get("estimate_before"), estimate_after=t.get("estimate_after"),
            actual_before=t.get("actual_before"), actual_after=t.get("actual_after"),
            plan_changed=t.get("plan_changed"),
            measured_before=_measurement(t.get("blocks_before"), t.get("ms_before"), t.get("timed_out_before", False)),
            measured_after=_measurement(t.get("blocks_after"), t.get("ms_after"), t.get("timed_out_after", False)),
            missing_samples=list(t.get("missing_samples") or []), trial_rows=t.get("trial_rows"),
            production_rows=t.get("production_rows"),
            dependencies=[Dependency(list(x["columns"]), x["column"], x["degree"])
                          for x in t.get("dependencies") or []],
            unanalyzed_tables=list(t.get("unanalyzed_tables") or []),
            schema_difference=_difference_from(t.get("schema_difference")))
    return StatisticsCandidate(schema=d["schema"], table=d["table"], columns=list(d["columns"]), sql=d["sql"],
                               estimated_rows=d.get("estimated_rows"), readers=d.get("other_statements") or 0,
                               trial=trial, projection=_projection_from(d.get("projection")))


def _hide_check_from(d: dict | None) -> HideCheck | None:
    if d is None:
        return None
    return HideCheck(status=d["status"], reason=d.get("reason") or "", statements=[
        HiddenStatement(queryid=s["queryid"], rolname=s["rolname"], label=s["label"], outcome=s["outcome"],
                        uses_after=s.get("uses_after"), node_after=s.get("node_after"),
                        cost_before=s.get("cost_before"), cost_after=s.get("cost_after"), reason=s.get("reason") or "")
        for s in d.get("statements") or []])


def _measured_from(d: dict | None) -> MeasuredRun | None:
    if d is None:
        return None
    return MeasuredRun(
        status=d["status"], reason=d.get("reason") or "", sample_values=d.get("sample_values") or "", ms=d.get("ms"),
        blocks=d.get("blocks"), blocks_read=d.get("blocks_read"), io_ms=d.get("io_ms"), rows=d.get("rows"),
        temp_blocks=d.get("temp_blocks"), top_node=d.get("top_node"),
        nodes=[MeasuredNode(node=n["node"], relation=n.get("relation"), index=n.get("index"),
                            relationship=n.get("relationship"), loops=n.get("loops") or 0.0,
                            rows_per_loop=n.get("rows_per_loop") or 0.0, rows=n.get("rows") or 0.0,
                            rows_removed_by_filter=n.get("rows_removed_by_filter"),
                            heap_fetches=n.get("heap_fetches"), blocks=n.get("blocks") or 0.0,
                            share_pct=n.get("share_pct") or 0.0) for n in d.get("nodes") or []],
        observations=[Observation(o["kind"], o["sentence"], o.get("short") or o["sentence"])
                      for o in d.get("observations") or []],
        disagreements=[PlanDisagreement(x.get("table"), x["planned"], x["measured"], x["sentence"])
                       for x in d.get("disagreements") or []],
        rule_supported=d.get("rule_supported"), candidate_supported=d.get("candidate_supported"),
        summary=d.get("summary") or "", caveat=d.get("caveat") or "")


def _statement(rolname: str, queryid: str, query: str, calls: int, mean_ms: float, blocks_per_call: float,
               rows_per_call: float, disk_share: float | None, days: float) -> PeriodStatement:
    total = mean_ms * calls
    return PeriodStatement(rolname=rolname, queryid=queryid, calls=calls, total_exec_time=total,
                           rows=rows_per_call * calls, shared_blks_hit=blocks_per_call * calls, shared_blks_read=0,
                           read_time=(disk_share or 0.0) * total, query=query, days=days)


def _decision_from(d: dict | None) -> Decision | None:
    if d is None:
        return None
    return Decision(kind=d["kind"], reason=d.get("reason") or "", pr_url=d.get("pr_url") or "",
                    decided_at=_time(d.get("decided_at")))


def _finding_from(d: dict, days: float, trial_database: str) -> Finding:
    calls, per_day = d["calls"], d.get("calls_per_day") or 0
    statement = _statement(d["role"], d["queryid"], d["statement"], calls, d["mean_ms"], d["blocks_per_call"],
                           d["rows_per_call"], d.get("disk_share"), calls / per_day if per_day else days)
    tables = list(d["tables"])
    default = f"{d['kind']} on {', '.join(tables)}" if tables else d["kind"]
    option = d.get("option")
    rewrite = d.get("rewrite")
    h = d.get("hypothetical")
    return Finding(
        rank=d["rank"], statement=statement, kind=d["kind"], tables=tables,
        caller="" if d["label"] == default else d["label"], share_pct=d["share_pct"], diagnosis=d["rule"],
        headline=d["headline"], explanation=d["explanation"], reason=d.get("reason") or "",
        candidate_index=d.get("candidate_index"), flags=list(d.get("flags") or []), plan_note=d.get("plan_note") or "",
        hypothetical=None if h is None else HypotheticalResult(
            status=h["status"], reason=h.get("reason") or "", cost_before=h.get("cost_before"),
            cost_after=h.get("cost_after"), index_bytes=h.get("index_bytes"), plan_node=h.get("plan_node")),
        trial=_trial_from(d.get("trial"), trial_database),
        index_evidence=d.get("index_evidence"),
        statistics=_statistics_from(d.get("statistics"), trial_database),
        option=option["text"] if option else None,
        option_projection=_projection_from(option.get("projection")) if option else None,
        index_projection=_projection_from(d.get("index_projection")), new=d.get("new"),
        rewrite=RewriteCandidate(rewrite["reason"], rewrite["detail"]) if rewrite else None,
        measured=_measured_from(d.get("measured")), decision=_decision_from(d.get("decision")),
        attempts=[Attempt(a["by"], a["reason"], _time(a.get("attempted_at"))) for a in d.get("attempts") or []])


def _index(ids: dict[tuple[str, str], int], schema: str, table: str, name: str, nbytes: int = 0, scans: int = 0,
           last_scan: str | None = None) -> IndexInfo:
    index_id = ids.setdefault((schema, name), len(ids) + 1)
    return IndexInfo(index_id=index_id, table_id=0, schema=schema, table_name=table, name=name, definition="",
                     bytes=nbytes, idx_scan=scans, last_idx_scan=_time(last_scan), is_unique=False, is_primary=False,
                     is_valid=True, backs_constraint=False, method="btree", predicate=None, columns=[], opclasses=[],
                     has_expressions=False)


def _hygiene_from(d: dict) -> Hygiene:
    ids: dict[tuple[str, str], int] = {}
    w = d.get("usage_window")
    return Hygiene(
        usage_window=None if w is None else UsageWindow(kind=w["kind"], since=_time(w.get("since")),
                                                        days=w.get("days")),
        unused=[UnusedIndex(_index(ids, u["schema"], u["table"], u["index"], u["bytes"], u["scans"],
                                   u.get("last_scan")), u["table_writes"], _hide_check_from(u.get("hide_check")))
                for u in d["unused"]],
        duplicates=[DuplicateIndex(_index(ids, x["schema"], x["table"], x["index"], x["bytes"], x.get("scans") or 0),
                                   _index(ids, x["schema"], x["table"], x["covered_by"]),
                                   _hide_check_from(x.get("hide_check"))) for x in d["duplicates"]],
        invalid=[_index(ids, x["schema"], x["table"], x["index"], x["bytes"]) for x in d["invalid"]],
        fk_missing=[MissingFkIndex(ForeignKeyInfo(constraint_id=i, name=m["constraint"], table_id=0, schema=m["schema"],
                                                  table_name=m["table"], referenced_table=m["referenced_table"],
                                                  columns=list(m["columns"])), m.get("table_rows") or 0)
                    for i, m in enumerate(d["fk_missing"], start=1)])


def _followup_from(d: dict) -> Followup:
    before, after = d.get("before"), d.get("after")
    return Followup(
        label=d["label"], queryid=d["queryid"], rolname="", previous_rank=d["previous_rank"],
        previous_review_at=_time(d["previous_review_at"]), status=d["status"], index=d.get("index"),
        decision=_decision_from(d.get("decision")),
        result=d.get("result"),
        before=None if before is None else PerCall(before["mean_ms"], before["blocks_per_call"]),
        after=None if after is None else PerCall(after["mean_ms"], after["blocks_per_call"]),
        writes_slower=d.get("writes_slower", False), read_ms_saved_per_day=d.get("read_ms_saved_per_day"),
        write_ms_added_per_day=d.get("write_ms_added_per_day"), revert_sql=d.get("revert_sql"),
        notes=list(d.get("notes") or []), current_rank=d.get("current_rank"), after_since=_time(d.get("after_since")))


def _other_user_from(d: dict, days: float) -> OtherUser:
    heaviest = [_statement(d["role"], "", s["statement"], s["calls"], s["mean_ms"], s["blocks_per_call"], 0.0, None,
                           days) for s in d["heaviest"]]
    return OtherUser(rolname=d["role"], share_pct=d["share_pct"], hours=d["hours"], heaviest=heaviest,
                     slow_statements=d["slow_statements"])


def review_from_dict(doc: dict[str, Any]) -> Review:
    """A review from the document `review_to_dict` made, for rendering it again. The document leaves out a few
    details the reports can show (plan node names, what a candidate index touches, the vacuum table, the roles
    table), so a report rendered from it lacks those parts."""
    if not isinstance(doc, dict) or "error" in doc:
        raise ReviewDocumentError("the document is an error document, not a review")
    if doc.get("schema") != SCHEMA_VERSION:
        raise ReviewDocumentError(f"unsupported schema {doc.get('schema')!r}; this Mirqab reads schema "
                                  f"{SCHEMA_VERSION}")
    try:
        return _review_from(doc)
    except (KeyError, TypeError, ValueError) as exc:
        raise ReviewDocumentError(f"the document is not a complete review: {type(exc).__name__} {exc}") from None


def _review_from(doc: dict[str, Any]) -> Review:
    p = doc.get("period")
    period = None if p is None else Period(statements=[], start=_time(p["start"]), end=_time(p["end"]),
                                           first_run=p["first_run"])
    days = period.days if period is not None else 1.0
    summary = doc.get("trial")
    trial_database = (summary or {}).get("database") or ""
    findings = [_finding_from(f, days, trial_database) for f in doc["findings"]]
    roles, thresholds = doc["roles"], doc["thresholds"]
    llm = doc.get("llm")
    explained = {f["rank"]: Explanation(**f["explained"]) for f in doc["findings"] if f.get("explained")}
    t = doc.get("projection")
    hypopg = doc.get("hypopg")
    slack = doc.get("slack") or {}
    scope_total_ms = 0.0
    if findings and findings[0].share_pct > 0:
        scope_total_ms = findings[0].statement.total_exec_time / (findings[0].share_pct / 100)
    return Review(
        database=doc["database"], source_name=doc["source"], server_version=doc["server_version"],
        generated_at=_time(doc["generated_at"]), period=period, findings=findings,
        hygiene=_hygiene_from(doc["hygiene"]), app_roles=list(roles["reviewed"]),
        ignored_roles={r["role"]: r["reason"] for r in roles["ignored"]}, roles_auto_selected=roles["auto_selected"],
        min_calls=thresholds["min_calls"], min_share_pct=thresholds["min_share_pct"], scope_total_ms=scope_total_ms,
        notes=list(doc["notes"]), stopped=doc.get("stopped") or "",
        other_users=[_other_user_from(u, days) for u in doc["other_users"]],
        llm=None if llm is None else LlmExplanations(model=llm["model"], overview=llm.get("overview") or "",
                                                     findings=explained),
        previous_reading=_time(doc.get("previous_reading")),
        inactive=[InactiveStatement(label=s["label"], share_pct=s["share_pct"], calls=s["calls_per_day"] * days,
                                    days=days, expected_calls=s["expected_calls"]) for s in doc["inactive"]],
        hypopg=None if hypopg is None else HypopgSummary(
            installed_version=hypopg.get("installed_version"), available_version=hypopg.get("available_version"),
            used=hypopg.get("used", False), note=hypopg.get("note") or "", suggestion=hypopg.get("suggestion") or ""),
        trial=None if summary is None else TrialSummary(
            database=summary.get("database") or "", host=summary.get("host") or "", role=summary.get("role") or "",
            candidates=summary["candidates"], tested=summary["tested"], statistics=summary.get("statistics", 0),
            statistics_tested=summary.get("statistics_tested", 0),
            statistics_distinct=summary.get("statistics_distinct", 0), reason=summary.get("reason") or "",
            warnings=list(summary.get("warnings") or [])),
        followups=[_followup_from(fu) for fu in doc["followups"]],
        delivery=Delivery(posted=slack.get("posted", False), messages=slack.get("messages", 0),
                          error=slack.get("error") or "", report_path=doc.get("report_path"),
                          attached=list(slack.get("attached") or []), not_attached=slack.get("not_attached") or "",
                          channel_id=slack.get("channel_id") or "", thread_ts=slack.get("thread_ts") or ""),
        projection=None if t is None else ProjectionTotal(
            share_saved_pct=t["share_saved_pct"], hours_per_day_saved=t["hours_per_day_saved"],
            ceiling_share_pct=t["ceiling_share_pct"], ceiling_hours_per_day=t["ceiling_hours_per_day"],
            estimated=t["findings_estimated"], ceilings=t["findings_with_ceiling"],
            not_counted=dict(t.get("not_counted") or {})))


def load_review(source: Path | dict[str, Any]) -> Review:
    """A review saved with `mirqab run --json > review.json`, or that document already parsed."""
    if isinstance(source, dict):
        return review_from_dict(source)
    try:
        doc = json.loads(source.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ReviewDocumentError(f"{source} is not JSON: {exc}") from None
    return review_from_dict(doc)


REVIEW_ELEMENT_ID = "mirqab-review"
EMBEDDED = re.compile(r'<script type="application/json" id="' + REVIEW_ELEMENT_ID + r'">(.*?)</script>', re.DOTALL)


def embedded_review(review: Review, secrets: list[str] | None = None) -> str:
    """The review document as an inert data element for the full HTML report. Every `<` is written as \\u003c, so
    no text in the review can close the element."""
    text = json.dumps(redact_document(review_to_dict(review), list(secrets or [])), ensure_ascii=False,
                      allow_nan=False, separators=(",", ":"))
    return (f'<script type="application/json" id="{REVIEW_ELEMENT_ID}">' + text.replace("<", "\\u003c")
            + "</script>")


def review_from_html(content: bytes | str) -> Review:
    """The review embedded in a full HTML report. Raises ReviewDocumentError when the page carries none."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    match = EMBEDDED.search(text)
    if match is None:
        raise ReviewDocumentError("the page carries no review document")
    try:
        doc = json.loads(match.group(1))
    except ValueError as exc:
        raise ReviewDocumentError(f"the embedded review is not JSON: {exc}") from None
    return load_review(doc)


def error_to_dict(message: str) -> dict[str, Any]:
    return {"schema": SCHEMA_VERSION, "error": message}


def dumps(document: dict[str, Any]) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False)
