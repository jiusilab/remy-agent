"""
Background fact extraction for Remy memory.

Runs AFTER the reply is sent, as an asyncio task, so it never eats the 20 s SLA.
One Nebius call returns strict JSON {"upsert": [...], "delete": [...]}; the
result is validated by memory.parse_extraction and silently dropped on failure.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from llm_client import complete
from memory import KINDS, apply_extraction, parse_city_guess, parse_extraction

LOGGER = logging.getLogger("remy.extract")

# Safety net on top of the prompt (live bug 2026-12-14): ASI:One metadata such as
# "User location: Los Angeles, California" must never become a saved city. The
# user's own words are passed in already stripped, but a model can still copy the
# platform town from the reply (the brief header names it). A city value that
# appears nowhere in the user's message is therefore not the user's statement.
_CITY_KINDS = ("home_city", "current_city")
_CITY_JUNK = {"", "unknown", "none", "n/a", "not provided", "asia", "europe", "usa"}


def _user_stated(user_text: str, value: str) -> bool:
    """True when `value` (or its first word-group) appears in the user's words."""
    haystack = (user_text or "").lower()
    needle = " ".join((value or "").split()).strip(" .,;:").lower()
    if not needle:
        return False
    if needle in haystack:
        return True
    head = needle.split(",")[0].strip()
    return len(head) >= 3 and head in haystack


def drop_unstated_cities(parsed: dict[str, list[dict[str, Any]]], user_text: str
                         ) -> dict[str, list[dict[str, Any]]]:
    """Remove home_city / current_city upserts the user never actually stated."""
    kept = []
    for item in parsed.get("upsert", []):
        if item.get("kind") in _CITY_KINDS:
            value = str(item.get("value") or "").strip()
            if value.lower() in _CITY_JUNK or not _user_stated(user_text, value):
                LOGGER.info("dropped unstated city fact (kind=%s, %d chars)",
                            item.get("kind"), len(value))
                continue
        kept.append(item)
    return {"upsert": kept, "delete": parsed.get("delete", [])}


EXTRACT_SYSTEM_PROMPT = (
    "You extract durable, user-stated facts from ONE chat turn. "
    'Reply with STRICT JSON only, no prose, no code fences: '
    '{"upsert": [{"kind": "...", "subject": "...", "value": "...", "date": "YYYY-MM-DD" or null}], '
    '"delete": [{"kind": "...", "subject": "..."}], '
    '"city_guess": {"city": "City name", "reason": "short reason", "home": false} or null}. '
    f'"kind" must be one of: {", ".join(KINDS)}. '
    '"subject" is a short lower-case key (e.g. "home_city", "peanut", "amy"). '
    '"value" is a short human-readable value (e.g. "Singapore", "allergic to peanuts", '
    '"birthday"). '
    '"home_city" ONLY if the user says it is home ("I live in X"); "current_city" if '
    "they only say where they are now. A city the assistant merely mentioned (in its "
    "reply or in a location line) is NEVER a user fact. "
    "Rules: only facts the user stated about themselves or their pets; never guess; "
    "never record health conditions the user did not state; never record mood or "
    "mental state; no addresses, phone numbers, emails or account numbers. "
    "city_guess is optional and ONLY from the USER MESSAGE (never from the assistant "
    "reply, a location line, or platform metadata): if the user\'s own words strongly "
    "imply a city without naming it outright - a landmark, neighbourhood, local term, "
    "local time or timezone, or a home statement - propose that city with a short "
    "reason and home=true only for a home statement. The guess is NOT saved as a city; "
    "it is only offered for confirmation on the next turn. If the user already named a "
    "city explicitly, set city_guess to null. Never guess from nothing. "
    'If the turn contains no durable fact, reply {"upsert": [], "delete": [], "city_guess": null}.'
)


def _extract_timeout() -> float:
    raw = os.getenv("EXTRACT_TIMEOUT_SECONDS", "").strip()
    try:
        val = float(raw)
        return val if val > 0 else 12.0
    except ValueError:
        return 12.0


async def extract_and_store(store: Any, uid: str, user_text: str, reply_text: str) -> dict[str, int]:
    """One background extraction pass. Returns counters; never raises."""
    try:
        prompt = (
            "USER MESSAGE:\n"
            f"{user_text[:1200]}\n\n"
            "ASSISTANT REPLY (context only, never a source of facts; any city named "
            "here is NOT the user's statement):\n"
            f"{reply_text[:800]}\n\n"
            "Return the JSON now."
        )
        result = await complete(
            [{"role": "user", "content": prompt}],
            system_prompt=EXTRACT_SYSTEM_PROMPT,
            max_tokens=300,
            temperature=0.0,
            timeout_seconds=_extract_timeout(),
        )
        if not result.get("ok"):
            LOGGER.info("extraction skipped (%s)", result.get("error") or "llm_failure")
            return {"written": 0, "deleted": 0}
        # Only the user's own words are a source (never the reply, never platform
        # metadata): the prompt keeps the reply as context, the guard enforces it.
        raw_reply = result.get("text", "")
        parsed = drop_unstated_cities(parse_extraction(raw_reply), user_text)
        counts = apply_extraction(store, uid, parsed, source_len=len(user_text))
        # Location inference: only the user's own words, never platform text, and
        # never stored as home_city/current_city until the user confirms next turn.
        guess = parse_city_guess(raw_reply) if (user_text or "").strip() else None
        if guess and not any(i.get("kind") in _CITY_KINDS for i in parsed["upsert"]):
            added = False
            try:
                added = bool(store.add_location_guess(
                    uid,
                    city=guess["city"],
                    reason=guess["reason"],
                    is_home=guess["is_home"],
                    turn=store.turn_count(uid),
                ))
            except Exception as exc:  # noqa: BLE001 - never break extraction
                LOGGER.warning("city guess store failed: %s", type(exc).__name__)
            if added:
                LOGGER.info("city guess pending (%d chars reason=%d chars)",
                            len(guess["city"]), len(guess["reason"]))
        LOGGER.info(
            "extraction ok: %d upsert / %d delete requested, %d written / %d deleted, %d ms",
            len(parsed["upsert"]), len(parsed["delete"]),
            counts["written"], counts["deleted"], int(result.get("latency_ms") or 0),
        )
        return counts
    except Exception as exc:  # noqa: BLE001 - background task must stay silent
        LOGGER.warning("extraction failed: %s", type(exc).__name__)
        return {"written": 0, "deleted": 0}
