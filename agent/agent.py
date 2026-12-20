"""
Remy - a memory-carrying daily-brief agent for ASI:One (Fetch.ai + Nebius).

Built on the Merry Shipmas Fetch.ai starter. Kept from the starter:
- Immediate ChatAcknowledgement on every inbound ChatMessage (TASK.md rule #1)
- Hard 15 s SLA guard with a useful structured fallback, never silence (rule #2)
- Fire-and-forget Merry Shipmas telemetry with channel `fetch` and u_+24-hex (rule #5)
Replaced: the stub `run_specialist_task` / blanket in-memory history now route to
the Remy pipeline (tools.py + intent.py + memory.py + llm_client.py).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from datetime import date, datetime, timezone
from typing import Awaitable, Callable, Sequence
from uuid import uuid4

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

import pipeline
from fetch_users_ping import track_shipmas_user
from inbound import parse_inbound
from intent import INTENT_WEEK_PLAN, classify_intent
from llm_client import format_badge, resolve_llm_config

_MEMORY = None
_MEMORY_INIT_FAILED = False


def get_memory():
    """Lazily open the SQLite store. Returns None if memory cannot be opened."""
    global _MEMORY, _MEMORY_INIT_FAILED
    if _MEMORY is not None or _MEMORY_INIT_FAILED:
        return _MEMORY
    try:
        from memory import MemoryStore

        _MEMORY = MemoryStore()
        LOGGER.info("memory store ready at %s", _MEMORY.db_path)
    except Exception as exc:  # noqa: BLE001 - agent must still serve briefs
        _MEMORY_INIT_FAILED = True
        LOGGER.error("memory unavailable: %s", type(exc).__name__)
    return _MEMORY


def reset_memory() -> None:
    """Test hook: drop the cached store so the next call re-opens from disk."""
    global _MEMORY, _MEMORY_INIT_FAILED
    _MEMORY = None
    _MEMORY_INIT_FAILED = False

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
# httpx logs every outbound URL at INFO; keep logs to lengths/timings only (rule #8).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
LOGGER = logging.getLogger("remy.agent")

_PLACEHOLDER_SEEDS = {
    "",
    "replace-with-a-unique-random-seed-phrase",
    "replace-with-a-random-seed-phrase",
    "shipmas-dev-seed-change-me",
}

DEFAULT_AGENT_NAME = "Remy"


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def is_placeholder_seed(seed: str) -> bool:
    cleaned = (seed or "").strip()
    return cleaned in _PLACEHOLDER_SEEDS or cleaned.startswith("replace-with-")


def extract_user_text(content_items: Sequence[object]) -> str:
    """Extract non-empty text parts while ignoring session control frames."""
    text_parts: list[str] = []
    for item in content_items:
        item_type = getattr(item, "type", "")
        text = getattr(item, "text", None)
        if item_type == "text" and isinstance(text, str) and text.strip():
            text_parts.append(text.strip())
    return "\n".join(text_parts).strip()


def ensure_remy_header(reply: str, *, kind: str = "brief") -> str:
    """Rule #3: the first line of every reply starts with 'Remy'."""
    text = (reply or "").strip()
    if text.lower().startswith("remy"):
        return text
    stamp = datetime.now(timezone.utc).astimezone()
    header = f"Remy · {kind} for {stamp.strftime('%a %d %b')}"
    return header if not text else f"{header}\n{text}"


def build_sla_fallback(*, elapsed_ms: int, reason: str, city: str = "") -> str:
    """
    Rule #2: on timeout/error send a useful template, never silence.
    Still a Remy header and still a badge (marked `fallback`).
    """
    where = f" for {city}" if city else ""
    head = f"Remy · Quick brief{where}\n"
    if reason == "timeout":
        body = (
            "My live lookup ran past the reply deadline, so here is what I can still "
            "tell you.\n\n"
            "***Weather***\nCheck your local forecast for the next 3 hours — an "
            "agent reply is never a substitute for the warning on your weather "
            "app.\n\n"
            "***Nearby***\nI could not finish the event search in time.\n\n"
            "Send it again in a moment; a second try usually lands inside the window."
        )
    else:
        body = (
            "Something failed while I was assembling the brief, so I stopped early "
            "instead of hanging.\n"
            "Try naming your city in the message (e.g. \"I'm in Singapore, what's "
            "today like?\") and I'll retry the full pipeline."
        )
    badge = format_badge({"ok": False, "model": reason or "timeout"})
    return head + body + badge


async def _safe_after_reply(coro: Awaitable[None]) -> None:
    """Background work (memory extraction). Swallow errors, log type only."""
    try:
        await coro
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("background task failed: %s", type(exc).__name__)


async def _run_extraction(queue: list) -> None:
    """One background extraction pass per queued turn. Never blocks the reply."""
    from extract import extract_and_store

    for store, uid, user_text, reply in queue:
        await extract_and_store(store, uid, user_text, reply)


async def handle_user_query(
    user_text: str,
    *,
    sender: str = "local-tester",
    sla_seconds: float | None = None,
    worker: Callable[[str], Awaitable[dict]] | None = None,
    track_usage: bool = True,
    memory: object | None = None,
    run_background: bool = False,
    today: "date | None" = None,
) -> str:
    """Core async handler: SLA guard, telemetry, Remy header, badge."""
    clean_text = (user_text or "").strip()
    if not clean_text:
        return ""

    if track_usage:
        track_shipmas_user(sender)

    deadline = _float_env("AGENT_SLA_SECONDS", 15.0) if sla_seconds is None else sla_seconds
    started = time.perf_counter()
    store = memory if memory is not None else get_memory()
    background: list = []
    reply: str

    try:
        if worker is not None:
            result = await asyncio.wait_for(worker(clean_text), timeout=deadline)
        else:
            result = await asyncio.wait_for(
                pipeline.run_pipeline(
                    clean_text,
                    sender=sender,
                    memory=store,
                    today=today,
                    background=background,
                ),
                timeout=deadline,
            )
        text = str(result.get("reply", "")).strip()
        if not text:
            raise RuntimeError("empty_reply")
        reply = ensure_remy_header(text)
    except asyncio.TimeoutError:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        LOGGER.warning("SLA timeout after %d ms (deadline=%.1fs, %d chars)",
                       elapsed_ms, deadline, len(clean_text))
        reply = build_sla_fallback(elapsed_ms=elapsed_ms, reason="timeout")
        background = []  # nothing to extract from a fallback reply
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        LOGGER.error("pipeline failed after %d ms: %s", elapsed_ms, type(exc).__name__)
        reply = build_sla_fallback(elapsed_ms=elapsed_ms, reason="error")
        background = []

    # The reply string is final at this point; extraction only ever runs after it.
    if background:
        if run_background:
            await _run_extraction(background)
        else:
            asyncio.get_running_loop().create_task(_run_extraction(background))
    return reply


async def handle_week_plan_request(
    ctx: object,
    sender: str,
    raw_text: str,
    buyer_text: str,
    *,
    wallet_address: str,
) -> None:
    """
    Optional paid add-on trigger (explicit ask only).

    Stores the request for (uid, session), sends a short explanation, then the
    official RequestPayment. Never called for a normal brief.
    """
    import payments
    import week_plan

    if not payments.payment_enabled():
        await ctx.send(sender, payments.create_text_chat(payments.disabled_text()))
        return
    if not wallet_address:
        LOGGER.warning("week-plan request refused: no agent wallet address")
        await ctx.send(sender, payments.create_text_chat(payments.disabled_text()))
        return

    inbound = parse_inbound(raw_text)
    memory = get_memory()
    uid = payments.uid_for_sender(sender, memory)
    city, _source = week_plan.request_city(
        memory, uid, buyer_text, platform_city=inbound.platform_city
    )
    if not city:
        # Do not ask for money before we know where the user is.
        await ctx.send(sender, payments.create_text_chat(payments.city_needed_text()))
        return

    session = str(getattr(ctx, "session", "") or uuid4())
    store = payments.get_payment_store()
    store.save_request(
        uid,
        session,
        buyer_text,
        payments.fixed_amount(),
        platform_city=inbound.platform_city,
    )
    LOGGER.info(
        "week-plan offer session=%s city_src=%s chars=%d",
        session[:12],
        _source or "-",
        len(buyer_text),
    )
    await ctx.send(sender, payments.create_text_chat(payments.offer_text()))
    await ctx.send(sender, payments.build_request_payment(wallet_address, session))


def create_uagent():
    """Construct the uAgents Agent + Chat Protocol instance."""
    from uagents import Agent, Context, Protocol
    from uagents_core.contrib.protocols.chat import (
        ChatAcknowledgement,
        ChatMessage,
        EndSessionContent,
        StartSessionContent,
        TextContent,
        chat_protocol_spec,
    )

    seed = os.getenv("AGENT_SEED", "").strip()
    if is_placeholder_seed(seed) and os.getenv("ALLOW_DEV_SEED", "").lower() != "true":
        raise ValueError(
            "Set a unique AGENT_SEED in .env so your agent does not collide on Agentverse. "
            'Generate one with: python3 -c "import secrets; print(secrets.token_hex(24))"'
        )

    agent = Agent(
        name=os.getenv("AGENT_NAME", DEFAULT_AGENT_NAME) or DEFAULT_AGENT_NAME,
        seed=seed or "shipmas-dev-seed-change-me",
        port=_int_env("AGENT_PORT", 8001),
        mailbox=os.getenv("AGENT_MAILBOX", "true").lower() == "true",
    )

    wallet_address = ""
    try:
        wallet_address = str(agent.wallet.address())
    except Exception as exc:  # noqa: BLE001 - chat must still work
        LOGGER.warning("agent wallet unavailable (%s); paid add-on disabled",
                       type(exc).__name__)

    chat_proto = Protocol(spec=chat_protocol_spec)

    @chat_proto.on_message(ChatMessage)
    async def on_chat_message(ctx: Context, sender: str, msg: ChatMessage):
        # 1. Immediate acknowledgement so ASI:One knows the agent is alive.
        await ctx.send(
            sender,
            ChatAcknowledgement(
                timestamp=datetime.now(timezone.utc),
                acknowledged_msg_id=msg.msg_id,
            ),
        )

        # 2. Session lifecycle frames + user text extraction.
        for item in msg.content:
            if isinstance(item, StartSessionContent):
                ctx.logger.info("Chat session started (msg_id=%s)", msg.msg_id)
            elif isinstance(item, EndSessionContent):
                ctx.logger.info("Chat session ended (msg_id=%s)", msg.msg_id)

        user_text = extract_user_text(msg.content)
        if not user_text:
            return

        # 3. Non-blocking usage ping (real text turns only).
        track_shipmas_user(sender)
        ctx.logger.info("Handling inbound text (%d chars)", len(user_text))

        # 3b. Optional paid add-on, only on an explicit ask. The free brief path
        #     below is untouched and never sends a payment prompt.
        buyer_text = parse_inbound(user_text).user_text or user_text
        if classify_intent(buyer_text) == INTENT_WEEK_PLAN:
            await handle_week_plan_request(
                ctx,
                sender,
                user_text,
                buyer_text,
                wallet_address=wallet_address,
            )
            return

        # 4. Pipeline under the hard <15s SLA guard. Any memory extraction this
        #    turn triggers is launched after the reply is sent, not before.
        memory = get_memory()
        reply_text = await handle_user_query(
            user_text,
            sender=sender,
            track_usage=False,  # Already tracked above.
            memory=memory,
        )

        await ctx.send(
            sender,
            ChatMessage(
                timestamp=datetime.now(timezone.utc),
                msg_id=uuid4(),
                content=[TextContent(type="text", text=reply_text)],
            ),
        )
        ctx.logger.info("reply sent (%d chars)", len(reply_text))

    @chat_proto.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        ctx.logger.debug("Ack for %s", msg.acknowledged_msg_id)

    agent.include(chat_proto, publish_manifest=True)

    # Optional seller-side Agent Payment Protocol. Testnet only; disabled unless
    # FET_USE_TESTNET is exactly 'true' and the agent wallet is available.
    try:
        import payments

        payment_proto = payments.create_payment_protocol(
            wallet_address=wallet_address, memory_getter=get_memory
        )
        if payment_proto is not None:
            agent.include(payment_proto, publish_manifest=True)
            LOGGER.info("paid add-on enabled: Remy Plus, testnet only")
        else:
            LOGGER.warning("paid add-on disabled (testnet guard or missing wallet)")
    except Exception as exc:  # noqa: BLE001 - free brief must still start
        LOGGER.error("payment protocol unavailable: %s", type(exc).__name__)
    return agent


def main() -> None:
    parser = argparse.ArgumentParser(description="Remy - daily brief agent")
    parser.add_argument(
        "--local-test",
        type=str,
        default=None,
        help="Run one query locally, print the reply, do not start uAgents or send telemetry.",
    )
    args = parser.parse_args()

    if args.local_test is not None:
        started = time.perf_counter()
        output = asyncio.run(handle_user_query(args.local_test, track_usage=False))
        elapsed = int((time.perf_counter() - started) * 1000)
        print(output)
        print(f"\n[local-test] {elapsed} ms | model={resolve_llm_config()['model_id'] or 'unconfigured'}")
        return

    agent = create_uagent()
    print(f"Starting Fetch.ai agent: {agent.name}")
    print(f"Agentverse address: {agent.address}")
    print(f"Agentverse profile: https://agentverse.ai/agents/details/{agent.address}/profile")
    agent.run()


if __name__ == "__main__":
    main()
