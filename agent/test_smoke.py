"""
Smoke tests for Remy (agent/).

Covered (TASK.md Step 3):
- ack is sent on every ChatMessage
- first line of every reply starts with "Remy"
- LLM timeout -> useful template fallback, still under the SLA
- memory remember / recall / forget
- pet ask-once, then honoured decline
- no raw sender address ever reaches the DB file
- telemetry payload shape (channel `fetch`, u_ + 24 hex, no raw sender)
- badge comes from real usage numbers

Everything runs offline: the LLM, Open-Meteo and Tavily are replaced by fakes.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import freshness
import agent
import inbound
import extract
import fetch_users_ping
import intent
import llm_client
import memory
import payments
import pipeline
import pet_tips
import week_plan

SENDER = "agent1qsmoketestuser0001"


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------
def fake_llm_ok(prompt_text: str = "", **_: object) -> dict:
    """A well-formed Nebius response dict with plausible usage numbers."""
    return {
        "ok": True,
        "error": "",
        "text": (
            "Remy · Daily brief for Singapore, Sat 13 Dec\n"
            "***Weather***\nDry until 14:00, then 90% rain; 33C peak, UV 8 at 13:00.\n"
            "***Nearby***\n- Christmas market ([example.com](https://example.com/market))\n"
            "***Your topics***\n- Cost of open models fell ([example.com](https://example.com/llm))\n"
        ),
        "model": "test-model",
        "latency_ms": 1200,
        "prompt_tokens": 1500,
        "completion_tokens": 250,
        "total_tokens": 1750,
        "tok_per_s": 208.3,
        "truncated": False,
    }


def fake_llm_timeout(**_: object) -> dict:
    return {
        "ok": False,
        "error": "timeout",
        "text": "",
        "model": "test-model",
        "latency_ms": 8000,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "tok_per_s": 0.0,
    }


def make_chat_llm(text: str = "Remy · Got it — tell me what's on your mind."):
    """Return a zero-arg fake LLM with chat-shaped text and normal usage."""
    def _llm() -> dict:
        return {**fake_llm_ok(), "text": text}
    return _llm


def make_varying_chat_llm():
    counter = {"n": 0}

    def _llm() -> dict:
        counter["n"] += 1
        return {
            **fake_llm_ok(),
            "text": f"Remy · Reply {counter['n']} — noted, tell me more.",
        }
    return _llm


def make_extract_llm(city: str = "Lisbon", reason: str = "mentioned Alfama",
                     home: bool = False, extra: dict | None = None):
    """Return a zero-arg fake extractor that proposes an inferred city guess."""
    payload = {
        "upsert": (extra or {}).get("upsert", []),
        "delete": (extra or {}).get("delete", []),
        "city_guess": {"city": city, "reason": reason, "home": home},
    }

    def _llm() -> dict:
        return {**fake_llm_ok(), "text": json.dumps(payload)}
    return _llm


async def fake_geocode(name: str) -> dict:
    return {
        "ok": True,
        "name": name.title(),
        "country": "Singapore",
        "latitude": 1.29,
        "longitude": 103.85,
        "timezone": "Asia/Singapore",
        "latency_ms": 120,
    }


async def fake_weather(_place: dict) -> dict:
    today = date.today().isoformat()
    hours = []
    for hour in range(6, 23):
        hours.append(
            {
                "time": f"{today}T{hour:02d}:00",
                "temp_c": 28.0 + (hour % 5),
                "precip_prob": 90 if hour >= 14 else 10,
                "uv": 8.0 if 11 <= hour <= 15 else 2.0,
                "wind_kmh": 6.0,
            }
        )
    return {"ok": True, "hours": hours, "timezone": "Asia/Singapore", "latency_ms": 200}


async def fake_tavily(query: str, *, max_results: int = 3, topic: str = "general",
                      days: int | None = None, time_range: str | None = None) -> dict:
    fake_tavily.calls.append({"query": query, "max_results": max_results,
                             "topic": topic, "days": days, "time_range": time_range})
    return {
        "ok": True,
        "query": query,
        "items": [
            {"title": "Christmas Market at the Bay", "url": "https://example.com/market",
             "snippet": "Sat-Sun, pet-friendly lawn."},
            {"title": "Night cycling along the bay", "url": "https://example.com/cycle",
             "snippet": "Sat 19:00, leashed dogs allowed."},
        ][:max_results],
        "latency_ms": 300,
    }


fake_tavily.calls = []  # type: ignore[attr-defined]


class _TelemetryServer:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                parent.calls.append(
                    {
                        "ingest_key": self.headers.get("X-MS-Ingest-Key"),
                        "body": json.loads(raw or "{}"),
                        "raw": raw,
                    }
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(
            # Small poll interval: the default 0.5 s made every test's teardown wait
            # half a second, which pushed the whole suite towards the 20 s ceiling.
            target=lambda: self._server.serve_forever(poll_interval=0.01),
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# --------------------------------------------------------------------------
# Base class
# --------------------------------------------------------------------------
class RemyTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # One telemetry sink for the whole class: starting/stopping an HTTP server
        # per test is pure overhead and the payload assertions stay isolated.
        cls.telemetry = _TelemetryServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.telemetry.close()

    def setUp(self) -> None:
        self._orig_env = dict(os.environ)
        self.telemetry.calls.clear()
        fake_tavily.calls.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        os.environ["REMY_DATA_DIR"] = str(self.dir)
        os.environ["MEMORY_KEY"] = "unit-test-memory-key"
        os.environ["NEBIUS_MODEL_ID"] = "test-model"
        os.environ["NEBIUS_API_KEY"] = "test-nebius-key"
        os.environ["LLM_TIMEOUT_SECONDS"] = "8"
        os.environ["FET_USE_TESTNET"] = "true"
        os.environ.pop("FIXED_FET_AMOUNT", None)
        payments.reset_payment_store()
        agent.reset_memory()
        self.store = memory.MemoryStore(self.dir / "memory.db", key=b"unit-test-memory-key")
        os.environ["MS_USERS_ENDPOINT"] = f"{self.telemetry.base_url}/api/v1/public/users"
        os.environ["MS_PROJECT_ID"] = "proj_remy_smoke"
        os.environ["MS_INGEST_KEY"] = "test-ingest-key"
        self._patches = [
            patch("pipeline.geocode_city", fake_geocode),
            patch("pipeline.fetch_weather", fake_weather),
            patch("pipeline.tavily_search", fake_tavily),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in self._patches:
            patcher.stop()
        self._tmp.cleanup()
        os.environ.clear()
        os.environ.update(self._orig_env)
        agent.reset_memory()

    async def _ask(self, text: str, *, llm=fake_llm_ok, sender: str = SENDER,
                   extract_llm=None) -> str:
        async def fake_complete(*args, **kwargs):
            return llm()

        async def fake_extract_complete(*args, **kwargs):
            return (extract_llm or llm)()

        with patch.object(pipeline, "complete", fake_complete), \
             patch.object(extract, "complete", fake_extract_complete):
            return await agent.handle_user_query(
                text, sender=sender, track_usage=False, memory=self.store,
                run_background=True,
            )


# --------------------------------------------------------------------------
# The tests
# --------------------------------------------------------------------------
class ReplyShapeTests(RemyTestBase):
    def test_header_line_and_badge_from_real_usage(self) -> None:
        reply = asyncio.run(self._ask("I'm in Singapore, what's up today?"))
        first = reply.splitlines()[0]
        self.assertTrue(first.startswith("Remy"), first)
        # v2 badge: ONE quiet italic footer line with real numbers, seconds in one
        # decimal, token counts kept out of the visible line (telemetry only).
        self.assertIn("_Nebius · test-model · 1.2 s · 208 tok/s_", reply)
        self.assertNotIn("tokens", reply)
        self.assertNotIn("⚡", reply)
        self.assertIn("***Weather***", reply)
        self.assertIn("***Nearby***", reply)
        self.assertIn("https://example.com/market", reply)

    def test_brief_hits_external_tools(self) -> None:
        with patch("pipeline.geocode_city", wraps=fake_geocode) as geo, \
             patch("pipeline.fetch_weather", wraps=fake_weather) as wx, \
             patch("pipeline.tavily_search", wraps=fake_tavily) as tav:
            asyncio.run(self._ask("I'm in Singapore, brief me"))
        self.assertEqual(geo.call_count, 1)
        self.assertEqual(wx.call_count, 1)
        self.assertEqual(tav.call_count, 2, "nearby + topics searches expected")

    def test_no_city_from_a_new_user_gets_a_chat_reply_not_the_sample(self) -> None:
        # fix4: a first real message without a city chats naturally and adds one
        # short hint on how to see the sample brief.
        reply = asyncio.run(self._ask(
            "what should I watch out for today?", llm=make_chat_llm()
        ))
        self.assertTrue(reply.startswith("Remy"))
        self.assertNotIn("here's what a brief looks like", reply)
        self.assertNotIn("Try:", reply)
        self.assertIn('Say "what do you do" to see a sample brief.', reply)
        self.assertLess(len(reply), 900)

    def test_help_intent(self) -> None:
        reply = asyncio.run(self._ask("help"))
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("sample", reply.lower())
        self.assertIn("Try:", reply)
        self.assertIn("forget", reply.lower())


class SampleBriefTests(RemyTestBase):
    """Peer feedback @duc-34: show a sample brief, instantly and offline."""

    def test_what_do_you_do_returns_the_sample_brief(self) -> None:
        reply = asyncio.run(self._ask("what do you do?"))
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("sample", reply.lower())
        self.assertIn("Try:", reply)
        self.assertIn("Mochi", reply)

    def test_sample_marks_itself_as_sample_and_shows_memory(self) -> None:
        reply = asyncio.run(self._ask("你是谁"))
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("sample", reply.lower())
        # v2: the personalisation is shown as the memory block, not a prose line.
        self.assertIn("***Used from memory***", reply)
        self.assertIn("Singapore", reply)
        self.assertIn("pollen", reply)
        # No fake links, and the how-to-start line is last-but-one before the
        # compressed capabilities line.
        self.assertNotIn("http", reply)
        self.assertLessEqual(len(reply), 1200)

    def test_help_does_no_network_or_llm_call_and_is_instant(self) -> None:
        calls: list[str] = []

        async def spy_llm(*_a, **_k):
            calls.append("llm")
            return fake_llm_ok()

        async def spy_geo(*_a, **_k):
            calls.append("geocode")
            return await fake_geocode("x")

        async def spy_wx(*_a, **_k):
            calls.append("weather")
            return await fake_weather({})

        async def spy_tavily(*_a, **_k):
            calls.append("tavily")
            return await fake_tavily("q")

        started = time.perf_counter()
        with patch.object(pipeline, "complete", spy_llm), \
             patch.object(extract, "complete", spy_llm), \
             patch.object(pipeline, "geocode_city", spy_geo), \
             patch.object(pipeline, "fetch_weather", spy_wx), \
             patch.object(pipeline, "tavily_search", spy_tavily):
            reply = asyncio.run(
                agent.handle_user_query(
                    "what do you do?", sender=SENDER, track_usage=False,
                    memory=self.store, run_background=True,
                )
            )
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertTrue(reply.startswith("Remy"))
        self.assertEqual(calls, [], "help must not hit the LLM or the network")
        self.assertLess(elapsed_ms, 50.0, f"help took {elapsed_ms:.1f} ms")

    def test_sample_brief_is_shared_by_help_and_first_greeting(self) -> None:
        # fix4: a first-ever greeting/empty turn still gets the sample brief;
        # first real content goes to chat instead.
        new_user = asyncio.run(self._ask("hi"))
        self.assertTrue(new_user.startswith(pipeline.sample_brief()))
        # Help uses the same sample brief on any turn; it may add the Remy Plus line.
        later_uid = self.store.uid_for("agent1qsecondsmoketestuser")
        self.store.add_turn(later_uid, "intent=brief reply_chars=120")
        help_reply = asyncio.run(
            self._ask("what do you do?", sender="agent1qsecondsmoketestuser")
        )
        self.assertTrue(help_reply.startswith(pipeline.sample_brief()))

    def test_memory_off_no_city_message_gets_chat_and_sample_hint(self) -> None:
        calls: list[int] = []

        async def chat_complete(*_a, **_k):
            calls.append(1)
            return make_chat_llm()()

        with patch.object(pipeline, "complete", chat_complete):
            reply = asyncio.run(
                agent.handle_user_query(
                    "what should I watch out for today?", sender=SENDER,
                    track_usage=False, memory=None,
                )
            )
        self.assertTrue(reply.startswith("Remy"))
        self.assertEqual(len(calls), 1)
        self.assertIn('Say "what do you do" to see a sample brief.', reply)
        self.assertNotIn("here's what a brief looks like", reply)
        self.assertNotIn("Try:", reply)

    def test_returning_user_without_city_gets_chat_not_the_short_ask(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="interest", subject="ai", value="AI news")
        self.store.add_turn(uid, "intent=brief reply_chars=420")  # spoke before
        reply = asyncio.run(self._ask(
            "what should I watch out for today?", llm=make_chat_llm()
        ))
        self.assertIn("Remy", reply.splitlines()[0])
        self.assertNotIn("here's what a brief looks like", reply)
        self.assertNotIn("which city", reply.lower())
        self.assertNotIn(pipeline.CHAT_CITY_NUDGE, reply)  # turn 1, cap not reached
        self.assertLess(len(reply), 900)


class FirstContactTests(RemyTestBase):
    """
    TASK fix3b (follow-up to @duc-34): the full sample brief is shown ONLY on the
    user's first-ever turn or when they explicitly ask. Live journal showed three
    different messages in four minutes all getting the same 907-char sample because
    the user had zero stored facts.
    """

    def test_first_turn_without_city_gets_chat_and_a_one_time_sample_hint(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.assertFalse(self.store.has_any_turn(uid), "fresh uid must be first contact")
        reply = asyncio.run(self._ask(
            "what should I watch out for today?", llm=make_chat_llm()
        ))
        self.assertTrue(reply.startswith("Remy"))
        self.assertNotEqual(reply, pipeline.sample_brief())
        self.assertNotIn("here's what a brief looks like", reply)
        self.assertIn('Say "what do you do" to see a sample brief.', reply)
        self.assertTrue(self.store.has_any_turn(uid), "the turn must be recorded")

    def test_greeting_on_first_turn_still_gets_the_sample(self) -> None:
        reply = asyncio.run(self._ask("hi"))
        self.assertTrue(reply.startswith(pipeline.sample_brief()))
        self.assertIn("here's what a brief looks like", reply)

    def test_second_turn_without_city_gets_chat_not_sample_or_repeated_ask(self) -> None:
        llm = make_varying_chat_llm()
        first = asyncio.run(self._ask("what should I watch out for today?", llm=llm))
        self.assertIn('Say "what do you do" to see a sample brief.', first)
        second = asyncio.run(self._ask("how about tomorrow then?", llm=llm))
        self.assertTrue(second.startswith("Remy"))
        self.assertNotIn("here's what a brief looks like", second)
        self.assertNotIn("(sample)", second.lower())
        self.assertNotIn("Sample user", second)
        self.assertNotIn('Say "what do you do" to see a sample brief.', second)
        self.assertNotIn("I need a city first", second)
        self.assertNotEqual(second, first)
        self.assertLess(len(second), 900)
        # Still zero facts: stored facts alone must never trigger the sample.
        self.assertEqual(self.store.all_facts(self.store.uid_for(SENDER)), [])

    def test_repeated_no_city_messages_vary_and_never_repeat_the_sample(self) -> None:
        llm = make_varying_chat_llm()
        asyncio.run(self._ask("what should I watch out for today?", llm=llm))
        replies = [
            asyncio.run(self._ask("and what about the week?", llm=llm))
            for _ in range(4)
        ]
        for reply in replies:
            self.assertTrue(reply.startswith("Remy"), reply)
            self.assertNotIn("here's what a brief looks like", reply)
            self.assertLess(len(reply), 900, reply)
        self.assertGreaterEqual(len(set(replies)), 2, "chat replies should vary")
        for i in range(1, len(replies)):
            self.assertNotEqual(replies[i], replies[i - 1])

    def test_help_ask_on_a_later_turn_still_returns_the_sample(self) -> None:
        asyncio.run(self._ask("what should I watch out for today?",
                              llm=make_chat_llm()))  # first contact
        short = asyncio.run(self._ask("i still don't know what you do",
                                      llm=make_chat_llm()))
        self.assertNotIn("here's what a brief looks like", short)
        for ask in ("what do you do?", "help", "你是谁"):
            reply = asyncio.run(self._ask(ask))
            self.assertTrue(reply.startswith("Remy"), ask)
            self.assertIn("here's what a brief looks like", reply, ask)
            self.assertTrue(reply.startswith(pipeline.sample_brief()), ask)

    def test_complaint_wording_gets_ack_then_normal_chat(self) -> None:
        asyncio.run(self._ask("what should I watch out for today?",
                              llm=make_chat_llm()))
        for text in (
            "why do you keep sending the same thing",
            "this is the same reply again",
            "you're repeating yourself",
            "为什么总是一样的",
            "你好傻",
        ):
            reply = asyncio.run(self._ask(
                text, llm=make_chat_llm("Remy · Here's something a little different.")
            ))
            self.assertTrue(reply.startswith("Remy"), text)
            lines = [ln for ln in reply.splitlines() if ln.strip()]
            self.assertRegex(lines[0].lower(), r"fair|sorry|understand", text)
            # The plain one-sentence ack is followed by a normal chat reply.
            self.assertIn("Here's something a little different.", reply, text)
            self.assertNotIn("here's what a brief looks like", reply, text)
            self.assertNotIn("city", reply.lower(), text)
            self.assertLess(len(reply), 900, text)

    def test_complaint_about_repeats_names_the_reason(self) -> None:
        asyncio.run(self._ask("what should I watch out for today?",
                              llm=make_chat_llm()))
        reply = asyncio.run(self._ask(
            "why did I get the same thing again?", llm=make_chat_llm()
        ))
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("repeating myself", reply)
        self.assertNotIn("city", reply.lower())

    def test_complaint_detector_ignores_ordinary_messages(self) -> None:
        for text in (
            "I'm in Singapore, what's up today?",
            "remember that I'm allergic to pollen",
            "what's on this weekend?",
            "为啥",
        ):
            expected = pipeline.looks_like_complaint(text)
            self.assertEqual(expected, text == "为啥", text)

    def test_all_no_city_chat_replies_start_with_remy_and_stay_short(self) -> None:
        llm = make_varying_chat_llm()
        asyncio.run(self._ask("what should I watch out for today?", llm=llm))
        for text in ("then?", "why?", "again", "what should I do"):
            reply = asyncio.run(self._ask(text, llm=llm))
            self.assertTrue(reply.startswith("Remy"), reply)
            self.assertLess(len(reply), 900, reply)

    def test_brief_with_a_city_on_a_later_turn_is_unaffected(self) -> None:
        asyncio.run(self._ask("hi"))
        reply = asyncio.run(self._ask("I'm in Singapore, what's up today?"))
        self.assertIn("Daily brief for Singapore", reply)
        self.assertNotIn("here's what a brief looks like", reply)

    def test_turn_count_and_has_any_turn_track_turns(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.assertEqual(self.store.turn_count(uid), 0)
        self.assertFalse(self.store.has_any_turn(uid))
        self.store.add_turn(uid, "intent=brief reply_chars=10")
        self.store.add_turn(uid, "intent=brief reply_chars=12")
        self.assertEqual(self.store.turn_count(uid), 2)
        self.assertTrue(self.store.has_any_turn(uid))
        # Other users are untouched.
        self.assertFalse(self.store.has_any_turn(self.store.uid_for("someone-else")))


class ChatTests(RemyTestBase):
    """fix4: no-city messages chat naturally, with real tool use and a hard cap."""

    def test_no_city_message_calls_llm_not_city_ask_not_sample(self) -> None:
        calls: list[str] = []
        base = make_chat_llm("Remy · Good to meet you — what's on your mind?")

        def spy_llm() -> dict:
            calls.append("llm")
            return base()

        reply = asyncio.run(self._ask(
            "tell me something interesting", llm=spy_llm, extract_llm=make_chat_llm()
        ))
        self.assertTrue(reply.startswith("Remy"))
        self.assertGreaterEqual(len(calls), 1, "chat path must call the LLM")
        self.assertIn("Good to meet you", reply)
        self.assertNotIn("here's what a brief looks like", reply)
        self.assertNotIn("which city", reply.lower())
        self.assertNotIn("I need a city first", reply.lower())
        self.assertIn(pipeline.CHAT_SAMPLE_HINT, reply)
        self.assertIn("_Nebius · test-model · 1.2 s · 208 tok/s_", reply)

    def test_chat_repairs_missing_header_and_clips_long_body(self) -> None:
        long_text = "Here is a very long thought. " + ("more words " * 120)
        reply = asyncio.run(self._ask(
            "say something", llm=make_chat_llm(long_text),
            extract_llm=make_chat_llm(),
        ))
        first = reply.splitlines()[0]
        self.assertTrue(first.startswith("Remy"), first)
        self.assertLess(len(reply), 900, "chat body must be clipped to ~600 chars")

    def test_city_nudge_frequency_is_capped(self) -> None:
        llm = make_chat_llm("Remy · I'm with you on that.")
        replies = [
            asyncio.run(self._ask("just chatting about my day", llm=llm))
            for _ in range(12)
        ]
        nudges = sum(r.count(pipeline.CHAT_CITY_NUDGE) for r in replies)
        self.assertEqual(nudges, 2, "expected ~once per 5 turns in 12 turns")
        self.assertTrue(all(r.count(pipeline.CHAT_CITY_NUDGE) <= 1 for r in replies))
        for reply in replies[:5]:
            self.assertNotIn(pipeline.CHAT_CITY_NUDGE, reply)
        for reply in replies:
            self.assertTrue(reply.startswith("Remy"))

    def test_complaint_gets_plain_ack_then_normal_chat(self) -> None:
        calls: list[str] = []
        base = make_chat_llm("Remy · Here's a fresh idea: take a short walk.")
        asyncio.run(self._ask("just chatting", llm=base, extract_llm=make_chat_llm()))

        def spy_llm() -> dict:
            calls.append("llm")
            return base()

        reply = asyncio.run(self._ask(
            "why do you keep sending the same thing", llm=spy_llm,
            extract_llm=make_chat_llm(),
        ))
        self.assertTrue(reply.startswith("Remy"))
        self.assertRegex(reply.splitlines()[0].lower(), r"fair|sorry|understand")
        self.assertIn("Here's a fresh idea: take a short walk.", reply)
        self.assertGreaterEqual(len(calls), 1)
        self.assertNotIn("city", reply.lower())

    def test_topic_mention_runs_tavily_and_reply_has_link(self) -> None:
        reply = asyncio.run(self._ask(
            "I love F1 racing, any news?",
            llm=make_chat_llm("Remy · The F1 season is heating up."),
            extract_llm=make_chat_llm(),
        ))
        self.assertTrue(fake_tavily.calls, "topic mention must trigger Tavily")
        self.assertIn("f1 racing", fake_tavily.calls[0]["query"].lower())
        self.assertIn("https://example.com/market", reply)
        self.assertTrue(reply.startswith("Remy"))
        # The link must sit above the real badge.
        self.assertTrue(reply.strip().splitlines()[-1].startswith("_Nebius · "))

    def test_stored_interest_and_whats_new_runs_tavily(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="interest", subject="f1", value="F1 racing")
        reply = asyncio.run(self._ask(
            "what's new?", llm=make_chat_llm("Remy · Here's the latest."),
            extract_llm=make_chat_llm(),
        ))
        self.assertTrue(fake_tavily.calls, "stored interest + news ask must search")
        self.assertIn("f1 racing", fake_tavily.calls[0]["query"].lower())
        self.assertIn("https://example.com/market", reply)

    def test_chat_llm_timeout_falls_back_fast_with_remy_header(self) -> None:
        started = time.perf_counter()
        reply = asyncio.run(self._ask(
            "just talk to me", llm=fake_llm_timeout,
            extract_llm=make_chat_llm(),
        ))
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 15.0)
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("fallback", reply)
        self.assertIn("no live model response", reply)
        self.assertIn(pipeline.CHAT_SAMPLE_HINT, reply)

    def test_chat_prompt_has_hard_rules(self) -> None:
        prompt = pipeline.CHAT_SYSTEM_PROMPT.lower()
        for needle in ("medical", "veterinary", "mental-health",
                       "never claim live weather"):
            self.assertIn(needle, prompt)


class LocationGuessTests(RemyTestBase):
    """fix4: inferred cities are pending, asked once, and only saved on yes."""

    def _seed_guess(self, city: str = "Lisbon", home: bool = False) -> None:
        asyncio.run(self._ask(
            "I spent the morning wandering Alfama, the hills are steep",
            llm=make_chat_llm("Remy · That sounds lovely."),
            extract_llm=make_extract_llm(city=city, reason="mentioned Alfama", home=home),
        ))

    def test_inferred_guess_is_pending_and_never_used_for_weather(self) -> None:
        self._seed_guess()
        uid = self.store.uid_for(SENDER)
        guess = self.store.get_location_guess(uid)
        self.assertIsNotNone(guess)
        self.assertEqual(guess["city"], "Lisbon")
        self.assertEqual(guess["state"], "pending")
        facts = self.store.all_facts(uid)
        self.assertEqual([f for f in facts if f["kind"].endswith("_city")], [])
        self.assertEqual(fake_tavily.calls, [])
        # A weather ask on the next turn must NOT use the unconfirmed guess.
        reply = asyncio.run(self._ask(
            "what's the weather like?",
            llm=make_chat_llm("Remy · I need a city for live weather."),
            extract_llm=make_chat_llm(),
        ))
        self.assertNotIn("Daily brief for Lisbon", reply)
        self.assertIn("Sounds like you might be in Lisbon — want me to use that for weather? (yes/no)", reply)
        guess = self.store.get_location_guess(uid)
        self.assertEqual(guess["state"], "asked")

    def test_guess_asked_once_then_dropped_if_ignored(self) -> None:
        self._seed_guess()
        uid = self.store.uid_for(SENDER)
        ask_line = "Sounds like you might be in Lisbon — want me to use that for weather? (yes/no)"
        asked = asyncio.run(self._ask(
            "what should I do this afternoon?",
            llm=make_chat_llm("Remy · A slow walk sounds nice."),
            extract_llm=make_chat_llm(),
        ))
        self.assertEqual(asked.count(ask_line), 1)
        self.assertEqual(self.store.get_location_guess(uid)["state"], "asked")

        ignored = asyncio.run(self._ask(
            "maybe later", llm=make_chat_llm("Remy · No rush."),
            extract_llm=make_chat_llm(),
        ))
        self.assertNotIn(ask_line, ignored)
        self.assertIsNone(self.store.get_location_guess(uid))
        facts = self.store.all_facts(uid)
        self.assertEqual([f for f in facts if f["kind"].endswith("_city")], [])

    def test_yes_saves_current_city_and_offers_brief(self) -> None:
        self._seed_guess(home=False)
        uid = self.store.uid_for(SENDER)
        asyncio.run(self._ask(
            "so what now?", llm=make_chat_llm(), extract_llm=make_chat_llm()
        ))
        reply = asyncio.run(self._ask(
            "yes", llm=make_chat_llm(), extract_llm=make_chat_llm()
        ))
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("saved", reply.lower())
        self.assertIn("Lisbon", reply)
        self.assertIn("brief", reply.lower())
        kinds = {f["kind"]: f["value"] for f in self.store.all_facts(uid)}
        self.assertEqual(kinds.get("current_city"), "Lisbon")
        self.assertNotIn("home_city", kinds)
        self.assertIsNone(self.store.get_location_guess(uid))
        # Never asked again on later turns.
        later = asyncio.run(self._ask(
            "what should I watch out for today?",
            llm=make_chat_llm(), extract_llm=make_chat_llm(),
        ))
        self.assertNotIn("want me to use that for weather", later)

    def test_home_statement_guess_saves_home_city_on_yes(self) -> None:
        self._seed_guess(home=True)
        uid = self.store.uid_for(SENDER)
        asyncio.run(self._ask(
            "so what now?", llm=make_chat_llm(), extract_llm=make_chat_llm()
        ))
        asyncio.run(self._ask("yes", llm=make_chat_llm(), extract_llm=make_chat_llm()))
        kinds = {f["kind"]: f["value"] for f in self.store.all_facts(uid)}
        self.assertEqual(kinds.get("home_city"), "Lisbon")
        self.assertNotIn("current_city", kinds)

    def test_no_remembers_decline_and_never_asks_again(self) -> None:
        self._seed_guess()
        uid = self.store.uid_for(SENDER)
        asyncio.run(self._ask(
            "so what now?", llm=make_chat_llm(), extract_llm=make_chat_llm()
        ))
        denied = asyncio.run(self._ask(
            "no", llm=make_chat_llm(), extract_llm=make_chat_llm()
        ))
        self.assertTrue(denied.startswith("Remy"))
        self.assertIn("no problem", denied.lower())
        self.assertTrue(self.store.is_city_declined(uid, "Lisbon"))
        facts = self.store.all_facts(uid)
        self.assertEqual([f for f in facts if f["kind"].endswith("_city")], [])

        # Even if the extractor proposes Lisbon again, it is never re-asked.
        later = asyncio.run(self._ask(
            "I'm still thinking about Alfama",
            llm=make_chat_llm("Remy · Lovely memory."),
            extract_llm=make_extract_llm(city="Lisbon"),
        ))
        self.assertNotIn("want me to use that for weather", later)
        self.assertIsNone(self.store.get_location_guess(uid))
        facts = self.store.all_facts(uid)
        self.assertEqual([f for f in facts if f["kind"].endswith("_city")], [])


class FallbackTests(RemyTestBase):
    def test_llm_timeout_returns_template_brief_with_fallback_badge(self) -> None:
        started = time.perf_counter()
        reply = asyncio.run(self._ask("I'm in Singapore, brief me", llm=fake_llm_timeout))
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 15.0, "fallback must stay inside the SLA")
        self.assertTrue(reply.splitlines()[0].startswith("Remy"))
        self.assertIn("Weather", reply)
        self.assertIn("fallback", reply)
        self.assertIn("no live model response", reply)

    def test_sla_guard_fires_with_useful_fallback(self) -> None:
        async def slow(_text: str) -> dict:
            await asyncio.sleep(5)
            return {"reply": "too late"}

        started = time.perf_counter()
        reply = asyncio.run(
            agent.handle_user_query("I'm in Singapore", sender=SENDER, sla_seconds=0.1,
                                    worker=slow, track_usage=False, memory=None)
        )
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 1.0)
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("fallback", reply)

    def test_llm_error_never_raises(self) -> None:
        async def boom(*_a, **_k):
            raise RuntimeError("nebius down")

        with patch.object(pipeline, "complete", boom):
            reply = asyncio.run(
                agent.handle_user_query("I'm in Singapore", sender=SENDER,
                                        track_usage=False, memory=None)
            )
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("fallback", reply)


class AckTests(RemyTestBase):
    def test_ack_sent_immediately_on_chat_message(self) -> None:
        """The handler must send ChatAcknowledgement before doing any work."""
        sent: list[object] = []
        order: list[str] = []

        class FakeCtx:
            logger = SimpleNamespace(info=lambda *a, **k: None,
                                     debug=lambda *a, **k: None,
                                     warning=lambda *a, **k: None,
                                     error=lambda *a, **k: None)

            async def send(self, _to: str, msg: object) -> None:
                order.append(type(msg).__name__)
                sent.append(msg)

        captured = {}

        class FakeProto:
            def on_message(self, _type: object):
                def deco(fn):
                    captured[fn.__name__ + "_" + getattr(_type, "__name__", "x")] = fn
                    return fn

                return deco

        class FakeAgent:
            name = "Remy"
            address = "agent1qfakestubaddress"

            def include(self, *_a, **_k) -> None:
                return None

            def run(self) -> None:
                return None

        import uagents
        import uagents_core.contrib.protocols.chat as chatmod

        with patch.object(uagents, "Agent", lambda **_: FakeAgent()), \
             patch.object(uagents, "Context", FakeCtx), \
             patch.object(uagents, "Protocol", lambda **_: FakeProto()), \
             patch.object(agent, "handle_user_query", self._echo_handler):
            agent.create_uagent()

        handler = None
        for key, fn in captured.items():
            if key.startswith("on_chat_message"):
                handler = fn
        self.assertIsNotNone(handler, f"chat handler not registered: {list(captured)}")

        msg = chatmod.ChatMessage(
            timestamp=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
            msg_id=__import__("uuid").uuid4(),
            content=[chatmod.TextContent(type="text", text="help")],
        )
        asyncio.run(handler(FakeCtx(), SENDER, msg))
        self.assertGreaterEqual(len(order), 2, "expected ack then reply")
        self.assertEqual(order[0], "ChatAcknowledgement")
        self.assertIn("ChatMessage", order[1:])

    async def _echo_handler(self, text: str, **_: object) -> str:
        return "Remy · test reply"


class MemoryTests(RemyTestBase):
    def test_remember_recall_forget_roundtrip(self) -> None:
        asyncio.run(self._ask("remember that I'm allergic to peanuts"))
        uid = self.store.uid_for(SENDER)
        facts = self.store.all_facts(uid)
        self.assertTrue(any("peanut" in f["value"].lower() for f in facts), facts)

        recall = asyncio.run(self._ask("what do you remember about me"))
        self.assertTrue(recall.startswith("Remy"))
        self.assertIn("peanut", recall.lower())
        self.assertIn("forget <number>", recall)

        forget = asyncio.run(self._ask("forget 1"))
        self.assertTrue(forget.startswith("Remy"))
        self.assertIn("deleted", forget.lower())
        self.assertEqual(len(self.store.all_facts(uid)), len(facts) - 1)

    def test_recall_on_empty_memory(self) -> None:
        reply = asyncio.run(self._ask("what do you remember about me"))
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("nothing stored", reply.lower())

    def test_forget_everything(self) -> None:
        asyncio.run(self._ask("remember that I'm allergic to pollen"))
        asyncio.run(self._ask("forget everything"))
        self.assertEqual(self.store.all_facts(self.store.uid_for(SENDER)), [])

    def test_used_from_memory_section_numbered(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="home_city", subject="home_city", value="Singapore")
        self.store.upsert_fact(uid, kind="allergy_health", subject="pollen",
                               value="allergic to pollen")
        reply = asyncio.run(self._ask("what should I watch out for today?"))
        self.assertIn("***Used from memory***", reply)
        self.assertRegex(reply, r"1\) .*")

    def test_plan_expires_day_after(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="plan", subject="old", value="old plan",
                               date_str="2020-01-01")
        self.store.purge_expired()
        self.assertFalse(any(f["kind"] == "plan" for f in self.store.all_facts(uid)))

    def test_same_kind_and_subject_overwrites(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="home_city", subject="home_city", value="Singapore")
        self.store.upsert_fact(uid, kind="home_city", subject="home_city", value="Tokyo")
        values = [f["value"] for f in self.store.all_facts(uid) if f["kind"] == "home_city"]
        self.assertEqual(values, ["Tokyo"])

    def test_plural_and_singular_subject_do_not_duplicate(self) -> None:
        # Rule writer says "peanuts", the LLM extractor says "peanut": one fact.
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="allergy_health", subject="peanuts",
                               value="allergic to peanuts")
        self.store.upsert_fact(uid, kind="allergy_health", subject="peanut",
                               value="allergic to peanuts")
        allergies = [f for f in self.store.all_facts(uid) if f["kind"] == "allergy_health"]
        self.assertEqual(len(allergies), 1)
        self.assertEqual(memory._norm_subject("peanuts"), memory._norm_subject("peanut"))
        # Plural folding is conservative: real endings are left intact.
        self.assertEqual(memory._norm_subject("allergies"), "allergy")
        for word in ("status", "analysis", "class"):
            self.assertEqual(memory._norm_subject(word), word)

    def test_extraction_drops_invalid_json_and_bad_kinds(self) -> None:
        self.assertEqual(memory.parse_extraction("not json"), {"upsert": [], "delete": []})
        parsed = memory.parse_extraction(
            '{"upsert":[{"kind":"bogus","subject":"x","value":"y"},'
            '{"kind":"interest","subject":"llm","value":"open models"}],"delete":[]}'
        )
        self.assertEqual(len(parsed["upsert"]), 1)
        self.assertEqual(parsed["upsert"][0]["kind"], "interest")

    def test_no_raw_sender_in_db(self) -> None:
        asyncio.run(self._ask("remember that I'm allergic to peanuts and I live in Singapore"))
        asyncio.run(self._ask("I'm in Singapore with my corgi Mochi, brief me"))
        raw = (self.dir / "memory.db").read_bytes()
        self.assertNotIn(SENDER.encode(), raw)
        for suffix in ("-wal", "-shm"):
            extra = self.dir / f"memory.db{suffix}"
            if extra.exists():
                self.assertNotIn(SENDER.encode(), extra.read_bytes())
        # And the uid that IS stored is the HMAC, not the address.
        uid = self.store.uid_for(SENDER)
        self.assertRegex(uid, r"^[0-9a-f]{32}$")
        self.assertNotEqual(uid, SENDER)


class PetTests(RemyTestBase):
    def _pet_messages(self, reply: str) -> list[str]:
        return [ln for ln in reply.splitlines() if "Want me to remember" in ln]

    def test_pet_asked_once_then_declined_and_never_again(self) -> None:
        first = asyncio.run(self._ask("I'm in Singapore with my corgi Mochi, brief me"))
        self.assertEqual(len(self._pet_messages(first)), 1, first)
        self.assertIn("Mochi", first)

        # Pet must be pending, not an active record yet.
        uid = self.store.uid_for(SENDER)
        pets = self.store.get_pets(uid)
        self.assertEqual([p["state"] for p in pets], ["pending"])

        # Ignoring it: no second ask.
        second = asyncio.run(self._ask("I'm in Singapore, what about tomorrow?"))
        self.assertEqual(self._pet_messages(second), [])

        decline = asyncio.run(self._ask("no"))
        self.assertIn("no problem", decline.lower())

        third = asyncio.run(self._ask("I'm in Singapore, brief me again"))
        self.assertEqual(self._pet_messages(third), [], "must not ask twice")
        self.assertEqual(
            [p["state"] for p in self.store.get_pets(uid)], ["declined"]
        )

    def test_pet_yes_creates_record_and_due_items(self) -> None:
        asyncio.run(self._ask("I'm in Singapore with my corgi Mochi, brief me"))
        ok = asyncio.run(self._ask("yes please"))
        self.assertTrue(ok.startswith("Remy"))
        uid = self.store.uid_for(SENDER)
        pets = self.store.get_pets(uid)
        self.assertEqual([p["state"] for p in pets], ["active"])
        # Due dates are computed in code from last_date + interval_days.
        self.store.add_pet_event(pets[0]["id"], type="deworming",
                                 last_date="2026-12-10", interval_days=90)
        self.store.add_pet_event(pets[0]["id"], type="vaccine",
                                 last_date="2026-12-01", interval_days=365)
        due = self.store.pet_events_due(pets[0]["id"], within_days=7)
        self.assertEqual([d["type"] for d in due], [])

    def test_no_pet_ask_without_a_pet(self) -> None:
        reply = asyncio.run(self._ask("I'm in Singapore, brief me"))
        self.assertEqual(self._pet_messages(reply), [])


class TelemetryTests(RemyTestBase):
    def test_payload_shape_channel_fetch_and_hashed_id(self) -> None:
        asyncio.run(
            agent.handle_user_query("help", sender=SENDER, track_usage=True, memory=None)
        )
        # The ping runs in an executor; give it a moment.
        for _ in range(50):
            if self.telemetry.calls:
                break
            time.sleep(0.05)
        self.assertEqual(len(self.telemetry.calls), 1)
        call = self.telemetry.calls[0]
        self.assertEqual(call["body"]["channel"], "fetch")
        self.assertEqual(call["body"]["project_id"], "proj_remy_smoke")
        self.assertRegex(call["body"]["hashed_person_id"], r"^u_[0-9a-f]{24}$")
        self.assertNotIn(SENDER, call["raw"])
        self.assertEqual(call["ingest_key"], "test-ingest-key")

    def test_empty_session_frames_skip_telemetry(self) -> None:
        frames = [
            SimpleNamespace(type="start-session"),
            SimpleNamespace(type="text", text="   "),
        ]
        self.assertEqual(agent.extract_user_text(frames), "")
        reply = asyncio.run(
            agent.handle_user_query("   ", sender=SENDER, track_usage=True, memory=None)
        )
        self.assertEqual(reply, "")
        time.sleep(0.2)
        self.assertEqual(self.telemetry.calls, [])

    def test_telemetry_never_raises(self) -> None:
        with patch("urllib.request.urlopen", side_effect=OSError("unreachable")) as req:
            fetch_users_ping._post_ping(SENDER)
        req.assert_called_once()


class FreshnessTests(unittest.TestCase):
    """Hark's v1 feedback #1: no May/July events in a December brief."""

    TODAY = date(2026, 12, 13)

    def setUp(self) -> None:
        fake_tavily.calls.clear()
        self._patches = [
            patch("pipeline.geocode_city", fake_geocode),
            patch("pipeline.fetch_weather", fake_weather),
            patch("pipeline.tavily_search", fake_tavily),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in self._patches:
            patcher.stop()

    def test_stale_detection_examples(self) -> None:
        stale = [
            "Sakura festival May 2026",
            "Weekend guide: July 2026",
            "Event on 12 July 2026",
            "WEEKEND MAY 2026 round-up",
            "Last year's lantern parade",
            "2025 highlights reel",
        ]
        for title in stale:
            self.assertTrue(freshness.is_stale({"title": title}, today=self.TODAY), title)
        fresh = [
            "Best things to do in Singapore this week",
            "13 Dec 2026: Christmas Wonderland opens",
            "Happening Sat 20 Dec 2026",
            "December 13, 2026 meetup",
            "CNA: mpox cases rise",  # undated -> kept; the prompt handles noise
        ]
        for title in fresh:
            self.assertFalse(freshness.is_stale({"title": title}, today=self.TODAY), title)

    def test_stale_in_url(self) -> None:
        self.assertTrue(freshness.is_stale(
            {"url": "https://example.com/2026/05/event"}, today=self.TODAY))
        self.assertFalse(freshness.is_stale(
            {"url": "https://example.com/2026/12/20"}, today=self.TODAY))

    def test_query_names_current_month_and_year(self) -> None:
        collected = asyncio.run(pipeline._collect(
            "Singapore", [], False, [], today=self.TODAY))
        self.assertIn("December 2026", collected["nearby_query"])
        self.assertIn("December 2026", collected["topic_query"])
        # Tavily freshness: last ~14 days for events, recent for news.
        calls = fake_tavily.calls[-2:]
        nearby_call = next(c for c in calls if "things to do" in c["query"])
        self.assertEqual(nearby_call["days"], freshness.NEARBY_FRESH_DAYS)
        self.assertEqual(nearby_call["time_range"], freshness.NEARBY_TIME_RANGE)
        self.assertLessEqual(freshness.NEARBY_FRESH_DAYS, 14)

    def test_prompt_tells_llm_to_drop_past_items(self) -> None:
        data = {
            "place": {"ok": True, "name": "Singapore", "country": "Singapore"},
            "weather": {"ok": False},
            "nearby": {"ok": True, "items": []},
            "topics": {"ok": True, "items": []},
            "topic_mode": "local",
            "month_year": "December 2026",
        }
        prompt = pipeline.build_brief_user_prompt(
            "brief me", data, city="Singapore", today=self.TODAY)
        self.assertIn("clearly dated before today", prompt)
        self.assertIn("Sun 13 Dec 2026", prompt)
        self.assertIn("none current", prompt)

    def test_stale_items_never_reach_the_llm(self) -> None:
        stale_items = [
            {"title": "Singapore Food Festival July 2026", "url": "https://example.com/old1",
             "snippet": "July 2026"},
            {"title": "Sakura matsuri May 2026", "url": "https://example.com/old2",
             "snippet": "May 2026"},
        ]

        async def stale_tavily(query: str, **_: object) -> dict:
            return {"ok": True, "query": query, "items": list(stale_items), "latency_ms": 10}

        seen: dict[str, str] = {}

        async def capture_complete(messages, **_: object) -> dict:
            seen["prompt"] = messages[0]["content"]
            return fake_llm_ok()

        with patch("pipeline.tavily_search", stale_tavily), \
             patch.object(pipeline, "complete", capture_complete):
            result = asyncio.run(pipeline.handle_brief(
                "I'm in Singapore, brief me", today=self.TODAY))
        self.assertNotIn("example.com/old1", seen["prompt"])
        self.assertNotIn("example.com/old2", seen["prompt"])
        self.assertEqual(result["data"]["nearby"]["dropped_stale"], 2)

    def test_template_says_nothing_current_instead_of_old_events(self) -> None:
        data = {
            "place": {"ok": True, "name": "Singapore"},
            "weather": {"ok": False},
            "nearby": {"ok": True, "items": [], "dropped_stale": 3},
            "topics": {"ok": True, "items": [], "dropped_stale": 1},
            "topic_mode": "local",
        }
        body = pipeline.build_template_brief(city="Singapore", today=self.TODAY, data=data)
        self.assertIn("nothing current nearby this week", body.lower())

    def test_unsourced_bullet_is_dropped(self) -> None:
        # A model bullet that matches no supplied result = an invented/old event.
        data = {
            "nearby": {"ok": True, "items": [
                {"title": "Christmas Market at the Bay", "url": "https://example.com/market"}]},
            "topics": {"ok": False, "items": []},
        }
        body = (
            "Remy · Daily brief for Singapore, Sun 13 Dec\n"
            "***Nearby***\n"
            "- Christmas Market at the Bay\n"
            "- Sakura festival in July\n"
        )
        fixed = pipeline._restore_links(body, data)
        self.assertIn("https://example.com/market", fixed)
        self.assertNotIn("Sakura festival", fixed)


class TopicsLabelTests(RemyTestBase):
    """Hark's v1 feedback #2: 'Your topics' only when interests are saved."""

    def test_no_interests_uses_today_in_city_and_invites_topics(self) -> None:
        reply = asyncio.run(self._ask("I'm in Singapore, brief me", llm=fake_llm_timeout))
        self.assertIn("***Today in Singapore***", reply)
        self.assertNotIn("Your topics", reply)
        self.assertIn("topics you follow", reply.lower())

    def test_local_query_avoids_alarm_topics(self) -> None:
        fake_tavily.calls.clear()
        asyncio.run(self._ask("I'm in Singapore, brief me", llm=fake_llm_timeout))
        # nearby + topics are the only two searches; take the topics one.
        news = [c for c in fake_tavily.calls if c is not fake_tavily.calls[0]]
        self.assertEqual(len(news), 1)
        query = news[0]["query"].lower()
        self.assertIn("mrt bus service changes", query)
        self.assertIn("new shop openings", query)
        self.assertIn(date.today().strftime("%B %Y").lower(), query)
        # Not the old catch-all, and not phrased like the nearby query.
        self.assertNotIn("local news this week", query)
        self.assertNotIn("things to do in", query)
        self.assertNotIn("mpox", query)

    def test_topic_results_never_duplicate_nearby_links(self) -> None:
        shared = {"title": "Same link", "url": "https://example.com/shared",
                  "snippet": "appears in both searches"}

        async def dup_tavily(query: str, **_: object) -> dict:
            return {"ok": True, "query": query, "items": [dict(shared)], "latency_ms": 5}

        with patch("pipeline.tavily_search", dup_tavily):
            data = asyncio.run(pipeline._collect(
                "Singapore", [], False, [], today=date(2026, 12, 13)))
        self.assertEqual([i["url"] for i in data["nearby"]["items"]],
                         ["https://example.com/shared"])
        self.assertEqual(data["topics"]["items"], [])

    def test_llm_label_is_overridden_when_no_interests(self) -> None:
        reply = asyncio.run(self._ask("I'm in Singapore, brief me"))  # LLM says "Your topics:"
        self.assertNotIn("Your topics", reply)
        self.assertIn("***Today in Singapore***", reply)
        self.assertIn("topics you follow", reply.lower())

    def test_saved_interest_keeps_your_topics_label(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="home_city", subject="home_city", value="Singapore")
        self.store.upsert_fact(uid, kind="interest", subject="f1", value="F1 racing")
        reply = asyncio.run(self._ask("brief me", llm=fake_llm_timeout))
        self.assertIn("***Your topics***", reply)
        self.assertNotIn("Today in", reply)
        self.assertNotIn("topics you follow", reply.lower())

    def test_interest_query_is_used_for_news(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="home_city", subject="home_city", value="Singapore")
        self.store.upsert_fact(uid, kind="interest", subject="f1", value="F1 racing")
        fake_tavily.calls.clear()
        asyncio.run(self._ask("brief me", llm=fake_llm_timeout))
        news = [c for c in fake_tavily.calls if c["topic"] == "news"]
        self.assertEqual(len(news), 1)
        self.assertIn("F1", news[0]["query"])

    def test_local_mode_skips_disease_writing(self) -> None:
        # The prompt must steer the model away from case counts in local mode.
        data = {
            "place": {"ok": True, "name": "Singapore", "country": "Singapore"},
            "weather": {"ok": False},
            "nearby": {"ok": True, "items": []},
            "topics": {"ok": True, "items": []},
            "topic_mode": "local",
            "month_year": "December 2026",
        }
        prompt = pipeline.build_brief_user_prompt(
            "brief me", data, city="Singapore", today=date(2026, 12, 13))
        self.assertIn("***Today in Singapore***", prompt)
        self.assertIn("Skip crime, disease", prompt)
        self.assertIn("topics you follow", prompt)


# --------------------------------------------------------------------------
# Inbound parsing + city priority (live bug, ASI:One 2026-12-14 13:34 CST)
# --------------------------------------------------------------------------
LA_TAIL = "\nUser location: Los Angeles, California"


def ask_sync(test: "RemyTestBase", text: str, **kwargs) -> str:
    return asyncio.run(test._ask(text, **kwargs))


class InboundParseTests(unittest.TestCase):
    """Robustness of the splitter against the patterns ASI:One is assumed to use."""

    def check(self, raw: str, user: str, city: str) -> None:
        parsed = inbound.parse_inbound(raw)
        self.assertEqual(parsed.user_text, user, raw)
        self.assertEqual(parsed.platform_city, city, raw)

    def test_mention_is_stripped(self) -> None:
        self.check("@remy-brief I'm in Singapore", "I'm in Singapore", "")
        self.check("@Remy what's today like?", "what's today like?", "")
        self.check("@remy_brief help", "help", "")

    def test_user_location_line(self) -> None:
        self.check("@remy-brief I'm in Singapore" + LA_TAIL, "I'm in Singapore", "Los Angeles")
        self.check("I'm in Singapore\nLocation: Los Angeles, United States",
                   "I'm in Singapore", "Los Angeles")

    def test_inline_bracketed_context(self) -> None:
        self.check(
            "@remy-brief I'm in Singapore [Context: User location: Los Angeles, "
            "United States | Timezone: America/Los_Angeles]",
            "I'm in Singapore",
            "Los Angeles",
        )

    def test_context_json(self) -> None:
        self.check(
            '@remy-brief brief me\nContext: {"location": "Los Angeles", "lat": 34.05}',
            "brief me",
            "Los Angeles",
        )
        self.check(
            'hello\n```json\n{"user": {"city": "Los Angeles"}}\n```',
            "hello",
            "Los Angeles",
        )
        # A JSON blob with no location key is not metadata: leave it alone.
        self.check('I said {"count": 2}', 'I said {"count": 2}', "")

    def test_footer_bracket_and_wrapper_forms(self) -> None:
        self.check("> Your location: Los Angeles, California (approximate, from IP)",
                   "", "Los Angeles")
        self.check(
            "brief me\nThe following user context is provided for you:\n"
            "City: Los Angeles\nTimezone: America/Los_Angeles",
            "brief me",
            "Los Angeles",
        )

    def test_unknown_location_is_not_a_city(self) -> None:
        self.check("brief me\nUser location: unknown", "brief me", "")
        self.check("brief me\nUser location: 34.05, -118.24", "brief me", "")

    def test_plain_text_is_untouched(self) -> None:
        for text in (
            "what should I watch out for today?",
            "I'm in Singapore with my corgi Mochi",
            "You are in Singapore, right?",
            "你好，我在新加坡",
        ):
            self.check(text, text, "")

    def test_debug_log_is_off_by_default_and_text_never_logged(self) -> None:
        parsed = inbound.parse_inbound("hi" + LA_TAIL)
        with patch.dict(os.environ, {"REMY_DEBUG_INBOUND": ""}):
            with self.assertNoLogs("remy.inbound", level="DEBUG"):
                inbound.log_inbound("hi" + LA_TAIL, parsed)
        with patch.dict(os.environ, {"REMY_DEBUG_INBOUND": "1"}):
            with self.assertLogs("remy.inbound", level="DEBUG") as captured:
                inbound.log_inbound("hi" + LA_TAIL, parsed)
        joined = "\n".join(captured.output)
        self.assertIn("platform_city='Los'", joined)
        # Privacy: no message text and no full city in the log line.
        self.assertNotIn("Los Angeles", joined)
        self.assertNotIn(LA_TAIL.strip(), joined)


class CityPriorityTests(RemyTestBase):
    def test_platform_location_used_with_soft_line_and_never_saved(self) -> None:
        reply = ask_sync(self, "@remy-brief what's today like?" + LA_TAIL)
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("Daily brief for Los Angeles", reply)
        self.assertIn("Using Los Angeles from your ASI:One location", reply)
        # The soft line sits at the end, just above the badge.
        lines = [ln for ln in reply.strip().splitlines() if ln.strip()]
        self.assertIn("ASI:One location", lines[-2])
        self.assertIn("_Nebius · ", lines[-1])
        # Never memory: no home_city, no current_city, nothing from platform,
        # and no inferred location guess either.
        uid = self.store.uid_for(SENDER)
        facts = self.store.all_facts(uid)
        self.assertEqual([f for f in facts if f["kind"].endswith("_city")], [])
        self.assertIsNone(self.store.get_location_guess(uid))

    def test_user_stated_city_beats_memory_and_platform(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="home_city", subject="home_city", value="Tokyo")
        reply = ask_sync(self, "@remy-brief I'm in Singapore" + LA_TAIL)
        self.assertIn("Daily brief for Singapore", reply)
        self.assertNotIn("Los Angeles", reply)
        self.assertNotIn("Tokyo", reply)
        self.assertNotIn("ASI:One location", reply, "no soft line for a user-stated city")
        # "I'm in X" is a current location, not a home city.
        kinds = {f["kind"]: f["value"] for f in self.store.all_facts(uid)}
        self.assertEqual(kinds.get("home_city"), "Tokyo")
        self.assertEqual(kinds.get("current_city"), "Singapore")

    def test_user_home_statement_updates_home_city(self) -> None:
        uid = self.store.uid_for(SENDER)
        ask_sync(self, "@remy-brief I live in Singapore" + LA_TAIL)
        kinds = {f["kind"]: f["value"] for f in self.store.all_facts(uid)}
        self.assertEqual(kinds.get("home_city"), "Singapore")
        self.assertNotIn("Los Angeles", " ".join(kinds.values()))

    def test_remembered_city_beats_platform_location(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="home_city", subject="home_city", value="Singapore")
        reply = ask_sync(self, "@remy-brief what's today like?" + LA_TAIL)
        self.assertIn("Daily brief for Singapore", reply)
        self.assertNotIn("ASI:One location", reply)

    def test_no_city_anywhere_gets_chat_for_a_new_user(self) -> None:
        reply = ask_sync(self, "@remy-brief what should I watch out for today?",
                         llm=make_chat_llm())
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn('Say "what do you do" to see a sample brief.', reply)
        self.assertNotIn("here's what a brief looks like", reply)
        self.assertNotIn("I need a city first", reply)
        self.assertEqual(self.store.all_facts(self.store.uid_for(SENDER)), [])

    def test_returning_user_without_city_gets_chat_not_the_short_ask(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="interest", subject="ai", value="AI news")
        # "returning" means they have spoken before (turns table).
        self.store.add_turn(uid, "intent=brief reply_chars=420")
        reply = ask_sync(self, "@remy-brief what should I watch out for today?",
                         llm=make_chat_llm())
        self.assertTrue(reply.startswith("Remy"))
        self.assertNotIn("here's what a brief looks like", reply)
        self.assertNotIn("which city", reply.lower())
        self.assertNotIn(pipeline.CHAT_CITY_NUDGE, reply)
        self.assertLess(len(reply), 900)

    def test_extractor_never_sees_platform_text(self) -> None:
        seen: list[str] = []

        async def capture(*args, **kwargs):
            return fake_llm_ok()

        orig = extract.extract_and_store

        async def spy(store, uid, user_text, reply_text):
            seen.append(user_text)
            return {"written": 0, "deleted": 0}

        with patch.object(agent, "_run_extraction", lambda queue: _run(queue, spy)):
            ask_sync(self, "@remy-brief I'm in Singapore" + LA_TAIL)
        self.assertEqual(seen, ["I'm in Singapore"], "platform text reached the extractor")

    def test_lone_platform_block_does_not_become_a_stored_city(self) -> None:
        """A turn that is ONLY platform metadata must not add a city fact."""
        reply = ask_sync(self, "@remy-brief" + LA_TAIL.replace("\n", " · "))
        self.assertTrue(reply.startswith("Remy"))
        facts = self.store.all_facts(self.store.uid_for(SENDER))
        self.assertEqual([f for f in facts if f["kind"].endswith("_city")], [], facts)

    def test_extraction_guard_drops_city_the_user_never_said(self) -> None:
        # The model echoes the city from the brief it just wrote (platform town).
        parsed = {
            "upsert": [
                {"kind": "current_city", "subject": "", "value": "Los Angeles"},
                {"kind": "home_city", "subject": "", "value": "Los Angeles"},
                {"kind": "current_city", "subject": "", "value": "Singapore"},
                {"kind": "home_city", "subject": "", "value": "Singapore, Singapore"},
                {"kind": "interest", "subject": "f1", "value": "F1 racing"},
            ],
            "delete": [],
        }
        kept = extract.drop_unstated_cities(parsed, "I'm in Singapore")
        kinds = [(i["kind"], i["value"]) for i in kept["upsert"]]
        self.assertIn(("current_city", "Singapore"), kinds)
        self.assertIn(("home_city", "Singapore, Singapore"), kinds)
        self.assertIn(("interest", "F1 racing"), kinds)
        self.assertNotIn(("current_city", "Los Angeles"), kinds)
        self.assertNotIn(("home_city", "Los Angeles"), kinds)

    def test_memory_line_is_compact_above_badge(self) -> None:
        uid = self.store.uid_for(SENDER)
        self.store.upsert_fact(uid, kind="home_city", subject="home_city", value="Singapore")
        self.store.upsert_fact(uid, kind="interest", subject="f1", value="F1 racing")
        reply = ask_sync(self, "what should I watch out for today?")
        lines = [ln for ln in reply.strip().splitlines() if ln.strip()]
        # v2: own small block directly above the badge, one compact line.
        self.assertEqual(lines[-3], "***Used from memory***")
        self.assertIn("1) home city: Singapore", lines[-2])
        self.assertIn("2) interest: F1 racing", lines[-2])
        self.assertTrue(lines[-1].startswith("_Nebius · "))


async def _run(queue, spy):
    for store, uid, user_text, reply in queue:
        await spy(store, uid, user_text, reply)


class WeekPlanTriggerTests(RemyTestBase):
    def test_explicit_asks_trigger_the_paid_add_on(self) -> None:
        for text in (
            "plan my week",
            "week plan",
            "week ahead plan",
            "Remy Plus",
            "upgrade",
            "plan my week in Singapore",
            "weekly outlook",
        ):
            self.assertEqual(intent.classify_intent(text), intent.INTENT_WEEK_PLAN, text)

    def test_normal_and_ambiguous_messages_stay_free_brief(self) -> None:
        for text in (
            "I'm in Singapore, what's up today?",
            "what does my week look like?",
            "upgrade my phone plan",
            "help",
            "remember that I live in Singapore",
        ):
            self.assertNotEqual(
                intent.classify_intent(text), intent.INTENT_WEEK_PLAN, text
            )

    def test_free_brief_has_no_payment_prompt(self) -> None:
        reply = asyncio.run(self._ask("I'm in Singapore, what's up today?"))
        self.assertTrue(reply.startswith("Remy"))
        self.assertIn("***Weather***", reply)
        self.assertNotIn("Remy Plus", reply)
        self.assertNotIn("testnet FET", reply)
        self.assertNotIn("RequestPayment", reply)

    def test_help_may_mention_remy_plus_but_brief_does_not(self) -> None:
        reply = asyncio.run(self._ask("help"))
        self.assertIn("plan my week", reply)
        self.assertIn("Remy Plus", reply)

    def test_request_payment_fields(self) -> None:
        req = payments.build_request_payment("fetch1agentwallet", "sess-42")
        self.assertIsInstance(req, payments.RequestPayment)
        self.assertEqual(len(req.accepted_funds), 1)
        funds = req.accepted_funds[0]
        self.assertEqual(funds.currency, "FET")
        self.assertEqual(funds.amount, "0.1")
        self.assertEqual(funds.payment_method, "fet_direct")
        self.assertEqual(req.recipient, "fetch1agentwallet")
        self.assertEqual(req.deadline_seconds, 300)
        self.assertEqual(req.reference, "sess-42")
        self.assertEqual(req.metadata["fet_network"], "stable-testnet")
        self.assertEqual(req.metadata["service"], "week_plan")

    def test_fixed_amount_env_override(self) -> None:
        with patch.dict(os.environ, {"FIXED_FET_AMOUNT": "0.25"}):
            self.assertEqual(payments.fixed_amount(), "0.25")
            req = payments.build_request_payment("fetch1agentwallet", "s")
            self.assertEqual(req.accepted_funds[0].amount, "0.25")

    def test_live_trigger_stores_session_and_sends_request_payment(self) -> None:
        ctx = FakePaymentCtx(session="sess-live-1")
        asyncio.run(
            agent.handle_week_plan_request(
                ctx,
                SENDER,
                "plan my week in Singapore",
                "plan my week in Singapore",
                wallet_address="fetch1agentwallet",
            )
        )
        types = ctx.types()
        self.assertEqual(types, ["ChatMessage", "RequestPayment"])
        request = ctx.sent[1][1]
        self.assertEqual(request.reference, "sess-live-1")
        self.assertEqual(request.recipient, "fetch1agentwallet")
        stored = payments.get_payment_store().get_request(
            self.store.uid_for(SENDER), "sess-live-1"
        )
        self.assertIsNotNone(stored)
        self.assertIn("Singapore", stored["user_text"])

    def test_trigger_without_city_never_asks_for_payment(self) -> None:
        ctx = FakePaymentCtx()
        asyncio.run(
            agent.handle_week_plan_request(
                ctx,
                SENDER,
                "plan my week",
                "plan my week",
                wallet_address="fetch1agentwallet",
            )
        )
        self.assertEqual(ctx.types(), ["ChatMessage"])
        self.assertIn("which city", ctx.sent[0][1].content[0].text.lower())
        self.assertIsNone(
            payments.get_payment_store().get_request(
                self.store.uid_for(SENDER), "sess-1"
            )
        )

    def test_trigger_disabled_on_mainnet_guard(self) -> None:
        ctx = FakePaymentCtx()
        with patch.dict(os.environ, {"FET_USE_TESTNET": "false"}):
            asyncio.run(
                agent.handle_week_plan_request(
                    ctx,
                    SENDER,
                    "plan my week in Singapore",
                    "plan my week in Singapore",
                    wallet_address="fetch1agentwallet",
                )
            )
        self.assertEqual(ctx.types(), ["ChatMessage"])
        self.assertIn("turned off", ctx.sent[0][1].content[0].text)


class PaymentVerificationTests(unittest.TestCase):
    RECIPIENT = "fetch1recipientagentwallet"
    BUYER = "fetch1buyerwallet"

    def _tx(self, *, recipient: str | None = None, sender: str | None = None,
            amount: str = "100000000000000000atestfet", ok: bool = True) -> object:
        return SimpleNamespace(
            is_successful=lambda: ok,
            code=0 if ok else 5,
            events={
                "transfer": {
                    "recipient": recipient if recipient is not None else self.RECIPIENT,
                    "sender": sender if sender is not None else self.BUYER,
                    "amount": amount,
                }
            },
        )

    def test_verification_success(self) -> None:
        with patch.object(payments, "_query_tx", return_value=self._tx()):
            self.assertTrue(
                payments._verify_fet_payment_blocking(
                    "ABC123", "0.1", self.BUYER, self.RECIPIENT
                )
            )

    def test_verification_fails_wrong_recipient_sender_amount_or_status(self) -> None:
        cases = [
            self._tx(recipient="fetch1someoneelse"),
            self._tx(sender="fetch1someoneelse"),
            self._tx(amount="1atestfet"),
            self._tx(ok=False),
        ]
        for tx in cases:
            with patch.object(payments, "_query_tx", return_value=tx):
                self.assertFalse(
                    payments._verify_fet_payment_blocking(
                        "ABC123", "0.1", self.BUYER, self.RECIPIENT
                    )
                )

    def test_mainnet_guard_never_queries_chain(self) -> None:
        with patch.dict(os.environ, {"FET_USE_TESTNET": "false"}), \
             patch.object(payments, "_query_tx", side_effect=AssertionError("queried")):
            self.assertFalse(payments.payment_enabled())
            self.assertFalse(
                payments._verify_fet_payment_blocking(
                    "ABC123", "0.1", self.BUYER, self.RECIPIENT
                )
            )
            self.assertIsNone(
                payments.create_payment_protocol(wallet_address=self.RECIPIENT)
            )


class FakePaymentCtx:
    def __init__(self, session: str = "sess-1") -> None:
        self.session = session
        self.sent: list[tuple[str, object]] = []
        self.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        )

    async def send(self, to: str, msg: object) -> None:
        self.sent.append((to, msg))

    def types(self) -> list[str]:
        return [type(msg).__name__ for _, msg in self.sent]


class PaymentHandlerTests(RemyTestBase):
    def _commit(self, *, tx: str = "TX-1", metadata: dict | None = None) -> object:
        return payments.CommitPayment(
            funds=payments.Funds(
                currency="FET", amount="0.1", payment_method="fet_direct"
            ),
            recipient="fetch1agentwallet",
            transaction_id=tx,
            reference="sess-1",
            metadata=metadata if metadata is not None else {
                "buyer_fet_wallet": "fetch1buyerwallet"
            },
        )

    def _store_with_request(self) -> tuple[payments.PaymentStore, str]:
        store = payments.PaymentStore(self.dir / "payments.db")
        uid = self.store.uid_for(SENDER)
        store.save_request(uid, "sess-1", "plan my week in Singapore", "0.1")
        return store, uid

    def test_payment_db_never_stores_the_raw_sender(self) -> None:
        store, _uid = self._store_with_request()
        raw = (self.dir / "payments.db").read_bytes()
        self.assertNotIn(SENDER.encode(), raw)
        self.assertIn(self.store.uid_for(SENDER).encode(), raw)

    def test_missing_buyer_wallet_cancels_without_verifying(self) -> None:
        store, _uid = self._store_with_request()
        ctx = FakePaymentCtx()
        verify = AsyncMock(return_value=True)
        with patch.object(payments, "verify_payment", verify):
            asyncio.run(
                payments.handle_commit_payment(
                    ctx,
                    SENDER,
                    self._commit(metadata={}),
                    memory=self.store,
                    payment_store=store,
                    agent_wallet_address="fetch1agentwallet",
                )
            )
        verify.assert_not_called()
        self.assertIn("CancelPayment", ctx.types())
        self.assertNotIn("CompletePayment", ctx.types())

    def test_verified_payment_completes_then_sends_week_plan(self) -> None:
        store, _uid = self._store_with_request()
        ctx = FakePaymentCtx()
        plans: list[dict] = []

        async def fake_plan(request, **_kwargs):
            plans.append(request)
            return "Remy Plus · test week plan"

        with patch.object(payments, "verify_payment", AsyncMock(return_value=True)):
            asyncio.run(
                payments.handle_commit_payment(
                    ctx,
                    SENDER,
                    self._commit(),
                    memory=self.store,
                    payment_store=store,
                    agent_wallet_address="fetch1agentwallet",
                    plan_builder=fake_plan,
                )
            )
        types = ctx.types()
        self.assertIn("CompletePayment", types)
        complete_at = types.index("CompletePayment")
        self.assertIn("ChatMessage", types[complete_at + 1:])
        self.assertEqual(len(plans), 1)
        self.assertIn("Singapore", plans[0]["user_text"])
        self.assertTrue(store.transaction_used("TX-1"))

    def test_failed_verification_cancels(self) -> None:
        store, _uid = self._store_with_request()
        ctx = FakePaymentCtx()
        with patch.object(payments, "verify_payment", AsyncMock(return_value=False)):
            asyncio.run(
                payments.handle_commit_payment(
                    ctx,
                    SENDER,
                    self._commit(),
                    memory=self.store,
                    payment_store=store,
                    agent_wallet_address="fetch1agentwallet",
                )
            )
        self.assertIn("CancelPayment", ctx.types())
        self.assertNotIn("CompletePayment", ctx.types())

    def test_one_transaction_unlocks_only_one_plan(self) -> None:
        store, _uid = self._store_with_request()
        plans: list[str] = []

        async def fake_plan(_request, **_kwargs):
            plans.append("sent")
            return "Remy Plus · test week plan"

        verify = AsyncMock(return_value=True)
        with patch.object(payments, "verify_payment", verify):
            for attempt in range(2):
                ctx = FakePaymentCtx()
                asyncio.run(
                    payments.handle_commit_payment(
                        ctx,
                        SENDER,
                        self._commit(),
                        memory=self.store,
                        payment_store=store,
                        agent_wallet_address="fetch1agentwallet",
                        plan_builder=fake_plan,
                    )
                )
                if attempt == 0:
                    self.assertIn("CompletePayment", ctx.types())
                else:
                    self.assertIn("CancelPayment", ctx.types())
                    self.assertNotIn("CompletePayment", ctx.types())
        self.assertEqual(len(plans), 1, "one tx must not generate two plans")
        self.assertEqual(verify.await_count, 1, "duplicate must not re-verify")

    def test_reject_payment_is_graceful_and_never_nags(self) -> None:
        store, _uid = self._store_with_request()
        ctx = FakePaymentCtx()
        asyncio.run(
            payments.handle_reject_payment(
                ctx,
                SENDER,
                payments.RejectPayment(reason="changed my mind"),
                memory=self.store,
                payment_store=store,
            )
        )
        self.assertEqual(ctx.types(), ["ChatMessage"])
        text = ctx.sent[0][1].content[0].text
        self.assertTrue(text.startswith("Remy"))
        self.assertIn("No problem", text)


class WeekPlanGeneratorTests(unittest.TestCase):
    def test_generator_builds_seven_days_weekend_and_pet_notes(self) -> None:
        today = date.today()
        hours = []
        days = []
        for offset in range(7):
            day = today + __import__("datetime").timedelta(days=offset)
            days.append(
                {
                    "date": day.isoformat(),
                    "temp_max": 31.0,
                    "temp_min": 26.0,
                    "precip_prob": 20.0,
                    "uv_max": 6.0,
                    "wind_max": 10.0,
                }
            )
            for hour in range(6, 23):
                hours.append(
                    {
                        "time": f"{day.isoformat()}T{hour:02d}:00",
                        "temp_c": 27.0,
                        "precip_prob": 10,
                        "uv": 3.0,
                        "wind_kmh": 5.0,
                    }
                )
        weather = {"ok": True, "hours": hours, "days": days}

        async def fake_week_complete(*_a, **_k):
            return fake_llm_timeout()

        with patch.object(week_plan, "geocode_city", fake_geocode), \
             patch.object(week_plan, "fetch_week_weather", AsyncMock(return_value=weather)), \
             patch.object(week_plan, "tavily_search", fake_tavily), \
             patch.object(week_plan, "complete", fake_week_complete):
            result = asyncio.run(
                week_plan.generate(
                    "plan my week in Singapore",
                    city_hint="Singapore",
                    pet_line="Mochi: deworming due in 2 days",
                    pet_known=True,
                    today=today,
                )
            )
        reply = result["reply"]
        self.assertTrue(reply.startswith("Remy Plus"))
        # v2: ***Days*** block with one "- <day>:" line per day.
        self.assertIn("***Days***", reply)
        self.assertEqual(reply.count(": 26.0–31.0°C"), 7)
        self.assertIn("best outdoors 07:00–09:00", reply)
        self.assertIn("***Weekend***", reply)
        self.assertIn("https://example.com/market", reply)
        self.assertIn("Mochi: deworming due in 2 days", reply)
        self.assertIn("fallback", reply)
        self.assertLess(result["elapsed_ms"], 20000)

    def test_no_city_does_not_build_or_charge(self) -> None:
        result = asyncio.run(week_plan.generate("plan my week"))
        self.assertIn("which city", result["reply"].lower())
        self.assertEqual(result["city"], "")


class IntentTests(unittest.TestCase):
    def test_classification(self) -> None:
        cases = {
            "what do you remember about me": "recall",
            "forget 2": "forget",
            "forget everything": "forget",
            "remember that I'm allergic to pollen": "remember",
            "help": "help",
            "what do you do?": "help",
            "你是做什么的": "help",
            "I'm in Singapore, what's up today?": "brief",
            "随便说点什么": "brief",
        }
        for text, expected in cases.items():
            self.assertEqual(intent.classify_intent(text), expected, text)

    def test_intro_phrasings_are_help(self) -> None:
        for text in (
            "hi",
            "hello?",
            "help",
            "what can you do?",
            "what do you do",
            "what do you do?",
            "What do you do??",
            "what are you?",
            "who are you",
            "what is remy",
            "what is this?",
            "how does this work",
            "tell me about yourself",
            "你是做什么的",
            "你是做什么的？",
            "你是谁",
            "你是谁?",
        ):
            self.assertEqual(intent.classify_intent(text), "help", text)
        # Real asks that merely start with an intro phrase stay briefs.
        for text in (
            "what do you do for my corgi Mochi?",
            "what is this weather like in Singapore",
            "who are you hiking with in Lisbon?",
        ):
            self.assertEqual(intent.classify_intent(text), "brief", text)

    def test_city_extraction(self) -> None:
        self.assertEqual(intent.extract_city("I'm in Singapore with my corgi"), "Singapore")
        self.assertEqual(intent.extract_city("I live in Tokyo"), "Tokyo")
        self.assertEqual(intent.extract_city("no city here"), "")

    def test_city_intent_splits_home_from_current(self) -> None:
        self.assertEqual(intent.extract_city_intent("I'm in Singapore"), ("Singapore", "current"))
        self.assertEqual(intent.extract_city_intent("I live in Tokyo"), ("Tokyo", "home"))
        self.assertEqual(intent.extract_city_intent("I'm based in Lisbon"), ("Lisbon", "home"))
        self.assertEqual(intent.extract_city_intent("我住在新加坡"), ("新加坡", "home"))
        self.assertEqual(intent.extract_city_intent("what's today like?"), ("", ""))

    def test_pet_name_extraction(self) -> None:
        self.assertEqual(intent.find_pet_names("my corgi Mochi is tired"), ["Mochi"])
        self.assertEqual(intent.find_pet_names("my dog is tired"), [])


class V2ReadabilityTests(unittest.TestCase):
    """v2 @yzj5378: blank line between blocks, short bold labels, "- " bullets."""

    BODY = (
        "Remy · Daily brief for Singapore, Sat 13 Dec\n"
        "***Weather***\n"
        "28-32C, rain after 2pm.\n"
        "***Nearby***\n"
        "- Pet fair at the Bay\n"
        "- Night cycling\n"
        "***Today***\n"
        "Tell me your interests."
    )

    def test_blocks_are_blank_line_separated_with_short_labels(self) -> None:
        data = {"nearby": {"ok": True, "items": []}, "topics": {"ok": False, "items": []},
                "topic_mode": "local"}
        fixed = pipeline._blank_line_sections(
            pipeline._relabel_sections(self.BODY, data, "Singapore"))
        # every section label on its own line, exactly one blank line before it
        for label in ("Weather", "Nearby", "Today in Singapore"):
            self.assertIn(f"\n\n***{label}***\n", fixed)
        self.assertNotIn("\n\n\n", fixed, "never more than one blank line")
        # bullets stay "- " inside their block so ASI:One renders a list
        self.assertIn("\n- Pet fair at the Bay", fixed)
        self.assertIn("\n- Night cycling", fixed)

    def test_template_brief_uses_the_same_block_layout(self) -> None:
        data = {
            "place": {"ok": True, "name": "Singapore"},
            "weather": {"ok": False},
            "nearby": {"ok": True, "items": [
                {"title": "Pet fair at the Bay", "url": "https://example.com/market"}]},
            "topics": {"ok": False, "items": []},
            "topic_mode": "local",
        }
        body = pipeline.build_template_brief(
            city="Singapore", today=date(2026, 12, 13), data=data)
        self.assertIn("\n\n***Nearby***\n", body)
        self.assertIn("\n- Pet fair at the Bay", body)
        self.assertNotIn("\n\n\n", body)

    def test_llm_reply_is_reflowed_into_the_block_layout(self) -> None:
        data = {"nearby": {"ok": True, "items": [1]}, "topics": {"ok": False, "items": []},
                "topic_mode": "local"}
        body = pipeline._blank_line_sections(pipeline._relabel_sections(
            "Remy · x\nWeather\n28C\nNearby\n- A\n- B\nYour topics\nc",
            data, "Singapore"))
        self.assertIn("\n\n***Weather***\n28C", body)
        self.assertIn("\n\n***Nearby***\n- A\n- B", body)
        self.assertIn("***Today in Singapore***", body)


class V2FooterTests(unittest.TestCase):
    """v2 both reviewers: the footer must stay, but quiet, short and token-free."""

    def _result(self, **over: object) -> dict:
        base = {
            "ok": True,
            "model": "deepseek-ai/DeepSeek-V4.1-Flash-1017-fast",
            "latency_ms": 1912,
            "tok_per_s": 42.4,
            "total_tokens": 1750,
            "completion_tokens": 81,
        }
        base.update(over)
        return base

    def test_one_quiet_italic_line_with_model_latency_and_tok_per_s(self) -> None:
        badge = llm_client.format_badge(self._result())
        self.assertEqual(
            badge, "\n\n_Nebius · DeepSeek-V4.1-Flash-1017-fast · 1.9 s · 42 tok/s_")
        lines = [ln for ln in badge.strip("\n").splitlines() if ln]
        self.assertEqual(len(lines), 1, "the footer is one line, not a block")
        self.assertTrue(lines[0].startswith("_") and lines[0].endswith("_"))
        # token counts stay out of the visible line (they go to the logs)
        self.assertNotIn("1750", badge)
        self.assertNotIn("tokens", badge)

    def test_provider_prefix_and_date_stamp_are_shortened(self) -> None:
        self.assertEqual(
            llm_client.short_model_name("nebyius/DeepSeek-V4.1-Flash-20260117"),
            "DeepSeek-V4.1-Flash")
        self.assertEqual(llm_client.short_model_name("Qwen3-235B"), "Qwen3-235B")
        self.assertEqual(llm_client.short_model_name(""), "model")

    def test_fallback_footer_stays_honest(self) -> None:
        badge = llm_client.format_badge({"ok": False, "model": "test-model"})
        self.assertIn("fallback", badge)
        self.assertNotIn(" tok/s", badge)

    def test_live_reply_keeps_the_footer_last(self) -> None:
        class Live(RemyTestBase):
            pass

        # the reply shape is covered in ReplyShapeTests; here only the ordering
        reply = "Remy · x\n\n**Weather**\n28C" + llm_client.format_badge(self._result())
        last = [ln for ln in reply.splitlines() if ln.strip()][-1]
        self.assertTrue(last.startswith("_Nebius · "))
        self.assertTrue(last.endswith("_"))


class V2PetTipTests(unittest.TestCase):
    """v2 @yzj5378: weather-linked pet tips chosen in code, care only, no vet advice."""

    HOT = {"ok": True, "max_temp": 33.0, "peak_uv": 9.0,
           "hourly": [{"temp_c": 33.0, "humidity": 85}]}
    CALM = {"ok": True, "max_temp": 26.0, "peak_uv": 2.0,
            "hourly": [{"temp_c": 26.0, "humidity": 60}]}
    WET = {"ok": True, "max_temp": 27.0, "peak_uv": 2.0, "rain_start": "14:00",
           "rain_peak": 90, "hourly": [{"temp_c": 27.0, "humidity": 70}]}

    def test_hot_pavement_and_water_on_a_hot_humid_day(self) -> None:
        tips = pet_tips.dog_tips(self.HOT)
        self.assertTrue(any("pavement" in t for t in tips))
        self.assertTrue(any("water" in t for t in tips))

    def test_wet_day_mentions_paws(self) -> None:
        self.assertTrue(any("paw" in t for t in pet_tips.dog_tips(self.WET)))

    def test_calm_day_is_mild_not_alarmist(self) -> None:
        tips = pet_tips.dog_tips(self.CALM)
        self.assertTrue(tips)
        self.assertFalse(any("pavement" in t for t in tips))

    def test_no_weather_data_still_gives_general_care(self) -> None:
        self.assertTrue(pet_tips.dog_tips({"ok": False}))

    def test_tips_never_give_medical_or_vet_advice(self) -> None:
        banned = ("diagnos", "medicat", "antibiotic", "dose", "treatment",
                  "prescription", "give them", "should see a vet now")
        for summary in (self.HOT, self.CALM, self.WET, {"ok": False}):
            for tip in pet_tips.dog_tips(summary) + pet_tips.cat_tips(summary):
                lowered = tip.lower()
                for word in banned:
                    self.assertNotIn(word, lowered, tip)

    def test_symptoms_send_the_user_to_a_vet(self) -> None:
        self.assertIn("check with a vet", pet_tips.TIPS["mild"].lower())

    def test_cats_get_at_most_one_generic_line(self) -> None:
        self.assertLessEqual(len(pet_tips.cat_tips(self.HOT)), 1)

    def test_pet_block_is_filled_in_place_and_never_duplicated(self) -> None:
        # The model often writes the pet label itself, sometimes with no bullets.
        empty = pipeline._append_pet_block(
            "Remy · x\n\n***Mochi***\n\n***Nearby***\n- a", ["Hot pavement tip."], "Mochi")
        self.assertEqual(empty.count("***Mochi***"), 1)
        self.assertIn("***Mochi***\n- Hot pavement tip.\n", empty)
        filled = pipeline._append_pet_block(
            "Remy · x\n\n***Mochi***\n- due: walk\n\n***Nearby***\n- a",
            ["Hot pavement tip."], "Mochi")
        self.assertEqual(filled.count("***Mochi***"), 1)
        self.assertIn("- due: walk", filled)
        self.assertIn("- Hot pavement tip.", filled)
        added = pipeline._append_pet_block("Remy · x\n\n***Nearby***\n- a", ["Tip."], "Mochi")
        self.assertIn("\n\n***Mochi***\n- Tip.", added)

    def test_pet_kind_detection(self) -> None:
        self.assertTrue(pet_tips.is_dog("my corgi Mochi"))
        self.assertFalse(pet_tips.is_dog("my cat Momo"))
        self.assertTrue(pet_tips.is_cat("Momo the cat"))
        self.assertEqual(pet_tips.tips_for(self.HOT, dog=False, cat=False), [])

    def test_brief_shows_pet_tips_for_a_dog_only(self) -> None:
        weather = {"ok": True, "summary": dict(self.HOT),
                   "hours": [], "timezone": "Asia/Singapore", "latency_ms": 1}
        data = {
            "place": {"ok": True, "name": "Singapore"},
            "weather": weather,
            "nearby": {"ok": True, "items": []},
            "topics": {"ok": False, "items": []},
            "topic_mode": "local",
        }
        tips = pet_tips.tips_for(self.HOT, dog=True)
        with_dog = pipeline.build_template_brief(
            city="Singapore", today=date(2026, 12, 13), data=data,
            pet_name="Mochi", pet_tips=tips)
        without = pipeline.build_template_brief(
            city="Singapore", today=date(2026, 12, 13), data=data)
        self.assertIn("Mochi", with_dog)
        self.assertIn("pavement", with_dog)
        self.assertNotIn("Mochi", without)
        self.assertNotIn("pavement", without)


class V2FreshnessTests(unittest.TestCase):
    """v2 @lookli2023: an ended date range means the item is stale."""

    TODAY = date(2026, 12, 20)

    def test_range_end_reads_every_common_form(self) -> None:
        cases = {
            "Christmas market 20-24 Dec": date(2026, 12, 24),
            "Pet fair 6-13 Dec 2026": date(2026, 12, 13),
            "Festival 25 Nov to 3 Dec": date(2026, 12, 3),
            "Runs until 13 December": date(2026, 12, 13),
            "Dec 6-13 pet fair": date(2026, 12, 13),
            "Christmas lights until 2 Jan": date(2027, 1, 2),
            "New Year 28 Dec - 3 Jan": date(2027, 1, 3),
        }
        for text, expected in cases.items():
            self.assertEqual(freshness.range_end(text, today=self.TODAY), expected, text)

    def test_a_word_ending_in_a_month_name_is_not_a_month(self) -> None:
        # "market" ends in "mar" but is not March.
        self.assertEqual(freshness._month_first_ranges("Christmas market 20-24 Dec"), [])
        self.assertEqual(
            freshness.range_end("Christmas market 20-24 Dec", today=self.TODAY),
            date(2026, 12, 24))

    def test_ended_ranges_are_stale_and_future_ones_are_not(self) -> None:
        self.assertTrue(freshness.is_stale(
            {"title": "Pet fair 6-13 Dec"}, today=self.TODAY))
        self.assertFalse(freshness.is_stale(
            {"title": "Christmas market 20-24 Dec"}, today=self.TODAY))
        self.assertFalse(freshness.is_stale(
            {"title": "Christmas lights until 2 Jan"}, today=self.TODAY))

    def test_ended_wording_is_stale(self) -> None:
        for title in ("The night market has ended", "Lantern parade wrapped up"):
            self.assertTrue(freshness.is_stale({"title": title}, today=self.TODAY), title)

    def test_city_today_uses_the_user_city_timezone(self) -> None:
        from datetime import UTC, datetime

        # 2026-12-20 17:30 UTC is already 21 Dec in Singapore.
        now = datetime(2026, 12, 20, 17, 30, tzinfo=UTC)
        self.assertEqual(freshness.city_today("Singapore", now=now), date(2026, 12, 21))
        self.assertEqual(freshness.city_today("Nowhere", now=now), date(2026, 12, 20))


class V2RelevanceTests(unittest.TestCase):
    """v2 @lookli2023: generic transit/news out of Nearby."""

    def test_kinds(self) -> None:
        self.assertEqual(
            freshness.relevance({"title": "Pet fair at the Bay"}), "event")
        self.assertEqual(
            freshness.relevance({"title": "MRT service disruption till 10pm today"}),
            "alert")
        self.assertEqual(
            freshness.relevance({"title": "MRT fare hike from next month"}), "junk")
        self.assertEqual(
            freshness.relevance({"title": "Budget 2027: what it means"}), "junk")
        self.assertEqual(
            freshness.relevance({"title": "Man arrested after robbery"}), "junk")

    def test_split_nearby_keeps_at_most_one_alert_and_counts_junk(self) -> None:
        block = {"ok": True, "items": [
            {"title": "Night cycling along the bay"},
            {"title": "MRT disruption until 9pm today"},
            {"title": "Bus service 12 diverted tonight"},
            {"title": "Election results"},
            {"title": "Christmas market 20-24 Dec"},
        ]}
        out = freshness.split_nearby(block)
        titles = [item["title"] for item in out["items"]]
        self.assertIn("Night cycling along the bay", titles)
        self.assertIn("Christmas market 20-24 Dec", titles)
        self.assertNotIn("Election results", titles)
        self.assertEqual(len(out["alerts"]), 1)
        self.assertEqual(out["dropped_junk"], 1)

    def test_pet_items_come_first_when_the_user_has_a_dog(self) -> None:
        block = {"ok": True, "items": [
            {"title": "Art exhibition at the museum"},
            {"title": "Pet-friendly dog run at Bishan"},
        ]}
        out = freshness.split_nearby(block, pet_needed=True)
        self.assertEqual(out["items"][0]["title"], "Pet-friendly dog run at Bishan")

    def test_transit_goes_to_one_getting_around_line_not_nearby(self) -> None:
        block = {"ok": True, "items": [
            {"title": "Night cycling along the bay", "url": "https://example.com/cycle"},
            {"title": "MRT disruption until 9pm today",
             "url": "https://example.com/mrt"},
        ]}
        data = {
            "place": {"ok": True, "name": "Singapore"},
            "weather": {"ok": False},
            "nearby": block,
            "topics": {"ok": False, "items": []},
            "topic_mode": "local",
        }
        collected = freshness.split_nearby(data["nearby"])
        data["nearby"] = collected
        body = pipeline.build_template_brief(
            city="Singapore", today=date(2026, 12, 13), data=data)
        self.assertIn("Getting around", body)
        self.assertEqual(body.count("MRT"), 1, "one line, not a list")
        nearby_block = body.split("***Nearby***")[1]
        self.assertNotIn("MRT", nearby_block, "an alert is never also a Nearby item")
        self.assertIn("Night cycling along the bay", body)


class HeaderGuardTests(unittest.TestCase):
    def test_ensure_header_prepends_when_missing(self) -> None:
        self.assertTrue(agent.ensure_remy_header("plain text").startswith("Remy"))
        self.assertEqual(agent.ensure_remy_header("Remy · x"), "Remy · x")


if __name__ == "__main__":
    unittest.main(verbosity=2)
