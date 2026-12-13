"""
Freshness guard for Tavily results (Hark's v1 feedback #1).

The Singapore brief linked events from May and July 2026. Four lines of defence,
cheapest first:

1. the search query names the current month and year (``pipeline._collect``),
2. Tavily is asked for recent results only (``days`` / ``time_range``),
3. items whose title/snippet/url is CLEARLY dated in the past are dropped here,
4. the prompt tells the model to drop them too, and to say so when nothing current
   is left instead of listing old events.

Deliberately conservative: undated items survive, so a normal "things to do this
week" link is never thrown away just because no date matched.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

NEARBY_FRESH_DAYS = 14  # "prefer the last ~14 days" for events / things to do
TOPIC_FRESH_DAYS = 7
NEARBY_TIME_RANGE = "week"  # Tavily: day | week | month | year
TOPIC_TIME_RANGE = "week"

_MONTH_NAMES = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]
_MONTHS: dict[str, int] = {}
for _i, _name in enumerate(_MONTH_NAMES, start=1):
    _MONTHS[_name] = _i
    _MONTHS[_name[:3]] = _i
_MONTHS["sept"] = 9
# Longest alternatives first so "may" does not shadow nothing but "sept" wins over "se".
_MONTH_ALT = "|".join(
    sorted({k for k in _MONTHS if len(k) >= 3}, key=len, reverse=True)
)

# 2026-12-13 · 2026/05 · 2026/05/12 — the day is optional (URLs often stop at the month).
_RE_ISO = re.compile(
    r"(?<!\d)(20\d{2})[-/](\d{1,2})(?:[-/](\d{1,2})(?!\d)|(?=\D|$))"
)
_RE_DAY_MONTH_YEAR = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?[\s\-.,]+(" + _MONTH_ALT + r")[a-z]*[\s\-.,]+(20\d{2})\b",
    re.IGNORECASE,
)
_RE_MONTH_DAY_YEAR = re.compile(
    r"\b(" + _MONTH_ALT + r")[a-z]*[\s\-.,]+(\d{1,2})(?:st|nd|rd|th)?[\s\-.,]+(20\d{2})\b",
    re.IGNORECASE,
)
_RE_NUMERIC = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
# A bare month+year ("May 2026") is a past date unless it is the current month.
_RE_MONTH_YEAR = re.compile(
    r"\b(" + _MONTH_ALT + r")[a-z]*[\s\-.,']+(20\d{2})\b", re.IGNORECASE
)
_RE_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
# Explicitly past-looking phrasing that needs no year at all.
_RE_PAST_WORDS = re.compile(
    r"\b("
    r"last (?:year|month|summer|winter|spring|autumn|season)"
    r"|earlier (?:this year|in 20\d{2})"
    r"|back in 20\d{2}"
    r"|(?:held|took place|happened|concluded|wrapped up|ended) (?:in|on)\b"
    r")",
    re.IGNORECASE,
)


def _month_num(raw: str) -> int | None:
    clean = (raw or "").strip(" .,").lower()
    return _MONTHS.get(clean) or _MONTHS.get(clean[:3])


def mentioned_dates(text: str) -> list[tuple[int, int | None, int | None]]:
    """
    Every explicit calendar date in `text` as (year, month, day).

    `month`/`day` are None for a bare month+year. Order of the match attempts does
    not matter: duplicates only ever reinforce the same verdict.
    """
    text = text or ""
    found: list[tuple[int, int | None, int | None]] = []
    for year, month, day in _RE_ISO.findall(text):
        found.append((int(year), int(month), int(day) if day else None))
    for day, month, year in _RE_NUMERIC.findall(text):
        found.append((int(year), int(month), int(day)))
    for day, month, year in _RE_DAY_MONTH_YEAR.findall(text):
        m = _month_num(month)
        if m:
            found.append((int(year), m, int(day)))
    for month, day, year in _RE_MONTH_DAY_YEAR.findall(text):
        m = _month_num(month)
        if m:
            found.append((int(year), m, int(day)))
    for month, year in _RE_MONTH_YEAR.findall(text):
        m = _month_num(month)
        if m:
            found.append((int(year), m, None))
    return found


def is_stale(
    item: dict[str, Any], *, today: date, max_age_days: int = NEARBY_FRESH_DAYS
) -> bool:
    """
    True only when an item is CLEARLY dated in the past.

    Undated items are kept; dates today or in the future are kept. URLs help:
    "2026/05/…", "event-2026-05-12", "may-2026" all get caught.
    """
    blob = " ".join(str(item.get(k) or "") for k in ("title", "snippet", "url"))
    if not blob.strip():
        return False
    cutoff = today - timedelta(days=max_age_days)
    for year, month, day in mentioned_dates(blob):
        if month is None or day is None:
            # Bare month+year: stale once that month is behind the cutoff month.
            if year < cutoff.year:
                return True
            if year == cutoff.year and month and month < cutoff.month:
                return True
            continue
        try:
            stamp = date(year, month, day)
        except ValueError:
            continue
        if stamp < cutoff:
            return True
    if _RE_PAST_WORDS.search(blob):
        return True
    # A year stamp on its own only counts when that year is fully over.
    for year_raw in _RE_YEAR.findall(blob):
        if int(year_raw) < today.year:
            return True
    return False


def filter_fresh(
    block: dict[str, Any],
    *,
    today: date,
    max_age_days: int = NEARBY_FRESH_DAYS,
    limit: int | None = None,
) -> dict[str, Any]:
    """Drop clearly-past items from a Tavily block and count what was removed."""
    items = list(block.get("items") or [])
    kept = [i for i in items if not is_stale(i, today=today, max_age_days=max_age_days)]
    out = dict(block)
    out["items"] = kept[:limit] if limit else kept
    out["dropped_stale"] = len(items) - len(kept)
    return out
