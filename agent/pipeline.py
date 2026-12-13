"""
Remy v1 brief pipeline (Step 1: no memory yet).

Flow, all inside the starter's 15 s SLA guard:
  1. classify_intent (rules, no LLM)
  2. resolve city (message -> Open-Meteo geocoding); ask for one if unknown
  3. asyncio.gather: hourly forecast + "nearby things to do" + "your topics",
     each with its own ~5 s timeout
  4. ONE Nebius call turns the tool data into the reply
  5. if that call fails or times out, a code template renders the raw tool data

Every reply's first line starts with "Remy" and the last line is the real
Nebius badge (model | ms | tok/s | tokens), or `fallback` when no LLM answered.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date, datetime, timedelta
from typing import Any

from intent import (
    INTENT_BRIEF,
    INTENT_FORGET,
    INTENT_HELP,
    INTENT_RECALL,
    INTENT_REMEMBER,
    classify_intent,
    extract_city,
)
from llm_client import complete, format_badge
from tools import fetch_weather, geocode_city, tavily_search

LOGGER = logging.getLogger("remy.pipeline")

BRIEF_SYSTEM_PROMPT = (
    "You are Remy, a daily-brief agent in ASI:One chat. You get real tool output "
    "(hourly weather, nearby events, topic news) and optional memory facts. "
    "Write a short markdown brief. HARD RULES:\n"
    "1. The FIRST line must be exactly the `HEADER` line supplied in the input, "
    "verbatim (it starts with 'Remy'). Do not write any other title.\n"
    "2. Then use exactly these section labels, each on its own line, and skip a section "
    "only if its data says 'unavailable': '🌤 Weather:', '📍 Nearby:', '📰 Your topics:', "
    "'🧠 Used from memory:'.\n"
    "3. Weather: one or two lines. Name the best window to be outside and what to watch "
    "out for (rain hours, heat, UV, wind).\n"
    "4. Nearby and topics: 2-3 bullets each. FORMAT EACH BULLET AS "
    "'- <title from the data>' + a markdown link whose URL is copied EXACTLY from the "
    "SAME data line. Never mix one item's title with another item's URL. If a line has "
    "no URL, use the title without a link.\n"
    "5. Never invent facts, links, prices, times or place names. Only use what is in the "
    "data. Do not add an event that is not in NEARBY RESULTS.\n"
    "6. No medical, mental-health, or veterinary advice. If symptoms come up, say to "
    "contact a vet or doctor.\n"
    "7. Max 140 words, no preamble, no closing offer, no badge line (added by the code).\n"
    "8. Answer in the user's language."
)

EXTRACT_SYSTEM_PROMPT = (
    "You extract durable facts about the user from one chat turn. "
    'Reply with STRICT JSON only: {"upsert": [...], "delete": [...]}. '
    "Each upsert item: {\"kind\": one of [home_city, plan, allergy_health, preference, "
    "interest, person, routine, pet], \"subject\": short lower-case key, \"value\": short "
    "value, \"date\": \"YYYY-MM-DD\" or null}. "
    "Use delete only when the user says something is no longer true, with "
    '{"kind": ..., "subject": ...}. Never infer health conditions or moods. '
    "Store only what the user stated explicitly. If nothing qualifies, reply "
    '{"upsert": [], "delete": []}.'
)


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _max_tokens() -> int:
    raw = os.getenv("LLM_MAX_TOKENS", "").strip()
    try:
        val = int(raw)
        return val if 64 <= val <= 1500 else 350
    except ValueError:
        return 350


# --------------------------------------------------------------------------
# Data collection
# --------------------------------------------------------------------------
async def _collect(city_query: str, topics: list[str], pet_known: bool, pet_names: list[str]) -> dict[str, Any]:
    """Parallel tool fan-out. Every branch degrades to a dict, never raises."""
    place = await geocode_city(city_query)
    weather_task = fetch_weather(place)

    nearby_query = f"events and things to do in {city_query} this week"
    if pet_known or pet_names:
        nearby_query += " pet-friendly"
    nearby_task = tavily_search(nearby_query, max_results=4, topic="general")

    if topics:
        topic_query = " OR ".join(t.strip() for t in topics[:2] if t.strip())
        topic_query = f"{topic_query} news this week"
    else:
        topic_query = f"{city_query} local news this week"
    topics_task = tavily_search(topic_query, max_results=3, topic="news", days=7)

    weather, nearby, topic_res = await asyncio.gather(weather_task, nearby_task, topics_task)
    return {
        "place": place,
        "weather": weather,
        "nearby": nearby,
        "topics": topic_res,
        "nearby_query": nearby_query,
        "topic_query": topic_query,
    }


def _hours_for_day(weather: dict[str, Any], day: date) -> list[dict[str, Any]]:
    """Hourly rows for one local day, restricted to daylight-ish hours."""
    if not weather.get("ok"):
        return []
    prefix = day.isoformat()
    rows = []
    for row in weather.get("hours") or []:
        ts = row.get("time") or ""
        if not ts.startswith(prefix):
            continue
        try:
            hour = int(ts[11:13])
        except (ValueError, IndexError):
            continue
        if 6 <= hour <= 22:
            rows.append(row)
    return rows


def summarise_weather(weather: dict[str, Any], day: date) -> dict[str, Any]:
    """Code-side weather read: best outdoor window, rain hours, peak temp/UV."""
    rows = _hours_for_day(weather, day)
    if not rows:
        return {"ok": False}
    wet = [r for r in rows if (r.get("precip_prob") or 0) >= 50]
    dry = [r for r in rows if (r.get("precip_prob") or 0) < 30]
    temps = [r["temp_c"] for r in rows if r.get("temp_c") is not None]
    uvs = [r["uv"] for r in rows if r.get("uv") is not None]
    winds = [r["wind_kmh"] for r in rows if r.get("wind_kmh") is not None]
    window = None
    if dry:
        best = max(dry, key=lambda r: ((r.get("precip_prob") or 0) * -1, -(r.get("temp_c") or 99)))
        hour = int((best.get("time") or "T00")[11:13])
        window = f"{hour:02d}:00-{hour + 2:02d}:00"
    return {
        "ok": True,
        "min_temp": min(temps) if temps else None,
        "max_temp": max(temps) if temps else None,
        "peak_uv": max(uvs) if uvs else None,
        "max_wind": max(winds) if winds else None,
        "rain_start": (wet[0]["time"][11:16] if wet else ""),
        "rain_end": (wet[-1]["time"][11:16] if wet else ""),
        "rain_peak": (max(r.get("precip_prob") or 0 for r in wet) if wet else 0),
        "best_window": window,
        "hourly": rows,
    }


# --------------------------------------------------------------------------
# Prompt assembly
# --------------------------------------------------------------------------
def _fmt_weather_rows(rows: list[dict[str, Any]]) -> str:
    out = []
    for r in rows:
        ts = (r.get("time") or "")[11:16]
        out.append(
            f"{ts} {r.get('temp_c')}C precip {r.get('precip_prob')}% "
            f"uv {r.get('uv')} wind {r.get('wind_kmh')}km/h"
        )
    return "\n".join(out)


def build_brief_user_prompt(
    user_text: str,
    data: dict[str, Any],
    *,
    city: str,
    today: date,
) -> str:
    place = data.get("place") or {}
    weather = data.get("weather") or {}
    nearby = data.get("nearby") or {}
    topics = data.get("topics") or {}

    city_label = place.get("name") or city
    country = (place.get("country") or "").strip()
    where = city_label
    if country and country.lower() != city_label.lower():
        where = f"{city_label}, {country}"
    header = f"Remy · Daily brief for {where}, {today.strftime('%a %d %b')}"

    parts = [
        f"HEADER (copy this line verbatim as line 1): {header}",
        f"Local date: {today.strftime('%a %d %b %Y')}",
        f"City: {where}",
        "",
        "USER MESSAGE:",
        user_text[:800],
        "",
    ]
    rows = _hours_for_day(weather, today)
    if rows:
        parts += ["HOURLY FORECAST (today, local time):", _fmt_weather_rows(rows), ""]
    else:
        parts += ["HOURLY FORECAST: unavailable", ""]

    if nearby.get("ok") and nearby.get("items"):
        parts.append("NEARBY RESULTS:")
        for item in nearby["items"]:
            parts.append(f"- {item['title']} | {item['url']} | {item['snippet']}")
        parts.append("")
    else:
        parts += ["NEARBY RESULTS: unavailable", ""]

    if topics.get("ok") and topics.get("items"):
        parts.append("TOPIC RESULTS:")
        for item in topics["items"]:
            parts.append(f"- {item['title']} | {item['url']} | {item['snippet']}")
        parts.append("")
    else:
        parts += ["TOPIC RESULTS: unavailable", ""]

    return "\n".join(parts).strip()


# --------------------------------------------------------------------------
# Code-template fallback (no LLM)
# --------------------------------------------------------------------------
def _short(text: str, n: int = 95) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def build_template_brief(
    *,
    city: str,
    today: date,
    data: dict[str, Any],
    memory_facts: list[str] | None = None,
    pet_line: str = "",
    degraded: bool = False,
) -> str:
    lines = [f"Remy · Daily brief for {city}, {today.strftime('%a %d %b')}"]
    if degraded:
        lines.append("_(live model unavailable — this brief is rendered from raw tool data)_")

    weather = data.get("weather") or {}
    summary = summarise_weather(weather, today)
    if summary.get("ok"):
        bits = []
        if summary.get("min_temp") is not None and summary.get("max_temp") is not None:
            bits.append(f"{summary['min_temp']}–{summary['max_temp']}°C")
        if summary.get("rain_start"):
            bits.append(f"rain up to {summary['rain_peak']}% around {summary['rain_start']}–{summary['rain_end']}")
        else:
            bits.append("rain unlikely")
        if summary.get("peak_uv") is not None:
            bits.append(f"UV peak {summary['peak_uv']}")
        if summary.get("max_wind") is not None:
            bits.append(f"wind up to {summary['max_wind']} km/h")
        lines.append("🌤 Weather: " + ", ".join(bits) + ".")
        if summary.get("best_window"):
            lines.append(f"   Best outdoor window: {summary['best_window']}.")
    else:
        lines.append("🌤 Weather: forecast unavailable right now.")

    nearby = data.get("nearby") or {}
    if nearby.get("ok") and nearby.get("items"):
        lines.append("📍 Nearby:")
        for item in nearby["items"][:3]:
            lines.append(f"   • {_short(item['title'])} — [{_host(item['url'])}]({item['url']})")
    else:
        lines.append("📍 Nearby: search unavailable right now.")

    topics = data.get("topics") or {}
    if topics.get("ok") and topics.get("items"):
        lines.append("📰 Your topics:")
        for item in topics["items"][:3]:
            lines.append(f"   • {_short(item['title'])} — [{_host(item['url'])}]({item['url']})")
    else:
        lines.append("📰 Your topics: search unavailable right now.")

    if pet_line:
        lines.append(f"🐾 Pet: {pet_line}")

    if memory_facts:
        lines.append("🧠 Used from memory:")
        for idx, fact in enumerate(memory_facts[:8], start=1):
            lines.append(f"   {idx}) {fact}")

    return "\n".join(lines)


def _host(url: str) -> str:
    clean = (url or "").replace("https://", "").replace("http://", "")
    return clean.split("/")[0][:40] or "link"


# --------------------------------------------------------------------------
# Intent handlers
# --------------------------------------------------------------------------
def help_text() -> str:
    return (
        "Remy · what I can do\n"
        "Ask for a brief: \"I'm in Singapore with my corgi Mochi — what should we "
        "watch out for today?\" I fetch live weather, nearby events and news on your "
        "topics, then write a short brief.\n"
        "Soon: memory. Tell me things like \"remember that I'm allergic to pollen\" "
        "and I'll fold them into future briefs.\n"
        "Give me a city and I'll start; no city yet and I'll ask for one."
    )


def _city_prompt() -> str:
    return (
        "Remy · I need a city first.\n"
        "Tell me where you are, e.g. \"I'm in Singapore\", and I'll pull today's "
        "weather, nearby events and news into one short brief."
    )


def _remember_pending() -> str:
    return (
        "Remy · memory isn't switched on in this build yet.\n"
        "I can still do a full brief: give me your city and I'll fetch live weather, "
        "events and news right now."
    )


async def handle_brief(
    user_text: str,
    *,
    city_hint: str = "",
    memory_facts: list[str] | None = None,
    memory_lines: list[str] | None = None,
    pet_line: str = "",
    pet_known: bool = False,
    pet_names: list[str] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """
    Full brief. Returns {reply, llm, elapsed_ms, city, ok_sections, degraded}.
    """
    started = time.perf_counter()
    today = today or date.today()
    memory_facts = memory_facts or []
    pet_names = pet_names or []
    city_query = city_hint or extract_city(user_text)

    if not city_query:
        return {
            "reply": _city_prompt(),
            "llm": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "city": "",
            "degraded": True,
            "reason": "no_city",
        }

    topics = [f.split(":", 1)[1].strip() if ":" in f and f.startswith("interest") else f
              for f in memory_facts if f.startswith("interest")]
    data = await _collect(city_query, topics, pet_known, pet_names)
    place = data.get("place") or {}
    city_name = place.get("name") or city_query

    if not place.get("ok"):
        # Geocoding failed: never pretend we have weather for an unknown place.
        reply = (
            f"Remy · I couldn't find \"{_short(city_query, 40)}\" as a city.\n"
            "Try a city name like \"Singapore\" or \"Lisbon\" and I'll fetch live "
            "weather, events and news."
        )
        return {
            "reply": reply,
            "llm": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "city": city_query,
            "degraded": True,
            "reason": "geocode_failed",
        }

    prompt = build_brief_user_prompt(user_text, data, city=city_name, today=today)
    if memory_facts:
        prompt += "\n\nMEMORY FACTS (already filtered, may inform advice):\n" + "\n".join(
            f"- {f}" for f in memory_facts
        )

    llm = await complete(
        [{"role": "user", "content": prompt}],
        system_prompt=BRIEF_SYSTEM_PROMPT,
        max_tokens=_max_tokens(),
        temperature=0.3,
        timeout_seconds=_float_env("LLM_TIMEOUT_SECONDS", 8.0),
    )

    memory_for_template = memory_lines or []
    if llm.get("ok"):
        body = _repair_header(llm["text"], city_name, today)
        if pet_line:
            body = _append_pet_line(body, pet_line)
        if memory_for_template and "🧠" not in body:
            body += "\n🧠 Used from memory:\n" + "\n".join(
                f"   {i}) {f}" for i, f in enumerate(memory_for_template[:8], 1)
            )
        badge = format_badge(llm)
        reply = body + badge
        degraded = False
    else:
        body = build_template_brief(
            city=city_name,
            today=today,
            data=data,
            memory_facts=memory_for_template,
            pet_line=pet_line,
            degraded=True,
        )
        reply = body + format_badge(llm)
        degraded = True

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    LOGGER.info(
        "brief city_ok=%s weather=%s nearby=%s topics=%s llm=%s total=%d ms",
        bool(place.get("ok")),
        bool((data.get("weather") or {}).get("ok")),
        bool((data.get("nearby") or {}).get("ok")),
        bool((data.get("topics") or {}).get("ok")),
        llm.get("ok"),
        elapsed_ms,
    )
    return {
        "reply": reply,
        "llm": dict(llm),
        "elapsed_ms": elapsed_ms,
        "city": city_name,
        "degraded": degraded,
        "data": data,
    }


def _repair_header(body: str, city: str, today: date) -> str:
    """Guarantee rule #3: first line starts with 'Remy'."""
    text = (body or "").strip()
    header = f"Remy · Daily brief for {city}, {today.strftime('%a %d %b')}"
    if not text:
        return header
    lines = text.split("\n")
    if lines[0].strip().lower().startswith("remy"):
        # Keep the model's body but force the canonical header (city + date).
        rest = lines[1:]
        while rest and not rest[0].strip():
            rest.pop(0)
        return "\n".join([header] + rest)
    return header + "\n\n" + text


def _append_pet_line(body: str, pet_line: str) -> str:
    if "🐾" in body:
        return body
    return body.rstrip() + f"\n🐾 Pet: {pet_line}"


# --------------------------------------------------------------------------
# Entry point used by agent.py (and scripts/try_local.py)
# --------------------------------------------------------------------------
async def run_pipeline(
    user_text: str,
    *,
    sender: str = "local-tester",
    memory: Any = None,
    today: date | None = None,
) -> dict[str, Any]:
    """
    Route one message. `memory` is a MemoryStore or None (Step 1 has none).

    Returns {reply, intent, llm, elapsed_ms, ...}. The reply always starts with
    'Remy' and always carries a badge, even on the error path.
    """
    started = time.perf_counter()
    text = (user_text or "").strip()
    if not text:
        return {"reply": "", "intent": "", "llm": None, "elapsed_ms": 0}

    intent = classify_intent(text)
    LOGGER.info("intent=%s chars=%d", intent, len(text))

    if intent == INTENT_HELP:
        return {
            "reply": help_text(),
            "intent": intent,
            "llm": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
    if intent in (INTENT_RECALL, INTENT_REMEMBER, INTENT_FORGET):
        # Step 1: memory is not wired yet; never leave the user with silence.
        return {
            "reply": _remember_pending(),
            "intent": intent,
            "llm": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    try:
        result = await handle_brief(text, today=today)
    except Exception as exc:  # noqa: BLE001 - last line of defence
        LOGGER.error("pipeline error: %s", type(exc).__name__)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return {
            "reply": (
                "Remy · something broke on my side before I could build the brief.\n"
                "Send it again in a moment; if it keeps failing, try naming your city "
                "in the message (e.g. \"I'm in Singapore, what's today like?\")."
                + format_badge({"ok": False, "model": "error"})
            ),
            "intent": intent,
            "llm": None,
            "elapsed_ms": elapsed_ms,
        }

    result["intent"] = intent
    return result
