"""Index publication checks for consumers of Mirqab review documents."""
import math
import subprocess
from dataclasses import dataclass

from mirqab import trial, write_probe
from mirqab.index_evidence import BUCKETS, RUNS, representative
from mirqab.index_summary import comparison, summary
from mirqab.sources.base import UnsafeQueryError


@dataclass(frozen=True)
class IndexCheck:
    reason: str | None
    markdown: str = ""

    @property
    def ready(self) -> bool:
        return self.reason is None and bool(self.markdown)


def check_index(finding: dict, *, benchmark: bool = False) -> IndexCheck:
    """Check one exported finding. Only explicit benchmark mode may launch local Docker.

    A read-only preview can explain a rejection but cannot authorize publication.
    The benchmark always runs locally, ignoring any write timings in the input.
    """
    try:
        candidate = trial.parse_candidate(finding.get("candidate_index") or "")
        reason = _reason(finding, candidate.table)
        if reason or not benchmark:
            return IndexCheck(reason)
        try:
            timings = write_probe.measure(candidate)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
            return IndexCheck(f"synthetic write comparison unavailable ({type(exc).__name__})")
        return IndexCheck(None, _markdown(finding, timings))
    except (UnsafeQueryError, AttributeError, TypeError, KeyError, ValueError, OverflowError):
        return IndexCheck("invalid index candidate or measurement document")


def positive(*values):
    return all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in values)


def _reason(finding, table):
    if finding.get("decision"):
        return "a decision is already recorded"
    projection = finding.get("index_projection") or finding.get("index_screen") or {}
    if (projection.get("kind") != "index" or projection.get("counted") is not True
            or projection.get("confidence") != "normal"):
        return "missing counted index projection with normal confidence"
    h, t, m = (finding.get(key) or {} for key in ("hypothetical", "trial", "measured"))
    workload = ("calls", "calls_per_day", "mean_ms", "blocks_per_call")
    if (not finding.get("role") or not finding.get("queryid")
            or not positive(*(finding.get(k) for k in workload))):
        return "missing application workload statistics"
    if (h.get("status") != "would_use" or not positive(h.get("cost_before"), h.get("cost_after"), h.get("index_bytes"))
            or h["cost_after"] >= h["cost_before"]):
        return "HypoPG needs a lower cost and a size estimate"
    if m.get("status") != "measured":
        return "missing a completed production EXPLAIN ANALYZE"
    if m.get("candidate_supported") is not True:
        return "production EXPLAIN ANALYZE did not confirm the proposed access path"
    scans = [n for n in m.get("nodes") or [] if n.get("relation") == table and positive(n.get("loops"))]
    if len(scans) != 1 or not positive(scans[0].get("rows")):
        return f"production probe needs one nonempty scan of {table} below any aggregate"
    if not positive(m.get("blocks"), m.get("ms")) or not 0.5 <= m["blocks"] / finding["blocks_per_call"] <= 2:
        return "production probe outside 0.5–2× the workload blocks per call or missing timing"
    if (t.get("status") != "confirmed" or not positive(t.get("production_rows"), t.get("trial_rows"))
            or not representative(t["trial_rows"], t["production_rows"])):
        return "need a confirmed trial on at least 10,000 rows and 10% of production"
    drift = t.get("schema_difference") or {}
    if (t.get("missing_samples") != [] or t.get("unanalyzed_tables") != [] or drift.get("plan_uses")
            or drift.get("production_only")
            or any(t.get(f"timed_out_{side}") is not False for side in ("before", "after"))):
        return "incomplete staging sample, timeout or schema difference"
    for metric in ("ms", "blocks"):
        before, after = t.get(metric + "_before"), t.get(metric + "_after")
        if not positive(before, after) or after >= before:
            return f"staging trial needs lower {metric}"
    e = finding.get("index_evidence") or {}
    if e.get("reason"):
        return e["reason"]
    if (e.get("role") != finding["role"] or e.get("queryid") != finding["queryid"]
            or e.get("table") != table or e.get("candidate") != finding["candidate_index"]
            or not isinstance(e.get("overlaps"), list) or type(e.get("writes")) is not int or e["writes"] < 0
            or type(e.get("all_visible")) not in (int, float) or not 0 <= e["all_visible"] <= 1):
        return "missing matching production catalog, visibility or write statistics"
    pairs = e.get("pairs") or []
    if e.get("runs") != RUNS or tuple(p.get("group") for p in pairs) != BUCKETS:
        return "need five paired staging runs for each of four key groups"
    sizes = set()
    for pair in pairs:
        a, b = pair.get("before") or {}, pair.get("after") or {}
        if not positive(a.get("rows"), b.get("rows")) or a["rows"] != b["rows"]:
            return "empty or inconsistent matching row counts in staging"
        sizes.add(a["rows"])
        for side in (a, b):
            if (not positive(side.get("ms"), side.get("max_ms"), side.get("blocks")) or side["max_ms"] < side["ms"]
                    or any(type(side.get(k)) not in (int, float) or not math.isfinite(side[k]) or side[k] < 0
                           for k in ("reads", "removed", "heap"))):
                return "incomplete staging measurements"
        for metric in ("ms", "blocks"):
            if b[metric] > 1.05 * a[metric] or (pair["group"] != "small" and b[metric] >= a[metric]):
                return f"{pair['group']} staging group did not pass the {metric} comparison"
    if len(sizes) < 2:
        return "sampled keys did not cover different match counts"
    return None


def _markdown(f, w):
    e = f.get("index_evidence") or {}
    h, t = f["hypothetical"], f["trial"]
    changes = summary(h["cost_before"], h["cost_after"], t["blocks_before"], t["blocks_after"],
                      t["trial_rows"], t["production_rows"])
    m = f["measured"]
    scan = next(n for n in m["nodes"] if n["relation"] == e["table"] and n["loops"])
    access = scan["node"] + (f" via `{scan['index']}`" if scan.get("index") else "")
    lines = [
        "### Index comparison", "",
        *(f"- {line}" for line in changes.splitlines()), "",
        "Planner cost is an estimate. Block counts include cache hits and reads. "
        "Production runtime savings remain unverified.", "",
        "### Production sample and staging comparisons", "",
        f"{f['calls']:,} production calls. The measured production {access} on `{e['table']}` "
        f"matched {scan['rows']:,} rows in {m['ms']:.3f} ms and touched {m['blocks']:,} shared blocks "
        f"versus {f['blocks_per_call']:.1f} per call on average.",
        f"Production pages all-visible: {e['all_visible']:.1%}. Inserts, non-HOT updates and deletes since "
        f"the statistics reset: {e['writes']:,}. Valid indexes sharing the first key: "
        + (", ".join(f"`{name}`" for name in e["overlaps"]) or "none") + ".", "",
        "Staging groups by frequency in up to 50,000 qualifying rows. One warm-up and five executions "
        "per side per group. Each scan used the candidate after the build. Medians except for the maximum time.", "",
        "| Group | Matches | ms | Max ms | Shared blocks | Reads | Filtered rows | Heap fetches¹ |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for pair in e["pairs"]:
        a, b = pair["before"], pair["after"]
        cells = [comparison(a[k], b[k]) if k == "blocks" else f"{a[k]:g} → {b[k]:g}"
                 for k in ("ms", "max_ms", "blocks", "reads", "removed", "heap")]
        lines.append(f"| {pair['group']} | {a['rows']:,} | " + " | ".join(cells) + " |")
    lines += ["", "¹ PostgreSQL reports heap fetches for index-only scans. Absent counters display as zero.",
              "Group frequencies do not establish the production request mix. Validate savings after deployment.", "",
              "### Synthetic write overhead", "",
              "Isolated PostgreSQL 17, six alternating pairs of 1,000 rows. Both tables have a primary key "
              "and a first-key index. UUID columns reproduce key and INCLUDE counts. All rows qualify. "
              "These timings exclude production contention and do not predict production write latency.", ""]
    for i, operation in enumerate(("Insert", "Indexed-key update")):
        before, after = w["baseline"][i], w["candidate"][i]
        lines.append(f"- {operation} median per batch {before:.3f} → {after:.3f} ms ({after / before - 1:+.1%})")
    return "\n".join(lines) + "\n\n"
