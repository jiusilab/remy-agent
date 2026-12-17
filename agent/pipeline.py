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
    filter_fresh,
)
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
    "2. Then write ONLY these three sections, each label on its own line, skipping a "
    "section whose data says 'unavailable' or 'none current': '🌤 Weather:', "
    "'📍 Nearby:', and the topics label given as `TOPICS SECTION LABEL` (copy it "
    "verbatim; it is either '📰 Your topics:' or '📰 Today in <City>:'). Do NOT write a "
    "memory section - the code appends it.\n"
    "3. Weather: one or two lines. Name the best window to be outside and what to watch "
    "out for (rain hours, heat, UV, wind).\n"
    "4. Nearby and topics: 2 bullets each (3 max). EVERY bullet MUST end with a "
    "markdown link, like '- Short title ([source](https://...))'. The URL is copied "
    "EXACTLY from the SAME data line as the title. Keep titles under 10 words. Never "
    "mix one item's title with another item's URL. A bullet without a link is a bug.\n"
    "5. Never invent facts, links, prices, times or place names. Only use what is in the "
    "data. Do not add an event that is not in NEARBY RESULTS.\n"
    "6. FRESHNESS: today's date is given above. Drop any item whose title, snippet or "
    "url is clearly dated in the past (an earlier month or year, 'last year', a past "
    "edition). Never present an old event as upcoming. If a section has no current item "
    "left, write exactly one short line saying so (e.g. 'Nothing current nearby this "
    "week.') instead of listing old items.\n"
    "7. If the label is '📰 Today in <City>:', the user has no saved topics: pick light, "
    "useful local items (transport, weather alerts, events, notable openings) and skip "
    "crime and disease counts. End that section with the one-line invitation supplied "
    "in the input.\n"
    "8. No medical, mental-health, or veterinary advice. If symptoms come up, say to "
    "contact a vet or doctor.\n"
    "9. Max 120 words. No preamble, no closing offer, no badge line (added by the code).\n"
    "10. Answer in the user's language."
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
    """'📰 Your topics:' only with saved interests; otherwise '📰 Today in <City>:'."""
    if topic_mode == "topics":
        return "📰 Your topics:"
    return f"📰 Today in {city}:"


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
    nearby = filter_fresh(
        nearby_raw, today=today, max_age_days=NEARBY_FRESH_DAYS, limit=4
    )
    topic_res = filter_fresh(
        topic_raw,
        today=today,
        max_age_days=TOPIC_FRESH_DAYS,
        limit=4 if topic_mode == "local" else 3,
    )
    # Never show the same link under both Nearby and Topics.
    seen_urls = {i.get("url") for i in nearby.get("items") or []}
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
) -> str:
    place = data.get("place") or {}
    weather = data.get("weather") or {}
    nearby = data.get("nearby") or {}
    topics = data.get("topics") or {}
    topic_mode = data.get("topic_mode") or ("topics" if topics.get("items") else "local")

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
    ]
    if topic_mode == "local":
        parts.append(
            "The user has NO saved topics. This section is local news for today, not "
            "their interests. Prefer light, useful items: transport/MRT disruptions, "
            "weather alerts, festivals and events, notable new openings. Skip crime, "
            "disease/outbreak counts, politics and anything alarming unless it changes "
            "their plans today. After the bullets, add one short line inviting them to "
            f"say which topics they follow: {TOPICS_INVITE}"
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
    elif nearby.get("ok"):
        lines.append("📍 Nearby: nothing current nearby this week.")
    else:
        lines.append("📍 Nearby: search unavailable right now.")

    topics = data.get("topics") or {}
    topic_mode = data.get("topic_mode") or ("topics" if topics.get("items") else "local")
    label = topics_label(topic_mode, city)
    if topics.get("ok") and topics.get("items"):
        lines.append(label)
        for item in topics["items"][:3 if topic_mode == "topics" else 4]:
            lines.append(f"   • {_short(item['title'])} — [{_host(item['url'])}]({item['url']})")
    elif topics.get("ok"):
        empty = TOPICS_EMPTY_TOPICS if topic_mode == "topics" else TOPICS_EMPTY_LOCAL
        lines.append(f"{label} {empty}")
    else:
        lines.append(f"{label} search unavailable right now.")
    if topic_mode == "local":
        # Hark's feedback #2: no saved interests -> say so and invite topics.
        lines.append(f"   _{TOPICS_INVITE}_")

    if pet_line:
        lines.append(f"🐾 Pet: {pet_line}")

    if memory_facts:
        items = " · ".join(f"{i}) {f}" for i, f in enumerate(memory_facts[:8], 1))
        lines.append(f"🧠 Used from memory: {items}")

    return "\n".join(lines)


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
    """Clearly labelled example brief for help/intro and brand-new users."""
    text = (
        "Remy · here's what a brief looks like (sample)\n"
        "Sample user: Singapore · corgi Mochi · Saturday hike at MacRitchie · "
        "follows AI news · pollen allergy\n"
        "🌤 Weather to watch: afternoon showers from ~2pm — go early for Saturday's "
        "hike; hot midday for Mochi's walk, check the pavement first.\n"
        "📍 Nearby (example): a weekend market with a pet-friendly lawn; a night "
        "walk along the water.\n"
        "📰 Your topics (example): AI news — open-model tooling keeps getting cheaper.\n"
        "🐾 Mochi (example): heartworm dose due in 3 days — reminder only, no vet advice.\n"
        "Why it's personal: I remembered Singapore, Mochi, your Saturday hike and "
        "pollen allergy from earlier chats.\n"
        "(Sample only — ask me for today and I'll fetch live weather, events and news.)\n"
        + SAMPLE_BRIEF_TRY + "\n"
        "Remember / forget anything you tell me · pets opt-in · no medical or vet advice."
    )
    return text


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

    prompt = build_brief_user_prompt(user_text, data, city=city_name, today=today)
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
        body = _force_topics_label(body, data)
        body = _ensure_topics_invite(body, data)
        body = _repair_header(body, city_name, today)
        if pet_line:
            body = _append_pet_line(body, pet_line)
        if shown_memory and "🧠" not in body:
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


def _force_topics_label(body: str, data: dict[str, Any]) -> str:
    """
    Hark's feedback #2: '📰 Your topics:' may only appear when interests exist.
    Whatever label the model wrote, the code puts the correct one on that line.
    """
    topics = data.get("topics") or {}
    topic_mode = data.get("topic_mode") or ("topics" if topics.get("items") else "local")
    if topic_mode == "topics":
        return body
    place = data.get("place") or {}
    city = place.get("name") or ""
    label = topics_label(topic_mode, city)
    out = []
    for line in (body or "").split("\n"):
        stripped = line.strip()
        if "📰" in stripped and not stripped.startswith(("- ", "•")):
            out.append(label)
            continue
        out.append(line)
    return "\n".join(out)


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
    return text.rstrip() + f"\n_{TOPICS_INVITE}_"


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
    TASK fix #6: the memory list is ONE compact line, directly above the badge:
        🧠 Used from memory: 1) home city: Singapore · 2) interest: F1
    Numbers are kept so `forget <n>` still lines up with what the user sees.
    """
    if not memory_lines:
        return body
    items = " · ".join(f"{i}) {f}" for i, f in enumerate(memory_lines[:8], 1))
    return body.rstrip() + f"\n🧠 Used from memory: {items}"


def _append_platform_notice(body: str, note: str) -> str:
    """
    Soft confirmation when the city came from ASI:One metadata (TASK fix #3).
    Appended AFTER the brief so the user never waits on an extra round trip.
    """
    if not note:
        return body
    if "ASI:One location" in body:
        return body
    return body.rstrip() + f"\n_{note}_"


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

    - the user's own words drive intent, city, pet detection and ALL memory writes
    - a platform-supplied location is used for this brief only and never saved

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
    # Everything downstream (intent, city, pets, memory) sees the user's words.
    text = inbound.user_text or raw_text

    intent = classify_intent(text)
    LOGGER.info(
        "intent=%s chars=%d raw_chars=%d platform=%s memory=%s",
        intent, len(text), len(raw_text), bool(inbound.has_platform_context),
        memory is not None,
    )

    store = memory
    uid = store.uid_for(sender) if store is not None else ""

    def _record_turn(reply: str) -> None:
        """Count this turn (fix3b): first contact decides who sees the sample brief."""
        if not store:
            return
        try:
            store.add_turn(uid, f"intent={intent} reply_chars={len(reply or '')}")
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

    # --- brief --------------------------------------------------------
    memory_facts: list[str] = []
    memory_lines: list[str] = []
    pet_line = ""
    pet_known = False
    city_hint = ""
    # First contact (fix3b) = this uid has no recorded turn yet. Only then does a
    # no-city message show the full sample brief; later turns get a short city ask.
    # Memory off -> nothing is recorded, so treat it as first contact (as before).
    first_contact = True
    turn_count = 0
    if store:
        try:
            recalled = store.recall_for_prompt(uid, today=today)
            turn_count = store.turn_count(uid)
            first_contact = not store.has_any_turn(uid)
            memory_facts = [f"{f['kind']}: {f['value']}" for f in recalled]
            memory_lines = [describe_fact(f) for f in recalled]
            home = next((f for f in recalled if f["kind"] == "home_city"), None)
            city_hint = home["value"] if home else ""
            if not city_hint:
                # "I'm in Singapore" last time (no "I live in"): still the user's
                # own earlier words, so it ranks above the platform location.
                current = next(
                    (f for f in store.all_facts(uid) if f["kind"] == "current_city"), None
                )
                city_hint = current["value"] if current else ""
            pets = [p for p in store.get_pets(uid) if p.get("state") == "active"]
            pet_known = bool(pets)
            pet_line = _pet_brief_line(store, pets, today)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("memory recall error: %s", type(exc).__name__)

    try:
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
    except Exception as exc:  # noqa: BLE001 - last line of defence
        LOGGER.error("pipeline error: %s", type(exc).__name__)
        return _done(
            "Remy · something broke on my side before I could build the brief.\n"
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

