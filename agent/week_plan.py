"""
Remy Plus · week-ahead plan (the optional paid add-on).

This is the deliverable unlocked by ``payments.py``. It reuses the free brief's
tool layer (Open-Meteo geocoding + 7-day forecast, Tavily events) and memory, and
adds:

- one compact line per day with temperature, rain, UV and the best 2-hour outdoor
  window computed in code from the hourly forecast;
- weekend events from Tavily (freshness-filtered);
- pet-specific notes when a pet is remembered (no vet/medical advice).

One Nebius call writes the prose; if it fails or times out a code template renders
the same live data with a ``fallback`` badge. No payment code lives here, so
``scripts/try_week_plan.py`` can run it directly without touching the protocol.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date, timedelta
from typing import Any

import pipeline
import pet_tips
from freshness import NEARBY_FRESH_DAYS, filter_fresh, split_nearby
from llm_client import complete, format_badge
from tools import fetch_week_weather, geocode_city, tavily_search

LOGGER = logging.getLogger("remy.week_plan")

WEEK_PLAN_SYSTEM_PROMPT = (
    "You are Remy, writing the optional Remy Plus week-ahead plan in ASI:One chat. "
    "You get a real 7-day Open-Meteo outlook, weekend event search results, and "
    "optional saved pet/memory notes. HARD RULES:\n"
    "1. The FIRST line must be exactly the `HEADER` line supplied, verbatim (it "
    "starts with 'Remy'). Do not write another title.\n"
    "2. READABILITY: every section is its own block, separated by ONE blank line, "
    "and each block starts on its own line with its short bold label, copied "
    "verbatim: '***Days***', '***Weekend***', and '***<pet name>***' (or "
    "'***Pet***'). No emoji prefixes.\n"
    "3. In the days block write one line per day, exactly in this shape: "
    "'- Mon 15 Dec: 26–31°C, rain up to 60%, UV 8, best outdoors 07:00–09:00.' "
    "Use only the numbers and windows supplied. If a day has no good outdoor "
    "window, say 'indoor day' instead of inventing one.\n"
    "4. The weekend block has 1–3 bullets from the supplied event results, each "
    "starting '- ' and ending with a markdown link copied from the same data "
    "line. If no current events were found, write one short line saying so.\n"
    "5. If pet care tips are supplied, put 1–2 of them as '- ' bullets in the pet "
    "block, plus the saved reminder note if one is given. General care only - "
    "never medical or veterinary advice or diagnosis; for health questions say to "
    "check with a vet.\n"
    "6. 180 words max. No preamble, no closing sales pitch, no badge line (added "
    "by the code). Never invent events, links, times or temperatures.\n"
    "7. Answer in the user's language."
)


def _max_tokens() -> int:
    raw = os.getenv("WEEK_PLAN_MAX_TOKENS", "").strip()
    try:
        value = int(raw)
        return value if 128 <= value <= 1200 else 480
    except ValueError:
        return 480


def _llm_timeout() -> float:
    raw = os.getenv("LLM_TIMEOUT_SECONDS", "").strip()
    try:
        value = float(raw)
        return value if value > 0 else 8.0
    except ValueError:
        return 8.0


def _rows_for_day(weather: dict[str, Any], day: date) -> list[dict[str, Any]]:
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


def best_outdoor_window(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Best contiguous 2-hour daylight window, scored from rain, heat, UV and wind.

    Returns {"label": "07:00–09:00", "ok": True} for a genuinely pleasant window,
    or {"label": "", "ok": False} when every block is wet/hot/hazy.
    """
    by_hour = {}
    for row in rows:
        ts = row.get("time") or ""
        try:
            by_hour[int(ts[11:13])] = row
        except (ValueError, IndexError):
            continue
    best: tuple[float, int] | None = None
    for start in range(7, 20):
        block = [by_hour.get(start), by_hour.get(start + 1)]
        if not all(block):
            continue
        precip = max((r.get("precip_prob") or 0) for r in block)
        temps = [r.get("temp_c") for r in block if r.get("temp_c") is not None]
        uvs = [r.get("uv") for r in block if r.get("uv") is not None]
        winds = [r.get("wind_kmh") for r in block if r.get("wind_kmh") is not None]
        temp = sum(temps) / len(temps) if temps else 30.0
        uv = sum(uvs) / len(uvs) if uvs else 0.0
        wind = sum(winds) / len(winds) if winds else 0.0
        score = (
            precip * 10
            + max(0.0, temp - 30.0) * 8
            + max(0.0, uv - 8.0) * 6
            + max(0.0, wind - 25.0)
        )
        if precip >= 55 or temp >= 34 or uv >= 10:
            continue
        if best is None or score < best[0]:
            best = (score, start)
    if best is None:
        return {"label": "", "ok": False}
    start = best[1]
    return {"label": f"{start:02d}:00–{start + 2:02d}:00", "ok": True}


def build_days(weather: dict[str, Any], start: date, count: int = 7) -> list[dict[str, Any]]:
    daily_by_date = {
        row.get("date"): row for row in (weather.get("days") or []) if row.get("date")
    }
    out = []
    for offset in range(count):
        day = start + timedelta(days=offset)
        rows = _rows_for_day(weather, day)
        daily = daily_by_date.get(day.isoformat()) or {}
        temps = [r.get("temp_c") for r in rows if r.get("temp_c") is not None]
        rains = [r.get("precip_prob") for r in rows if r.get("precip_prob") is not None]
        uvs = [r.get("uv") for r in rows if r.get("uv") is not None]
        winds = [r.get("wind_kmh") for r in rows if r.get("wind_kmh") is not None]
        window = best_outdoor_window(rows) if rows else {"label": "", "ok": False}
        out.append(
            {
                "date": day,
                "label": day.strftime("%a %d %b"),
                "temp_min": daily.get("temp_min") if daily.get("temp_min") is not None
                else (min(temps) if temps else None),
                "temp_max": daily.get("temp_max") if daily.get("temp_max") is not None
                else (max(temps) if temps else None),
                "rain": daily.get("precip_prob") if daily.get("precip_prob") is not None
                else (max(rains) if rains else None),
                "uv": daily.get("uv_max") if daily.get("uv_max") is not None
                else (max(uvs) if uvs else None),
                "wind": daily.get("wind_max") if daily.get("wind_max") is not None
                else (max(winds) if winds else None),
                "window": window["label"],
                "outdoor_ok": window["ok"],
            }
        )
    return out


def _host(url: str) -> str:
    clean = (url or "").replace("https://", "").replace("http://", "")
    return clean.split("/")[0][:40] or "link"


def _short(text: str, n: int = 95) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _day_line(day: dict[str, Any]) -> str:
    bits = []
    if day.get("temp_min") is not None and day.get("temp_max") is not None:
        bits.append(f"{day['temp_min']}–{day['temp_max']}°C")
    if day.get("rain") is not None:
        bits.append(f"rain up to {int(day['rain'])}%")
    if day.get("uv") is not None:
        bits.append(f"UV {day['uv']}")
    if day.get("window"):
        bits.append(f"best outdoors {day['window']}")
    else:
        bits.append("indoor day")
    return f"- {day['label']}: " + ", ".join(bits) + "."


def _week_summary(days: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Today's slice of the 7-day outlook, in the shape pet_tips expects: the hottest
    day, the highest UV and any rain - enough for pavement/water/paw tips.
    """
    if not days:
        return {"ok": False}
    temps = [d.get("temp_max") for d in days if isinstance(d.get("temp_max"), (int, float))]
    uvs = [d.get("uv") for d in days if isinstance(d.get("uv"), (int, float))]
    rainy = [d for d in days if isinstance(d.get("rain"), (int, float)) and d["rain"] >= 60]
    first = rainy[0] if rainy else {}
    return {
        "ok": True,
        "max_temp": max(temps) if temps else None,
        "peak_uv": max(uvs) if uvs else None,
        "rain_start": "09:00" if first else "",
        "rain_peak": first.get("rain") if first else 0,
        "best_window": first.get("window") if first else None,
        "hourly": [],
    }


def _event_lines(items: list[dict[str, Any]], limit: int = 3) -> list[str]:
    lines = []
    for item in items[:limit]:
        title = _short(item.get("title") or "Event")
        url = item.get("url") or ""
        if url:
            lines.append(f"- {title} ([{_host(url)}]({url}))")
        else:
            lines.append(f"- {title}")
    return lines


def build_prompt(
    *,
    user_text: str,
    header: str,
    where: str,
    today: date,
    days: list[dict[str, Any]],
    events: dict[str, Any],
    pet_line: str,
    pet_known: bool,
    memory_facts: list[str],
    pet_tips: list[str] | None = None,
    pet_name: str = "",
) -> str:
    parts = [
        f"HEADER (copy verbatim as line 1): {header}",
        f"Local date: {today.strftime('%a %d %b %Y')} (today)",
        f"City: {where}",
        "SECTION LABELS (copy verbatim, each on its own line, one blank line "
        "between blocks): ***Days*** | ***Weekend*** | pet block",
        "",
        "7-DAY OUTLOOK (Open-Meteo; use these numbers, do not invent):",
    ]
    parts += [_day_line(d) for d in days]
    parts.append("")
    if events.get("ok") and events.get("items"):
        parts.append("WEEKEND EVENT RESULTS (Tavily; drop anything clearly past):")
        for item in events["items"]:
            parts.append(
                f"- {item.get('title')} | {item.get('url')} | {item.get('snippet')}"
            )
    else:
        parts.append(
            "WEEKEND EVENT RESULTS: none current — say so in one short line, do not "
            "list old events."
        )
    parts.append("")
    if pet_line:
        parts.append(f"SAVED PET NOTE (not medical advice): {pet_line}")
    elif pet_known:
        parts.append(
            "SAVED PET: the user has a pet. Mention that the outdoor windows above "
            "are pet-friendly only when venue rules allow it, and say to ask a vet "
            "for health questions. No medical or veterinary advice."
        )
    if pet_tips:
        parts.append(
            "PET CARE TIPS (fixed wording from code, chosen from the outlook; use "
            "1-2 as '- ' bullets, general care only, no diagnosis):"
        )
        parts += [f"- {tip}" for tip in pet_tips]
    if memory_facts:
        parts.append("MEMORY FACTS (already filtered):")
        parts += [f"- {fact}" for fact in memory_facts]
    parts += ["", "USER MESSAGE:", user_text[:800]]
    return "\n".join(parts).strip()


def build_template_plan(
    *,
    header: str,
    days: list[dict[str, Any]],
    events: dict[str, Any],
    pet_line: str,
    pet_known: bool,
    memory_lines: list[str],
    llm: dict[str, Any],
    degraded: bool = True,
    pet_tips: list[str] | None = None,
    pet_name: str = "",
) -> str:
    """Code-rendered week plan: one labelled block per section, blank line between."""
    blocks = [header]
    if degraded:
        blocks.append("_(live model unavailable — built from live weather + search data)_")
    blocks.append("\n".join(["***Days***"] + [_day_line(day) for day in days]))
    if events.get("ok") and events.get("items"):
        blocks.append("\n".join(["***Weekend***"] + _event_lines(events["items"])))
    elif events.get("ok"):
        blocks.append("***Weekend***\nNothing current came up for this weekend.")
    else:
        blocks.append("***Weekend***\nEvent search unavailable right now.")
    pet_bits = [pet_line] if pet_line else []
    pet_bits += [tip for tip in (pet_tips or []) if tip][:2]
    if pet_bits:
        label = f"***{pet_name}***" if pet_name else "***Pet***"
        blocks.append("\n".join([label] + [f"- {bit}" for bit in pet_bits]))
    elif pet_known:
        blocks.append(
            "***Pet***\n- Your pet can join the outdoor windows above where venue "
            "rules allow it; for health questions check with a vet."
        )
    if memory_lines:
        items = " · ".join(f"{i}) {f}" for i, f in enumerate(memory_lines[:8], 1))
        blocks.append(f"***Used from memory***\n{items}")
    return "\n\n".join(blocks) + format_badge(llm)


def _repair_header(body: str, header: str) -> str:
    text = (body or "").strip()
    if not text:
        return header
    lines = text.split("\n")
    if lines[0].strip().lower().startswith("remy"):
        rest = lines[1:]
        while rest and not rest[0].strip():
            rest.pop(0)
        return "\n".join([header] + rest)
    return header + "\n\n" + text


def _memory_context(store: Any, uid: str, today: date) -> dict[str, Any]:
    from memory import describe_fact

    ctx: dict[str, Any] = {
        "memory_facts": [],
        "memory_lines": [],
        "city_hint": "",
        "pets": [],
        "pet_names": [],
        "pet_line": "",
        "pet_known": False,
    }
    if store is None or not uid:
        return ctx
    try:
        recalled = store.recall_for_prompt(uid, today=today)
        ctx["memory_facts"] = [f"{f['kind']}: {f['value']}" for f in recalled]
        ctx["memory_lines"] = [describe_fact(f) for f in recalled]
        home = next((f for f in recalled if f["kind"] == "home_city"), None)
        city_hint = home["value"] if home else ""
        if not city_hint:
            current = next(
                (f for f in store.all_facts(uid) if f["kind"] == "current_city"), None
            )
            city_hint = current["value"] if current else ""
        ctx["city_hint"] = city_hint
        pets = [p for p in store.get_pets(uid) if p.get("state") == "active"]
        ctx["pets"] = pets
        ctx["pet_names"] = [p["name"] for p in pets]
        ctx["pet_known"] = bool(pets)
        ctx["pet_line"] = pipeline._pet_brief_line(store, pets, today)
    except Exception as exc:  # noqa: BLE001 - the paid plan must still render
        LOGGER.warning("week-plan memory read failed: %s", type(exc).__name__)
    return ctx


def request_city(
    memory: Any,
    uid: str,
    user_text: str,
    *,
    platform_city: str = "",
    today: date | None = None,
) -> tuple[str, str]:
    """Resolve the city before charging: message > memory > platform > none."""
    today = today or date.today()
    ctx = _memory_context(memory, uid, today)
    return pipeline.resolve_city(
        user_text, memory_city=ctx["city_hint"], platform_city=platform_city
    )


def city_needed_reply() -> str:
    return (
        "Remy · happy to plan your week — which city should I use? "
        "Say something like \"plan my week in Singapore\" and I'll set up the "
        "optional Remy Plus request."
    )


async def generate(
    user_text: str,
    *,
    city_hint: str = "",
    memory_facts: list[str] | None = None,
    memory_lines: list[str] | None = None,
    pet_line: str = "",
    pet_known: bool = False,
    pet_names: list[str] | None = None,
    platform_city: str = "",
    today: date | None = None,
) -> dict[str, Any]:
    """Build the week plan from live tools. Returns {reply, llm, elapsed_ms, ...}."""
    started = time.perf_counter()
    today = today or date.today()
    memory_facts = memory_facts or []
    memory_lines = memory_lines or []

    city_query, city_source = pipeline.resolve_city(
        user_text, memory_city=city_hint, platform_city=platform_city
    )
    if not city_query:
        return {
            "reply": city_needed_reply(),
            "llm": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "city": "",
            "city_source": "",
            "degraded": True,
            "reason": "no_city",
        }

    place = await geocode_city(city_query)
    if not place.get("ok"):
        return {
            "reply": (
                f"Remy · I couldn't find \"{_short(city_query, 40)}\" as a city, so I "
                "didn't build the week plan. Try a city name like \"Singapore\" or "
                "\"Lisbon\"."
            ),
            "llm": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "city": city_query,
            "city_source": city_source,
            "degraded": True,
            "reason": "geocode_failed",
        }

    city_name = place.get("name") or city_query
    month_year = today.strftime("%B %Y")
    weekend_query = f"events and things to do in {city_query} this weekend {month_year}"
    if pet_known:
        weekend_query += " pet-friendly"
    weather, events_raw = await asyncio.gather(
        fetch_week_weather(place),
        tavily_search(
            weekend_query,
            max_results=6,
            topic="general",
            days=NEARBY_FRESH_DAYS,
            time_range="week",
        ),
    )
    nearby = split_nearby(
        filter_fresh(events_raw, today=today, max_age_days=NEARBY_FRESH_DAYS, limit=6),
        pet_needed=bool(pet_known),
        limit=3,
    )
    events = {"ok": nearby.get("ok", True), "items": nearby.get("items") or []}
    days = build_days(weather, today, count=7)
    # Pet care tips from the outlook itself (chat brief does the same from today).
    week_summary = _week_summary(days)
    tips = pet_tips.tips_for(
        week_summary,
        dog=pet_tips.is_dog(*(pet_names or [])) or pet_tips.is_dog(*(memory_facts or [])),
        cat=pet_tips.is_cat(*(memory_facts or [])),
    )
    pet_name = (pet_names or [""])[0] if pet_names else ""

    country = (place.get("country") or "").strip()
    where = city_name
    if country and country.lower() != city_name.lower():
        where = f"{city_name}, {country}"
    end = today + timedelta(days=6)
    header = (
        f"Remy Plus · week ahead for {where}, "
        f"{today.strftime('%a %d %b')}–{end.strftime('%a %d %b')}"
    )

    shown_memory = pipeline._memory_lines_for_brief(
        memory_lines, city_name, city_source
    )
    prompt = build_prompt(
        user_text=user_text,
        header=header,
        where=where,
        today=today,
        days=days,
        events=events,
        pet_line=pet_line,
        pet_known=pet_known,
        memory_facts=memory_facts,
        pet_tips=tips,
        pet_name=pet_name,
    )
    llm = await complete(
        [{"role": "user", "content": prompt}],
        system_prompt=WEEK_PLAN_SYSTEM_PROMPT,
        max_tokens=_max_tokens(),
        temperature=0.3,
        timeout_seconds=_llm_timeout(),
    )

    if llm.get("ok"):
        body = _repair_header(llm["text"], header)
        body = pipeline._relabel_sections(body, {}, city_name, pet_name=pet_name)
        body = pipeline._blank_line_sections(body)
        if pet_line or tips:
            body = pipeline._append_pet_block(body, [pet_line] + tips, pet_name)
        if shown_memory:
            items = " · ".join(f"{i}) {f}" for i, f in enumerate(shown_memory[:8], 1))
            body = body.rstrip() + f"\n\n***Used from memory***\n{items}"
        reply = body.rstrip() + format_badge(llm)
        degraded = False
    else:
        reply = build_template_plan(
            header=header,
            days=days,
            events=events,
            pet_line=pet_line,
            pet_known=pet_known,
            memory_lines=shown_memory,
            llm=llm,
            degraded=True,
            pet_tips=tips,
            pet_name=pet_name,
        )
        degraded = True

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    LOGGER.info(
        "week_plan city_ok=%s weather=%s events=%s days=%d llm=%s total=%d ms",
        bool(place.get("ok")),
        bool(weather.get("ok")),
        bool(events.get("ok")),
        len(days),
        bool(llm.get("ok")),
        elapsed_ms,
    )
    return {
        "reply": reply,
        "llm": dict(llm),
        "elapsed_ms": elapsed_ms,
        "city": city_name,
        "city_source": city_source,
        "city_query": city_query,
        "days": days,
        "events": events,
        "weekend_query": weekend_query,
        "degraded": degraded,
    }


async def generate_for_user(
    memory: Any,
    uid: str,
    user_text: str,
    *,
    platform_city: str = "",
    today: date | None = None,
) -> dict[str, Any]:
    """Gather memory context, then build the paid plan."""
    today = today or date.today()
    ctx = _memory_context(memory, uid, today)
    return await generate(
        user_text,
        city_hint=ctx["city_hint"],
        memory_facts=ctx["memory_facts"],
        memory_lines=ctx["memory_lines"],
        pet_line=ctx["pet_line"],
        pet_known=ctx["pet_known"],
        pet_names=ctx["pet_names"],
        platform_city=platform_city,
        today=today,
    )
