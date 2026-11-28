from datetime import UTC, datetime


def num(value: float) -> str:
    if value >= 10:
        return f"{value:,.0f}"
    if value >= 1:
        return f"{value:,.1f}".rstrip("0").rstrip(".")
    return f"{value:.2f}".rstrip("0").rstrip(".") or "0"


def pct(value: float) -> str:
    return f"{value:.1f}%" if value < 10 else f"{value:.0f}%"


def size(nbytes: float) -> str:
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(nbytes) < 1024 or unit == "TB":
            return f"{nbytes:,.0f} {unit}" if unit in ("B", "kB") else f"{nbytes:,.1f} {unit}"
        nbytes /= 1024
    return f"{nbytes:,.1f} TB"


def ms(value: float) -> str:
    if value >= 1000:
        return f"{value / 1000:,.1f} s"
    return f"{num(value)} ms"


def hours(value: float) -> str:
    if value >= 1:
        return f"{value:,.1f} h"
    if value * 60 >= 1:
        return f"{value * 60:,.0f} min"
    return f"{value * 3600:,.1f} s"


def duration(days: float) -> str:
    if days >= 1.5:
        return count(days, "day")
    if days >= 1:
        return "1 day"
    if days * 24 >= 1:
        return count(days * 24, "hour")
    minutes = max(1, round(days * 1440))
    return "1 minute" if minutes == 1 else f"{minutes:,} minutes"


def calls_rate(calls: int, days: float) -> str:
    if days >= 1:
        return f"{num(calls / days)} calls/day"
    return f"{calls:,} calls in {duration(days)}"


def plural(n: int, word: str, words: str | None = None) -> str:
    return f"{n} {word if n == 1 else (words or word + 's')}"


def count(value: float, word: str, words: str | None = None) -> str:
    text = num(value)
    return f"{text} {word if text == '1' else (words or word + 's')}"


def change(before: float, after: float, word: str, words: str | None = None) -> str:
    return f"{num(before)} → {count(after, word, words)}"


def change_pct(before: float, after: float) -> str:
    """The signed change from before to after, for example "+31%" or "−57%"; empty when before is not positive."""
    if before <= 0:
        return ""
    value = 100 * (after - before) / before
    text = pct(abs(value))
    if text in ("0%", "0.0%"):
        return "0%"
    return ("+" if value > 0 else "−") + text


def utc(value: datetime) -> datetime:
    """The instant in UTC; a naive value is taken to be UTC already."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def day(value: datetime | None) -> str:
    return utc(value).strftime("%Y-%m-%d") if value else "never"


def when(value: datetime | None) -> str:
    return utc(value).strftime("%Y-%m-%d %H:%M UTC") if value else "never"


def rows(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:,.1f}M"
    if value >= 10_000:
        return f"{value / 1000:,.0f}k"
    return f"{value:,.0f}"


def and_(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


def missing_samples(missing: list[int], columns: dict[int, str], unanalyzed: list[str] = ()) -> str:
    """For example "no sample value for $3 and $4 (Orders.CreatedAt) in the trial database's statistics; Orders has
    no statistics on the trial database"."""
    groups: dict[str, list[str]] = {}
    for n in missing:
        groups.setdefault(columns.get(n, ""), []).append(f"${n}")
    names = [and_(params) + (f" ({column})" if column else "") for column, params in groups.items()]
    text = f"no sample value for {and_(names)} in the trial database's statistics"
    if unanalyzed:
        verb = "has" if len(unanalyzed) == 1 else "have"
        text += f"; {and_(list(unanalyzed))} {verb} no statistics on the trial database"
    return text
