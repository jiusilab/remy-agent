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
from memory import KINDS, apply_extraction, parse_extraction

LOGGER = logging.getLogger("remy.extract")

EXTRACT_SYSTEM_PROMPT = (
    "You extract durable, user-stated facts from ONE chat turn. "
    'Reply with STRICT JSON only, no prose, no code fences: '
    '{"upsert": [{"kind": "...", "subject": "...", "value": "...", "date": "YYYY-MM-DD" or null}], '
    '"delete": [{"kind": "...", "subject": "..."}]}. '
    f'"kind" must be one of: {", ".join(KINDS)}. '
    '"subject" is a short lower-case key (e.g. "home_city", "peanut", "amy"). '
    '"value" is a short human-readable value (e.g. "Singapore", "allergic to peanuts", '
    '"birthday"). '
    "Rules: only facts the user stated about themselves or their pets; never guess; "
    "never record health conditions the user did not state; never record mood or "
    "mental state; no addresses, phone numbers, emails or account numbers. "
    'If the turn contains no durable fact, reply {"upsert": [], "delete": []}.'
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
            "ASSISTANT REPLY (context only, never a source of facts):\n"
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
        parsed = parse_extraction(result.get("text", ""))
        counts = apply_extraction(store, uid, parsed, source_len=len(user_text))
        LOGGER.info(
            "extraction ok: %d upsert / %d delete requested, %d written / %d deleted, %d ms",
            len(parsed["upsert"]), len(parsed["delete"]),
            counts["written"], counts["deleted"], int(result.get("latency_ms") or 0),
        )
        return counts
    except Exception as exc:  # noqa: BLE001 - background task must stay silent
        LOGGER.warning("extraction failed: %s", type(exc).__name__)
        return {"written": 0, "deleted": 0}
