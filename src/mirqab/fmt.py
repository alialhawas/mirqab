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
        return f"{days:,.0f} days"
    if days >= 1:
        return "1 day"
    if days * 24 >= 1:
        return f"{days * 24:,.1f} hours"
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


def day(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d") if value else "never"


def when(value: datetime | None) -> str:
    if value is None:
        return "never"
    if value.tzinfo is not None:
        value = value.astimezone(UTC)
    return value.strftime("%Y-%m-%d %H:%M UTC")


def rows(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:,.1f}M"
    if value >= 10_000:
        return f"{value / 1000:,.0f}k"
    return f"{value:,.0f}"
