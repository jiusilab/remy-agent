"""
Concrete, weather-linked pet care tips chosen in code (peer review @yzj5378).

The reviewer liked the brief but wanted tips that actually apply to a dog: hot
pavement, water on hot/humid days, a paw check after rain. So the tips are picked
here, from *today's* numbers, before the LLM sees anything - the model only gets
the 1-2 lines that fit and is told to keep them as general care.

Hard rules (TASK.md #9): general care only. No diagnosis, no dosage, no medical or
veterinary advice; anything that sounds like a symptom goes to "check with a vet".
Cats and other pets get at most one generic comfort line (or nothing).
"""

from __future__ import annotations

import re
from typing import Any

# Thresholds (named so tests and reviewers can see the rule, not a magic number).
HOT_PAVEMENT_TEMP_C = 30.0   # air temp at or above this -> pavement check
STRONG_SUN_UV = 6.0          # UV at or above this -> pavement check too
HUMID_PERCENT = 80.0         # humidity at or above this -> carry water

TIPS = {
    "pavement": (
        "Hot pavement: back-of-hand test for 7 seconds before the walk — if it is "
        "too hot for your hand, it is too hot for paws; walk early or late instead."
    ),
    "water": (
        "Carry water and offer it often on a hot, humid day; short walks and shade "
        "beat one long one."
    ),
    "paws": (
        "After rain or a wet walk, wipe and check the paws between the toes for "
        "cuts, grit and irritation."
    ),
    "mild": (
        "Comfortable conditions for a walk today — normal route and water breaks are "
        "fine; check with a vet about anything that looks like a symptom."
    ),
}

DOG_WORDS = re.compile(r"\bdogs?\b", re.IGNORECASE)
DOG_BREEDS = re.compile(
    r"\b(?:corgi|poodle|pug|husky|golden retriever|labrador|retriever|shiba|"
    r"chihuahua|dachshund|beagle|bulldog|terrier|shepherd|collie|schnauzer|"
    r"pomeranian|samoyed|maltese|papillon|hound|spaniel|mutt|puppy)\b",
    re.IGNORECASE,
)
CAT_WORDS = re.compile(r"\bcats?\b|\bkitten\b", re.IGNORECASE)


def is_dog(*texts: str) -> bool:
    """True when any of the given strings clearly refers to a dog."""
    blob = " ".join(t for t in texts if t)
    if not blob:
        return False
    return bool(DOG_WORDS.search(blob) or DOG_BREEDS.search(blob))


def is_cat(*texts: str) -> bool:
    return bool(CAT_WORDS.search(" ".join(t for t in texts if t or "")))


def dog_tips(summary: dict[str, Any], *, limit: int = 2) -> list[str]:
    """
    Pick 1-2 concrete dog tips from today's weather summary.

    `summary` is ``pipeline.summarise_weather(...)``: max_temp, peak_uv,
    best_window, rain_start/rain_peak, plus the hourly rows. Missing data never
    invents heat, sun or rain - the mild line is used instead.
    """
    if not summary or not summary.get("ok"):
        return [TIPS["paws"], TIPS["mild"]][: max(1, limit)]
    max_temp = summary.get("max_temp")
    peak_uv = summary.get("peak_uv")
    hot = isinstance(max_temp, (int, float)) and max_temp >= HOT_PAVEMENT_TEMP_C
    strong_sun = isinstance(peak_uv, (int, float)) and peak_uv >= STRONG_SUN_UV
    humid = _humid_hours(summary) >= HUMID_PERCENT
    rain_start = summary.get("rain_start") or ""
    rain_after_dawn = bool(rain_start) and _hour(rain_start) >= 6

    # Care tips that follow from the numbers, in priority order. The first one or
    # two that apply are shown - a hot day gets pavement + water, a wet day a paw
    # check, a calm day the mild line.
    picked: list[str] = []
    if hot or strong_sun:
        picked.append(TIPS["pavement"])
    if hot or humid:
        picked.append(TIPS["water"])
    if rain_after_dawn:
        picked.append(TIPS["paws"])
    if not picked:
        picked.append(TIPS["mild"])
    return picked[: max(1, limit)]


def cat_tips(summary: dict[str, Any]) -> list[str]:
    """One generic line for cats/other pets - no hot-pavement or walk advice."""
    if summary and summary.get("ok"):
        max_temp = summary.get("max_temp")
        if isinstance(max_temp, (int, float)) and max_temp >= HOT_PAVEMENT_TEMP_C:
            return [
                "Warm one today: fresh water in the shade and a cool spot indoors; "
                "check with a vet about anything that looks like a symptom."
            ]
    return []


def _hour(hhmm: str) -> int:
    try:
        return int(str(hhmm)[:2])
    except (TypeError, ValueError):
        return 0


def _humid_hours(summary: dict[str, Any]) -> float:
    """Peak humidity for the day, when the forecast carries it."""
    values = [
        row.get("humidity")
        for row in summary.get("hourly") or []
        if isinstance(row.get("humidity"), (int, float))
    ]
    return max(values) if values else 0.0


def tips_for(
    summary: dict[str, Any], *, dog: bool, cat: bool = False, limit: int = 2
) -> list[str]:
    """Single entry point used by the brief and the week plan."""
    if dog:
        return dog_tips(summary, limit=limit)
    if cat:
        return cat_tips(summary)
    return []
