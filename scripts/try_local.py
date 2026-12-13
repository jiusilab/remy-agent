#!/usr/bin/env python
"""Run the Remy pipeline locally, without uAgents, and print the reply + timings.

    scripts/try_local.py "I'm in Singapore with my corgi Mochi - what should we watch out for today?"
    scripts/try_local.py --json "help"
    scripts/try_local.py --loop "I'm in Singapore"   # then type prompts until EOF

Uses the same code path as the live agent (agent.handle_user_query), so what you
see here is what ASI:One gets, including the 15 s SLA guard and the real badge.
Telemetry is off: local runs never count as users.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO / "agent"
sys.path.insert(0, str(AGENT_DIR))

try:
    from dotenv import load_dotenv

    load_dotenv(AGENT_DIR / ".env")
except ImportError:
    pass

import agent  # noqa: E402  (path setup must come first)
import pipeline  # noqa: E402

SLA_SECONDS = 20.0  # judge-visible ceiling; the agent itself guards at 15 s


def _sender() -> str:
    return os.getenv("REMY_LOCAL_SENDER", "local-tester-0001").strip() or "local-tester-0001"


async def run_once(prompt: str, *, json_out: bool = False, sender: str | None = None) -> int:
    started = time.perf_counter()
    # run_background=True awaits the async memory extraction so a follow-up turn in
    # the same process sees the new facts. The reply was already produced by then,
    # so this does not change the measured reply latency.
    reply = await agent.handle_user_query(
        prompt, sender=sender or _sender(), track_usage=False, run_background=True
    )
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    if json_out:
        print(json.dumps({"prompt_chars": len(prompt), "elapsed_ms": elapsed_ms, "reply": reply},
                         ensure_ascii=False, indent=2))
        return 0 if elapsed_ms < SLA_SECONDS * 1000 else 1

    print("=" * 72)
    print(f"> {prompt}")
    print("-" * 72)
    print(reply)
    print("-" * 72)
    verdict = "OK" if elapsed_ms < SLA_SECONDS * 1000 else "TOO SLOW"
    print(f"[{verdict}] {elapsed_ms} ms end to end (ceiling {int(SLA_SECONDS * 1000)} ms)")
    return 0 if elapsed_ms < SLA_SECONDS * 1000 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Run Remy locally without uAgents")
    ap.add_argument("prompt", nargs="*", help="the user message")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--loop", action="store_true", help="read prompts from stdin, one per line")
    ap.add_argument("--intent", action="store_true", help="only print the intent classification")
    args = ap.parse_args()

    if args.intent:
        text = " ".join(args.prompt).strip()
        print(pipeline.classify_intent(text))
        return 0

    if args.loop:
        worst = 0
        for line in sys.stdin:
            prompt = line.strip()
            if not prompt:
                continue
            worst = max(worst, asyncio.run(run_once(prompt, json_out=args.json)))
        return worst

    prompt = " ".join(args.prompt).strip()
    if not prompt:
        prompt = os.getenv("REMY_PROMPT", "").strip()
    if not prompt:
        ap.print_help()
        return 2
    return asyncio.run(run_once(prompt, json_out=args.json))


if __name__ == "__main__":
    raise SystemExit(main())
