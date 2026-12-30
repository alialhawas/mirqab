import re
import string

# What PostgreSQL's lexer reads as an identifier, for use inside a regex character class: every non-ASCII character
# counts, also one that is no letter.
_NON_ASCII = r"\x80-\U0010ffff"
IDENT_START = rf"A-Za-z_{_NON_ASCII}"
IDENT_CHAR = rf"{IDENT_START}0-9$"

IDENTIFIER = re.compile(rf"[{IDENT_START}][{IDENT_CHAR}]*")
_TAG = re.compile(rf"\$(?:[{IDENT_START}][{IDENT_START}0-9]*)?\$")
_LINE_END = re.compile(r"[\n\r]")
# After a string's closing quote: PostgreSQL reads on into the next quote when only whitespace with a line break
# (and `--` comments) is between them.
_CONTINUED = re.compile(r"(?:[ \t\f\v]|--[^\n\r]*+)*+[\n\r](?:[ \t\n\r\f\v]|--[^\n\r]*+[\n\r])*+'")
_UNICODE_ESCAPE = re.compile(
    rf"""(?<![{IDENT_CHAR}])(?:U&\s*(?P<quote>['"])|UESCAPE(?![{IDENT_CHAR}]))""", re.IGNORECASE)
_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def fold(name: str) -> str:
    """An unquoted identifier as PostgreSQL stores it: only ASCII letters are folded to lower case."""
    return name.translate(_FOLD)


def _line_end(text: str, start: int = 0) -> int:
    m = _LINE_END.search(text, start)
    return m.start() if m else len(text)


def mask_sql(sql: str, *, identifiers: bool = True, comments: bool = True) -> str:
    """Return `sql` with string literals (and optionally comments and quoted identifiers) blanked.

    The result has the same length as the input so positions stay valid.
    """
    out = list(sql)
    i, n = 0, len(sql)
    escape_at = -1

    def blank(start: int, end: int) -> None:
        for k in range(start, min(end, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = _line_end(sql, i)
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
            escaped = i == escape_at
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
            if escaped and (m := _CONTINUED.match(sql, i)):
                escape_at = m.end() - 1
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
        elif m := IDENTIFIER.match(sql, i):
            i = m.end()
            if m.group(0) in ("e", "E"):
                escape_at = i
        elif ch == "$":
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
            end = _line_end(stripped)
            leading.append(stripped[2:end].strip())
            text = stripped[end + 1:]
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
        last_line = max(body.rfind("\n"), body.rfind("\r")) + 1
        pos = masked[last_line:].find("--")
        if pos != -1:
            absolute = last_line + pos
            trailing.insert(0, body[absolute + 2:].strip())
            text = body[:absolute]
            continue
        text = body
        break
    return [c for c in leading if c], text.strip(), [c for c in trailing if c]
