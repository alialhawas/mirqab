import re

_TAG = re.compile(r"\$([A-Za-z_][A-Za-z_0-9]*)?\$")
_IDENT_CHAR = re.compile(r"[A-Za-z_0-9$]")
_UNICODE_ESCAPE = re.compile(r"""(?<![\w$])(?:U&\s*(?P<quote>['"])|UESCAPE(?![\w$]))""", re.IGNORECASE)


def mask_sql(sql: str, *, identifiers: bool = True, comments: bool = True) -> str:
    """Return `sql` with string literals (and optionally comments and quoted identifiers) blanked.

    The result has the same length as the input so positions stay valid.
    """
    out = list(sql)
    i, n = 0, len(sql)

    def blank(start: int, end: int) -> None:
        for k in range(start, min(end, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            end = n if end == -1 else end
            if comments:
                blank(i, end)
            i = end
        elif ch == "/" and nxt == "*":
            depth, j = 1, i + 2
            while j < n and depth:
                if sql.startswith("/*", j):
                    depth += 1
                    j += 2
                elif sql.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            if comments:
                blank(i, j)
            i = j
        elif ch == "'":
            escaped = i > 0 and sql[i - 1] in "eE" and (i < 2 or not _IDENT_CHAR.match(sql[i - 2]))
            j = i + 1
            while j < n:
                if escaped and sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            blank(i + 1, j)
            i = j + 1
        elif ch == '"':
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    break
                j += 1
            if identifiers:
                blank(i + 1, j)
            i = j + 1
        elif ch == "$" and (i == 0 or not _IDENT_CHAR.match(sql[i - 1])):
            m = _TAG.match(sql, i)
            if m:
                tag = m.group(0)
                end = sql.find(tag, m.end())
                end = n if end == -1 else end
                blank(m.end(), end)
                i = end + len(tag)
            else:
                i += 1
        else:
            i += 1
    return "".join(out)


def unicode_escape(sql: str) -> str | None:
    """The first Unicode-escape form outside literals, comments and quoted identifiers: `U&'…'`, `U&"…"` or
    `UESCAPE`. They spell text with escapes that a lexical check cannot read."""
    m = _UNICODE_ESCAPE.search(mask_sql(sql))
    if m is None:
        return None
    quote = m.group("quote")
    return f"U&{quote}…{quote}" if quote else "UESCAPE"


def split_comments(sql: str) -> tuple[list[str], str, list[str]]:
    """Split leading and trailing comments from the statement body."""
    leading: list[str] = []
    text = sql
    while True:
        stripped = text.lstrip()
        if stripped.startswith("--"):
            end = stripped.find("\n")
            leading.append(stripped[2:end if end != -1 else None].strip())
            text = "" if end == -1 else stripped[end + 1:]
        elif stripped.startswith("/*"):
            end = stripped.find("*/")
            if end == -1:
                break
            leading.append(stripped[2:end].strip())
            text = stripped[end + 2:]
        else:
            text = stripped
            break
    trailing: list[str] = []
    while True:
        body = text.rstrip().rstrip(";").rstrip()
        if body.endswith("*/"):
            start = body.rfind("/*")
            if start == -1:
                break
            trailing.insert(0, body[start + 2:-2].strip())
            text = body[:start]
            continue
        masked = mask_sql(body, identifiers=False, comments=False)
        last_nl = body.rfind("\n")
        tail = masked[last_nl + 1:] if last_nl != -1 else masked
        pos = tail.find("--")
        if pos != -1:
            absolute = (last_nl + 1 if last_nl != -1 else 0) + pos
            trailing.insert(0, body[absolute + 2:].strip())
            text = body[:absolute]
            continue
        text = body
        break
    return [c for c in leading if c], text.strip(), [c for c in trailing if c]
