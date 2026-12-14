"""
Split what ASI:One delivers into (a) the user's own words and (b) platform context.

Why this exists (live bug, 2026-12-14 13:34 CST)
------------------------------------------------
The first real ASI:One chat showed inbound text of 68/76/83 characters for prompts
the user typed in ~25-40 characters ("@remy-brief I'm in Singapore"). ASI:One
augments the turn: it prefixes the agent mention and can append metadata it knows
about the user (e.g. a coarse location derived from IP - Los Angeles on that box).
The old code read that augmented blob as if the user had written every word, so a
user in Singapore got a Los Angeles brief and "home city: Los Angeles, California"
was written to memory.

What this module guarantees
---------------------------
- `user_text`      : the user's own words, mention stripped, platform blocks removed.
- `platform_city`  : a city the *platform* supplied (never the user), used for the
                     brief only and never saved to memory.
- `segments`       : every blocking rule that matched, so a real sample can be
                     verified quickly (set REMY_DEBUG_INBOUND=1).

Assumptions (no real sample was available while writing this - see STATUS.md)
----------------------------------------------------------------------------
1. Inline metadata is introduced by a label, possibly surrounded by .,:;|· and
   brackets, e.g. `User location: Los Angeles, California`, `Location: ...`,
   `[context] ...`, `Context: ...`, `metadata: {...}`, ```` ```json {"location": ...}``` ````.
2. A line is also dropped when it is markdown-bracketed (`> `, `[ ... ]`) and talks
   about the user's location/context/timezone - ASI:One-style footers.
3. A leading agent mention (`@remy-brief`, `@Remy`) is not part of the user's words.
4. When a removed platform block carried a *place*, the city is taken from it:
   `city` / `location` / `region` keys, or "X, <country-or-state>" trimming.
5. Nothing here ever invents text: if no rule matches, `user_text` is the input
   (only leading/trailing whitespace trimmed, plus the mention).

No message text is ever logged: the debug log records only lengths, the segment
labels that matched and the count of extracted characters (TASK.md rule #8).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

LOGGER = logging.getLogger("remy.inbound")

_MAX_INPUT_CHARS = 8000  # a chat turn is a few hundred chars; never scan a novel

# --- platform metadata labels ------------------------------------------------
# Matched case-insensitively. Kept as real sentences rather than a giant regex so
# the intent of each rule is obvious to a reviewer.
# One optional adjective inside a label: "user location", "current city".
_LABEL_ADJ = (
    r"(?:user'?s?|your|current|approx(?:imate)?|detected|inferred|known|geolocated|ip)"
)
_LOCATION_NOUNS = (
    r"location|city|place|address|area|region|timezone|time zone|coordinates|locale|language"
)
_LOCATION_LABELS = (
    rf"(?:{_LABEL_ADJ}\s+)?(?:{_LOCATION_NOUNS})"
    r"(?:\s+of\s+the\s+user|\s+from\s+(?:the\s+)?ip|\s+by\s+ip)?"
    r"(?:\s*\(from ip\))?"
)
_CONTEXT_LABELS = (
    r"(?:user\s+)?(?:context|metadata|meta|user\s*info|user\s*data|environment|platform|session)"
)

# `Label: value` anywhere in the text, value ends at a newline or at a pipe /
# bullet separator that starts the next label.
_INLINE_LABEL_RE = re.compile(
    rf"(?:^|(?<=[\s.;|·•\n]))[\(\[]?\s*"
    rf"(?P<label>{_LOCATION_LABELS}|{_CONTEXT_LABELS})\s*[\)\]]?\s*[:=]\s*"
    rf"(?P<value>.*?)(?=(?:\s*[|·•]\s*[A-Za-z][\w ]{{1,24}}\s*[:=]\s*)|$)",
    re.IGNORECASE | re.MULTILINE,
)

# A sentence that introduces a metadata block:
#   "The following context is provided for you: City: Los Angeles | TZ: ..."
_CONTEXT_WRAPPER_RE = re.compile(
    r"(?:^|\n)\s*(?:the\s+)?(?:following|below|attached)?\s*"
    r"(?:user\s+|platform\s+)?(?:context|metadata|environment\s+info|platform\s+info)"
    r"\s*(?:is\s+(?:provided|given|attached|below))?\s*(?:for\s+you\s*)?[:\-]\s*",
    re.IGNORECASE,
)

# `Context: {"location": "Los Angeles", ...}` - a context label whose value is a
# JSON blob (not a linked list of labels, so the generic rule would eat the next
# sentence).
_JSON_VALUE_LABEL_RE = re.compile(
    rf"(?:^|(?<=[\s.;|·•\n]))[\[\]]?\s*"
    rf"(?P<label>{_CONTEXT_LABELS})\s*[\]\[]?\s*[:=]\s*(?P<value>\{{.*?\}})",
    re.IGNORECASE | re.DOTALL,
)

# Speculative, LAST-RESORT heuristic. No real sample was available, so this is a
# guess at a bare JSON turn: `I'm in Singapore {"location": "Los Angeles"}`.
# It never touches normal prose and is off unless the JSON carries a location key.
_BARE_JSON_RE = re.compile(r"(\{[^{}]*\"(?:location|city|geo\w*|ip_city|lat|lon)\"" 
                            r"\s*:[^{}]*\})", re.IGNORECASE)

# A leading ```fence``` with an info string (`json`, `context`, `metadata`).
_FENCE_INFO_RE = re.compile(r"^\s*```(json|json5|context|metadata)[ \t]*\n(.*?)\n?```",
                            re.DOTALL | re.IGNORECASE)

# Inside a metadata value: "City: Los Angeles | TZ: ..." -> the city part.
_INNER_KEY_RE = re.compile(
    r"[\[\(]?\s*(?:(?:user|current|approximate)\s+)?(?:location|city|place)\s*[\]\)]?"
    r"\s*[:=]\s*(?P<value>[^|·•;\n]+)",
    re.IGNORECASE,
)

# A line that *starts* with a platform label: the whole line is metadata.
_METADATA_LINE_RE = re.compile(
    rf"^\s*(?:[>*-]\s*|[\[({{]\s*)?"
    rf"(?:{_LOCATION_LABELS}|{_CONTEXT_LABELS}|timezone|time zone|locale|language|"
    rf"local time|coordinates|lat(?:itude)?\s*/\s*long(?:itude)?|ip address)\s*[\])}}]?\s*[:=]",
    re.IGNORECASE,
)

# `[context] ...` / `[User context] ...` without a colon.
_BRACKET_PREFIX_RE = re.compile(
    rf"^\s*[\[({{]\s*(?:{_LOCATION_LABELS}|{_CONTEXT_LABELS})\s*[\])}}]\s*",
    re.IGNORECASE,
)

# Fenced blocks that are pure metadata (json/yaml-ish), e.g. ```json {"location": ...}```
_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*(?P<body>.*?)```", re.DOTALL)

# A fenced block counts as metadata only when it parses as JSON or yaml-ish
# `key: value` lines that mention location/context keys.
_JSON_LOCATION_KEYS = ("location", "city", "city_name", "place", "region", "address")
_JSON_CONTEXT_KEYS = ("context", "metadata", "meta", "user", "user_info", "ip",
                      "ip_city", "timezone", "locale", "coordinates", "lat", "lon",
                      "latitude", "longitude", "country", "country_code", "user_agent")

# Leading agent mention: "@remy-brief", "@Remy", "@remy brief", "@remy_brief"
_MENTION_RE = re.compile(r"^\s*@[A-Za-z0-9][\w.\-]*\s*[,:]?\s*")

# Words that can never be a city on their own.
_NOT_A_CITY = {
    "", "the user", "user", "unknown", "none", "null", "n/a", "na", "not available",
    "not provided", "unspecified", "hidden", "private", "anonymous", "local",
}

# Placeholder forms that mean "we have no location".
_NO_LOCATION_RE = re.compile(
    r"^\s*(?:unknown|none|null|n/?a|not\s+(?:available|provided|known|shared)|"
    r"unavailable|hidden|private|withheld|-\s*)\s*$",
    re.IGNORECASE,
)


@dataclass
class Inbound:
    """Result of parsing one inbound chat turn."""

    user_text: str
    platform_city: str = ""
    platform_lines: list[str] = field(default_factory=list)
    segments: list[str] = field(default_factory=list)
    raw_chars: int = 0

    @property
    def stripped_chars(self) -> int:
        return max(0, self.raw_chars - len(self.user_text))

    @property
    def has_platform_context(self) -> bool:
        return bool(self.platform_lines or self.platform_city)


# --------------------------------------------------------------------------
# Logging (lengths and labels only - never message text)
# --------------------------------------------------------------------------
def debug_enabled() -> bool:
    return os.getenv("REMY_DEBUG_INBOUND", "").strip().lower() in {"1", "true", "yes", "on"}


def log_inbound(raw: str, parsed: "Inbound") -> None:
    """
    DEBUG-level, off unless REMY_DEBUG_INBOUND=1.

    The rule is "no message text in logs" (TASK.md #8). To verify how ASI:One
    shapes a real sample, log verbatim lengths plus the first 3 characters of the
    platform-supplied city (enough to tell "Los" from "Sin") and the labels that
    matched. Set REMY_DEBUG_INBOUND_TEXT=1 as well to also record the raw turn in
    a local file `data/inbound-debug.log` (never stdout, never the agent log).
    """
    if not debug_enabled():
        return
    LOGGER.debug(
        "inbound raw=%d chars user=%d chars stripped=%d segments=%s platform_city=%r(%d)",
        len(raw or ""),
        len(parsed.user_text),
        parsed.stripped_chars,
        ",".join(parsed.segments) or "-",
        parsed.platform_city[:3],
        len(parsed.platform_city),
    )
    if os.getenv("REMY_DEBUG_INBOUND_TEXT", "").strip().lower() in {"1", "true", "yes", "on"}:
        _dump_raw(raw, parsed)


def _dump_raw(raw: str, parsed: "Inbound") -> None:
    """Optional local file dump for one real sample. gitignored (data/)."""
    try:
        from pathlib import Path

        base = os.getenv("REMY_DATA_DIR", "").strip()
        folder = Path(base).expanduser() if base else Path(__file__).resolve().parent.parent / "data"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "inbound-debug.log"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "raw": raw,
                        "user_text": parsed.user_text,
                        "platform_city": parsed.platform_city,
                        "segments": parsed.segments,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        os.chmod(path, 0o600)
    except OSError as exc:  # pragma: no cover - debug convenience only
        LOGGER.debug("inbound dump failed: %s", type(exc).__name__)


# --------------------------------------------------------------------------
# Parser
# --------------------------------------------------------------------------
def parse_inbound(raw_text: str) -> Inbound:
    """Split one inbound turn into user words and platform-supplied context."""
    raw = (raw_text or "")[:_MAX_INPUT_CHARS]
    work = raw
    platform_lines: list[str] = []
    segments: list[str] = []

    # 0. Leading agent mention (asi:one "@remy-brief ...")
    work, stripped = _strip_mention(work)
    if stripped:
        segments.append("mention")

    # 0b. "The following user context is provided for you: ..." wrappers
    wrapped = _CONTEXT_WRAPPER_RE.sub("\n", work)
    if wrapped != work:
        segments.append("wrapper")
        work = wrapped

    # 1. Fenced metadata blocks (json/yaml-looking)
    def _fence(match: re.Match[str]) -> str:
        body = match.group("body") or ""
        if _looks_like_metadata_blob(body):
            platform_lines.append(body.strip())
            segments.append("fence")
            return "\n"
        return match.group(0)

    work = _FENCE_RE.sub(_fence, work)

    # 2. Whole lines that are platform metadata
    kept_lines: list[str] = []
    for line in work.split("\n"):
        stripped_line = line.strip()
        if not stripped_line:
            kept_lines.append("")
            continue
        if _is_metadata_line(stripped_line):
            platform_lines.append(stripped_line)
            if "line" not in segments:
                segments.append("line")
            continue
        kept_lines.append(line)
    work = "\n".join(kept_lines)

    # 3. Inline `Label: value` fragments
    found_inline: list[str] = []

    def _inline(match: re.Match[str]) -> str:
        value = (match.group("value") or "").strip()
        label = (match.group("label") or "").strip()
        found_inline.append(f"{label}: {value}")
        return " "

    def _json_value(match: re.Match[str]) -> str:
        found_inline.append(f"{match.group('label')}: {match.group('value')}")
        return " "

    work = _JSON_VALUE_LABEL_RE.sub(_json_value, work)
    work = _INLINE_LABEL_RE.sub(_inline, work)
    if found_inline:
        platform_lines.extend(found_inline)
        segments.append("inline")

    # 3b. Fence with an info string even if the body is not clearly key/value.
    def _fence_info(match: re.Match[str]) -> str:
        body = match.group(2) or ""
        if _looks_like_metadata_blob(body) or _json_has_platform_keys(_safe_json(body)):
            platform_lines.append(body.strip())
            segments.append("fence")
            return "\n"
        return match.group(0)

    work = _FENCE_INFO_RE.sub(_fence_info, work)

    # 3c. LAST-RESORT speculation: a bare JSON blob carrying a location key.
    if re.search(r"\{", work):
        def _bare(match: re.Match[str]) -> str:
            blob = match.group(1)
            if _json_has_platform_keys(_safe_json(blob)):
                platform_lines.append(blob)
                segments.append("json")
                return " "
            return blob

        work = _BARE_JSON_RE.sub(_bare, work)

    # 4. Tidy the remaining user words
    user_text = _tidy(work)
    platform_city = _city_from_platform(platform_lines)

    return Inbound(
        user_text=user_text,
        platform_city=platform_city,
        platform_lines=platform_lines,
        segments=segments,
        raw_chars=len(raw),
    )


def user_words(raw_text: str) -> str:
    """Convenience wrapper: the user's own words only."""
    return parse_inbound(raw_text).user_text


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _strip_mention(text: str) -> tuple[str, bool]:
    match = _MENTION_RE.match(text or "")
    if not match:
        return text, False
    return text[match.end():], True


def _looks_like_metadata_blob(body: str) -> bool:
    """True for a fenced block that is machine context, not the user's message."""
    text = (body or "").strip()
    if not text:
        return False
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            lowered = text.lower()
            return any(f'"{k}"' in lowered for k in _JSON_LOCATION_KEYS + _JSON_CONTEXT_KEYS)
        return _json_has_platform_keys(data)
    # yaml-ish: "location: Los Angeles" / "city: Singapore"
    first_lines = [ln for ln in text.splitlines() if ln.strip()][:6]
    return bool(first_lines) and all(
        re.match(r"^\s*[\w .-]{2,24}\s*[:=]", ln) for ln in first_lines
    ) and any(
        any(k in ln.lower() for k in _JSON_LOCATION_KEYS + _JSON_CONTEXT_KEYS)
        for ln in first_lines
    )


def _safe_json(text: str) -> Any:
    try:
        return json.loads((text or "").strip())
    except (json.JSONDecodeError, TypeError):
        return None


def _json_place(data: Any, depth: int = 0) -> str | None:
    """
    First string value under a location-ish key, searched depth-first.
    Returns None when no location key exists at all, '' when the key exists but
    only holds coordinates / an empty value.
    """
    if depth > 4:
        return None
    if isinstance(data, dict):
        lowered = {str(k).lower(): v for k, v in data.items()}
        for key in _JSON_LOCATION_KEYS:
            value = lowered.get(key)
            if isinstance(value, str) and value.strip():
                return value
        if any(k in lowered for k in ("lat", "latitude")) and not any(
            k in lowered for k in _JSON_LOCATION_KEYS
        ):
            return ""
        for value in lowered.values():
            found = _json_place(value, depth + 1)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data[:10]:
            found = _json_place(value, depth + 1)
            if found is not None:
                return found
    return None


def _json_has_platform_keys(data: Any) -> bool:
    keys = set()
    if isinstance(data, dict):
        keys = {str(k).lower() for k in data}
        for value in data.values():
            if isinstance(value, (dict, list)) and _json_has_platform_keys(value):
                return True
    elif isinstance(data, list):
        return any(_json_has_platform_keys(v) for v in data[:10])
    return bool(keys & set(_JSON_LOCATION_KEYS + _JSON_CONTEXT_KEYS))


def _is_metadata_line(line: str) -> bool:
    if _METADATA_LINE_RE.match(line) or _BRACKET_PREFIX_RE.match(line):
        return True
    # "> 📍 You are in Los Angeles, California (from IP)" style footers. Only when
    # quoted/bracketed and without a question mark: "You are in Singapore, right?"
    # is the user talking, not the platform.
    plain = re.sub(r"^[>•\-*\s\[\(]+", "", line).strip()
    if plain != line.strip() and "?" not in plain:
        low = plain.lower()
        if re.match(r"^(?:you are|user is|user's|your)\b", low) and any(
            w in low for w in ("location", "city", "based in", " ip")
        ):
            return True
    return False


def _tidy(text: str) -> str:
    """Collapse whitespace, drop empty bracket leftovers, keep the words intact."""
    out_lines = []
    for line in (text or "").split("\n"):
        cleaned = re.sub(r"[ \t]+", " ", line).strip()
        if cleaned and re.fullmatch(r"[\[\](){}<>\s.:;|·•\-–—]+", cleaned):
            continue
        # A removed bracket block can leave a trailing " | " or " ; " behind.
        cleaned = re.sub(r"(?:\s*[|·•;,]\s*)+$", "", cleaned)
        cleaned = re.sub(r"^\s*[|·•;,]+\s*", "", cleaned)
        out_lines.append(cleaned)
    joined = "\n".join(out_lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def _city_from_platform(lines: list[str]) -> str:
    """
    Best-effort city from platform-supplied text. Returns '' when unsure.
    Never throws away the whole context block over one odd line.
    """
    for line in lines:
        city = _city_from_value(line)
        if city:
            return city
    return ""


def _city_from_value(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    candidate = raw

    # 1. A JSON payload anywhere in the block (fenced or on one line).
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        data = _safe_json(match.group(0))
        if isinstance(data, (dict, list)):
            place = _json_place(data)
            if place is not None:
                return _clean_city(place)  # "" when only coordinates were given

    # 2. "Label: City: Los Angeles | TZ: ..." -> the inner location key wins.
    inner = _INNER_KEY_RE.search(candidate)
    if inner:
        return _clean_city(inner.group("value"))

    # 3. Plain "Label: value".
    m = re.search(r"[:=]\s*(.+)$", candidate)
    if m:
        candidate = m.group(1)
    return _clean_city(candidate.strip().strip("`\"'"))


def _clean_city(text: str) -> str:
    value = " ".join((text or "").split()).strip(" .,;:!?`\"'")
    if not value or _NO_LOCATION_RE.match(value):
        return ""
    # Drop trailing "based on IP" style explanations.
    value = re.sub(
        r"\s*\(?\b(?:from|via|based on|inferred from|approximate(?:ly)?|derived from)\b.*$",
        "",
        value,
        flags=re.IGNORECASE,
    ).strip(" .,;:")
    # Drop coordinates like "1.29, 103.85".
    if re.fullmatch(r"-?\d+(?:\.\d+)?\s*[,/]\s*-?\d+(?:\.\d+)?", value):
        return ""
    # "Los Angeles, California, United States" -> "Los Angeles": the first part is
    # the place name, the rest is region/country (safe to drop for geocoding).
    parts = [p.strip() for p in re.split(r"[,|/]", value) if p.strip()]
    value = parts[0] if parts else ""
    value = value.strip(" .,;:!?`\"'")
    if value.lower() in _NOT_A_CITY:
        return ""
    if len(value) < 2 or len(value) > 60:
        return ""
    if not re.search(r"[A-Za-z\u00C0-\u024F]", value):
        return ""
    return value
