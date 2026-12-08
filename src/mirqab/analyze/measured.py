"""What one `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` shows: the totals, where the blocks go, named patterns, and where
the measured plan differs from the plan a finding was diagnosed from.

Pure functions over the plan JSON; nothing here reads the database. Conditions, filters, sort and group keys and
output lists are never read into the result: with sampled values in place they hold real data values.
"""

import json
import re
from dataclasses import dataclass

from mirqab import fmt
from mirqab.analyze.plans import SCAN_TYPES, PlanNode, build_tree, limit_sorts, main_children
from mirqab.models import (
    OBSERVE_DISK_BOUND,
    OBSERVE_FILTER_AFTER_READ,
    OBSERVE_HEAP_FETCHES,
    OBSERVE_REPEATED_PROBE,
    OBSERVE_SPILL,
    MeasuredNode,
    Observation,
    PlanDisagreement,
)

TOP_NODES = 3
TOP_NODE_MIN_SHARE = 0.10
REPEATED_PROBE_MIN_LOOPS = 100
REPEATED_PROBE_MIN_SHARE = 0.25
REPEATED_PROBE_NODE_MIN_SHARE = 0.05
FILTER_MIN_REMOVED = 1_000
FILTER_REMOVED_RATIO = 10
DISK_BOUND_SHARE = 0.5
DISK_BOUND_MIN_BLOCKS = 1_000
HEAP_FETCH_MIN = 100
HEAP_FETCH_SHARE = 0.3
FILTER_OBSERVATIONS = 2

# Rules that read a pattern in the planned access path of one table; a measured plan that reads that table another
# way does not support them, nor the candidate index built from them.
PLAN_DEPENDENT_RULES = ("seq_scan_big_table", "index_then_filter", "join_then_filter", "sort_before_limit")

_IO_TIMES = ("I/O Read Time", "Shared I/O Read Time", "Local I/O Read Time", "Temp I/O Read Time")
_INITPLAN = re.compile(r"(InitPlan \d+)")
_RETURNS = re.compile(r"returns ((?:\$\d+,?)+)")
_HIDDEN_KEYS = ("Plans", "Subplan Name")


@dataclass
class Totals:
    ms: float | None = None
    blocks: float | None = None
    blocks_read: float | None = None
    io_ms: float | None = None
    rows: float | None = None
    temp_blocks: float | None = None


def shared_blocks(data: dict) -> float:
    return float(data.get("Shared Hit Blocks") or 0) + float(data.get("Shared Read Blocks") or 0)


def has_buffers(root: PlanNode) -> bool:
    return any("Shared Hit Blocks" in n.data or "Shared Read Blocks" in n.data for n in root.walk())


def totals(output: dict) -> Totals:
    plan = output["Plan"]
    root = build_tree(plan)
    buffers = has_buffers(root)
    io = [float(plan[k]) for k in _IO_TIMES if plan.get(k) is not None]
    temp = [float(plan[k]) for k in ("Temp Read Blocks", "Temp Written Blocks") if plan.get(k) is not None]
    ms = output.get("Execution Time")
    loops = float(plan.get("Actual Loops") or 1)
    return Totals(ms=None if ms is None else float(ms),
                  blocks=shared_blocks(plan) if buffers else None,
                  blocks_read=float(plan.get("Shared Read Blocks") or 0) if buffers else None,
                  io_ms=sum(io) if io else None,
                  rows=float(plan.get("Actual Rows") or 0) * max(loops, 1.0),
                  temp_blocks=sum(temp) if temp else None)


def _walk_except(node: PlanNode, skip: PlanNode):
    if node is skip:
        return
    yield node
    for child in node.children:
        yield from _walk_except(child, skip)


def _text(node: PlanNode) -> str:
    return json.dumps({k: v for k, v in node.data.items() if k not in _HIDDEN_KEYS}, default=str)


def _references(sub: PlanNode) -> list[re.Pattern]:
    """How the rest of the plan refers to an InitPlan's output: `(InitPlan 1).col1` (PostgreSQL 16+), or the `$n` it
    returns (`InitPlan 1 (returns $0)`, before 16)."""
    name = sub.data.get("Subplan Name") or ""
    patterns = []
    if m := _INITPLAN.match(name):
        patterns.append(re.compile(re.escape(f"({m.group(1)})") + r"\.col\d+"))
    if m := _RETURNS.search(name):
        patterns += [re.compile(rf"(?<![\w$]){re.escape(p)}(?!\d)") for p in m.group(1).split(",") if p]
    return patterns


def _evaluators(attach: PlanNode, sub: PlanNode) -> list[PlanNode]:
    """The nodes, in execution order, that run an InitPlan hanging from `attach`: the CTE Scans of a CTE, or the nodes
    whose expressions use its output."""
    name = sub.data.get("Subplan Name") or ""
    if name.startswith("CTE "):
        cte = name[4:]
        return [n for n in _walk_except(attach, sub) if n.type == "CTE Scan" and n.data.get("CTE Name") == cte]
    patterns = _references(sub)
    if not patterns:
        return []
    return [n for n in _walk_except(attach, sub) if any(p.search(_text(n)) for p in patterns)]


def exclusive_blocks(root: PlanNode) -> dict[int, float]:
    """Each node's own shared blocks, keyed by id(node): its buffers minus its children's. EXPLAIN reports buffers
    inclusive of everything that ran while the node ran, summed over its loops. A SubPlan runs inside the node it
    hangs from, so subtracting it there is right. An InitPlan (and a CTE) runs where its output is first used,
    which can be a node below the one it hangs from: there its blocks are counted in that node and its ancestors, so
    they are moved from the node that uses it back to the node it hangs from. The exclusive blocks of all nodes sum
    to the root's."""
    own = {id(n): shared_blocks(n.data) for n in root.walk()}
    exclusive = {id(n): own[id(n)] - sum(own[id(c)] for c in n.children) for n in root.walk()}
    for attach in root.walk():
        for sub in attach.children:
            amount = own[id(sub)]
            if sub.relationship != "InitPlan" or amount <= 0:
                continue
            takers = _evaluators(attach, sub)
            if not takers or takers[0] is attach:
                continue
            remaining = amount
            for taker in takers:
                take = min(remaining, max(exclusive[id(taker)], 0.0))
                exclusive[id(taker)] -= take
                remaining -= take
                if remaining <= 0:
                    break
            exclusive[id(attach)] += amount - remaining
    return exclusive


def _scan_indexes(node: PlanNode) -> list[str]:
    """The indexes a scan reads through: its own, or a Bitmap Heap Scan's bitmap index scans (not its sub-plans')."""
    if node.data.get("Index Name"):
        return [node.data["Index Name"]]
    if node.type != "Bitmap Heap Scan":
        return []
    found, queue = [], list(main_children(node))
    while queue:
        child = queue.pop(0)
        if child.data.get("Index Name") and child.data["Index Name"] not in found:
            found.append(child.data["Index Name"])
        queue.extend(main_children(child))
    return found


def breakdown(root: PlanNode) -> list[MeasuredNode]:
    """Every node in plan order with its exclusive blocks, loops, rows, rows removed by a filter and heap fetches."""
    blocks = exclusive_blocks(root) if has_buffers(root) else {}
    total = shared_blocks(root.data)
    out = []
    for node in root.walk():
        d = node.data
        loops = float(d.get("Actual Loops") or 0)
        per_loop = float(d.get("Actual Rows") or 0)
        removed = None
        if "Rows Removed by Filter" in d or "Rows Removed by Join Filter" in d:
            removed = (float(d.get("Rows Removed by Filter") or 0)
                       + float(d.get("Rows Removed by Join Filter") or 0)) * loops
        heap = d.get("Heap Fetches")
        own = blocks.get(id(node), 0.0)
        indexes = _scan_indexes(node)
        out.append(MeasuredNode(
            node=node.type, relation=node.relation, index=", ".join(indexes) if indexes else None,
            relationship=node.relationship if node.relationship in ("InitPlan", "SubPlan") else None,
            loops=loops, rows_per_loop=per_loop, rows=per_loop * loops, rows_removed_by_filter=removed,
            heap_fetches=None if heap is None else float(heap), blocks=own,
            share_pct=100 * own / total if total else 0.0))
    return out


def top_nodes(nodes: list[MeasuredNode]) -> list[MeasuredNode]:
    """The nodes that read the most blocks: the first TOP_NODES, and any other with TOP_NODE_MIN_SHARE of the total."""
    ranked = sorted((n for n in nodes if n.blocks > 0), key=lambda n: n.blocks, reverse=True)
    return [n for i, n in enumerate(ranked) if i < TOP_NODES or n.share_pct >= 100 * TOP_NODE_MIN_SHARE]


def article(word: str) -> str:
    return "an" if word[:1].upper() in "AEIOU" else "a"


def node_label(n: MeasuredNode) -> str:
    text = n.node
    if n.relation:
        text += f" on {n.relation}"
    if n.index:
        text += f" using {fmt.and_(n.index.split(', '))}"
    return text


def _short_label(n: MeasuredNode) -> str:
    return f"{n.node} on {n.relation}" if n.relation else n.node


def _times(loops: float) -> str:
    return "once" if loops == 1 else f"{fmt.num(loops)} times"


def _repeated_probe(nodes: list[MeasuredNode], total: float | None) -> Observation | None:
    if not total:
        return None
    probes = sorted((n for n in nodes if n.loops >= REPEATED_PROBE_MIN_LOOPS
                     and n.blocks >= REPEATED_PROBE_NODE_MIN_SHARE * total), key=lambda n: n.blocks, reverse=True)
    share = sum(n.blocks for n in probes) / total
    if not probes or share < REPEATED_PROBE_MIN_SHARE:
        return None
    pct = fmt.pct(100 * share)
    if len(probes) == 1:
        n = probes[0]
        return Observation(OBSERVE_REPEATED_PROBE,
                           f"{pct} of the blocks are {article(n.node)} {node_label(n)}, run {_times(n.loops)}, "
                           f"{fmt.count(n.blocks_per_loop, 'block')} each.",
                           f"{pct} of blocks are {article(n.node)} {_short_label(n)} run {_times(n.loops)}.")
    loops = {n.loops for n in probes}
    runs = (f"run {_times(probes[0].loops)} each" if len(loops) == 1
            else "run " + fmt.and_([fmt.num(n.loops) for n in probes]) + " times")
    parts = [f"{article(n.node)} {node_label(n)} ({fmt.count(n.blocks_per_loop, 'block')} each)" for n in probes]
    names = [f"{article(n.node)} {_short_label(n)}" for n in probes]
    return Observation(OBSERVE_REPEATED_PROBE, f"{pct} of the blocks are {fmt.and_(parts)}, {runs}.",
                       f"{pct} of blocks are {fmt.and_(names)}, {runs}.")


def _filters(pairs: list[tuple[PlanNode, MeasuredNode]]) -> list[Observation]:
    found = []
    for node, n in pairs:
        removed = n.rows_removed_by_filter
        if removed is None or removed < FILTER_MIN_REMOVED or removed < FILTER_REMOVED_RATIO * max(n.rows, 1.0):
            continue
        which = "filter" if "Rows Removed by Filter" in node.data else "join filter"
        loops = f" over {fmt.num(n.loops)} loops" if n.loops > 1 else ""
        found.append((removed, Observation(
            OBSERVE_FILTER_AFTER_READ,
            f"{article(n.node).capitalize()} {node_label(n)} reads {fmt.num(removed + n.rows)} rows{loops} and its "
            f"{which} removes {fmt.num(removed)} of them to return {fmt.count(n.rows, 'row')}.",
            f"{node_label(n)} removes {fmt.num(removed)} rows by its {which} to return {fmt.num(n.rows)}.")))
    found.sort(key=lambda item: item[0], reverse=True)
    return [o for _, o in found[:FILTER_OBSERVATIONS]]


def _spill(root: PlanNode, t: Totals) -> Observation | None:
    parts = []
    for node in root.walk():
        d = node.data
        method = str(d.get("Sort Method") or "")
        if node.type in ("Sort", "Incremental Sort") and (d.get("Sort Space Type") == "Disk"
                                                          or method.startswith("external")):
            used = d.get("Sort Space Used")
            size = f", {fmt.size(float(used) * 1024)} on disk" if used is not None else ""
            parts.append(f"a Sort spills to disk ({method or 'external'}{size})")
        elif node.type == "Hash" and int(d.get("Hash Batches") or 1) > 1:
            parts.append(f"a Hash spills to disk in {int(d['Hash Batches'])} batches")
        elif node.type == "Aggregate" and (int(d.get("HashAgg Batches") or 1) > 1 or float(d.get("Disk Usage") or 0)):
            parts.append("a HashAggregate spills to disk")
    if parts:
        text = "; ".join(parts)
        return Observation(OBSERVE_SPILL, text[:1].upper() + text[1:] + ": it does not fit in work_mem.",
                           f"{parts[0]}.")
    if t.temp_blocks:
        return Observation(OBSERVE_SPILL, f"It writes {fmt.count(t.temp_blocks, 'temporary block')}: a sort, hash or "
                                          "materialisation does not fit in work_mem.",
                           f"it spills {fmt.count(t.temp_blocks, 'temporary block')} to disk.")
    return None


def _heap_fetches(nodes: list[MeasuredNode]) -> Observation | None:
    for n in sorted(nodes, key=lambda n: n.heap_fetches or 0, reverse=True):
        heap = n.heap_fetches
        if n.node != "Index Only Scan" or heap is None or heap < HEAP_FETCH_MIN or heap < HEAP_FETCH_SHARE * n.rows:
            continue
        share = fmt.pct(100 * heap / n.rows) if n.rows else "all"
        return Observation(OBSERVE_HEAP_FETCHES,
                           f"The {node_label(n)} still visits the table for {fmt.num(heap)} of "
                           f"{fmt.count(n.rows, 'row')} ({share}): those pages are not marked all-visible, which "
                           "VACUUM does.",
                           f"the {node_label(n)} visits the table for {share} of its rows.")
    return None


def _disk(t: Totals) -> Observation | None:
    if t.io_ms is not None and t.ms and t.io_ms >= DISK_BOUND_SHARE * t.ms and t.blocks_read:
        share = fmt.pct(100 * min(t.io_ms / t.ms, 1.0))
        return Observation(OBSERVE_DISK_BOUND,
                           f"Most of the time is reading from disk: {fmt.ms(t.io_ms)} of {fmt.ms(t.ms)}, "
                           f"{fmt.count(t.blocks_read, 'block')} read from disk.",
                           f"{share} of the time is reading from disk.")
    if t.io_ms is None and t.blocks and t.blocks_read and t.blocks_read >= DISK_BOUND_MIN_BLOCKS \
            and t.blocks_read >= DISK_BOUND_SHARE * t.blocks:
        return Observation(OBSERVE_DISK_BOUND,
                           f"Most blocks came from disk: {fmt.num(t.blocks_read)} of {fmt.num(t.blocks)}. The time "
                           "spent reading is not known (track_io_timing is off).",
                           f"{fmt.pct(100 * t.blocks_read / t.blocks)} of blocks came from disk.")
    return None


def observations(root: PlanNode, nodes: list[MeasuredNode], t: Totals) -> list[Observation]:
    """The named patterns of a measured plan, strongest first. `nodes` is `breakdown(root)`."""
    pairs = list(zip(root.walk(), nodes, strict=True))
    found = [_repeated_probe(nodes, t.blocks), *_filters(pairs), _spill(root, t), _heap_fetches(nodes), _disk(t)]
    return [o for o in found if o is not None]


# --- the measured plan against the planned one -----------------------------------------------------------------


def accesses(root: PlanNode) -> dict[str, list[tuple[str, tuple[str, ...]]]]:
    """How the plan reads each table: (node type, indexes) per scan, in plan order without repeats."""
    out: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for node in root.walk():
        if node.type in SCAN_TYPES and node.relation:
            access = (node.type, tuple(_scan_indexes(node)))
            found = out.setdefault(node.relation, [])
            if access not in found:
                found.append(access)
    return out


def _access_text(table: str, items: list[tuple[str, tuple[str, ...]]]) -> str:
    parts = []
    for node, indexes in items:
        text = f"{article(node)} {node} on {table}"
        if indexes:
            text += f" using {fmt.and_(list(indexes))}"
        parts.append(text)
    return fmt.and_(parts)


def _plain(items: list[tuple[str, tuple[str, ...]]]) -> str:
    return "; ".join(node + (f" using {', '.join(indexes)}" if indexes else "") for node, indexes in items)


def disagreements(planned: dict | None, measured: dict, planned_words: str, diagnosed_table: str | None = None,
                  rule: str = "") -> list[PlanDisagreement]:
    """Where the measured plan reads a table through another node type or index than the planned one, the diagnosed
    table first. A diagnosed table the measured plan does not read at all, and, for `sort_before_limit`, a sort below
    the limit that is gone, count too."""
    if planned is None:
        return []
    before, after = build_tree(planned), build_tree(measured)
    was, now = accesses(before), accesses(after)
    out = []
    for table in sorted(was, key=lambda t: t != diagnosed_table):
        if table in now and sorted(was[table]) != sorted(now[table]):
            out.append(PlanDisagreement(
                table, _plain(was[table]), _plain(now[table]),
                f"With sampled values the planner uses {_access_text(table, now[table])}, not "
                f"{_access_text(table, was[table])} as in the {planned_words}."))
        elif table not in now and table == diagnosed_table:
            out.append(PlanDisagreement(table, _plain(was[table]), "not read",
                                        f"With sampled values the planner does not read {table} at all, unlike the "
                                        f"{planned_words}."))
    if rule == "sort_before_limit" and limit_sorts(before) and not limit_sorts(after):
        out.append(PlanDisagreement(None, "Sort below the Limit", "no Sort below the Limit",
                                    "With sampled values the planner does not sort every matching row before the "
                                    f"limit, as the {planned_words} does."))
    return out


def support(rule: str, diagnosed_table: str | None, planned: dict | None, found: list[PlanDisagreement],
            has_candidate: bool) -> tuple[bool | None, bool | None]:
    """(whether the measured plan supports the finding's rule, and its candidate index): None for a rule that does not
    depend on the planned access path, or without a planned plan."""
    if rule not in PLAN_DEPENDENT_RULES or planned is None:
        return None, None
    against = any(d.table is None or diagnosed_table is None or d.table == diagnosed_table for d in found)
    return not against, (not against) if has_candidate else None
