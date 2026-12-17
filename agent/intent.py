"""
Rule-based intent classification and light entity extraction for Remy.

Zero LLM calls: this runs on the hot path and must be sub-millisecond.
Intents (TASK.md Step 1): brief (default), remember, recall, forget, help.
"""

from __future__ import annotations

import re

INTENT_BRIEF = "brief"
INTENT_REMEMBER = "remember"
INTENT_RECALL = "recall"
INTENT_FORGET = "forget"
INTENT_HELP = "help"
INTENT_PET = "pet"
# Optional paid add-on (Remy Plus · week-ahead plan). Only an explicit ask
# triggers it; a normal brief never mentions or sends a payment request.
INTENT_WEEK_PLAN = "week_plan"

# --- intent patterns -------------------------------------------------------
_RECALL_PATTERNS = (
    r"\bwhat do you (remember|know) about me\b",
    r"\bwhat have you (remembered|stored|got) (about|on) me\b",
    r"\bwhat('s| is) in (my|your) memory\b",
    r"\bshow (me )?my memory\b",
    r"\blist (my )?(memories|facts)\b",
    r"\bwhat do you remember\b",
    r"你记得我什么",
    r"你还记得我",
)

_FORGET_ALL_PATTERNS = (
    r"\bforget everything\b",
    r"\bforget (it )?all\b",
    r"\bwipe (my )?memory\b",
    r"\bdelete (all|everything)\b.*\b(about me|memory)\b",
    r"忘掉一切",
    r"清空记忆",
)

_FORGET_PATTERNS = (
    r"^\s*(please\s+)?forget\s+(#?\d+|[a-z].*)$",
    r"\bforget (that|about)\b",
    r"^\s*(please\s+)?delete\s+(#?\d+)\s*$",
    r"^\s*忘掉\s*(#?\d+)",
)

_REMEMBER_PATTERNS = (
    r"\bremember that\b",
    r"\bremember (this|me)\b.*",
    r"\bplease remember\b",
    r"^\s*remember[:,]?\s",
    r"^\s*note that\b",
    r"\bmake a note\b",
    r"^\s*(fyi|btw)[:,].*\b(i|my)\b",
    r"我对.*过敏",
    r"记住",
)

_HELP_PATTERNS = (
    r"^\s*(help|what can you do|how do you work|commands)\??\s*$",
    r"^\s*(help|commands)\b",
    # "what do you do" style intros (peer review @duc-34). Trailing punctuation
    # and question marks are allowed; the whole message must be just the ask.
    r"^\s*what (do|can) you do\b[\s?!.,。？]*$",
    r"^\s*what are you\b[\s?!.,。？]*$",
    r"^\s*who are you\b[\s?!.,。？]*$",
    r"^\s*what(?:'s| is) remy\b[\s?!.,。？]*$",
    r"^\s*what(?:'s| is) this\b[\s?!.,。？]*$",
    r"^\s*how does (?:this|it) work\b[\s?!.,。？]*$",
    r"^\s*tell me about (?:yourself|remy)\b[\s?!.,。？]*$",
    r"^\s*(?:hi|hello|hey|yo)\b[\s?!.,。]*ask remy[\s?!.,。]*$",
    r"你(能|会)(做|干)什么",
    r"^\s*你是做什么的?\s*[?!.,。？]*$",
    r"^\s*你是谁\s*[?!.,。？]*$",
    r"^\s*你是什么\s*[?!.,。？]*$",
    r"^\s*你好?\s*\??$",
    r"^\s*(hi|hello|hey|yo)\s*[!.?]*\s*$",
)

# Explicit paid-add-on asks only. Keep this tight: "what's my week like" is a
# free brief, not a purchase.
_WEEK_PLAN_PATTERNS = (
    r"\bplan (?:my|the|our) week\b",
    r"\bplan (?:my|the|our) week ahead\b",
    r"\bweek[- ]ahead plan\b",
    r"\bweek (?:plan|planner)\b",
    r"\bweekly (?:plan|planner|outlook)\b",
    r"\bremy plus\b",
    r"^\s*upgrade(?:\s+(?:me|to remy plus|my plan))?\s*[.!?]*\s*$",
    r"一周计划",
    r"计划(?:一下)?我的一周",
)

_PET_WORDS = (
    "corgi", "dog", "puppy", "cat", "kitten", "rabbit", "bunny", "hamster",
    "parrot", "bird", "fish", "turtle", "guinea pig", "ferret", "pet",
)

_CITY_PATTERNS = (
    # Remy Plus asks name the city after the trigger ("plan my week in Singapore").
    r"\b(?:plan (?:my|the|our) week(?: ahead)?|week[- ]ahead plan|week (?:plan|planner)|weekly (?:plan|outlook)) (?:in|for) ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bremy plus (?:in|for) ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bi(?:'m| am) in ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bi live in ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bi(?:'m| am) (?:based|staying|visiting|moving) in ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bi(?:'m| am) (?:staying|visiting|moving) to ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bhere in ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bin ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40}) (?:today|this week|right now)\b",
    r"我在([\u4e00-\u9fffA-Za-z ]{2,20})",
)

# "I live in X" / "I moved to X" / "my home city is X": a home statement.
# "I'm in X" / "I'm visiting X" is only where the user is RIGHT NOW.
HOME_CITY_PATTERNS = (
    r"\bi live in ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bi(?:'m| am) based in ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bi(?:'ve| have) moved to ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bi moved to ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"\bmy (?:home|home city|hometown) (?:city )?is ([A-Z][A-Za-z\u00C0-\u024F.'\- ]{1,40})",
    r"我住在([\u4e00-\u9fffA-Za-z ]{2,20})",
    r"我家在([\u4e00-\u9fffA-Za-z ]{2,20})",
)

_CITY_STOPWORDS = {
    "the", "a", "an", "my", "this", "that", "today", "tomorrow", "town", "general",
    "english", "chinese", "fact", "case", "advance", "the morning", "the afternoon",
}

# Words that commonly follow "in <City>" and must not extend the captured name.
_CITY_TAIL_CUT = re.compile(
    r"\s+(?:with|and|today|tomorrow|tonight|this|next|for|to|at|on|right now|"
    r"but|so|because|since|which|where|what|is|are|was|were|has|have|should|"
    r"can|could|would|will|please|thanks|thank|now)\b.*$",
    re.IGNORECASE,
)


def classify_intent(text: str) -> str:
    """Ordered rule match; default is `brief`."""
    t = (text or "").strip()
    if not t:
        return INTENT_HELP
    low = t.lower()

    for pat in _RECALL_PATTERNS:
        if re.search(pat, low):
            return INTENT_RECALL
    for pat in _FORGET_ALL_PATTERNS:
        if re.search(pat, low):
            return INTENT_FORGET
    for pat in _FORGET_PATTERNS:
        if re.search(pat, low):
            return INTENT_FORGET
    for pat in _HELP_PATTERNS:
        if re.search(pat, low):
            return INTENT_HELP
    for pat in _REMEMBER_PATTERNS:
        if re.search(pat, low):
            return INTENT_REMEMBER
    for pat in _WEEK_PLAN_PATTERNS:
        if re.search(pat, low):
            return INTENT_WEEK_PLAN
    return INTENT_BRIEF


def _capture_city(t: str, patterns: tuple[str, ...]) -> str:
    """First valid city captured by `patterns`, '' when none."""
    for pat in patterns:
        m = re.search(pat, t, re.IGNORECASE)
        if not m:
            continue
        cand = _CITY_TAIL_CUT.sub("", m.group(1)).strip(" .,;:!?-'\"")
        cand = cand.strip()
        if not cand or cand.lower() in _CITY_STOPWORDS:
            continue
        if len(cand) > 40:
            continue
        return cand
    return ""


def extract_city(text: str) -> str:
    """Best-effort city string from the raw message; '' when none found."""
    t = (text or "").strip()
    return _capture_city(t, _CITY_PATTERNS) if t else ""


def extract_city_intent(text: str) -> tuple[str, str]:
    """
    (city, kind) where kind is 'home' ("I live in X"), 'current' ("I'm in X")
    or '' when the message names no city.

    City priority (live bug, 2026-12-14): the user's own words always beat the
    remembered city, which beats a platform-supplied location. Only 'home'
    statements update the saved home city; 'current' is for this brief only.
    """
    t = (text or "").strip()
    if not t:
        return "", ""
    home = _capture_city(t, HOME_CITY_PATTERNS)
    if home:
        return home, "home"
    current = _capture_city(t, _CITY_PATTERNS)
    if current:
        return current, "current"
    return "", ""


def mentions_pet(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in _PET_WORDS)


def find_pet_names(text: str) -> list[str]:
    """Capitalised names that follow a pet species word (e.g. 'corgi Mochi')."""
    t = (text or "").strip()
    names: list[str] = []
    for word in _PET_WORDS:
        for m in re.finditer(rf"\b{re.escape(word)}\s+(?:called\s+|named\s+)?([A-Z][a-zA-Z\-']{{1,20}})", t):
            name = m.group(1)
            if name.lower() in _CITY_STOPWORDS or name.lower() in _PET_WORDS:
                continue
            if name not in names:
                names.append(name)
    return names


def is_decline(text: str) -> bool:
    low = (text or "").strip().lower()
    return bool(re.match(r"^\s*(no|nope|nah|not now|don'?t|do not|skip|不用|不要|no thanks)\b", low)) \
        or low in {"no", "no thanks", "not now", "nope", "不用", "不要"}


def is_affirmative(text: str) -> bool:
    low = (text or "").strip().lower()
    return bool(re.match(r"^\s*(yes|yeah|yep|sure|ok|okay|please do|go ahead|sounds good|好|好的|可以)\b", low))
