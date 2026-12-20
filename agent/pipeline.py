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
import re
import time
from datetime import date, datetime, timedelta
from typing import Any

from freshness import (
    NEARBY_FRESH_DAYS,
    NEARBY_TIME_RANGE,
    TOPIC_FRESH_DAYS,
    TOPIC_TIME_RANGE,
    city_today,
    filter_fresh,
    split_nearby,
)
import pet_tips
from inbound import Inbound, log_inbound, parse_inbound
from intent import (
    INTENT_BRIEF,
    INTENT_FORGET,
    INTENT_HELP,
    INTENT_RECALL,
    INTENT_REMEMBER,
    INTENT_WEEK_PLAN,
    classify_intent,
    extract_city_intent,
    is_affirmative,
    is_decline,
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
    "2. READABILITY: every section is its own block, separated from the next one by "
    "ONE blank line. Each block starts on its own line with its short bold label, "
    "copying the given labels verbatim: '***Weather***', '***Nearby***' (or "
    "'***Getting around***' when only a transit alert is given - then no Nearby "
    "block), '***Mochi***' (the pet's name) or '***Pet***', and the "
    "`TOPICS SECTION LABEL`, which is either '***Your topics***' or "
    "'***Today in <City>***'. Do NOT use the 🌤 📍 📰 🐾 emoji prefixes. Do not write "
    "a memory block or a badge line - the code appends those.\n"
    "3. Weather: one short sentence. Name the best window to be outside and what to "
    "watch out for (rain hours, heat, UV, wind).\n"
    "4. Nearby and the topics block: 2 bullets each (3 max), each bullet starting "
    "with '- ' on its own line and ending with a markdown link, like "
    "'- Short title ([source](https://...))'. The URL is copied EXACTLY from the "
    "SAME data line as the title. Keep titles under 10 words. Never mix one item's "
    "title with another item's URL. A bullet without a link is a bug.\n"
    "5. Never invent facts, links, prices, times or place names. Only use what is in "
    "the data. Do not add an event that is not in NEARBY RESULTS, and never turn a "
    "transit or policy news item into an event.\n"
    "6. FRESHNESS: today's date is given above. Drop any item whose title, snippet or "
    "url is clearly in the past - an earlier month or year, 'last year', a past "
    "edition, or a date range that has already ended (e.g. '6-13 Dec' when today is "
    "20 Dec). Never present an old event as upcoming. If a block has no current item "
    "left, write exactly one short line saying so (e.g. 'Nothing current nearby this "
    "week.') instead of listing old items.\n"
    "7. If the topics label is '***Today in <City>***', the user has no saved topics: "
    "pick light, useful local items (things to do, openings, weather alerts) and skip "
    "crime, disease counts and generic transit news. End that block with the one-line "
    "invitation supplied in the input.\n"
    "8. If a TRANSIT ALERT line is supplied, put it inside the Weather block as one "
    "single short sentence starting 'Getting around: '. It is not an event and never "
    "gets a bullet in Nearby."
    "\n"
    "9. PET CARE: when a 'PET CARE TIPS (fixed wording)' block is supplied, add 1-2 "
    "of those bullets to the pet block, worded as general care. No medical, "
    "mental-health, or veterinary advice; if symptoms come up, say to check with a "
    "vet.\n"
    "10. Max 130 words. No preamble, no closing offer, no badge line (added by the "
    "code).\n"
    "11. Answer in the user's language."
)

CHAT_SYSTEM_PROMPT = (
    "You are Remy, a warm but restrained assistant in ASI:One chat. "
    "Reply in the user's language. Keep it short - at most about 600 characters. "
    "The FIRST line must start with 'Remy' (for example 'Remy · ...'). "
    "Be personal: use the remembered facts and recent turns when relevant, without "
    "listing them back mechanically. Do not ask the user for their city; the app adds "
    "a soft city reminder only occasionally, if at all. "
    "HARD RULES: never give medical, mental-health or veterinary advice or diagnosis; "
    "if the user mentions symptoms, suggest seeing a doctor or vet; never infer or "
    "label mental-health conditions; never claim live weather or local conditions "
    "without a city. Never invent facts, links, prices or times. "
    "If SEARCH RESULTS are supplied, cite 1-2 of them with markdown links copied "
    "exactly from the supplied title and url. Do not write a badge line; the code "
    "adds it."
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
def topics_label(topic_mode: str, city: str) -> str:
    """
    The topics block label. '***Your topics***' only with saved interests;
    otherwise '***Today in <City>***'.

    v2 (peer review @yzj5378): short bold labels on their own line, one block per
    section separated by a blank line, instead of the old emoji-prefixed lines that
    ran together in ASI:One's markdown.
    """
    if topic_mode == "topics":
        return "***Your topics***"
    return f"***Today in {city}***"


TOPICS_INVITE = (
    "Tell me the topics you follow (e.g. \"I follow F1 and AI startups\") and I'll "
    "tailor this section for you."
)
TOPICS_EMPTY_LOCAL = "Nothing current from your city in the last week."
TOPICS_EMPTY_TOPICS = "Nothing fresh on those topics in the last week."


async def _collect(
    city_query: str,
    topics: list[str],
    pet_known: bool,
    pet_names: list[str],
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Parallel tool fan-out. Every branch degrades to a dict, never raises."""
    today = today or date.today()
    place = await geocode_city(city_query)
    weather_task = fetch_weather(place)

    # Hark's v1 feedback #1: name the current month + year in the query so the
    # search engine cannot hand back a May or July festival in December, and ask
    # Tavily for the last ~2 weeks only. _filter_fresh then drops anything whose
    # title/snippet/url is still clearly dated in the past.
    month_year = today.strftime("%B %Y")
    nearby_query = f"events and things to do in {city_query} {month_year} this week"
    if pet_known or pet_names:
        nearby_query += " pet-friendly"
    nearby_task = tavily_search(
        nearby_query,
        max_results=6,
        topic="general",
        days=NEARBY_FRESH_DAYS,
        time_range=NEARBY_TIME_RANGE,
    )

    if topics:
        topic_query = " OR ".join(t.strip() for t in topics[:2] if t.strip())
        topic_query = f"{topic_query} news {month_year}"
        topic_mode = "topics"
    else:
        # No saved interests: ask for light, useful local items (transport, weather
        # alerts, notable openings, things to do) instead of whatever is alarming,
        # and label the section "Today in <City>:" rather than a fake "Your topics:".
        # A DISTINCT, concrete query from the nearby one: Tavily returns the same
        # hits for near-identical queries, so both sections would show one list.
        topic_query = (
            f"{city_query} MRT bus service changes, road closures and new shop "
            f"openings {month_year}"
        )
        topic_mode = "local"
    topics_task = tavily_search(
        topic_query,
        max_results=6,
        # `topic=general` + `time_range`: the news index returns near-duplicates of
        # the nearby search for this kind of query (verified live on Singapore).
        topic="general" if topic_mode == "local" else "news",
        days=TOPIC_FRESH_DAYS,
        time_range=TOPIC_TIME_RANGE,
    )

    weather, nearby_raw, topic_raw = await asyncio.gather(
        weather_task, nearby_task, topics_task
    )
    nearby = split_nearby(
        filter_fresh(nearby_raw, today=today, max_age_days=NEARBY_FRESH_DAYS, limit=7),
        pet_needed=bool(pet_known or pet_names),
        limit=4,
    )
    topic_res = filter_fresh(
        topic_raw,
        today=today,
        max_age_days=TOPIC_FRESH_DAYS,
        limit=4 if topic_mode == "local" else 3,
    )
    # Never show the same link under both Nearby and Topics.
    seen_urls = {i.get("url") for i in nearby.get("items") or []}
    # A transit alert shown as one line must not repeat as a "topic" bullet either.
    seen_urls |= {i.get("url") for i in nearby.get("alerts") or []}
    topic_res["items"] = [
        i for i in topic_res.get("items") or [] if i.get("url") not in seen_urls
    ]
    return {
        "place": place,
        "weather": weather,
        "nearby": nearby,
        "topics": topic_res,
        "nearby_query": nearby_query,
        "topic_query": topic_query,
        "topic_mode": topic_mode,
        "month_year": month_year,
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
    pet_name: str = "",
    pet_tips: list[str] | None = None,
) -> str:
    place = data.get("place") or {}
    weather = data.get("weather") or {}
    nearby = data.get("nearby") or {}
    topics = data.get("topics") or {}
    topic_mode = data.get("topic_mode") or ("topics" if topics.get("items") else "local")
    alerts = nearby.get("alerts") or (data.get("transit") or {}).get("alerts") or []

    city_label = place.get("name") or city
    country = (place.get("country") or "").strip()
    where = city_label
    if country and country.lower() != city_label.lower():
        where = f"{city_label}, {country}"
    header = f"Remy · Daily brief for {where}, {today.strftime('%a %d %b')}"
    label = topics_label(topic_mode, city_label)

    parts = [
        f"HEADER (copy this line verbatim as line 1): {header}",
        f"Local date: {today.strftime('%a %d %b %Y')} (today)",
        f"City: {where}",
        f"TOPICS SECTION LABEL (copy verbatim): {label}",
        "SECTION LABELS (copy verbatim, each on its own line, one blank line "
        "between blocks): ***Weather*** | ***Nearby*** | ***Getting around*** "
        "(only when a transit alert is supplied) | " + label + " | pet block = "
        + (f"***{pet_name}***" if pet_name else "***Pet***"),
    ]
    if topic_mode == "local":
        parts.append(
            "The user has NO saved topics. This block is local news for today, not "
            "their interests. Prefer light, useful items: things to do, festivals and "
            "events, notable new openings, weather alerts. Skip crime, disease/outbreak "
            "counts, politics and generic transit/policy news (that only belongs in one "
            "'Getting around: ...' sentence in Weather, and only when it changes today). "
            "After the bullets, add one short line inviting them to say which topics "
            f"they follow: {TOPICS_INVITE}"
        )
    else:
        parts.append(
            "These are the user's saved topics. Keep bullets on those topics only."
        )
    parts += [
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
        parts.append(
            f"NEARBY RESULTS (searched for {data.get('month_year') or today.strftime('%B %Y')}; "
            "any item clearly dated before today is stale - drop it):"
        )
        for item in nearby["items"]:
            parts.append(f"- {item['title']} | {item['url']} | {item['snippet']}")
        parts.append("")
    else:
        parts += [
            "NEARBY RESULTS: none current (no results clearly dated before today) - "
            "say in one short line that nothing current came up, do not list old events.",
            "",
        ]

    if alerts:
        item = alerts[0]
        parts += [
            "TRANSIT ALERT (affects today - ONE short 'Getting around: ...' sentence in "
            f"the Weather block, never an event bullet): - {item.get('title')} | "
            f"{item.get('snippet') or ''}",
            "",
        ]

    if pet_tips:
        parts.append(
            "PET CARE TIPS (fixed wording from code, chosen from today's weather; use "
            "1-2 of them in the pet block, general care only, no diagnosis, no dosage):"
        )
        parts += [f"- {tip}" for tip in pet_tips]
        parts.append("")

    if topics.get("ok") and topics.get("items"):
        parts.append(
            "TOPIC RESULTS (any item clearly dated before today is stale - drop it):"
        )
        for item in topics["items"]:
            parts.append(f"- {item['title']} | {item['url']} | {item['snippet']}")
        parts.append("")
    else:
        parts += [
            "TOPIC RESULTS: none current (no results clearly dated before today) - "
            "say so in one short line, do not list old items.",
            "",
        ]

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
    pet_name: str = "",
    pet_tips: list[str] | None = None,
) -> str:
    """
    Code-rendered brief (no LLM).

    v2 layout (peer review @yzj5378): every block is separated by ONE blank line and
    starts with its short bold label - no emoji-prefixed sections running together.
    The separation is blank lines, not a single newline, so it survives ASI:One's
    markdown renderer.
    """
    blocks: list[str] = [f"Remy · Daily brief for {city}, {today.strftime('%a %d %b')}"]
    if degraded:
        blocks.append("_(live model unavailable — this brief is rendered from raw tool data)_")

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
        weather_block = ["***Weather***", " ".join(bits) + "."]
        if summary.get("best_window"):
            weather_block.append(f"Best outdoor window: {summary['best_window']}.")
        alerts = (data.get("nearby") or {}).get("alerts") or []
        if alerts:
            # @lookli2023: transit news that changes today = one line, not an event.
            weather_block.append(f"Getting around: {_short(alerts[0].get('title') or '', 80)}.")
        blocks.append("\n".join(weather_block))
    else:
        weather_block = ["***Weather***", "Forecast unavailable right now."]
        alerts = (data.get("nearby") or {}).get("alerts") or []
        if alerts:
            # The forecast is missing but the disruption still changes today.
            weather_block.append(f"Getting around: {_short(alerts[0].get('title') or '', 80)}.")
        blocks.append("\n".join(weather_block))

    nearby = data.get("nearby") or {}
    # A transit alert already got its one "Getting around" line: keep it out of
    # Nearby so the same disruption is never both an alert and a thing to do.
    alert_titles = {str(a.get("title") or "") for a in nearby.get("alerts") or []}
    nearby_items = [
        item for item in nearby.get("items") or [] if str(item.get("title") or "") not in alert_titles
    ]
    if nearby.get("ok") and nearby_items:
        lines = ["***Nearby***"]
        for item in nearby_items[:3]:
            lines.append(f"- {_short(item['title'])} ([{_host(item['url'])}]({item['url']}))")
        blocks.append("\n".join(lines))
    elif nearby.get("ok"):
        blocks.append("***Nearby***\nNothing current nearby this week.")
    else:
        blocks.append("***Nearby***\nSearch unavailable right now.")

    topics = data.get("topics") or {}
    topic_mode = data.get("topic_mode") or ("topics" if topics.get("items") else "local")
    label = topics_label(topic_mode, city)
    if topics.get("ok") and topics.get("items"):
        lines = [label]
        for item in topics["items"][:3 if topic_mode == "topics" else 4]:
            lines.append(f"- {_short(item['title'])} ([{_host(item['url'])}]({item['url']}))")
        if topic_mode == "local":
            lines.append(f"_{TOPICS_INVITE}_")
        blocks.append("\n".join(lines))
    elif topics.get("ok"):
        empty = TOPICS_EMPTY_TOPICS if topic_mode == "topics" else TOPICS_EMPTY_LOCAL
        block = [label, empty]
        if topic_mode == "local":
            # Hark's feedback #2: no saved interests -> say so and invite topics.
            block.append(f"_{TOPICS_INVITE}_")
        blocks.append("\n".join(block))
    else:
        blocks.append(f"{label}\nSearch unavailable right now.")

    pet_bits = [pet_line] if pet_line else []
    pet_bits += [tip for tip in (pet_tips or []) if tip][:2]
    if pet_bits:
        pet_label = f"***{pet_name}***" if pet_name else "***Pet***"
        blocks.append("\n".join([pet_label] + [f"- {bit}" for bit in pet_bits]))

    if memory_facts:
        items = " · ".join(f"{i}) {f}" for i, f in enumerate(memory_facts[:8], 1))
        blocks.append(f"***Used from memory***\n{items}")

    return "\n\n".join(blocks)


def _host(url: str) -> str:
    clean = (url or "").replace("https://", "").replace("http://", "")
    return clean.split("/")[0][:40] or "link"


# --------------------------------------------------------------------------
# Intent handlers
# --------------------------------------------------------------------------
# Static sample brief (peer feedback @duc-34, Merry Shipmas): reviewers without an
# ASI:One account only tapped "what do you do" and never saw what Remy produces.
# Zero LLM, zero network: an instant, clearly labelled example.
SAMPLE_BRIEF_TRY = (
    'Try: "I\'m in Singapore with my corgi Mochi — what should we watch out for '
    'today?" — or tell me your city.'
)


def sample_brief() -> str:
    """
    Clearly labelled example brief for help/intro and brand-new users.

    v2 layout (peer review @yzj5378): one block per section, blank line between
    blocks, short bold label on its own line - the same shape as a live brief.
    """
    blocks = [
        "Remy · here's what a brief looks like (sample)",
        "Sample user: Singapore · corgi Mochi · Saturday hike at MacRitchie · "
        "follows AI news · pollen allergy",
        "***Weather***\n"
        "27–33°C, afternoon showers from ~2pm, UV 8 at midday. Best outdoors early "
        "morning — go before the rain for Saturday's hike.",
        # No links in the sample: every real bullet carries its source link, and a
        # made-up URL would either leak or look fake.
        "***Nearby***\n"
        "- Weekend market with a pet-friendly lawn (each real item carries its "
        "source link)\n"
        "- Night walk along the water",
        "***Your topics***\n"
        "- AI news: open-model tooling keeps getting cheaper",
        "***Mochi***\n"
        "- Heartworm dose due in 3 days — reminder only, no vet advice.\n"
        "- Hot pavement: back-of-hand test for 7 seconds first; walk early or late "
        "when the ground is cooler.",
        "***Used from memory***\n"
        "1) Singapore · 2) corgi Mochi · 3) Saturday hike · 4) pollen allergy",
        "(Sample only — ask me for today and I'll fetch live weather, events and news.)",
        SAMPLE_BRIEF_TRY,
        "Remember / forget anything you tell me · pets opt-in · no medical or vet advice.",
    ]
    return "\n\n".join(blocks)


def help_text() -> str:
    text = sample_brief()
    # Optional paid add-on line (TASK.md #6: help/intro only, never the brief).
    try:
        from payments import fixed_amount, payment_enabled

        if payment_enabled():
            text += (
                f"\nOptional: say \"plan my week\" for Remy Plus "
                f"({fixed_amount()} testnet FET)."
            )
    except Exception:  # noqa: BLE001 - help must work even if payments are broken
        pass
    return text


# Short city ask (fix3b): used on every no-city turn AFTER first contact, instead of
# repeating the full sample brief. Three phrasings, picked deterministically by turn
# count, so a user who keeps typing without a city does not see the same text twice.
SHORT_CITY_ASKS = (
    "Remy · I can't build a brief yet — I don't know which city you're in. Tell me "
    "something like \"I'm in Singapore\" (add your pet's name if you like) and I'll pull "
    "live weather, what's on nearby and news. Say \"what do you do\" to see a sample.",
    "Remy · happy to help — which city are you in? Say something like \"I'm in Lisbon\" "
    "and I'll fetch today's weather, what's on nearby and news. Add your pet's name if "
    "you like; \"what do you do\" shows a sample first.",
    "Remy · one thing I still need: your city. Try \"I'm in Tokyo\" (plus your pet's name "
    "if you like) and I'll pull live weather, nearby events and news right away. "
    "\"what do you do\" shows a sample.",
)

# Complaint / meta wording about the replies themselves (fix3b): lead with a plain
# acknowledgement before asking for the city, so "why do you keep sending the same
# thing" does not just get another canned ask. Code-only, no LLM call.
_COMPLAINT_PATTERNS = (
    r"\bsame\b",
    r"\brepeat(?:ing|ed|s)?\b",
    r"\bagain\b",
    r"\bwhy\b",
    r"\bbroken\b",
    r"\bbot\b",
    r"\brobot\b",
    r"\bnot (?:helpful|useful)\b",
    r"\bstupid\b",
    r"\bdumb\b",
    r"\bcopy[- ]?past",
    r"\bcan'?t (?:you|u)\b",
    r"\buseless\b",
    r"一样",
    r"重复",
    r"为什么",
    r"为啥",
    r"傻",
    r"笨",
    r"没用",
    r"听不懂",
    r"看不懂",
)
_COMPLAINT_RE = re.compile("|".join(_COMPLAINT_PATTERNS), re.IGNORECASE)

ACK_REPEAT = (
    "Remy · fair — I've been repeating myself because I don't know your city yet."
)
ACK_UNSURE = "Remy · fair — I'm missing one thing to be useful: which city you're in."


def looks_like_complaint(text: str) -> bool:
    """True when the message complains about (or asks about) the replies themselves."""
    return bool(_COMPLAINT_RE.search(text or ""))


def _short_city_ask(*, turn_count: int = 0, user_text: str = "") -> str:
    """Short, varied city ask (never the sample brief). < ~300 chars, starts with Remy."""
    if looks_like_complaint(user_text):
        word = (user_text or "").lower()
        repeated = any(k in word for k in ("same", "repeat", "again", "一样", "重复"))
        ack = ACK_REPEAT if repeated else ACK_UNSURE
        # One-sentence acknowledgement first, then the plain city ask.
        return f"{ack} Tell me a city like \"I'm in Singapore\" and I'll build it now."
    return SHORT_CITY_ASKS[turn_count % len(SHORT_CITY_ASKS)]


def _city_prompt(
    *, first_contact: bool = False, turn_count: int = 0, user_text: str = ""
) -> str:
    """
    Warm ask. Only used when NO source has a city.

    The full sample brief is shown ONLY on first contact (or on an explicit
    help/intro ask, which is handled by the help intent) — TASK fix3b: a user
    with zero stored facts used to get the identical 907-char sample on every
    no-city message. Every later turn gets a short, varied city ask.
    """
    if first_contact:
        return sample_brief()
    return _short_city_ask(turn_count=turn_count, user_text=user_text)


def _memory_off_note() -> str:
    return (
        "Remy · memory isn't available in this run.\n"
        "I can still do a full brief: give me your city and I'll fetch live weather, "
        "events and news right now."
    )


def render_recall(store: Any, uid: str, *, today: date | None = None) -> str:
    """'what do you remember about me' - numbered facts + how to delete."""
    from memory import describe_fact

    today = today or date.today()
    facts = store.all_facts(uid)
    if not facts:
        return (
            "Remy · nothing stored about you yet.\n"
            "Tell me things like \"remember that I'm allergic to pollen\" or \"I live in "
            "Singapore\", and I'll keep them for your next brief."
        )
    lines = [f"Remy · here's what I remember ({len(facts)} item(s)):"]
    for fact in facts:
        lines.append(f"{fact['n']}) {describe_fact(fact)}")
    lines.append("")
    lines.append("Say `forget <number>` to remove one, or `forget everything` to clear all.")
    pets = store.get_pets(uid)
    active = [p for p in pets if p.get("state") == "active"]
    if active:
        names = ", ".join(p["name"] for p in active)
        lines.append(f"Pets on file: {names}.")
    return "\n".join(lines)


def render_forget(store: Any, uid: str, target: str) -> str:
    status, count = store.forget(uid, target)
    if status == "everything":
        return (
            "Remy · done — I cleared everything I had on you"
            + (f" ({count} fact(s) deleted)" if count else "")
            + ". My next brief won't use any past context."
        )
    if status == "numbered":
        return "Remy · deleted that item. Say `what do you remember about me` to see the rest."
    if status == "matched":
        return f"Remy · deleted {count} matching item(s)."
    if status == "ambiguous":
        return (
            f"Remy · {count} items match that, so I didn't delete anything. "
            "Say `what do you remember about me` and use `forget <number>` instead."
        )
    if count == 0 and target.strip().lower() in {"everything", "all", "*"}:
        return "Remy · there was nothing stored, so nothing to forget."
    if re.search(r"\d", target):
        return (
            "Remy · that number isn't in the list. Say `what do you remember about me` "
            "to see the current numbering."
        )
    return (
        "Remy · I couldn't match that to anything I stored, so nothing was deleted. "
        "Say `what do you remember about me` to see the list."
    )


def render_remember(store: Any, uid: str, user_text: str, *, today: date | None = None) -> str:
    """
    Rule-based write so `remember ...` works even before the LLM extractor runs:
    catch explicit allergy/interest/city statements and confirm them.
    """
    today = today or date.today()
    written: list[str] = []
    text = user_text.strip()
    body = re.sub(
        r"^\s*(please\s+)?(remember (that|this)?|note that|make a note[:,]?|fyi|btw)[:,]?\s*",
        "", text, flags=re.IGNORECASE,
    ).strip() or text

    allergy = re.search(
        r"\b(?:allergic to|allergy to|can'?t eat)\s+([A-Za-z0-9\-']{2,30})", body, re.IGNORECASE
    )
    if allergy:
        subject = allergy.group(1).strip(" .!").lower()
        if subject and store.upsert_fact(uid, kind="allergy_health", subject=subject,
                                        value=f"allergic to {subject}", source_len=len(text)):
            written.append(f"allergy: {subject}")

    # City: only the user's own words can save a home city, and only when phrased
    # as home ("I live in X"). "Remember I'm in Singapore" is a current location.
    city, city_kind = extract_city_intent(body)
    if city:
        if city_kind == "home":
            if store.upsert_fact(uid, kind="home_city", subject="home_city",
                                 value=city, source_len=len(text)):
                written.append(f"home city: {city}")
        else:
            if store.upsert_fact(uid, kind="current_city", subject="current_city",
                                 value=city, source_len=len(text)):
                written.append(f"current city: {city} (say \"I live in {city}\" to make it home)")

    if not written:
        return (
            "Remy · noted — I'll save what I can from that in the background.\n"
            "Say `what do you remember about me` any time to review or delete it. "
            "Nothing health-related is stored unless you state it directly."
        )
    lines = ["Remy · saved:"] + [f"• {w}" for w in written]
    lines.append("Say `what do you remember about me` to review, or `forget everything` to clear it.")
    return "\n".join(lines)


CITY_FROM_MESSAGE_CURRENT = "message_current"
CITY_FROM_MESSAGE_HOME = "message_home"
CITY_FROM_MEMORY = "memory"
CITY_FROM_PLATFORM = "platform"


def resolve_city(
    user_text: str,
    *,
    memory_city: str = "",
    platform_city: str = "",
) -> tuple[str, str]:
    """
    City priority (live bug 2026-12-14, TASK fix #2):

      1. city in the user's own current message
      2. city remembered from the user's own earlier words
      3. platform-supplied location (ASI:One metadata) - used, never saved
      4. nothing -> ask

    Returns (city, source) with source one of the CITY_FROM_* constants or ''.
    """
    city, kind = extract_city_intent(user_text)
    if city:
        return city, (CITY_FROM_MESSAGE_HOME if kind == "home" else CITY_FROM_MESSAGE_CURRENT)
    if memory_city:
        return memory_city, CITY_FROM_MEMORY
    if platform_city:
        return platform_city, CITY_FROM_PLATFORM
    return "", ""


def platform_notice(city: str, source: str) -> str:
    """
    One short soft line when the city came from platform context (never from the
    user). Saves the whole "I need a city first" round trip.
    """
    if source != CITY_FROM_PLATFORM or not city:
        return ""
    return (
        f"Using {city} from your ASI:One location — tell me if you're somewhere else."
    )


# --------------------------------------------------------------------------
# No-city chat path (fix4)
# --------------------------------------------------------------------------
CHAT_SAMPLE_HINT = 'Say "what do you do" to see a sample brief.'
CHAT_CITY_NUDGE = "If you tell me your city, I can unlock live weather and nearby events."
CITY_NUDGE_INTERVAL = 5  # mention at most once per ~5 turns

CHAT_ACK_REPEAT = "Remy · fair — sorry for repeating myself; I'll keep it fresh."
CHAT_ACK_UNSURE = "Remy · fair — sorry about that, I'll keep it useful."

_NEWS_ASK_RE = re.compile(
    r"\b(?:news|headlines?|latest|what(?:'s| is) new|whats new|what(?:'s| is) happening|"
    r"updates?|anything new)\b|新闻|最新|有什么新|发生了什么",
    re.IGNORECASE,
)
_TOPIC_PATTERNS = (
    r"\b(?:i(?:'m| am)\s+(?:really\s+)?(?:into|interested in|following|a fan of|fond of)|"
    r"i\s+(?:really\s+)?(?:like|love|follow|adore|care about))\s+(.+)$",
    r"\bmy (?:hobby|interest|passion) is\s+(.+)$",
    r"\b(?:news|updates?|headlines?|latest)\s+(?:on|about|for|with)\s+(.+)$",
    r"\b(?:tell me about|what(?:'s| is) new (?:with|about|on)|whats new (?:with|about|on)|"
    r"anything new (?:with|about|on))\s+(.+)$",
)
_TOPIC_TAIL = re.compile(r"[\n\r].*$")


def _chat_max_tokens() -> int:
    return 300


def _chat_llm_timeout(has_search: bool = False) -> float:
    # Search (max 5 s) + chat LLM must stay inside the 15 s SLA guard. Chat
    # replies need a little more room than the brief default on the 1-vCPU box;
    # CHAT_LLM_TIMEOUT_SECONDS can lower it, but never past the guard ceiling.
    ceiling = 9.0 if has_search else 12.0
    override = _float_env("CHAT_LLM_TIMEOUT_SECONDS", 0.0)
    return min(override, ceiling) if override > 0 else ceiling


def _strip_remy_prefix(text: str) -> str:
    clean = (text or "").lstrip()
    if clean.lower().startswith("remy"):
        clean = clean[4:].lstrip(" ·:-—\n\t")
    return clean


def _repair_chat_header(text: str) -> str:
    """Rule #3 for chat replies: the first line starts with 'Remy'."""
    body = (text or "").strip()
    if not body:
        return "Remy · I'm here."
    if body.startswith("Remy"):
        return body
    if body.lower().startswith("remy"):
        return "Remy" + body[4:]
    return "Remy · " + body


def _clip_chat_body(text: str, limit: int = 600) -> str:
    body = (text or "").strip()
    if len(body) <= limit:
        return body
    cutoff = body[:limit]
    best = -1
    for sep in ("\n", ". ", "! ", "? ", "。", "！", "？"):
        idx = cutoff.rfind(sep)
        if idx > best:
            best = idx + len(sep)
    if best >= limit // 2:
        return cutoff[:best].rstrip()
    return cutoff[: limit - 1].rstrip() + "…"


def _complaint_ack(text: str) -> str:
    low = (text or "").lower()
    repeated = any(k in low for k in ("same", "repeat", "again", "一样", "重复"))
    return CHAT_ACK_REPEAT if repeated else CHAT_ACK_UNSURE


def _clean_topic(raw: str) -> str:
    text = _TOPIC_TAIL.sub(" ", raw or "")
    text = re.split(r"[,;.!?。！？]", text)[0]
    text = " ".join(text.split()).strip(" \"'`")
    return text[:80]


def chat_search_query(text: str, interests: list[str] | None = None) -> str:
    """
    Decide whether this chat turn needs a live Tavily search, and on what topic.
    Returns '' when no search is warranted.
    """
    t = (text or "").strip()
    if not t:
        return ""
    low = t.lower()
    tokens = {w for w in re.split(r"\W+", low) if len(w) >= 2}
    interests = [i for i in (interests or []) if i and i.strip()]
    for interest in interests:
        ilow = interest.lower().strip()
        itokens = {w for w in re.split(r"\W+", ilow) if len(w) >= 2}
        if ilow and (ilow in low or (itokens and (itokens & tokens))):
            base = interest.strip()
            return base if "news" in ilow else f"{base} news"
    for pat in _TOPIC_PATTERNS:
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            topic = _clean_topic(m.group(1))
            if topic and topic.lower() not in {
                "it", "that", "this", "more", "you", "me", "us", "yourself", "remy"
            }:
                return f"{topic} news"
    if _NEWS_ASK_RE.search(t):
        if interests:
            base = interests[0].strip()
            return base if "news" in base.lower() else f"{base} news"
        topic = _clean_topic(t)
        return f"{topic} news" if topic else "latest news"
    return ""


def _ensure_chat_links(body: str, items: list[dict[str, Any]]) -> str:
    """If search gave results but the model dropped them, cite 1-2 in code."""
    if not items:
        return body
    urls = [i.get("url") for i in items if i.get("url")]
    if any(u in body for u in urls):
        return body
    lines = []
    for item in items[:2]:
        url = item.get("url") or ""
        if not url:
            continue
        title = _short(item.get("title") or _host(url), 60)
        lines.append(f"- [{title}]({url})")
    if not lines:
        return body
    return body.rstrip() + "\n" + "\n".join(lines)


def build_chat_prompt(
    user_text: str,
    *,
    memory_facts: list[str] | None = None,
    recent_turns: list[str] | None = None,
    search_items: list[dict[str, Any]] | None = None,
    today: date | None = None,
) -> str:
    today = today or date.today()
    parts = [f"Today: {today.strftime('%a %d %b %Y')}"]
    if memory_facts:
        parts.append("REMEMBERED FACTS (use only when relevant):")
        parts.extend(f"- {f}" for f in memory_facts[:8])
    if recent_turns:
        parts.append("RECENT TURNS (oldest first):")
        for turn in recent_turns[-4:]:
            parts.append(f"- {_short(turn, 200)}")
    if search_items:
        parts.append(
            "SEARCH RESULTS (live Tavily search just now; cite 1-2 with the exact url):"
        )
        for item in search_items[:3]:
            parts.append(f"- {item.get('title') or ''} | {item.get('url') or ''}")
    parts.append("")
    parts.append("USER MESSAGE:")
    parts.append((user_text or "")[:1200])
    return "\n".join(parts).strip()


async def handle_chat(
    user_text: str,
    *,
    memory_facts: list[str] | None = None,
    memory_lines: list[str] | None = None,
    recent_turns: list[str] | None = None,
    interests: list[str] | None = None,
    first_contact: bool = False,
    turn_count: int = 0,
    complaint: bool = False,
    has_guess_ask: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    """
    Natural no-city chat reply: real Tavily search when the turn mentions a topic
    or asks about news, then one Nebius call. Never hangs: an LLM timeout gives a
    short template reply that still starts with 'Remy' and carries a fallback badge.
    """
    started = time.perf_counter()
    query = chat_search_query(user_text, interests)
    search_items: list[dict[str, Any]] = []
    if query:
        search = await tavily_search(
            query, max_results=3, topic="news", days=7, time_range="week"
        )
        if search.get("ok"):
            search_items = list(search.get("items") or [])[:3]

    prompt = build_chat_prompt(
        user_text,
        memory_facts=memory_facts,
        recent_turns=recent_turns,
        search_items=search_items,
        today=today,
    )
    llm = await complete(
        [{"role": "user", "content": prompt}],
        system_prompt=CHAT_SYSTEM_PROMPT,
        max_tokens=_chat_max_tokens(),
        temperature=0.5,
        timeout_seconds=_chat_llm_timeout(bool(query)),
    )

    if llm.get("ok"):
        body = _clip_chat_body(_repair_chat_header(llm.get("text", "")))
        body = _ensure_chat_links(body, search_items)
        if complaint:
            body = f"{_complaint_ack(user_text)}\n{_strip_remy_prefix(body)}"
        degraded = False
    else:
        core = (
            "Remy · my live model didn't answer in time, so I'll keep this short — "
            "I'm still here and learning from what you tell me."
        )
        if complaint:
            body = f"{_complaint_ack(user_text)}\n{_strip_remy_prefix(core)}"
        else:
            body = core
        body = _ensure_chat_links(body, search_items)
        degraded = True

    extras: list[str] = []
    if not first_contact and not complaint and not has_guess_ask and turn_count > 0 \
            and turn_count % CITY_NUDGE_INTERVAL == 0:
        extras.append(CHAT_CITY_NUDGE)
    if first_contact:
        extras.append(CHAT_SAMPLE_HINT)
    if extras:
        body = body.rstrip() + "\n" + "\n".join(extras)

    reply = body.rstrip() + format_badge(llm)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    LOGGER.info(
        "chat search=%s results=%d llm=%s total=%d ms",
        bool(query), len(search_items), llm.get("ok"), elapsed_ms,
    )
    return {
        "reply": reply,
        "llm": dict(llm),
        "elapsed_ms": elapsed_ms,
        "degraded": degraded,
        "search_query": query,
        "search_items": search_items,
        "city": "",
        "city_source": "",
    }


def _insert_before_badge(reply: str, line: str) -> str:
    """Add a soft line while keeping the real badge as the last line."""
    if not line:
        return reply
    text = (reply or "").rstrip()
    if not text:
        return line
    lines = text.split("\n")
    last = lines[-1].strip()
    if ("Nebius" in last and (last.startswith("`") or last.startswith("_"))):
        return "\n".join(lines[:-1]) + f"\n{line}\n" + lines[-1]
    return text + f"\n{line}"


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
    platform_city: str = "",
    first_contact: bool = False,
    turn_count: int = 0,
    user_text_raw: str | None = None,
) -> dict[str, Any]:
    """
    Full brief. Returns {reply, llm, elapsed_ms, city, city_source, degraded}.

    `city_hint` is the remembered city (user's own earlier words); `platform_city`
    is what ASI:One supplied. The user's current message wins over both.
    `first_contact` (this uid has no earlier turn) turns the no-city ask into the
    static sample brief. Every later no-city message gets a short, varied city ask;
    complaint/meta wording gets a plain acknowledgement first (fix3b).
    """
    started = time.perf_counter()
    today = today or date.today()
    memory_facts = memory_facts or []
    pet_names = pet_names or []
    city_query, city_source = resolve_city(
        user_text, memory_city=city_hint, platform_city=platform_city
    )

    if not city_query:
        return {
            "reply": _city_prompt(
                first_contact=first_contact,
                turn_count=turn_count,
                user_text=user_text_raw if user_text_raw is not None else user_text,
            ),
            "llm": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "city": "",
            "city_source": "",
            "degraded": True,
            "reason": "no_city",
        }

    topics = [f.split(":", 1)[1].strip() if ":" in f and f.startswith("interest") else f
              for f in memory_facts if f.startswith("interest")]
    data = await _collect(city_query, topics, pet_known, pet_names, today=today)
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
            "city_source": city_source,
            "degraded": True,
            "reason": "geocode_failed",
        }

    # Pet care tips (peer review @yzj5378): chosen in code from today's numbers, so
    # they always fit the weather; the model only words 1-2 of them, general care.
    summary = summarise_weather(data.get("weather") or {}, today)
    # The pet's name alone ("Mochi") says nothing about the species, so the user's
    # own words and the remembered facts are part of the check ("my corgi Mochi").
    said = (user_text, *(pet_names or []), *(memory_facts or []))
    dog = pet_tips.is_dog(*said)
    tips = pet_tips.tips_for(summary, dog=dog, cat=pet_tips.is_cat(*said))
    pet_name = (pet_names or [""])[0] if pet_names else ""

    prompt = build_brief_user_prompt(
        user_text,
        data,
        city=city_name,
        today=today,
        pet_name=pet_name,
        pet_tips=tips,
    )
    if memory_facts:
        prompt += "\n\nMEMORY FACTS (already filtered, may inform advice):\n" + "\n".join(
            f"- {f}" for f in memory_facts
        )

    platform_note = platform_notice(place.get("name") or city_query, city_source)
    # The memory line must not contradict the city this brief is about: when the
    # user just said "I'm in Singapore", a remembered "home city: Tokyo" would
    # read like a bug. The fact stays in memory, it just is not listed here.
    shown_memory = _memory_lines_for_brief(memory_lines or [], city_name, city_source)

    llm = await complete(
        [{"role": "user", "content": prompt}],
        system_prompt=BRIEF_SYSTEM_PROMPT,
        max_tokens=_max_tokens(),
        temperature=0.3,
        timeout_seconds=_float_env("LLM_TIMEOUT_SECONDS", 8.0),
    )

    if llm.get("ok"):
        body = _drop_partial_tail(llm["text"], llm.get("truncated"))
        body = _restore_links(body, data)
        body = _relabel_sections(body, data, city_name, pet_name=pet_name)
        body = _ensure_topics_invite(body, data)
        body = _repair_header(body, city_name, today)
        body = _blank_line_sections(body)
        pet_bits = [pet_line] if pet_line else []
        pet_bits += tips
        if pet_bits:
            body = _append_pet_block(body, pet_bits, pet_name)
        if shown_memory and "Used from memory" not in body:
            body = _append_memory_line(body, shown_memory)
        body = _append_platform_notice(body, platform_note)
        reply = body + format_badge(llm)
        degraded = False
    else:
        body = build_template_brief(
            city=city_name,
            today=today,
            data=data,
            memory_facts=shown_memory,
            pet_line=pet_line,
            degraded=True,
            pet_name=pet_name,
            pet_tips=tips,
        )
        body = _append_platform_notice(body, platform_note)
        reply = body + format_badge(llm)
        degraded = True

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    LOGGER.info(
        "brief city_src=%s city_ok=%s weather=%s nearby=%s topics=%s llm=%s total=%d ms",
        city_source or "-",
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
        "city_source": city_source,
        "city_query": city_query,
        "platform_city": platform_city,
        "degraded": degraded,
        "data": data,
    }


def _drop_partial_tail(body: str, truncated: Any) -> str:
    """If the model hit max_tokens mid-sentence, drop the incomplete last line."""
    if not truncated:
        return body
    lines = (body or "").rstrip().split("\n")
    if not lines:
        return body
    last = lines[-1].strip()
    # A cut-off bullet usually ends inside a markdown link or without punctuation.
    if last and (last.count("(") > last.count(")") or last.count("[") > last.count("]")):
        lines.pop()
    return "\n".join(lines)


def _restore_links(body: str, data: dict[str, Any]) -> str:
    """
    Code-side safety net: every Nearby/Topics bullet must carry a link from the
    supplied data. If the model dropped one, pair the bullet with the best
    matching result by title overlap (never invent a URL).

    Freshness guard (Hark's feedback #1): a bullet that matches no result at all -
    typically an old event the model remembered from training - is dropped rather
    than shown unlinked.
    """
    pool: list[tuple[str, str]] = []
    for key in ("nearby", "topics"):
        block = data.get(key) or {}
        if block.get("ok"):
            for item in block.get("items") or []:
                pool.append(((item.get("title") or "").lower(), item.get("url") or ""))

    out = []
    for line in (body or "").split("\n"):
        stripped = line.strip()
        if stripped.startswith("- ") and "](" not in stripped:
            if not pool:
                out.append(line)
                continue
            bare = stripped[2:].strip().lower()
            best_url, best_score = "", 0.0
            for title, url in pool:
                if not url:
                    continue
                words = {w for w in re.split(r"\W+", title) if len(w) > 3}
                if not words:
                    continue
                score = sum(1 for w in words if w in bare) / len(words)
                if score > best_score:
                    best_score, best_url = score, url
            if best_url and best_score >= 0.34:
                line = f"{line.rstrip()} ([{_host(best_url)}]({best_url}))"
            else:
                LOGGER.info("dropped unsourced bullet (%d chars)", len(stripped))
                continue
        out.append(line)
    return "\n".join(out)


# v2 (peer review @yzj5378): short bold section labels, one block per section,
# separated by a blank line so the separation survives ASI:One's markdown.
SECTION_CODES = {
    "weather": "***Weather***",
    "nearby": "***Nearby***",
    "topics": None,  # computed: ***Your topics*** or ***Today in <City>***
    "pet": "***Pet***",
    "memory": "***Used from memory***",
}
# Where the old briefs put those things: label text, emoji prefix, or bare title.
_SECTION_MATCHERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^\s*(?:[*_#]*\s*)?(?:🌤|⛅|🌦)?\s*weather\b[:*_]*", re.IGNORECASE), "weather"),
    (re.compile(r"^\s*(?:[*_#]*\s*)?(?:📍)?\s*nearby\b[:*_]*", re.IGNORECASE), "nearby"),
    (re.compile(r"^\s*(?:[*_#]*\s*)?(?:📰)?\s*(?:your topics|today in|today)\b[:*_]*", re.IGNORECASE), "topics"),
    (re.compile(r"^\s*(?:[*_#]*\s*)?(?:🐾)?\s*(?:pet|pets)\b[:*_]*", re.IGNORECASE), "pet"),
    (re.compile(r"^\s*(?:[*_#]*\s*)?(?:🧠)?\s*used from memory\b[:*_]*", re.IGNORECASE), "memory"),
)
_BULLET_START = re.compile(r"^\s*(?:[-*•]\s+|\d+[.)]\s+|_[^_]+_$)")


def _section_code(line: str) -> str:
    """Which section a line is (a label), '' when it is content."""
    for pattern, code in _SECTION_MATCHERS:
        if pattern.match(line):
            return code
    return ""


def _is_bulletish(line: str) -> bool:
    return bool(_BULLET_START.match(line))


def _relabel_sections(
    body: str,
    data: dict[str, Any],
    city: str,
    *,
    pet_name: str = "",
) -> str:
    """
    Put the canonical short label on every section heading, whatever the model wrote.

    Also enforces Hark's feedback #2 in code: the topics block may only be called
    "Your topics" when the user has saved interests, otherwise "Today in <City>".
    """
    topics = data.get("topics") or {}
    topic_mode = data.get("topic_mode") or ("topics" if topics.get("items") else "local")
    thresholds = {
        "weather": SECTION_CODES["weather"],
        "nearby": SECTION_CODES["nearby"],
        "topics": topics_label(topic_mode, city),
        "pet": f"***{pet_name}***" if pet_name else SECTION_CODES["pet"],
        "memory": SECTION_CODES["memory"],
    }
    out: list[str] = []
    seen: set[str] = set()
    for line in (body or "").split("\n"):
        code = _section_code(line)
        if not code and line.strip() and _is_bulletish(line) is False:
            # A bold/plain heading line such as "Weather to watch" without the colon.
            stripped = line.strip().strip("*_#").strip()
            code = ""
            if stripped and len(stripped) <= 32 and re.match(
                r"^(?:weather|nearby|getting around|your topics|today in |pet|pets|used from memory)",
                stripped,
                re.IGNORECASE,
            ):
                code = _section_code(stripped + ":")
        if code and code in thresholds:
            if code in seen:
                continue  # duplicate heading (e.g. the model repeated the block label)
            seen.add(code)
            out.append(thresholds[code])
            continue
        out.append(line)
    return "\n".join(out)


def _blank_line_sections(body: str) -> str:
    """
    One block per section, blank line between blocks (@yzj5378 readability).

    A section label directly followed by its content starts a new block; existing
    blank lines are preserved but never doubled. Bullets stay inside their block.
    """
    lines = [ln.rstrip() for ln in (body or "").split("\n")]
    out: list[str] = []
    pending_blank = False
    for line in lines:
        if not line.strip():
            pending_blank = bool(out)
            continue
        code = _section_code(line)
        if out and (pending_blank or code):
            out.append("")
        out.append(line)
        pending_blank = False
    return "\n".join(_squeeze(out))


def _squeeze(lines: list[str]) -> list[str]:
    """Collapse runs of blank lines to one and strip leading/trailing blanks."""
    out: list[str] = []
    for line in lines:
        if not line.strip() and (not out or not out[-1].strip()):
            continue
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return out


def _ensure_topics_invite(body: str, data: dict[str, Any]) -> str:
    """
    Hark's feedback #2: with no saved interests the section must invite the user
    to name their topics. The prompt asks for it; this makes it guaranteed.
    """
    topics = data.get("topics") or {}
    topic_mode = data.get("topic_mode") or ("topics" if topics.get("items") else "local")
    if topic_mode != "local" or not topics.get("ok"):
        return body
    text = body or ""
    lowered = text.lower()
    if "topics you follow" in lowered or "topics to follow" in lowered:
        return text
    # Insert at the end of the topics block, before the pet/memory blocks.
    lines = text.split("\n")
    out: list[str] = []
    inserted = False
    for index, line in enumerate(lines):
        code = _section_code(line)
        if code in ("pet", "memory") and not inserted:
            out.append(f"_{TOPICS_INVITE}_")
            inserted = True
        out.append(line)
    if not inserted:
        out.append(f"_{TOPICS_INVITE}_")
    return "\n".join(out)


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


def _append_pet_block(body: str, bits: list[str], pet_name: str = "") -> str:
    """
    The pet block: due-soon reminders from memory + 1-2 weather-linked care tips
    (@yzj5378), as its own labelled block with blank lines around it.
    """
    bits = [b for b in bits if b]
    if not bits:
        return body
    label = _section_code_of_pet(body, pet_name)
    block = label + "\n" + "\n".join(f"- {bit}" for bit in bits)
    text = (body or "").rstrip()
    lines = text.split("\n")
    pet_label = f"***{pet_name}***" if pet_name else ""
    pet_at = next(
        (
            i
            for i, line in enumerate(lines)
            if _section_code(line) == "pet" or (pet_label and line.strip() == pet_label)
        ),
        None,
    )
    if pet_at is None:
        return text + "\n\n" + block
    # The model already wrote a pet label: put our bullets right under it, and
    # drop the label when the model left it without any bullets of its own.
    after = lines[pet_at + 1:]
    has_bullets = bool(after) and _is_bulletish(after[0])
    if not has_bullets:
        # An empty label would render as a heading with nothing under it.
        lines[pet_at] = label
    bullets = [f"- {bit}" for bit in bits]
    merged = lines[: pet_at + 1] + bullets + after
    out: list[str] = []
    seen_pet = False
    for line in merged:
        is_pet = _section_code(line) == "pet" or (pet_label and line.strip() == pet_label)
        if is_pet and seen_pet:
            continue  # never two pet blocks
        seen_pet = seen_pet or is_pet
        out.append(line)
    return "\n".join(out)


def _section_code_of_pet(body: str, pet_name: str) -> str:
    for line in (body or "").split("\n"):
        if _section_code(line) == "pet":
            return line.strip()
    return f"***{pet_name}***" if pet_name else SECTION_CODES["pet"]


def _memory_lines_for_brief(
    memory_lines: list[str], city_name: str, city_source: str
) -> list[str]:
    """Drop the home/current-city lines when this brief uses a different city."""
    if city_source not in (CITY_FROM_MESSAGE_CURRENT, CITY_FROM_MESSAGE_HOME, CITY_FROM_PLATFORM):
        return memory_lines
    wanted = (city_name or "").strip().lower()
    out = []
    for line in memory_lines:
        low = line.lower()
        if low.startswith(("home city:", "current city:")) and not low.endswith(wanted):
            continue
        out.append(line)
    return out


def _append_memory_line(body: str, memory_lines: list[str]) -> str:
    """
    TASK fix #6 + v2: the memory list is ONE compact line in its own small block,
    directly above the badge:
        ***Used from memory***
        1) home city: Singapore · 2) interest: F1
    Numbers are kept so `forget <n>` still lines up with what the user sees.
    """
    if not memory_lines:
        return body
    items = " · ".join(f"{i}) {f}" for i, f in enumerate(memory_lines[:8], 1))
    return body.rstrip() + f"\n\n{SECTION_CODES['memory']}\n{items}"


def _append_platform_notice(body: str, note: str) -> str:
    """
    Soft confirmation when the city came from ASI:One metadata (TASK fix #3).
    Appended AFTER the brief so the user never waits on an extra round trip.
    """
    if not note:
        return body
    if "ASI:One location" in body:
        return body
    return body.rstrip() + f"\n\n_{note}_"


# --------------------------------------------------------------------------
# Entry point used by agent.py (and scripts/try_local.py)
# --------------------------------------------------------------------------
async def run_pipeline(
    user_text: str,
    *,
    sender: str = "local-tester",
    memory: Any = None,
    today: date | None = None,
    background: Any = None,
) -> dict[str, Any]:
    """
    Route one message. `memory` is a MemoryStore (or None to run stateless).
    `background` collects tasks that must run AFTER the reply is sent (memory
    extraction), so they never count against the SLA.

    `user_text` is the RAW inbound turn exactly as ASI:One delivered it (with the
    agent mention and any platform metadata). inbound.parse_inbound splits it:

    - the user's own words drive intent, city, pets and ALL memory writes
    - a platform-supplied location is used for this brief only and never saved

    fix4: a message with no city (and no platform city) goes to the natural chat
    path instead of repeatedly asking for a city. Inferred cities are stored as a
    pending guess and confirmed once before being saved or used for weather.

    Returns {reply, intent, llm, elapsed_ms, ...}. The reply always starts with
    'Remy' and always carries a badge, even on the error path.
    """
    from intent import find_pet_names
    from memory import describe_fact

    started = time.perf_counter()
    today = today or date.today()
    raw_text = (user_text or "").strip()
    if not raw_text:
        return {"reply": "", "intent": "", "llm": None, "elapsed_ms": 0}

    inbound: Inbound = parse_inbound(raw_text)
    log_inbound(raw_text, inbound)
    # Only the user's own words go downstream. If a turn was ONLY platform
    # metadata, this is empty (never fall back to the raw blob - it contains the
    # platform location and must never reach memory/inference).
    text = inbound.user_text

    intent = classify_intent(text)
    LOGGER.info(
        "intent=%s chars=%d raw_chars=%d platform=%s memory=%s",
        intent, len(text), len(raw_text), bool(inbound.has_platform_context),
        memory is not None,
    )

    store = memory
    uid = store.uid_for(sender) if store is not None else ""

    def _record_turn(reply: str) -> None:
        """Record a short turn summary (context for chat + first-contact check)."""
        if not store:
            return
        try:
            summary = (
                f"intent={intent} user={_short(text, 160) or '-'} "
                f"reply={_short(reply, 120)}"
            )
            store.add_turn(uid, summary)
        except Exception as exc:  # noqa: BLE001 - recording must never break a reply
            LOGGER.warning("turn record failed: %s", type(exc).__name__)

    def _done(reply: str, llm: Any = None, **extra: Any) -> dict[str, Any]:
        _record_turn(reply)
        out = {
            "reply": reply,
            "intent": intent,
            "llm": llm,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
        out.update(extra)
        return out

    # --- non-brief intents (no external calls) -------------------------
    if intent == INTENT_HELP:
        return _done(help_text())
    if intent == INTENT_RECALL:
        return _done(render_recall(store, uid, today=today) if store else _memory_off_note())
    if intent == INTENT_FORGET:
        if not store:
            return _done(_memory_off_note())
        target = _forget_target(text)
        return _done(render_forget(store, uid, target))
    if intent == INTENT_REMEMBER:
        if not store:
            return _done(_memory_off_note())
        reply = render_remember(store, uid, text, today=today)
        if background is not None:
            background.append((store, uid, text, reply))
        return _done(reply)

    if intent == INTENT_WEEK_PLAN:
        # Optional paid add-on. The live agent intercepts this intent before the
        # pipeline so it can send RequestPayment in the chat session; this branch
        # keeps local runs (scripts/try_local.py) and tests honest and explains
        # the add-on without ever charging.
        try:
            from payments import disabled_text, offer_text, payment_enabled

            reply = offer_text() if payment_enabled() else disabled_text()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("week-plan offer unavailable: %s", type(exc).__name__)
            reply = disabled_text() if "disabled_text" in locals() else (
                "Remy · the optional Remy Plus add-on isn't available right now. "
                "Your free daily brief still works — ask me for one any time."
            )
        return _done(reply)

    # --- memory recall (needed by both brief and chat) -----------------
    memory_facts: list[str] = []
    memory_lines: list[str] = []
    recent_turns: list[str] = []
    interests: list[str] = []
    pet_line = ""
    pet_known = False
    city_hint = ""
    first_contact = True
    turn_count = 0
    if store:
        try:
            recalled = store.recall_for_prompt(uid, today=today)
            turn_count = store.chat_turn_count(uid)
            first_contact = not store.has_any_turn(uid)
            memory_facts = [f"{f['kind']}: {f['value']}" for f in recalled]
            memory_lines = [describe_fact(f) for f in recalled]
            all_facts = store.all_facts(uid)
            interests = [f["value"] for f in all_facts if f["kind"] == "interest"]
            home = next((f for f in recalled if f["kind"] == "home_city"), None)
            city_hint = home["value"] if home else ""
            if not city_hint:
                # "I'm in Singapore" last time (no "I live in"): still the user's
                # own earlier words, so it ranks above the platform location.
                current = next(
                    (f for f in all_facts if f["kind"] == "current_city"), None
                )
                city_hint = current["value"] if current else ""
            pets = [p for p in store.get_pets(uid) if p.get("state") == "active"]
            pet_known = bool(pets)
            pet_line = _pet_brief_line(store, pets, today)
            recent_turns = store.recent_turns(uid)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("memory recall error: %s", type(exc).__name__)

    # --- pending inferred-location answer (confirm once) ----------------
    pending_guess: dict[str, Any] | None = None
    if store:
        try:
            active_guess = store.get_location_guess(uid)
            if active_guess:
                if active_guess["state"] == "asked":
                    explicit_city, _ = extract_city_intent(text)
                    if is_affirmative(text) and not explicit_city:
                        city = active_guess["city"]
                        kind = "home_city" if active_guess.get("is_home") else "current_city"
                        store.upsert_fact(
                            uid, kind=kind, subject=kind, value=city, source_len=len(text)
                        )
                        store.resolve_location_guess(uid, active_guess["id"], "accepted")
                        reply = (
                            f"Remy · saved — I'll use {city} for weather. Want today's "
                            "brief? Say \"what's today like?\" and I'll fetch weather, "
                            "nearby events and news."
                        )
                        return _done(reply)
                    if is_decline(text):
                        store.resolve_location_guess(uid, active_guess["id"], "declined")
                        reply = (
                            f"Remy · no problem — I won't use or ask about "
                            f"{active_guess['city']} again."
                        )
                        return _done(reply)
                    # Ignored after being asked once: drop it silently, no re-ask.
                    store.resolve_location_guess(uid, active_guess["id"], "dropped")
                elif active_guess["state"] == "pending":
                    pending_guess = active_guess
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("location guess state error: %s", type(exc).__name__)

    # --- pet opt-in bookkeeping ---------------------------------------
    pet_names = find_pet_names(text)
    ask_pet = ""
    if store:
        try:
            ask_pet = _handle_pet_state(store, uid, text, pet_names)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("pet state error: %s", type(exc).__name__)

    if ask_pet.endswith("__SKIP_BRIEF__"):
        # The user was answering our pet question; acknowledge and stay short.
        reply = ask_pet.replace("__SKIP_BRIEF__", "").strip()
        if background is not None and store:
            background.append((store, uid, text, reply))
        return _done(reply)

    city_query, city_source = resolve_city(
        text, memory_city=city_hint, platform_city=inbound.platform_city
    )
    guess_ask_line = ""
    if pending_guess and store:
        if city_query:
            # The user gave (or already has) a city - no need to ask about a guess.
            store.resolve_location_guess(uid, pending_guess["id"], "dropped")
        else:
            if store.mark_location_guess_asked(
                uid, pending_guess["id"], turn=turn_count
            ):
                guess_ask_line = (
                    f"Sounds like you might be in {pending_guess['city']} — want me "
                    "to use that for weather? (yes/no)"
                )

    try:
        if not city_query:
            result = await handle_chat(
                text,
                memory_facts=memory_facts,
                memory_lines=memory_lines,
                recent_turns=recent_turns,
                interests=interests,
                first_contact=first_contact,
                turn_count=turn_count,
                complaint=looks_like_complaint(text),
                has_guess_ask=bool(guess_ask_line),
                today=today,
            )
            intent = "chat"
            if guess_ask_line:
                result["reply"] = _insert_before_badge(
                    result.get("reply", ""), guess_ask_line
                )
        else:
            result = await handle_brief(
                text,
                city_hint=city_hint,
                memory_facts=memory_facts,
                memory_lines=memory_lines,
                pet_line=pet_line,
                pet_known=pet_known,
                pet_names=pet_names,
                today=today,
                platform_city=inbound.platform_city,
                first_contact=first_contact,
                turn_count=turn_count,
                user_text_raw=text,
            )
            if guess_ask_line:
                result["reply"] = _insert_before_badge(
                    result.get("reply", ""), guess_ask_line
                )
    except Exception as exc:  # noqa: BLE001 - last line of defence
        LOGGER.error("pipeline error: %s", type(exc).__name__)
        return _done(
            "Remy · something broke on my side before I could put a reply together.\n"
            "Send it again in a moment; if it keeps failing, try naming your city "
            "in the message (e.g. \"I'm in Singapore, what's today like?\")."
            + format_badge({"ok": False, "model": "error"})
        )

    reply = result.get("reply", "")
    if ask_pet:
        reply = reply.rstrip() + "\n\n" + ask_pet.replace("__SKIP_BRIEF__", "").strip()
        result["pet_ask"] = True
    result["reply"] = reply
    if store and result.get("city") and not result.get("degraded"):
        _save_city_from_turn(store, uid, result, text)

    # The extractor must only ever see the user's own words: platform metadata
    # (e.g. "User location: Los Angeles") would otherwise be saved as a fact.
    if background is not None and store:
        background.append((store, uid, text, reply))

    result["intent"] = intent
    result["memory_lines"] = memory_lines
    result["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    _record_turn(reply)
    return result


def _save_city_from_turn(store: Any, uid: str, result: dict[str, Any], text: str) -> None:
    """
    Only the user's own words save a city (TASK fix #4):

    - "I live in X" / "I'm based in X"  -> home_city (durable)
    - "I'm in X"                        -> current_city (for this brief and the
                                           next one, not presented as home)
    - platform-supplied location        -> nothing at all, ever
    - remembered city                   -> already stored, nothing to do
    """
    source = result.get("city_source") or ""
    city = result.get("city") or ""
    if not city or source == CITY_FROM_PLATFORM or source == CITY_FROM_MEMORY:
        return
    kind = "home_city" if source == CITY_FROM_MESSAGE_HOME else "current_city"
    try:
        store.upsert_fact(uid, kind=kind, subject=kind, value=city, source_len=len(text))
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("city save failed: %s", type(exc).__name__)


_FORGET_PREFIX = re.compile(
    r"^\s*(?:please\s+)?(?:forget|delete)\s+(?:that\s+|about\s+)?", re.IGNORECASE
)


def _forget_target(text: str) -> str:
    """'forget 2' -> '2', 'forget everything' -> 'everything', 'forget my allergy' -> 'my allergy'."""
    cleaned = _FORGET_PREFIX.sub("", text.strip()).strip(" .!?")
    return cleaned or text.strip()


def _handle_pet_state(store: Any, uid: str, text: str, pet_names: list[str]) -> str:
    """
    Pet opt-in (design §4.5): only create a pet record after the user agrees.
    Returns a line to append to this reply, or a full short reply ending with
    __SKIP_BRIEF__ when the turn is just an answer to our question.
    """
    from intent import is_affirmative, is_decline, mentions_pet

    pets = store.get_pets(uid)
    pending = [p for p in pets if p.get("state") == "pending"]
    declined = [p for p in pets if p.get("state") == "declined"]
    active = [p for p in pets if p.get("state") == "active"]

    # 1. Answering our pending question?
    if pending and not pet_names:
        target = pending[0]
        if is_affirmative(text):
            store.set_pet_state(uid, target["name"], "active")
            return (
                f"Remy · saved {target['name']} to your pets.\n"
                f"Tell me dates like \"{target['name']}'s deworming was 1 Nov, every 90 days\" "
                "and I'll remind you when they're due.\n__SKIP_BRIEF__"
            )
        if is_decline(text):
            store.set_pet_state(uid, target["name"], "declined")
            return (
                f"Remy · no problem, I won't ask about {target['name']} again.\n"
                "Anything else I can brief you on?\n__SKIP_BRIEF__"
            )

    # 2. New pet mentioned, not on file, not previously declined.
    if pet_names:
        on_file = {p["name"].lower() for p in pets}
        new = [n for n in pet_names if n.lower() not in on_file]
        if not new and active:
            return ""
        for name in new:
            store.add_pet(uid, name=name, species="", state="pending")
        if new:
            name = new[0]
            return (
                f"Want me to remember {name}'s vaccine and deworming dates? "
                f"I'll remind you when they're due."
            )

    # 3. User brought a declined pet back up: re-open the question.
    if declined and pet_names and mentions_pet(text):
        lowered = {n.lower() for n in pet_names}
        for pet in declined:
            if pet["name"].lower() in lowered:
                store.set_pet_state(uid, pet["name"], "pending")
                return (
                    f"Want me to remember {pet['name']}'s vaccine and deworming dates? "
                    "I'll remind you when they're due."
                )
    return ""


def _pet_brief_line(store: Any, pets: list[dict[str, Any]], today: date) -> str:
    """Pet section content: due-soon items computed in code (no LLM)."""
    if not pets:
        return ""
    parts = []
    for pet in pets:
        due = store.pet_events_due(pet["id"], within_days=7, today=today)
        for item in due:
            days = item["days"]
            when = "today" if days == 0 else ("tomorrow" if days == 1 else f"in {days} days")
            parts.append(f"{pet['name']}: {item['type']} due {when}")
    return "; ".join(parts)

