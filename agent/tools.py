"""
External tool layer for Remy: Open-Meteo weather/geocoding and Tavily search.

Network rules (TASK.md #7):
- Open-Meteo and Tavily go DIRECT, never through a proxy.
- Only Nebius traffic may use NEBIUS_PROXY (handled in llm_client.py).

Every function returns a plain dict and never raises: failures come back as
``{"ok": False, "error": "<TypeName>"}`` so the pipeline can degrade section by
section instead of failing the whole reply.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

import httpx

LOGGER = logging.getLogger("remy.tools")

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
TAVILY_URL = "https://api.tavily.com/search"

TOOL_TIMEOUT_SECONDS = 5.0
HOURLY_FIELDS = "temperature_2m,precipitation_probability,uv_index,wind_speed_10m"
DAILY_FIELDS = (
    "temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
    "precipitation_sum,uv_index_max,wind_speed_10m_max,weather_code,sunrise,sunset"
)


def _tool_timeout() -> float:
    raw = os.getenv("TOOL_TIMEOUT_SECONDS", "").strip()
    try:
        val = float(raw)
        return val if val > 0 else TOOL_TIMEOUT_SECONDS
    except ValueError:
        return TOOL_TIMEOUT_SECONDS


def _client(timeout: float) -> httpx.AsyncClient:
    # trust_env=False keeps any ambient HTTP(S)_PROXY out of these direct calls.
    return httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=True)


async def geocode_city(name: str) -> dict[str, Any]:
    """Resolve a free-text city name to lat/lon/country via Open-Meteo geocoding."""
    clean = (name or "").strip()
    if not clean:
        return {"ok": False, "error": "empty_city"}
    started = time.perf_counter()
    try:
        async with _client(_tool_timeout()) as client:
            resp = await client.get(
                GEOCODE_URL,
                params={"name": clean, "count": 5, "language": "en", "format": "json"},
            )
        results = (resp.json() or {}).get("results") or []
        if not results:
            LOGGER.info("geocode miss (%d chars, %d ms)", len(clean),
                        int((time.perf_counter() - started) * 1000))
            return {"ok": False, "error": "not_found"}
        # Open-Meteo ranks by name similarity, not size; for a bare city name the
        # most populous match is nearly always the intended one (Lisbon, PT not
        # Lisbon, Ohio). An exact name match still wins over a bigger fuzzy hit.
        lowered = clean.lower()
        top = max(
            results,
            key=lambda r: (
                (r.get("name") or "").lower() == lowered,
                int(r.get("population") or 0),
            ),
        )
        return {
            "ok": True,
            "name": top.get("name") or clean,
            "country": top.get("country") or "",
            "country_code": top.get("country_code") or "",
            "admin1": top.get("admin1") or "",
            "latitude": top.get("latitude"),
            "longitude": top.get("longitude"),
            "timezone": top.get("timezone") or "auto",
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - tools must never break the reply
        LOGGER.warning("geocode failed: %s", type(exc).__name__)
        return {"ok": False, "error": type(exc).__name__}


async def fetch_weather(place: dict[str, Any]) -> dict[str, Any]:
    """Hourly forecast (temp, precip probability, UV, wind) for a geocoded place."""
    if not place.get("ok"):
        return {"ok": False, "error": "no_place"}
    started = time.perf_counter()
    try:
        async with _client(_tool_timeout()) as client:
            resp = await client.get(
                FORECAST_URL,
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "hourly": HOURLY_FIELDS,
                    "forecast_days": 2,
                    "timezone": "auto",
                },
            )
        data = resp.json() or {}
        hourly = data.get("hourly") or {}
        times = hourly.get("time") or []
        if not times:
            return {"ok": False, "error": "empty_forecast"}
        rows = []
        for i, ts in enumerate(times):
            rows.append(
                {
                    "time": ts,
                    "temp_c": _at(hourly, "temperature_2m", i),
                    "precip_prob": _at(hourly, "precipitation_probability", i),
                    "uv": _at(hourly, "uv_index", i),
                    "wind_kmh": _at(hourly, "wind_speed_10m", i),
                }
            )
        return {
            "ok": True,
            "hours": rows,
            "timezone": data.get("timezone") or place.get("timezone"),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("weather failed: %s", type(exc).__name__)
        return {"ok": False, "error": type(exc).__name__}


def _at(hourly: dict[str, Any], key: str, idx: int) -> float | None:
    series = hourly.get(key) or []
    if idx >= len(series):
        return None
    val = series[idx]
    if val is None:
        return None
    try:
        return round(float(val), 1)
    except (TypeError, ValueError):
        return None


async def fetch_week_weather(place: dict[str, Any], *, days: int = 7) -> dict[str, Any]:
    """
    7-day Open-Meteo outlook for Remy Plus (hourly + daily).

    The hourly series is what lets the week plan name a best outdoor window per
    day; the daily series is the compact min/max/rain/UV summary. Same direct
    connection as fetch_weather (no proxy), same never-raise contract.
    """
    if not place.get("ok"):
        return {"ok": False, "error": "no_place"}
    wanted = max(1, min(int(days), 16))
    started = time.perf_counter()
    try:
        async with _client(_tool_timeout()) as client:
            resp = await client.get(
                FORECAST_URL,
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "hourly": HOURLY_FIELDS,
                    "daily": DAILY_FIELDS,
                    "forecast_days": wanted,
                    "timezone": "auto",
                },
            )
        data = resp.json() or {}
        hourly = data.get("hourly") or {}
        daily = data.get("daily") or {}
        times = hourly.get("time") or []
        if not times and not (daily.get("time") or []):
            return {"ok": False, "error": "empty_forecast"}
        hours = [
            {
                "time": ts,
                "temp_c": _at(hourly, "temperature_2m", i),
                "precip_prob": _at(hourly, "precipitation_probability", i),
                "uv": _at(hourly, "uv_index", i),
                "wind_kmh": _at(hourly, "wind_speed_10m", i),
            }
            for i, ts in enumerate(times)
        ]
        daily_rows = []
        keys = {
            "temp_max": "temperature_2m_max",
            "temp_min": "temperature_2m_min",
            "precip_prob": "precipitation_probability_max",
            "precip_mm": "precipitation_sum",
            "uv_max": "uv_index_max",
            "wind_max": "wind_speed_10m_max",
            "weather_code": "weather_code",
            "sunrise": "sunrise",
            "sunset": "sunset",
        }
        for i, day in enumerate(daily.get("time") or []):
            row: dict[str, Any] = {"date": day}
            for out_key, api_key in keys.items():
                if api_key in ("sunrise", "sunset"):
                    values = daily.get(api_key) or []
                    row[out_key] = values[i] if i < len(values) else None
                    continue
                raw = daily.get(api_key) or []
                val = raw[i] if i < len(raw) else None
                if val is None:
                    row[out_key] = None
                else:
                    try:
                        row[out_key] = round(float(val), 1)
                    except (TypeError, ValueError):
                        row[out_key] = None
            daily_rows.append(row)
        return {
            "ok": True,
            "hours": hours,
            "days": daily_rows,
            "timezone": data.get("timezone") or place.get("timezone"),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("week weather failed: %s", type(exc).__name__)
        return {"ok": False, "error": type(exc).__name__}


async def tavily_search(
    query: str,
    *,
    max_results: int = 3,
    topic: str = "general",
    days: int | None = None,
    time_range: str | None = None,
) -> dict[str, Any]:
    """
    One Tavily search. Direct connection, 5 s timeout.

    `days` (news topic) and `time_range` ('day'/'week'/...) are the two freshness
    knobs Tavily documents; both are only sent when set, so a search still works
    if the upstream ignores them.
    """
    key = os.getenv("TAVILY_API_KEY", "").strip()
    if not key:
        return {"ok": False, "error": "no_tavily_key"}
    payload: dict[str, Any] = {
        "api_key": key,
        "query": query,
        "max_results": max_results,
        "topic": topic,
        "search_depth": "basic",
        "include_answer": False,
        "include_raw_content": False,
    }
    if days:
        payload["days"] = days
    if time_range:
        payload["time_range"] = time_range
    started = time.perf_counter()
    try:
        async with _client(_tool_timeout()) as client:
            resp = await client.post(TAVILY_URL, json=payload)
        if resp.status_code != 200:
            LOGGER.warning("tavily HTTP %d", resp.status_code)
            return {"ok": False, "error": f"http_{resp.status_code}"}
        data = resp.json() or {}
        items = [
            {
                "title": (r.get("title") or "").strip()[:140],
                "url": (r.get("url") or "").strip(),
                "snippet": (r.get("content") or "").strip()[:260],
            }
            for r in (data.get("results") or [])
            if (r.get("url") or "").strip()
        ]
        return {
            "ok": True,
            "query": query,
            "items": items[:max_results],
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("tavily failed (%d-char query): %s", len(query), type(exc).__name__)
        return {"ok": False, "error": type(exc).__name__}


async def gather_tools(*coros: Any) -> list[Any]:
    """Run tool coroutines concurrently; a crash in one yields an error dict, not a raise."""
    return list(await asyncio.gather(*coros, return_exceptions=False))
