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
from datetime import UTC, date, datetime, timedelta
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


# "6-13 Dec" / "6 to 13 December": day range first, month last.
_DAY = r"(\d{1,2})"
_SEP = r"\s*(?:-|–|—|to|until|till|through|thru|至|到)\s*"

_RE_DAY_RANGE = re.compile(
    r"\b" + _DAY + r"(?:st|nd|rd|th)?" + _SEP + _DAY + r"(?:st|nd|rd|th)?\s*(?:of\s+)?("
    + _MONTH_ALT + r")\b",
    re.IGNORECASE,
)
# "Dec 6-13": month first, and the month must start a word (not "market").
_RE_MONTH_FIRST_RANGE = re.compile(
    r"(" + _MONTH_ALT + r")[a-z]*\.?\s*" + _DAY + _SEP + _DAY, re.IGNORECASE
)
# "25 Nov to 3 Dec": month written on both ends.
_RE_FULL_RANGE = re.compile(
    r"" + _DAY + r"(?:st|nd|rd|th)?\s*(?:of\s+)?(" + _MONTH_ALT + r")[a-z]*\.?\s*(?:-|–|—|to|until|till|through|thru|至|到)\s*"
    + _DAY + r"(?:st|nd|rd|th)?\s*(?:of\s+)?(" + _MONTH_ALT + r")\b",
    re.IGNORECASE,
)
# "until 13 December" / "runs 6 to 13 Dec".
_RE_UNTIL = re.compile(
    r"\b(?:until|till|through|thru|至|到)\s*" + _DAY + r"(?:st|nd|rd|th)?\s*(?:of\s+)?("
    + _MONTH_ALT + r")\b",
    re.IGNORECASE,
)
_RE_RUNS_TO = re.compile(
    r"\b(?:runs?|running|from)\b[^\n]{0,20}?" + _DAY + r"[^\n]{0,12}?"
    r"\b(?:to|until|till|through|thru)\b[^\n]{0,8}?" + _DAY
    + r"(?:st|nd|rd|th)?\s*(?:of\s+)?(" + _MONTH_ALT + r")\b",
    re.IGNORECASE,
)
# "last night", "has ended", "concluded" — finished wording, no date needed.
_RE_ENDED_WORDS = re.compile(
    r"\b("
    r"last (?:night|weekend|week)"
    r"|has (?:already )?ended|have (?:already )?ended|now over|is over"
    r"|(?:concluded|wrapped up|finished)\b"
    r"|已结束|已举办"
    r")",
    re.IGNORECASE,
)


def _month_first_ranges(text: str) -> list[tuple[str, str, str]]:
    """
    (month, start_day, end_day) for "Dec 6-13" ranges written month-first.

    Only whole month names count: the "mar" inside "market 20-24 Dec" is a word
    tail, not March, so anything but a space or a dot right after the month name
    means we are looking at a longer word.
    """
    out: list[tuple[str, str, str]] = []
    for month_raw, start_raw, end_raw in _RE_MONTH_FIRST_RANGE.findall(text):
        at = text.lower().find(month_raw.lower())
        after = "" if at < 0 else text[at + len(month_raw):at + len(month_raw) + 1]
        if after == "" or after in " ." or after.isspace():
            out.append((month_raw, start_raw, end_raw))
    return out


def _closest_year(month: int, day: int, today: date) -> int:
    """
    The year that puts `month`/`day` nearest to `today`, when no year is written.

    A date more than a month behind today is read as next year, so "until 2 Jan"
    read in December means January next year, while "20-24 Dec" read in December
    stays in the current year.
    """
    try:
        this_year = date(today.year, month, day)
    except ValueError:
        return today.year
    if (today - this_year).days > 31:
        return today.year + 1
    return today.year


def _explicit_years_near(text: str) -> dict[tuple[str, str], int]:
    """(day, month) -> year, for day/month pairs written right next to a year."""
    found: dict[tuple[str, str], int] = {}
    for match in re.finditer(
        r"(\d{1,2})(?:st|nd|rd|th)?[^\n]{0,4}?(" + _MONTH_ALT
        + r")[a-z]*(?:[\s\-.,]+(20\d{2}))\b",
        text,
        re.IGNORECASE,
    ):
        found[(match.group(1), match.group(2))] = int(match.group(3))
    for match in re.finditer(
        r"\b(20\d{2})[\s\-.,]+(\d{1,2})[\s\-.,]+(" + _MONTH_ALT + r")",
        text,
        re.IGNORECASE,
    ):
        found.setdefault((match.group(2), match.group(3)), int(match.group(1)))
    return found


CITY_TIMEZONES = {
    "singapore": "Asia/Singapore",
    "hong kong": "Asia/Hong_Kong",
    "tokyo": "Asia/Tokyo",
    "seoul": "Asia/Seoul",
    "shanghai": "Asia/Shanghai",
    "beijing": "Asia/Shanghai",
    "taipei": "Asia/Taipei",
    "bangkok": "Asia/Bangkok",
    "jakarta": "Asia/Jakarta",
    "kuala lumpur": "Asia/Kuala_Lumpur",
    "sydney": "Australia/Sydney",
    "melbourne": "Australia/Melbourne",
    "auckland": "Pacific/Auckland",
    "dubai": "Asia/Dubai",
    "london": "Europe/London",
    "paris": "Europe/Paris",
    "berlin": "Europe/Berlin",
    "amsterdam": "Europe/Amsterdam",
    "madrid": "Europe/Madrid",
    "lisbon": "Europe/Lisbon",
    "rome": "Europe/Rome",
    "zurich": "Europe/Zurich",
    "stockholm": "Europe/Stockholm",
    "new york": "America/New_York",
    "toronto": "America/Toronto",
    "chicago": "America/Chicago",
    "los angeles": "America/Los_Angeles",
    "san francisco": "America/Los_Angeles",
    "seattle": "America/Los_Angeles",
    "vancouver": "America/Vancouver",
}


def city_today(city: str | None, *, now: datetime | None = None) -> date:
    """
    Today's date in the user's city, when we know its timezone.

    Falls back to the server clock: a brief an hour off beats no brief at all.
    """
    now = now or datetime.now(UTC)
    zone = CITY_TIMEZONES.get((city or "").strip().lower())
    if zone:
        try:
            from zoneinfo import ZoneInfo

            return now.astimezone(ZoneInfo(zone)).date()
        except Exception:
            pass
    return now.date()


def _ended_range(blob: str, *, today: date) -> bool:
    """True when the item names a date range that is already over by `today`."""
    end = range_end(blob, today=today)
    return bool(end and end < today)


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
    if _RE_PAST_WORDS.search(blob) or _RE_ENDED_WORDS.search(blob):
        return True
    # A clearly dated range that has already finished ("6-13 Dec" read on the 20th).
    if _ended_range(blob, today=today):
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


# --- v2: ended date ranges, city "today", and a relevance gate ------------------

def range_end(text: str, *, today: date) -> date | None:
    """
    The END date of the clearest date range in `text`, or None.

    Handles "6-13 Dec", "6 Dec - 13 Dec", "Dec 6-13", "until 13 December" and
    "runs 6 to 13 Dec". Without a year the month is read in the year that puts it
    nearest to today, so "6-13 Dec" read in January means last December.
    An explicit year right after the range ("6-13 Dec 2026") wins over that guess.
    """
    text = text or ""
    spans: list[tuple[str, str, str]] = []
    end_only: set[int] = set()  # spans whose month already names the end
    # "6-13 Dec" and "6 Dec - 13 Dec"
    for start, end, month in _RE_DAY_RANGE.findall(text):
        spans.append((month, start, end))
    # "Dec 6-13" — whole words only, so "market 20-24" never reads as March.
    spans.extend(_month_first_ranges(text))
    # "until 13 December" / "runs 6 to 13 Dec"
    for day, month in _RE_UNTIL.findall(text):
        spans.append((month, "", day))
        end_only.add(len(spans) - 1)
    for start, end, month in _RE_RUNS_TO.findall(text):
        spans.append((month, start, end))
    # "25 Nov to 3 Dec": only the end month decides when it ends.
    for start, start_month, end, end_month in _RE_FULL_RANGE.findall(text):
        if _month_num(start_month) and _month_num(end_month):
            spans.append((end_month, start, end))
            end_only.add(len(spans) - 1)
    if not spans:
        return None
    explicit = _explicit_years_near(text)
    ends: list[date] = []
    for position, (month_raw, start_raw, end_raw) in enumerate(spans):
        month = _month_num(month_raw)
        try:
            end_day = int(end_raw)
            start_day = int(start_raw) if start_raw else 0
        except (TypeError, ValueError):
            continue
        if not month or not 1 <= end_day <= 31:
            continue
        year = explicit.get((end_raw, month_raw)) or _closest_year(month, end_day, today)
        if start_day > end_day and position not in end_only:
            # "28 Dec - 3 Jan" crosses into the next year.
            year += 1
        try:
            ends.append(date(year, month, end_day))
        except ValueError:
            continue
    return max(ends) if ends else None


# --- relevance: keep generic transit/news out of "Nearby" ----------------------

# Things that are useful once, as a line in "Getting around", never as an event.
_TRANSIT_WORDS = re.compile(
    r"\b("
    r"mrt|smrt|lrt|bus (?:service|route|stop|interchange)|bus |"
    r"transit|commuter|train (?:service|line|disruption)|"
    r"metro|subway|underground|tram|"
    r"road (?:closure|works)|lane closure|detour|diversion|"
    r"service disruption|fare (?:change|hike|increase)|"
    r"strike|walkout|"
    r"地铁|公交|巴士|封路|罢工|改道"
    r")",
    re.IGNORECASE,
)
# Generic news: politics, macro, crime, disease — never "something to do".
_NEWS_WORDS = re.compile(
    r"\b("
    r"election|by-election|parliament|minister|budget|gst|tax (?:rate|cut|hike)|"
    r"inflation|gdp|trade war|tariff|"
    r"murder|homicide|assault|robbery|rape|arrested|charged in court|"
    r"outbreak|dengue|influenza|measles|vaccination|"
    r"政策|预算|关税|选举|大选|新闻|谋杀|凶杀|被捕|疫情|病例"
    r")",
    re.IGNORECASE,
)
# ... but a transit disruption does belong in the day when it is about today.
_TODAY_WORDS = re.compile(
    r"\b(today|tonight|this (?:morning|afternoon|evening)|now|until \d|至|今天|今晚)",
    re.IGNORECASE,
)


def relevance(item: dict[str, Any], *, pet_needed: bool = False) -> str:
    """
    "event" | "alert" | "junk" for one search result.

    events  — something to do, goes under Nearby
    alert   — a disruption worth ONE "Getting around" line, nothing more
    junk    — generic transit / politics / crime / disease news, dropped
    """
    blob = " ".join(str(item.get(k) or "") for k in ("title", "snippet", "description"))
    if not blob.strip():
        return "event"
    if _NEWS_WORDS.search(blob):
        return "junk"
    if _TRANSIT_WORDS.search(blob):
        # A disruption that affects today keeps a single line; everything else goes.
        return "alert" if _TODAY_WORDS.search(blob) else "junk"
    return "event"


def split_nearby(
    block: dict[str, Any], *, pet_needed: bool = False, limit: int | None = None
) -> dict[str, Any]:
    """
    Split filtered search results into things to do, one transit alert, and junk.

    `pet_needed` keeps pet-friendly results first when the user has a dog, so a
    day out with Mochi is not pushed off the list by generic events.
    """
    items = list(block.get("items") or [])
    events: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    junk = 0
    for item in items:
        kind = relevance(item, pet_needed=pet_needed)
        if kind == "event":
            events.append(item)
        elif kind == "alert":
            alerts.append(item)
        else:
            junk += 1
    if pet_needed and events:
        def _pet_first(item: dict[str, Any]) -> int:
            blob = str(item.get("title") or "") + " " + str(item.get("snippet") or "")
            return 0 if re.search(r"\b(pet|dog|puppy|cat|paw|animal)\b", blob, re.I) else 1
        events.sort(key=_pet_first)
    out = dict(block)
    out["items"] = events[:limit] if limit else events
    out["alerts"] = alerts[:1]  # one "Getting around" line at most
    out["dropped_junk"] = junk
    return out
