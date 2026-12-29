import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from mirqab.analyze.params import base_type
from mirqab.sqllex import mask_sql, split_comments

SCAN_TYPES = {"Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan", "Tid Scan", "Tid Range Scan"}
SUBTREE_RELATIONSHIPS = {"SubPlan", "InitPlan"}
PASS_THROUGH = {"Gather Merge", "Gather", "Result", "Subquery Scan", "Unique"}

_PARAM = re.compile(r"\$(\d+)")
_PLAN_OUTPUT = re.compile(r"\((?:InitPlan|SubPlan) \d+\)\.col\d+")
_QUOTED = re.compile(r'"((?:[^"]|"")+)"')
_BARE = re.compile(r"(?<![\w$'.\"])([a-z_][a-z0-9_]*)(?![\w$'\"(])")
_SQL_WORDS = {"and", "or", "not", "is", "null", "true", "false", "any", "all", "in", "like", "ilike", "text",
              "integer", "bigint", "uuid", "boolean", "numeric", "timestamp", "with", "without", "time",
              "zone", "date", "interval", "character", "varying", "hashed", "subplan", "initplan", "array",
              "between", "distinct", "from", "jsonb", "json", "smallint", "double", "precision", "real",
              "bpchar", "name", "oid", "regclass", "now", "current_timestamp", "lower", "upper", "coalesce",
              "case", "when", "then", "else", "end", "some", "similar", "to", "collate", "escape", "row"}


@dataclass
class PlanNode:
    data: dict
    parent: "PlanNode | None" = None
    children: list["PlanNode"] = field(default_factory=list)

    @property
    def type(self) -> str:
        return self.data.get("Node Type", "")

    @property
    def relation(self) -> str | None:
        return self.data.get("Relation Name")

    @property
    def relationship(self) -> str:
        return self.data.get("Parent Relationship", "")

    def walk(self) -> Iterator["PlanNode"]:
        yield self
        for child in self.children:
            yield from child.walk()


def normalize_plan(value) -> dict | None:
    """Accept EXPLAIN (FORMAT JSON) output as a parsed list, a JSON string, or a one-row result."""
    if isinstance(value, list) and value and isinstance(value[0], dict) and "QUERY PLAN" in value[0]:
        value = value[0]["QUERY PLAN"]
    if isinstance(value, list) and value and isinstance(value[0], dict) and len(value[0]) == 1 \
            and "Plan" not in value[0]:
        value = next(iter(value[0].values()))
    if isinstance(value, (bytes, bytearray)):
        value = value.decode()
    if isinstance(value, str):
        value = json.loads(value)
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict) and "Plan" in value:
        return value["Plan"]
    if isinstance(value, dict) and "Node Type" in value:
        return value
    return None


def build_tree(plan: dict, parent: PlanNode | None = None) -> PlanNode:
    node = PlanNode(plan, parent)
    node.children = [build_tree(child, node) for child in plan.get("Plans", []) or []]
    return node


def strip_qualifier(cond: str) -> str:
    return re.sub(r'(?<![\w"])(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z_0-9]*)\.(?="|[A-Za-z_])', "", cond)


_CAST = re.compile(
    r"::(?:timestamp(?:\(\d\))? with(?:out)? time zone|time with(?:out)? time zone|character varying"
    r"|double precision|bit varying|\"(?:[^\"]|\"\")+\"|[a-z_][a-z0-9_]*)(?:\(\d+(?:,\d+)?\))?(?:\[\])?"
)
_ATOM_IN_PARENS = re.compile(
    r"(?<!ANY )(?<!ALL )(?<!IN )\((\"(?:[^\"]|\"\")+\"|\$\d+|[A-Za-z_][\w.]*|'(?:[^']|'')*')\)"
)


def pretty_condition(cond: str, placeholders: bool = False) -> str:
    """Readable condition text. `placeholders`: the plan came from substituted values, so $n are plan outputs."""
    text = _PLAN_OUTPUT.sub("a parameter", cond)
    if placeholders:
        text = re.sub(r"(?<![\w$])\$\d+", "a parameter", text)
    text = _CAST.sub("", text)
    previous = None
    while previous != text:
        previous = text
        text = _ATOM_IN_PARENS.sub(r"\1", text)
    while text.startswith("(") and text.endswith(")") and _balanced(text[1:-1]):
        text = text[1:-1]
    return text


def _balanced(text: str) -> bool:
    depth = 0
    for ch in mask_sql(text):
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            return False
    return depth == 0


def _normalize_params(cond: str) -> str:
    return re.sub(r"(?<![\w$])\$\d+", "?", _PLAN_OUTPUT.sub("?", cond))


def signature(node: PlanNode) -> tuple:
    d = node.data
    return (node.relation,
            _normalize_params(strip_qualifier(d.get("Index Cond") or d.get("Recheck Cond") or "")),
            _normalize_params(strip_qualifier(d.get("Filter") or "")))


def is_param_result(node: PlanNode) -> bool:
    """An InitPlan that only computes a value (what a substituted (SELECT NULL::type) becomes)."""
    return node.type == "Result" and node.relationship == "InitPlan" and not node.children


def main_children(node: PlanNode) -> list[PlanNode]:
    return [c for c in node.children if c.relationship not in SUBTREE_RELATIONSHIPS]


def plan_shape(root: PlanNode) -> list[str]:
    shape = []
    for node in root.walk():
        if is_param_result(node):
            continue
        label = node.type + (f" on {node.relation}" if node.relation else "")
        if node.data.get("Index Name"):
            label += f" using {node.data['Index Name']}"
        shape.append(label)
    return shape


def index_conditions(node: PlanNode) -> list[str]:
    conds = []
    if node.data.get("Index Cond"):
        conds.append(node.data["Index Cond"])
    if node.type == "Bitmap Heap Scan":
        for child in node.walk():
            if child is not node and child.type == "Bitmap Index Scan" and child.data.get("Index Cond"):
                conds.append(child.data["Index Cond"])
        if not conds and node.data.get("Recheck Cond"):
            conds.append(node.data["Recheck Cond"])
    return conds


def estimated_loops(node: PlanNode) -> float:
    """How often the planner expects `node` to run per execution: the outer side's rows of every nested loop it is on
    the inner side of, multiplied."""
    loops, cur = 1.0, node
    while cur.parent is not None:
        parent = cur.parent
        if parent.type == "Nested Loop" and cur.relationship == "Inner":
            outer = next((c for c in main_children(parent) if c.relationship == "Outer"), None)
            if outer is not None:
                loops *= max(1.0, float(outer.data.get("Plan Rows") or 1))
        cur = parent
    return loops


_LIMIT_PASS_THROUGH = {"Result", "Gather", "Gather Merge", "Subquery Scan"}


def limit_cap(node: PlanNode) -> float | None:
    """The rows of a LIMIT that stops `node` early: one right above it, with only pass-through nodes that filter
    nothing between. A Bitmap Index Scan builds its whole bitmap first, so no LIMIT stops it."""
    if node.type == "Bitmap Index Scan":
        return None
    cur = node.parent
    while cur is not None:
        if cur.type == "Limit":
            rows = float(cur.data.get("Plan Rows") or 0)
            return rows if rows > 0 else None
        if cur.type not in _LIMIT_PASS_THROUGH or cur.data.get("Filter"):
            return None
        cur = cur.parent
    return None


def index_names(node: PlanNode) -> list[str]:
    return [n.data["Index Name"] for n in node.walk() if n.data.get("Index Name")]


@dataclass
class Condition:
    """`value_equality_columns`: compared with `=` to a parameter, an expression or an outer column (not a constant).
    `constant_terms`: the conjuncts a partial index can hold (a boolean column, NOT column, IS [NOT] NULL/TRUE/FALSE,
    `=` or `<>` a constant), rendered for an index; `constant_columns` are their columns. `wrapped_columns` are used
    only inside a function or a cast that a plain index on the column cannot serve."""
    columns: list[str]
    equality_columns: list[str]
    simple: bool
    predicate_sql: str | None
    join_columns: list[str] = field(default_factory=list)
    value_equality_columns: list[str] = field(default_factory=list)
    range_columns: list[str] = field(default_factory=list)
    constant_terms: list[str] = field(default_factory=list)
    constant_columns: list[str] = field(default_factory=list)
    range_bounds: dict[str, int] = field(default_factory=dict)
    wrapped_columns: list[str] = field(default_factory=list)


def _parse_condition(text: str):
    prepared = _PARAM.sub(lambda m: f" :p{m.group(1)} ", _PLAN_OUTPUT.sub(" :initplan ", text))
    try:
        return sqlglot.parse_one(prepared, read="postgres")
    except Exception:
        return None


_TEXT_TYPES = (exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR)


def _column_name(node: exp.Expression) -> str | None:
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    if isinstance(node, exp.Column) and isinstance(node.this, exp.Identifier):
        ident = node.this
        return ident.this if ident.quoted else ident.this.lower()
    return None


def _keeps_index_usable(target: exp.DataType, type_: str | None) -> bool:
    """Whether a btree on a column of `type_` serves the column cast to `target`: its own type (a domain's base type),
    or varchar as text and the reverse. A length or precision in the cast changes the value. An unknown type counts as
    text."""
    source = None
    if type_ is not None:
        try:
            source = exp.DataType.build(base_type(type_), dialect="postgres")
        except sqlglot.errors.ParseError:
            return target.sql(dialect="postgres") == base_type(type_)
        if target == source:
            return True
    if target.expressions:
        return False
    if target.this in _TEXT_TYPES:
        return source is None or source.this in _TEXT_TYPES
    if target.this == exp.DataType.Type.BPCHAR:
        return source is not None and source.this in (exp.DataType.Type.CHAR, exp.DataType.Type.BPCHAR)
    return source is not None and target.this == source.this


def _index_column(node: exp.Expression, types: dict[str, str] | None) -> str | None:
    """The column whose plain index serves this expression: bare, or under casts that keep the index usable."""
    name = _column_name(node)
    if name is None:
        return None
    while isinstance(node, (exp.Paren, exp.Cast)):
        if isinstance(node, exp.Cast) and not _keeps_index_usable(node.to, (types or {}).get(name)):
            return None
        node = node.this
    return name


def _is_constant(node: exp.Expression) -> bool:
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    if isinstance(node, exp.Neg):
        node = node.this
    return isinstance(node, (exp.Literal, exp.Boolean))


def _conjuncts(node: exp.Expression) -> list[exp.Expression]:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.left) + _conjuncts(node.right)
    return [node]


def _simple_predicate(node: exp.Expression, types: dict[str, str] | None = None) -> bool:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Not):
        inner = node.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        return _index_column(inner, types) is not None or (isinstance(inner, exp.Is)
                                                           and _simple_predicate(inner, types))
    if _index_column(node, types) is not None:
        return True
    if isinstance(node, exp.Is):
        return _index_column(node.this, types) is not None and isinstance(node.expression, (exp.Null, exp.Boolean))
    if isinstance(node, (exp.EQ, exp.NEQ)):
        return (_index_column(node.left, types) is not None and _is_constant(node.right)) or \
               (_index_column(node.right, types) is not None and _is_constant(node.left))
    return False


def _clean_for_index(node: exp.Expression) -> exp.Expression:
    def transform(n: exp.Expression) -> exp.Expression:
        if isinstance(n, exp.Column) and n.table:
            return exp.Column(this=n.this.copy())
        if isinstance(n, exp.Cast) and (n.to.this in _TEXT_TYPES or _column_name(n) is not None):
            return n.this.copy()
        if isinstance(n, exp.Paren) and isinstance(n.this, (exp.Column, exp.Literal, exp.Paren)):
            return n.this.copy()
        return n

    result = node.copy()
    for _ in range(6):
        before = result.sql(dialect="postgres")
        result = result.transform(transform)
        if result.sql(dialect="postgres") == before:
            break
    return result


def _quote_ident(name: str) -> str:
    if re.fullmatch(r"[a-z_][a-z0-9_]*", name) and name not in _SQL_WORDS:
        return name
    return '"' + name.replace('"', '""') + '"'


def _outer_column(node: exp.Expression, own: set[str]) -> bool:
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    return bool(own) and isinstance(node, exp.Column) and bool(node.table) and node.table not in own


def parse_condition(text: str | None, alias: str | None = None, relation: str | None = None,
                    types: dict[str, str] | None = None) -> Condition:
    """`alias`/`relation`: the scanned node; columns qualified with any other name are outer references. `types`: the
    type of each column of the scanned table, as far as known."""
    if not text:
        return Condition([], [], True, None)
    own = {n for n in (alias, relation) if n}
    tree = _parse_condition(text)
    if tree is None:
        cols = _regex_columns(_drop_outer_columns(text, own))
        return Condition(cols, [], False, None)
    columns: list[str] = []
    for col in tree.find_all(exp.Column, bfs=False):
        name = _column_name(col)
        if name and name not in columns and not _outer_column(col, own):
            columns.append(name)
    equality: list[str] = []
    joins: list[str] = []
    for eq in tree.find_all(exp.EQ, bfs=False):
        for side, other in ((eq.left, eq.right), (eq.right, eq.left)):
            name = _index_column(side, types)
            if not name or _outer_column(side, own):
                continue
            outer = _outer_column(other, own)
            if (outer or _column_name(other) is None) and name not in equality:
                equality.append(name)
            if outer and name not in joins:
                joins.append(name)
    parts = _conjuncts(tree)
    simple = all(_simple_predicate(p, types) for p in parts)
    predicate = None
    if simple:
        rendered = [_clean_for_index(p).sql(dialect="postgres") for p in parts]
        predicate = " AND ".join(rendered)
        predicate = re.sub(r"^\((.*)\)$", r"\1", predicate) if len(parts) == 1 else predicate
    cond = Condition(columns, equality, simple, predicate, joins)
    for part in parts:
        _classify_term(part, own, cond, types)
    served = {*cond.equality_columns, *cond.range_columns, *cond.constant_columns}
    for part in parts:
        for name in _wrapped_columns(part, own, types):
            if name not in served:
                _add(cond.wrapped_columns, name)
    return cond


def _wrapped_columns(part: exp.Expression, own: set[str], types: dict[str, str] | None) -> list[str]:
    while isinstance(part, (exp.Paren, exp.Not)):
        part = part.this
    if isinstance(part, exp.Or):
        return []
    found = []
    for col in part.find_all(exp.Column, bfs=False):
        name = _column_name(col)
        if name is None or _outer_column(col, own):
            continue
        top = col
        while top is not part and isinstance(top.parent, (exp.Paren, exp.Cast)):
            top = top.parent
        wrapped = _index_column(top, types) is None
        while top is not part and not wrapped:
            top = top.parent
            operator = isinstance(top, exp.Connector) or (top is part and isinstance(top, exp.Binary))
            wrapped = isinstance(top, exp.Func) and not operator
        if wrapped:
            found.append(name)
    return found


def _add(items: list[str], name: str) -> None:
    if name not in items:
        items.append(name)


def _own_column(node: exp.Expression, own: set[str], types: dict[str, str] | None) -> str | None:
    name = _index_column(node, types)
    return name if name is not None and not _outer_column(node, own) else None


def _reads_own_column(node: exp.Expression, own: set[str]) -> bool:
    return _column_name(node) is not None and not _outer_column(node, own)


_RANGE_TYPES = (exp.GT, exp.GTE, exp.LT, exp.LTE)


def _classify_term(part: exp.Expression, own: set[str], cond: Condition, types: dict[str, str] | None) -> None:
    node = part
    while isinstance(node, exp.Paren):
        node = node.this
    if _simple_predicate(node, types) and not any(_outer_column(c, own) for c in node.find_all(exp.Column)):
        rendered = _clean_for_index(node).sql(dialect="postgres")
        rendered = re.sub(r"^\((.*)\)$", r"\1", rendered) if _balanced(rendered[1:-1]) else rendered
        _add(cond.constant_terms, rendered)
        for col in node.find_all(exp.Column):
            if (name := _column_name(col)) is not None:
                _add(cond.constant_columns, name)
        return
    if isinstance(node, exp.EQ):
        for side, other in ((node.left, node.right), (node.right, node.left)):
            name = _own_column(side, own, types)
            if name is not None and (_outer_column(other, own) or (_column_name(other) is None
                                                                   and not _is_constant(other))):
                _add(cond.value_equality_columns, name)
        return
    if isinstance(node, _RANGE_TYPES):
        for side, other in ((node.left, node.right), (node.right, node.left)):
            name = _own_column(side, own, types)
            if name is not None and not _reads_own_column(other, own):
                _add(cond.range_columns, name)
                cond.range_bounds[name] = cond.range_bounds.get(name, 0) + 1
                return
    if isinstance(node, exp.Between) and (name := _own_column(node.this, own, types)) is not None:
        _add(cond.range_columns, name)
        cond.range_bounds[name] = cond.range_bounds.get(name, 0) + 2


_QUALIFIED = re.compile(r'(?<![\w"])("(?:[^"]|"")+"|[A-Za-z_]\w*)\.(?:"(?:[^"]|"")+"|[A-Za-z_]\w*)')


def _drop_outer_columns(text: str, own: set[str]) -> str:
    if not own:
        return text
    out = list(text)
    for m in _QUALIFIED.finditer(mask_sql(text, identifiers=False, comments=False)):
        qualifier = m.group(1)
        name = qualifier[1:-1].replace('""', '"') if qualifier.startswith('"') else qualifier
        if name not in own:
            out[m.start():m.end()] = " " * (m.end() - m.start())
    return "".join(out)


def _regex_columns(text: str) -> list[str]:
    cleaned = strip_qualifier(mask_sql(text, identifiers=False, comments=False))
    cols: list[str] = []
    for m in _QUOTED.finditer(cleaned):
        name = m.group(1).replace('""', '"')
        if name not in cols:
            cols.append(name)
    for m in _BARE.finditer(_QUOTED.sub(" ", cleaned)):
        name = m.group(1)
        if name in _SQL_WORDS or name in cols or re.fullmatch(r"p\d+", name):
            continue
        cols.append(name)
    return cols


def ordered_columns(*conds: Condition) -> list[str]:
    out: list[str] = []
    for cond in conds:
        for name in cond.equality_columns:
            if name not in out:
                out.append(name)
    for cond in conds:
        for name in cond.columns:
            if name not in out:
                out.append(name)
    return out


@dataclass
class CandidateShape:
    """Key columns (equality, then at most one range column), the partial-index condition, and the range column."""
    columns: list[str]
    predicate: str | None
    range_column: str | None = None
    predicate_columns: list[str] = field(default_factory=list)
    range_two_sided: bool = False


def candidate_shape(*conds: Condition, extra_terms: tuple[str, ...] = ()) -> CandidateShape | None:
    """Equality columns first, then at most one range column, never a column the conditions do not constrain. Every
    constant condition becomes the partial-index condition instead of a key column. `extra_terms` are constant
    conditions known to hold for the statement (the partial condition of the index the plan already uses)."""
    terms: list[str] = []
    predicate_columns: list[str] = []
    for cond in conds:
        for term in cond.constant_terms:
            _add(terms, term)
        for name in cond.constant_columns:
            _add(predicate_columns, name)
    for text in extra_terms:
        extra = parse_condition(text)
        for term in extra.constant_terms:
            _add(terms, term)
        for name in extra.constant_columns:
            _add(predicate_columns, name)
    columns: list[str] = []
    for cond in conds:
        for name in cond.value_equality_columns:
            _add(columns, name)
    range_column = next((name for cond in conds for name in cond.range_columns if name not in columns), None)
    if range_column is not None:
        columns.append(range_column)
    if not columns:
        columns = list(predicate_columns)
    if not columns:
        return None
    predicate = " AND ".join(sorted(terms)) if terms else None
    bounds = sum(cond.range_bounds.get(range_column, 0) for cond in conds) if range_column else 0
    return CandidateShape(columns, predicate, range_column, predicate_columns, bounds >= 2)


def serves_all(shape: CandidateShape, texts: list[str], alias: str | None, relation: str | None,
               types: dict[str, str] | None = None) -> bool:
    """Whether an index of `shape` applies every one of these conditions through its key columns or its partial-index
    condition, so a scan of it filters nothing."""
    own = {n for n in (alias, relation) if n}
    for text in texts:
        tree = _parse_condition(text)
        if tree is None:
            return False
        for part in _conjuncts(tree):
            cond = Condition([], [], False, None)
            _classify_term(part, own, cond, types)
            served = {c for c in cond.value_equality_columns + cond.range_columns if c in shape.columns}
            served |= {c for c in cond.constant_columns if c in shape.predicate_columns}
            read = {_column_name(c) for c in part.find_all(exp.Column) if not _outer_column(c, own)}
            if not served or not read <= served:
                return False
    return True


def candidate_index_sql(table: str, columns: list[str], predicate: str | None = None,
                        include: list[str] | None = None) -> str:
    base = table.rsplit(".", 1)[-1]
    suffix = "partial" if predicate else "idx"
    name = "_".join([base, *columns, suffix])
    if len(name) > 63:
        name = name[:63]
    qualified = ".".join(_quote_ident(p) for p in table.split("."))
    cols = ", ".join(_quote_ident(c) for c in columns)
    sql = f"CREATE INDEX CONCURRENTLY {_quote_ident(name)} ON {qualified} ({cols})"
    if include:
        sql += f" INCLUDE ({', '.join(_quote_ident(c) for c in include)})"
    if predicate:
        sql += f" WHERE {predicate}"
    return sql + ";"


def _always_quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def statistics_name(table: str, columns: list[str]) -> str:
    return "_".join([table, *columns, "stats"])[:63]


def candidate_statistics_sql(schema: str, table: str, columns: list[str]) -> str:
    cols = ", ".join(_always_quote(c) for c in columns)
    return (f"CREATE STATISTICS {_always_quote(statistics_name(table, columns))} (dependencies) ON {cols} "
            f"FROM {_always_quote(schema)}.{_always_quote(table)};")


def subtree_roots(root: PlanNode) -> list[PlanNode]:
    roots = []
    for node in root.walk():
        if node is root or is_param_result(node):
            continue
        if node.relationship in SUBTREE_RELATIONSHIPS:
            roots.append(node)
        elif node.relationship == "Inner" and node.parent is not None and node.parent.type == "Nested Loop" \
                and node.type not in SCAN_TYPES and node.type not in ("Bitmap Index Scan", "Materialize",
                                                                      "Memoize", "Hash"):
            roots.append(node)
    return roots


def repeated_lookups(root: PlanNode) -> tuple[int, tuple] | None:
    roots = subtree_roots(root)
    if len(roots) < 2:
        return None
    root_ids = {id(r) for r in roots}
    counts: dict[tuple, set[int]] = {}
    for sub in roots:
        stack = [sub]
        while stack:
            node = stack.pop()
            if node is not sub and id(node) in root_ids:
                continue
            stack.extend(node.children)
            if node.type in SCAN_TYPES and node.relation:
                sig = signature(node)
                if sig[1] or sig[2]:
                    counts.setdefault(sig, set()).add(id(sub))
    best = max(counts.items(), key=lambda kv: len(kv[1]), default=None)
    if best and len(best[1]) >= 2:
        return len(best[1]), best[0]
    return None


def limit_sorts(root: PlanNode) -> list[tuple[PlanNode, PlanNode]]:
    found = []
    for node in root.walk():
        if node.type != "Limit":
            continue
        children = main_children(node)
        child = children[0] if children else None
        while child is not None and child.type in PASS_THROUGH and main_children(child):
            child = main_children(child)[0]
        if child is not None and child.type == "Sort":
            found.append((node, child))
    return found


def rewrite_as_select(sql: str, *, renumber: bool = True) -> str | None:
    """Turn a simple UPDATE/DELETE into a SELECT with the same scan, for readers without write privileges. With
    `renumber`, the remaining $n are numbered from $1 again, as a plan without values needs."""
    _, body, _ = split_comments(sql)
    masked = mask_sql(body)
    depth0 = _depth_zero_keywords(masked)
    words = [w for _, w in depth0]
    if not words or words[0] not in ("UPDATE", "DELETE"):
        return None
    pos = {w: p for p, w in reversed(depth0)}

    def section(start_kw: str, end_kws: tuple[str, ...]) -> str | None:
        if start_kw not in pos:
            return None
        start = pos[start_kw] + len(start_kw)
        ends = [pos[k] for k in end_kws if k in pos and pos[k] > start]
        return body[start:min(ends) if ends else len(body)].strip().rstrip(";").strip()

    if words[0] == "UPDATE":
        target = section("UPDATE", ("SET",))
        extra = section("FROM", ("WHERE", "RETURNING")) if "FROM" in pos and pos["FROM"] > pos.get("SET", 0) \
            else None
    else:
        if "FROM" not in pos:
            return None
        target = section("FROM", ("USING", "WHERE", "RETURNING"))
        extra = section("USING", ("WHERE", "RETURNING"))
    where = section("WHERE", ("RETURNING",))
    if not target or (where and re.match(r"CURRENT\s+OF\b", where, re.I)):
        return None
    sql_out = f"SELECT 1 FROM {target}" + (f", {extra}" if extra else "") + (f" WHERE {where}" if where else "")
    return renumber_params(sql_out) if renumber else sql_out


def _depth_zero_keywords(masked: str) -> list[tuple[int, str]]:
    found, depth = [], 0
    for m in re.finditer(r"[()]|\b(UPDATE|DELETE|SET|FROM|USING|WHERE|RETURNING|WITH)\b", masked, re.I):
        tok = m.group(0)
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        elif depth == 0:
            found.append((m.start(), tok.upper()))
    return found


def renumber_params(sql: str) -> str:
    mapping: dict[str, int] = {}
    masked = mask_sql(sql)
    out, last = [], 0
    for m in _PARAM.finditer(masked):
        new = mapping.setdefault(m.group(1), len(mapping) + 1)
        out.append(sql[last:m.start()])
        out.append(f"${new}")
        last = m.end()
    out.append(sql[last:])
    return "".join(out)
