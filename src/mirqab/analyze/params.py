"""Replace $n placeholders with values a plain EXPLAIN can plan.

Used when the source cannot send $n (Metabase binds them as real JDBC parameters) or the server
has no EXPLAIN (GENERIC_PLAN) (PostgreSQL < 16).
"""

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from mirqab.analyze.sqltext import bare_name
from mirqab.sqllex import mask_sql


class ColumnType(str):
    """A domain column's declared type, with the type under the domain in `base`."""
    base: str

    def __new__(cls, declared: str, base: str = "") -> "ColumnType":
        self = super().__new__(cls, declared)
        self.base = base or declared
        return self


def base_type(type_: str) -> str:
    return type_.base if isinstance(type_, ColumnType) else type_


ColumnTypes = dict[tuple[str, str], str]

_PARAM = re.compile(r"(?<![\w$])\$(\d+)(?!\w)")
_TYPED_LITERAL = re.compile(r"\b(timestamptz|timestamp|date|time|interval)\s+\$(\d+)(?!\w)", re.IGNORECASE)
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like, exp.ILike)
_BOOLEAN_PARENTS = (exp.Where, exp.And, exp.Or, exp.Not, exp.Having)
_ARITHMETIC = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)
_INTEGER_TYPES = {"smallint": "smallint", "int2": "smallint", "integer": "integer", "int": "integer",
                  "int4": "integer", "bigint": "bigint", "int8": "bigint"}
_INTEGER_FUNCTIONS = (exp.StrPosition, exp.Length, exp.ArraySize)
_INTEGER_ANONYMOUS = {"cardinality", "array_length", "char_length", "character_length", "octet_length",
                      "bit_length", "strpos", "length", "position"}
MAX_LIMIT = 1000
DEFAULT_LIMIT = 50


@dataclass
class Substitution:
    sql: str
    replacements: dict[int, str] = field(default_factory=dict)
    untyped: list[int] = field(default_factory=list)


def _identifier(ident) -> str:
    if isinstance(ident, exp.Identifier):
        return ident.this if ident.quoted else ident.this.lower()
    return str(ident or "")


def _table_name(table: exp.Table) -> str:
    return _identifier(table.args.get("this"))


def _alias(table: exp.Expression) -> str:
    alias = table.args.get("alias")
    return _identifier(alias.this) if alias is not None else ""


def _sources(node: exp.Expression) -> list[exp.Table]:
    """Tables named directly in this scope's FROM / JOIN / USING / target, not in nested subqueries."""
    found: list[exp.Table] = []
    for key in ("this", "from_", "from", "joins", "using", "tables"):
        value = node.args.get(key)
        for item in value if isinstance(value, list) else [value]:
            if item is None:
                continue
            if isinstance(item, exp.Schema):
                item = item.this
            if isinstance(item, (exp.From, exp.Join)):
                item = item.this
            if isinstance(item, exp.Table):
                found.append(item)
    return found


def _scopes(node: exp.Expression):
    current = node.parent
    while current is not None:
        if isinstance(current, (exp.Select, exp.Update, exp.Delete, exp.Insert)):
            yield current
        current = current.parent


class _Resolver:
    def __init__(self, tree: exp.Expression, types: ColumnTypes):
        self.types = types
        self.by_table: dict[str, dict[str, str]] = {}
        for (table, column), type_ in types.items():
            self.by_table.setdefault(bare_name(table), {})[column] = type_
        self.all_tables = list(tree.find_all(exp.Table))

    def column_type(self, column: exp.Column) -> str | None:
        ref = self.column_ref(column)
        return ref[1] if ref else None

    def column_ref(self, column: exp.Column) -> tuple[str, str] | None:
        name = _identifier(column.this)
        qualifier = _identifier(column.args.get("table")) if column.args.get("table") else ""
        for scope in _scopes(column):
            tables = _sources(scope)
            if qualifier:
                for clause in [scope.args.get("from_"), *(scope.args.get("joins") or [])]:
                    relation = clause.this if clause is not None else None
                    if isinstance(relation, exp.Subquery | exp.Lateral) and _alias(relation) == qualifier:
                        return self._projected(relation, name)
                for t in tables:
                    if qualifier in (_alias(t), _table_name(t)):
                        return self._lookup(_table_name(t), name)
            else:
                hits = [(_table_name(t), self.by_table[_table_name(t)][name]) for t in tables
                        if name in self.by_table.get(_table_name(t), {})]
                if len({type_ for _, type_ in hits}) == 1:
                    return hits[0]
        if qualifier:
            for t in self.all_tables:
                if qualifier in (_alias(t), _table_name(t)):
                    return self._lookup(_table_name(t), name)
            return None
        hits = [(_table_name(t), self.by_table[_table_name(t)][name]) for t in self.all_tables
                if name in self.by_table.get(_table_name(t), {})]
        return hits[0] if len({type_ for _, type_ in hits}) == 1 else None

    def _projected(self, relation: exp.Expression, name: str) -> tuple[str, str] | None:
        """Follow an unchanged projected column to its catalog statistics, without inferring expressions."""
        if relation.alias_column_names:
            return None
        if isinstance(relation, exp.Lateral):
            relation = relation.this
        if not isinstance(relation, exp.Subquery) or not isinstance(relation.this, exp.Select):
            return None
        select = relation.this
        direct = [c for c in select.expressions if isinstance(c, exp.Column) and _identifier(c.this) == name]
        if len(direct) != 1 or any(c.is_star or _alias(c) == name for c in select.expressions):
            return None
        qualifier = _identifier(direct[0].args.get("table"))
        sources = [t for t in _sources(select) if (_alias(t) or _table_name(t)) == qualifier]
        if len(sources) != 1 or sources[0].alias_column_names:
            return None
        return self._lookup(_table_name(sources[0]), name)

    def _lookup(self, table: str, name: str) -> tuple[str, str] | None:
        type_ = self.by_table.get(table, {}).get(name)
        return (table, type_) if type_ else None


def _strip(node: exp.Expression) -> exp.Expression:
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    return node


@dataclass
class ParamUse:
    """How a $n is used. kind: equal, any, lower, upper (a range bound), fixed (value known) or typed."""
    kind: str
    type_: str | None = None
    table: str = ""
    column: str = ""
    column_type: str | None = None
    fixed: str | None = None
    cast: bool = False

    def placeholder(self) -> str | None:
        if self.fixed is not None:
            return self.fixed
        if not self.type_:
            return None
        if self.kind == "any" and not self.cast:
            array = self.type_ if self.type_.endswith("[]") else f"{self.type_}[]"
            return f"{_null(array)}::{array}"
        return _null(self.type_)


_RANGE = {exp.GT: "lower", exp.GTE: "lower", exp.LT: "upper", exp.LTE: "upper"}
_FLIPPED = {"lower": "upper", "upper": "lower"}


def _climb(node: exp.Expression) -> tuple[exp.Expression, exp.Expression | None]:
    parent = node.parent
    while isinstance(parent, exp.Paren) and not isinstance(parent.parent, exp.Any):
        node, parent = parent, parent.parent
    return node, parent


def _integer_type(node: exp.Expression, resolver: "_Resolver") -> str | None:
    """The integer type an expression returns: an integer column, literal or function, or arithmetic on those and
    parameters; None when it is not known to be an integer."""
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Cast):
        return _INTEGER_TYPES.get(node.to.sql(dialect="postgres").lower())
    if isinstance(node, exp.Literal):
        return "integer" if not node.is_string and node.this.isdigit() else None
    if isinstance(node, _INTEGER_FUNCTIONS) or (isinstance(node, exp.Anonymous)
                                                 and str(node.this).lower() in _INTEGER_ANONYMOUS):
        return "integer"
    if isinstance(node, exp.Column):
        return _INTEGER_TYPES.get((resolver.column_type(node) or "").lower())
    if isinstance(node, _ARITHMETIC) and not isinstance(node, exp.Div):
        sides = [node.this, node.expression]
        types = [_integer_type(side, resolver) for side in sides]
        if any(t is None and not isinstance(_strip(side), exp.Parameter) for t, side in zip(types, sides, strict=True)):
            return None
        known = [t for t in types if t]
        if not known:
            return None
        return "bigint" if "bigint" in known else "integer"
    return None


def _column_use(kind: str, column: exp.Expression, resolver: _Resolver, type_: str | None = None) -> ParamUse | None:
    target = _strip(column)
    if not isinstance(target, exp.Column):
        return None
    ref = resolver.column_ref(target)
    table, column_type = ref if ref else ("", None)
    if type_ is None:
        type_ = column_type
    return ParamUse(kind, type_, table, _identifier(target.this), column_type)


def _compared(node: exp.Expression, parent: exp.Expression | None, resolver: _Resolver) -> ParamUse | None:
    if isinstance(parent, _COMPARISONS):
        other = parent.expression if node.arg_key == "this" else parent.this
        while isinstance(other, exp.Paren):
            other = other.this
        kind = _RANGE.get(type(parent), "equal")
        if node.arg_key == "this" and kind in _FLIPPED:
            kind = _FLIPPED[kind]
        if isinstance(other, exp.Cast) and isinstance(_strip(other), exp.Column):
            return _column_use(kind, other, resolver, other.to.sql(dialect="postgres"))
        if isinstance(_strip(other), exp.Column):
            return _column_use(kind, other, resolver)
        if type_ := _integer_type(other, resolver):
            return ParamUse("typed", type_)
        return ParamUse("unknown")
    if isinstance(parent, exp.Paren) and isinstance(parent.parent, exp.Any):
        comparison = parent.parent.parent
        if isinstance(comparison, _COMPARISONS):
            column = comparison.this if parent.parent.arg_key == "expression" else comparison.expression
            return _column_use("any", column, resolver) or ParamUse("unknown")
        return ParamUse("unknown")
    if isinstance(parent, exp.In) and node.arg_key == "expressions":
        return _column_use("equal", parent.this, resolver) or ParamUse("unknown")
    if isinstance(parent, exp.Between) and node.arg_key in ("low", "high"):
        kind = "lower" if node.arg_key == "low" else "upper"
        return _column_use(kind, parent.this, resolver) or ParamUse("unknown")
    return None


def _infer_use(param: exp.Parameter, resolver: _Resolver, limit_value: int) -> ParamUse | None:
    node, parent = _climb(param)
    if isinstance(parent, exp.Cast):
        type_ = parent.to.sql(dialect="postgres")
        outer, outer_parent = _climb(parent)
        use = _compared(outer, outer_parent, resolver)
        if use is not None and use.kind != "unknown":
            return ParamUse(use.kind, type_, use.table, use.column, use.column_type, cast=True)
        return ParamUse("typed", type_, cast=True)
    if isinstance(parent, exp.Limit):
        return ParamUse("fixed", fixed=str(limit_value))
    if isinstance(parent, exp.Offset):
        return ParamUse("fixed", fixed="0")
    if isinstance(parent, exp.Select) and node.arg_key == "expressions":
        return ParamUse("fixed", fixed="1")
    if isinstance(parent, exp.Alias) and isinstance(parent.parent, exp.Select):
        return ParamUse("fixed", fixed="1")
    use = _compared(node, parent, resolver)
    if use is not None:
        return use
    if isinstance(parent, _ARITHMETIC):
        other = parent.expression if node.arg_key == "this" else parent.this
        if type_ := _integer_type(other, resolver):
            return ParamUse("typed", type_)
    if isinstance(parent, exp.Tuple) and isinstance(parent.parent, exp.Values):
        insert = parent.parent.parent
        if isinstance(insert, exp.Insert):
            type_ = _insert_value(insert, parent, node, resolver)
            return ParamUse("typed", type_) if type_ else None
    if isinstance(parent, _BOOLEAN_PARENTS) or (isinstance(parent, exp.Join) and node.arg_key == "on"):
        return ParamUse("fixed", fixed="true")
    return None


def _insert_value(insert: exp.Insert, row: exp.Tuple, node: exp.Expression, resolver: _Resolver) -> str | None:
    target = insert.this
    columns: list[str] = []
    table = target.this if isinstance(target, exp.Schema) else target
    if isinstance(target, exp.Schema):
        columns = [_identifier(c) for c in target.expressions]
    if not isinstance(table, exp.Table):
        return None
    known = resolver.by_table.get(_table_name(table), {})
    if not columns:
        columns = list(known)
    index = row.expressions.index(node) if node in row.expressions else -1
    if 0 <= index < len(columns) and (type_ := known.get(columns[index])):
        return type_
    return None


def _null(type_: str) -> str:
    return f"(SELECT NULL::{type_})"


def _spaced(sql: str) -> str:
    masked = mask_sql(sql)
    out, last = [], 0
    for m in _PARAM.finditer(masked):
        out += [sql[last:m.start()], f" ${m.group(1)} "]
        last = m.end()
    return "".join(out) + sql[last:]


def param_uses(sql: str, column_types: ColumnTypes, rows_per_call: float | None = None) -> dict[int, ParamUse | None]:
    """How each $n in `sql` is used, for the placeholder values of a plan or for sample values."""
    limit_value = DEFAULT_LIMIT if rows_per_call is None else min(MAX_LIMIT, max(1, round(rows_per_call)))
    masked = mask_sql(sql)
    numbers = sorted({int(m.group(1)) for m in _PARAM.finditer(masked)})
    uses: dict[int, ParamUse | None] = {}
    if not numbers:
        return uses
    for m in _TYPED_LITERAL.finditer(masked):
        uses.setdefault(int(m.group(2)), ParamUse("typed", m.group(1).lower()))
    try:
        tree = sqlglot.parse_one(_spaced(_rewrite_typed_literals(sql, masked)), read="postgres")
    except Exception:
        tree = None
    if tree is not None:
        resolver = _Resolver(tree, column_types)
        for param in tree.find_all(exp.Parameter):
            if not param.name.isdigit():
                continue
            n = int(param.name)
            current = uses.get(n)
            if current is not None and current.placeholder() is not None:
                continue
            found = _infer_use(param, resolver, limit_value)
            if current is None or (found is not None and found.placeholder() is not None):
                uses[n] = found
    return {n: uses.get(n) for n in numbers}


def equality_uses(sql: str, column_types: ColumnTypes) -> list[tuple[int, ParamUse]]:
    """Every `column = $n` comparison in `sql`, one entry per occurrence, in text order."""
    masked = mask_sql(sql)
    try:
        tree = sqlglot.parse_one(_spaced(_rewrite_typed_literals(sql, masked)), read="postgres")
    except Exception:
        return []
    if tree is None:
        return []
    resolver = _Resolver(tree, column_types)
    out: list[tuple[int, ParamUse]] = []
    for param in tree.find_all(exp.Parameter, bfs=False):
        if not param.name.isdigit():
            continue
        use = _infer_use(param, resolver, DEFAULT_LIMIT)
        if use is not None and use.kind == "equal" and use.table and use.column:
            out.append((int(param.name), use))
    return out


def substitute_params(sql: str, column_types: ColumnTypes, rows_per_call: float | None = None,
                      *, untyped_fallback: bool = True) -> Substitution:
    uses = param_uses(sql, column_types, rows_per_call)
    if not uses:
        return Substitution(sql)
    replacements: dict[int, str] = {}
    for n, use in uses.items():
        if use is not None and (value := use.placeholder()) is not None:
            replacements[n] = value
    untyped = [n for n in uses if n not in replacements]
    if untyped_fallback:
        for n in untyped:
            replacements[n] = "(SELECT NULL)"
    return Substitution(apply_values(sql, replacements), replacements, untyped)


def apply_values(sql: str, values: dict[int, str]) -> str:
    """Replace each $n that has a value; placeholders inside literals, comments and identifiers stay."""
    return _apply(sql, mask_sql(sql), values)


def _rewrite_typed_literals(sql: str, masked: str) -> str:
    out, last = [], 0
    for m in _TYPED_LITERAL.finditer(masked):
        out += [sql[last:m.start()], f"CAST(${m.group(2)} AS {m.group(1)})"]
        last = m.end()
    return "".join(out) + sql[last:]


def _apply(sql: str, masked: str, replacements: dict[int, str]) -> str:
    """Replace placeholders found in code only; literals, comments and identifiers stay untouched."""
    spans = [(m.start(), m.end(), int(m.group(2))) for m in _TYPED_LITERAL.finditer(masked)]
    for m in _PARAM.finditer(masked):
        if not any(s <= m.start() < e for s, e, _ in spans):
            spans.append((m.start(), m.end(), int(m.group(1))))
    out, last = [], 0
    for start, end, n in sorted(spans):
        if n in replacements:
            out += [sql[last:start], replacements[n]]
            last = end
    out.append(sql[last:])
    return "".join(out)


def columns_of_table(sql: str, table: str, column_types: ColumnTypes) -> list[str] | None:
    """The columns of `table` the statement references anywhere, in order of appearance; None when it reads every
    column (`*`), names the table more than once, references a column whose table and type are not known, or cannot
    be parsed."""
    try:
        tree = sqlglot.parse_one(_spaced(sql), read="postgres")
    except Exception:
        return None
    if tree is None:
        return None
    wanted = bare_name(table)
    if sum(1 for t in tree.find_all(exp.Table) if _table_name(t) == wanted) != 1:
        return None
    for star in tree.find_all(exp.Star):
        if isinstance(star.parent, (exp.Select, exp.Column)):
            return None
    resolver = _Resolver(tree, column_types)
    found: list[str] = []
    for column in tree.find_all(exp.Column):
        ref = resolver.column_ref(column)
        if ref is None:
            return None
        if bare_name(ref[0]) == wanted:
            name = _identifier(column.this)
            if name not in found:
                found.append(name)
    return found
