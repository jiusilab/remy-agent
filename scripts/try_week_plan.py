#!/usr/bin/env python
"""Run the Remy Plus week-ahead plan directly, without payments or uAgents.

    scripts/try_week_plan.py "plan my week in Singapore"
    scripts/try_week_plan.py --json "week plan for Lisbon"

This exercises the same generator the paid flow calls after a verified testnet
payment. It never sends a RequestPayment and never touches the chain. Timings are
printed so the <20 s post-payment target is easy to check.
"""

from __future__ import annotations

import argparse
import asyncio
import json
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
import week_plan  # noqa: E402

SLA_SECONDS = 20.0


def _sender() -> str:
    import os

    return os.getenv("REMY_LOCAL_SENDER", "local-tester-week-plan").strip() or (
        "local-tester-week-plan"
    )


async def run_once(prompt: str, *, json_out: bool = False) -> int:
    memory = agent.get_memory()
    uid = memory.uid_for(_sender()) if memory else ""
    started = time.perf_counter()
    result = await week_plan.generate_for_user(memory, uid, prompt)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    reply = str(result.get("reply") or "")

    if json_out:
        print(
            json.dumps(
                {
                    "prompt_chars": len(prompt),
                    "elapsed_ms": elapsed_ms,
                    "degraded": bool(result.get("degraded")),
                    "city": result.get("city"),
                    "reply": reply,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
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
    ap = argparse.ArgumentParser(description="Run the Remy Plus week plan without payments")
    ap.add_argument("prompt", nargs="*", help="the user message")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()
    prompt = " ".join(args.prompt).strip() or "plan my week in Singapore"
    return asyncio.run(run_once(prompt, json_out=args.json))


if __name__ == "__main__":
    raise SystemExit(main())
