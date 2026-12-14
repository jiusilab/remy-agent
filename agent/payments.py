"""
Remy Plus · optional paid add-on using the Fetch.ai Agent Payment Protocol.

TESTNET ONLY (fetchai stable testnet / Dorado, denom atestfet). This module
implements the *seller* side of the official ``fet_direct`` flow:

    RequestPayment -> CommitPayment -> (on-chain check) -> CompletePayment
                                      \\-> CancelPayment
    RejectPayment -> friendly note, no nagging

Design notes
------------
- The recipient is the existing agent wallet (derived from ``AGENT_SEED``). No
  new keys are generated or stored here.
- ``FET_USE_TESTNET`` must be exactly ``true`` (default). Anything else refuses
  to start the payment protocol; mainnet is never used.
- Verification is a blocking cosmpy ``LedgerClient.query_tx`` call, off-loaded
  with ``asyncio.to_thread`` and a hard timeout.
- Used transaction hashes are stored in SQLite, so one payment can unlock at
  most one week plan. The raw sender address is never stored: rows are keyed by
  the same HMAC ``uid`` as the memory store.
- The free daily brief never touches this module.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

from uagents_core.contrib.protocols.chat import ChatMessage, TextContent
from uagents_core.contrib.protocols.payment import (
    CancelPayment,
    CommitPayment,
    CompletePayment,
    Funds,
    RejectPayment,
    RequestPayment,
    payment_protocol_spec,
)

LOGGER = logging.getLogger("remy.payments")

PAYMENT_METHOD = "fet_direct"
CURRENCY = "FET"
TESTNET_DENOM = "atestfet"
FET_NETWORK = "stable-testnet"
DEFAULT_FET_AMOUNT = "0.1"
VERIFY_TIMEOUT_SECONDS = 10.0
WEEK_PLAN_TIMEOUT_SECONDS = 18.0
REQUEST_DEADLINE_SECONDS = 300

_WALLET_KEYS = (
    "buyer_fet_wallet",
    "buyer_fet_address",
    "buyer_wallet",
    "buyer_address",
    "sender_fet_wallet",
    "sender_fet_address",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS payment_requests (
    uid           TEXT NOT NULL,
    session       TEXT NOT NULL,
    user_text     TEXT NOT NULL,
    platform_city TEXT,
    amount        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'requested',
    transaction_id TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (uid, session)
);

CREATE TABLE IF NOT EXISTS used_transactions (
    transaction_id TEXT PRIMARY KEY,
    uid            TEXT NOT NULL,
    session        TEXT NOT NULL,
    amount         TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
"""

_PAYMENT_STORE: "PaymentStore | None" = None


# --------------------------------------------------------------------------
# Environment / configuration
# --------------------------------------------------------------------------
def payment_enabled() -> bool:
    """Hard testnet guard: only the literal value ``true`` enables payments."""
    return os.getenv("FET_USE_TESTNET", "true").strip().lower() == "true"


def fixed_amount() -> str:
    """FIXED_FET_AMOUNT (default 0.1), validated as a positive decimal string."""
    raw = os.getenv("FIXED_FET_AMOUNT", DEFAULT_FET_AMOUNT).strip() or DEFAULT_FET_AMOUNT
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        LOGGER.warning("invalid FIXED_FET_AMOUNT; using %s", DEFAULT_FET_AMOUNT)
        return DEFAULT_FET_AMOUNT
    if not value.is_finite() or value <= 0:
        LOGGER.warning("non-positive FIXED_FET_AMOUNT; using %s", DEFAULT_FET_AMOUNT)
        return DEFAULT_FET_AMOUNT
    return format(value, "f")


def amount_in_atestfet(amount: str) -> int:
    """0.1 FET -> 100000000000000000 atestfet (18 decimals)."""
    try:
        return int(Decimal(str(amount)) * (10**18))
    except (InvalidOperation, ValueError):
        return 0


def _week_plan_timeout() -> float:
    raw = os.getenv("WEEK_PLAN_TIMEOUT_SECONDS", "").strip()
    try:
        value = float(raw)
        return value if value > 0 else WEEK_PLAN_TIMEOUT_SECONDS
    except ValueError:
        return WEEK_PLAN_TIMEOUT_SECONDS


# --------------------------------------------------------------------------
# Privacy-preserving storage
# --------------------------------------------------------------------------
def _data_dir() -> Path:
    raw = os.getenv("REMY_DATA_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent.parent / "data"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PaymentStore:
    """Per-(uid, session) request state + used transaction hashes."""

    def __init__(self, db_path: str | os.PathLike[str] | None = None):
        self.db_path = Path(db_path) if db_path else _data_dir() / "payments.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def save_request(
        self,
        uid: str,
        session: str,
        user_text: str,
        amount: str,
        *,
        platform_city: str = "",
    ) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO payment_requests
                    (uid, session, user_text, platform_city, amount, status,
                     transaction_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'requested', NULL, ?, ?)
                ON CONFLICT(uid, session) DO UPDATE SET
                    user_text=excluded.user_text,
                    platform_city=excluded.platform_city,
                    amount=excluded.amount,
                    status='requested',
                    transaction_id=NULL,
                    created_at=excluded.created_at,
                    updated_at=excluded.updated_at
                """,
                (uid, session, user_text[:1000], platform_city[:120], amount, now, now),
            )

    def get_request(self, uid: str, session: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM payment_requests WHERE uid=? AND session=?",
                (uid, session),
            ).fetchone()
        return dict(row) if row else None

    def latest_request(self, uid: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM payment_requests WHERE uid=? ORDER BY updated_at DESC LIMIT 1",
                (uid,),
            ).fetchone()
        return dict(row) if row else None

    def set_status(
        self,
        uid: str,
        session: str,
        status: str,
        transaction_id: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE payment_requests SET status=?, transaction_id=?, updated_at=? "
                "WHERE uid=? AND session=?",
                (status, transaction_id, _now(), uid, session),
            )

    def transaction_used(self, transaction_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM used_transactions WHERE transaction_id=?",
                (transaction_id,),
            ).fetchone()
        return row is not None

    def claim_transaction(
        self, transaction_id: str, uid: str, session: str, amount: str
    ) -> bool:
        """Atomically mark a tx as consumed. False means it was already used."""
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO used_transactions "
                "(transaction_id, uid, session, amount, created_at) VALUES (?, ?, ?, ?, ?)",
                (transaction_id, uid, session, amount, _now()),
            )
            return cur.rowcount == 1


def get_payment_store() -> PaymentStore:
    global _PAYMENT_STORE
    if _PAYMENT_STORE is None:
        _PAYMENT_STORE = PaymentStore()
    return _PAYMENT_STORE


def reset_payment_store() -> None:
    """Test hook: drop the cached store so the next call re-opens from disk."""
    global _PAYMENT_STORE
    _PAYMENT_STORE = None


# --------------------------------------------------------------------------
# Chat helpers
# --------------------------------------------------------------------------
def create_text_chat(text: str) -> ChatMessage:
    return ChatMessage(
        timestamp=datetime.now(timezone.utc),
        msg_id=uuid4(),
        content=[TextContent(type="text", text=text)],
    )


def offer_text(amount: str | None = None) -> str:
    amount = amount or fixed_amount()
    return (
        "Remy · Remy Plus is an optional add-on: a 7-day outlook for your city "
        f"(best outdoor windows each day, weekend events, pet-friendly notes) for "
        f"{amount} testnet FET on Dorado.\n"
        "The free daily brief stays free and unchanged. If you'd rather not pay, "
        "just ask for a normal brief and I'll send that instead."
    )


def disabled_text() -> str:
    return (
        "Remy · Remy Plus is turned off on this deployment (it is a testnet-only "
        "paid add-on). The free daily brief works exactly as before — tell me your "
        "city and I'll fetch it now."
    )


def city_needed_text() -> str:
    return (
        "Remy · happy to plan your week — which city should I use? "
        "Say something like \"plan my week in Singapore\" and I'll set up the "
        "optional Remy Plus request."
    )


def _as_remy(text: str) -> str:
    text = (text or "").strip()
    if text.lower().startswith("remy"):
        return text
    return "Remy Plus · week-ahead plan\n" + text


def _cancel_reason(reason: str) -> str:
    return {
        "missing_wallet": "missing buyer FET wallet address",
        "amount_below_expected": "amount below the fixed Remy Plus price",
        "bad_amount": "invalid payment amount",
        "unsupported_funds": "unsupported payment method or currency",
        "verification_failed": "payment verification failed",
        "transaction_already_used": "transaction already used for a Remy Plus plan",
        "no_request": "no matching Remy Plus request for this session",
    }.get(reason, reason)


# --------------------------------------------------------------------------
# Payment request / verification
# --------------------------------------------------------------------------
def build_request_payment(
    recipient_address: str,
    session: str,
    *,
    amount: str | None = None,
    description: str | None = None,
) -> RequestPayment:
    """Official AgentPaymentProtocol RequestPayment for a fixed fetch_direct amount."""
    amount = amount or fixed_amount()
    metadata: dict[str, str] = {
        "service": "week_plan",
        "addon": "Remy Plus · week-ahead plan",
        "fet_network": FET_NETWORK,
        "mainnet": "false",
        "provider_agent_wallet": str(recipient_address),
    }
    return RequestPayment(
        accepted_funds=[
            Funds(currency=CURRENCY, amount=str(amount), payment_method=PAYMENT_METHOD)
        ],
        recipient=str(recipient_address),
        deadline_seconds=REQUEST_DEADLINE_SECONDS,
        reference=str(session),
        description=description
        or "Optional Remy Plus add-on: a 7-day plan after this testnet FET payment.",
        metadata=metadata,
    )


def _extract_buyer_wallet(metadata: Any) -> str:
    """buyer_fet_wallet / buyer_fet_address, including one level of nesting."""
    if not isinstance(metadata, dict):
        return ""
    lowered = {str(k).lower(): v for k, v in metadata.items()}
    for key in _WALLET_KEYS:
        value = lowered.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            found = _extract_buyer_wallet(value)
            if found:
                return found
    for value in metadata.values():
        if isinstance(value, dict):
            found = _extract_buyer_wallet(value)
            if found:
                return found
    return ""


def _query_tx(transaction_id: str) -> Any:
    """Blocking testnet query, isolated so tests can replace it offline."""
    from cosmpy.aerial.client import LedgerClient, NetworkConfig

    ledger = LedgerClient(NetworkConfig.fetchai_stable_testnet())
    return ledger.query_tx(transaction_id)


def _verify_fet_payment_blocking(
    transaction_id: str,
    expected_amount_fet: str,
    sender_fet_address: str,
    recipient_agent_wallet: str,
) -> bool:
    """Verify one successful transfer event on the stable testnet."""
    if not payment_enabled():
        LOGGER.warning("payment verification refused: FET_USE_TESTNET is not 'true'")
        return False
    tx_id = (transaction_id or "").strip()
    buyer = (sender_fet_address or "").strip()
    recipient = (recipient_agent_wallet or "").strip()
    expected = amount_in_atestfet(expected_amount_fet)
    if not tx_id or not buyer or not recipient or expected <= 0:
        return False
    try:
        tx = _query_tx(tx_id)
    except Exception as exc:  # noqa: BLE001 - network / not found
        LOGGER.warning("on-chain query failed: %s", type(exc).__name__)
        return False
    try:
        if not tx.is_successful():
            LOGGER.info("tx not successful (code=%s)", getattr(tx, "code", "?"))
            return False
        events = getattr(tx, "events", {}) or {}
        for event_type, attrs in events.items():
            if event_type != "transfer" or not isinstance(attrs, dict):
                continue
            if (attrs.get("recipient") or "").strip() != recipient:
                continue
            if (attrs.get("sender") or "").strip() != buyer:
                continue
            amount_raw = (attrs.get("amount") or "").strip()
            if not amount_raw.endswith(TESTNET_DENOM):
                continue
            try:
                value = int(amount_raw[: -len(TESTNET_DENOM)])
            except ValueError:
                continue
            if value >= expected:
                return True
        LOGGER.info("tx matched no qualifying atestfet transfer")
        return False
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("tx parse failed: %s", type(exc).__name__)
        return False


async def verify_payment(
    transaction_id: str,
    expected_amount_fet: str,
    sender_fet_address: str,
    recipient_agent_wallet: str,
    *,
    timeout: float = VERIFY_TIMEOUT_SECONDS,
) -> bool:
    """Run the blocking cosmpy query in a thread with a hard timeout."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _verify_fet_payment_blocking,
                transaction_id,
                expected_amount_fet,
                sender_fet_address,
                recipient_agent_wallet,
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        LOGGER.warning("on-chain verification timed out after %.1fs", timeout)
        return False
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("on-chain verification error: %s", type(exc).__name__)
        return False


# --------------------------------------------------------------------------
# Protocol handlers (seller side)
# --------------------------------------------------------------------------
def _uid_for(sender: str, memory: Any = None) -> str:
    if memory is not None and hasattr(memory, "uid_for"):
        return memory.uid_for(sender)
    from memory import user_uid

    return user_uid(sender)


def uid_for_sender(sender: str, memory: Any = None) -> str:
    """Public wrapper: same HMAC uid as the memory store, never the raw sender."""
    return _uid_for(sender, memory)


def _session_for(ctx: Any, msg: CommitPayment | RejectPayment) -> str:
    reference = getattr(msg, "reference", None)
    if reference:
        return str(reference)
    return str(getattr(ctx, "session", "") or "")


async def _send_cancel(
    ctx: Any, sender: str, transaction_id: str, reason: str, note: str
) -> None:
    await ctx.send(
        sender,
        CancelPayment(transaction_id=transaction_id or None, reason=_cancel_reason(reason)),
    )
    await ctx.send(sender, create_text_chat(_as_remy(note)))


async def _default_plan_builder(
    request: dict[str, Any], *, memory: Any = None, uid: str = ""
) -> str:
    from week_plan import generate_for_user

    result = await generate_for_user(
        memory,
        uid,
        request.get("user_text") or "plan my week",
        platform_city=request.get("platform_city") or "",
    )
    return str(result.get("reply") or "")


async def handle_commit_payment(
    ctx: Any,
    sender: str,
    msg: CommitPayment,
    *,
    memory: Any = None,
    payment_store: PaymentStore | None = None,
    agent_wallet_address: str = "",
    plan_builder: Callable[..., Any] | None = None,
) -> None:
    """Verify a CommitPayment, unlock exactly once, then send the week plan."""
    if not payment_enabled():
        LOGGER.warning("CommitPayment ignored: FET_USE_TESTNET is not 'true'")
        return

    store = payment_store or get_payment_store()
    uid = _uid_for(sender, memory)
    session = _session_for(ctx, msg)
    tx_id = (msg.transaction_id or "").strip()
    funds = getattr(msg, "funds", None)

    if tx_id and store.transaction_used(tx_id):
        LOGGER.info("duplicate CommitPayment for an already-used transaction")
        request = store.get_request(uid, session) if session else None
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "transaction_already_used",
            "That transaction was already used for a Remy Plus plan. One payment "
            "unlocks one plan — ask again if you want a new one. The free daily "
            "brief is unchanged.",
        )
        if request:
            store.set_status(uid, session, "duplicate", tx_id)
        return

    if not funds or funds.payment_method != PAYMENT_METHOD or funds.currency != CURRENCY:
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "unsupported_funds",
            "I can only accept FET paid directly on the testnet (fet_direct). "
            "Nothing was unlocked. The free daily brief still works.",
        )
        return

    try:
        committed = Decimal(str(funds.amount))
    except (InvalidOperation, ValueError):
        committed = Decimal(0)
    expected = Decimal(fixed_amount())
    if not committed.is_finite() or committed <= 0:
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "bad_amount",
            "I couldn't read the payment amount, so I didn't unlock the plan. "
            "The free daily brief still works.",
        )
        return
    if committed < expected:
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "amount_below_expected",
            f"Remy Plus costs {fixed_amount()} testnet FET; this payment was "
            f"{committed} FET, so I didn't unlock the plan. The free daily brief "
            "still works.",
        )
        return

    request = store.get_request(uid, session) if session else None
    if request is None:
        request = store.latest_request(uid)
        if request:
            session = str(request["session"])
    if request is None:
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "no_request",
            "I couldn't match this payment to a Remy Plus request, so I didn't "
            "unlock anything. Ask me for a week plan and I'll send a fresh request.",
        )
        return

    buyer_wallet = _extract_buyer_wallet(getattr(msg, "metadata", None))
    if not buyer_wallet:
        LOGGER.warning("CommitPayment missing buyer FET wallet")
        store.set_status(uid, session, "cancelled", tx_id)
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "missing_wallet",
            "I couldn't read your FET wallet address from the payment, so I didn't "
            "unlock the plan. Try again from a wallet-enabled client — the free "
            "daily brief still works.",
        )
        return

    if not agent_wallet_address:
        LOGGER.error("agent wallet address not configured; refusing payment")
        store.set_status(uid, session, "cancelled", tx_id)
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "verification_failed",
            "My wallet address isn't configured on this deployment, so I can't "
            "verify payments. Nothing was unlocked. The free daily brief still works.",
        )
        return

    verified = await verify_payment(
        tx_id, str(expected), buyer_wallet, agent_wallet_address
    )
    if not verified:
        LOGGER.info("payment verification failed; cancelling")
        store.set_status(uid, session, "failed", tx_id)
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "verification_failed",
            "I couldn't confirm that testnet FET transfer (wrong recipient, sender "
            "or amount). I didn't unlock the plan. The free daily brief still works.",
        )
        return

    if not store.claim_transaction(tx_id, uid, session, str(expected)):
        LOGGER.info("transaction claim lost a race; treating as duplicate")
        await _send_cancel(
            ctx,
            sender,
            tx_id,
            "transaction_already_used",
            "That transaction was already used for a Remy Plus plan. One payment "
            "unlocks one plan. The free daily brief is unchanged.",
        )
        return

    store.set_status(uid, session, "paid", tx_id)
    await ctx.send(sender, CompletePayment(transaction_id=tx_id))

    builder = plan_builder or _default_plan_builder
    try:
        plan_text = await asyncio.wait_for(
            builder(request, memory=memory, uid=uid),
            timeout=_week_plan_timeout(),
        )
    except asyncio.TimeoutError:
        LOGGER.warning("week plan generation timed out after payment")
        plan_text = (
            "Remy · your testnet payment is confirmed, but the week plan took too "
            "long to build. Ask me for the free daily brief now; the payment stays "
            "recorded so I won't ask you to pay again for this request."
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("week plan generation failed: %s", type(exc).__name__)
        plan_text = (
            "Remy · your testnet payment is confirmed, but I hit an error building "
            "the week plan. The free daily brief still works; please try again later."
        )
    await ctx.send(sender, create_text_chat(_as_remy(plan_text)))


async def handle_reject_payment(
    ctx: Any,
    sender: str,
    msg: RejectPayment,
    *,
    memory: Any = None,
    payment_store: PaymentStore | None = None,
) -> None:
    if not payment_enabled():
        return
    store = payment_store or get_payment_store()
    uid = _uid_for(sender, memory)
    session = _session_for(ctx, msg)
    if session:
        store.set_status(uid, session, "rejected")
    LOGGER.info("payment rejected by user (no nagging)")
    await ctx.send(
        sender,
        create_text_chat(
            _as_remy(
                "No problem — I won't send that payment request again. The free "
                "daily brief is unchanged; just ask for a normal brief whenever you "
                "want one."
            )
        ),
    )


def create_payment_protocol(
    *,
    wallet_address: str,
    memory_getter: Callable[[], Any] | None = None,
    payment_store: PaymentStore | None = None,
    plan_builder: Callable[..., Any] | None = None,
) -> Any:
    """
    Seller-side AgentPaymentProtocol. Returns None when the testnet guard is off
    or no wallet address is available (paid add-on disabled).
    """
    if not payment_enabled():
        LOGGER.warning(
            "payment protocol disabled: FET_USE_TESTNET is not 'true' (testnet only)"
        )
        return None
    if not wallet_address:
        LOGGER.warning("payment protocol disabled: no agent wallet address")
        return None
    from uagents import Protocol

    store = payment_store or get_payment_store()
    proto = Protocol(spec=payment_protocol_spec, role="seller")

    @proto.on_message(CommitPayment)
    async def on_commit_payment(ctx: Any, sender: str, msg: CommitPayment):
        memory = memory_getter() if callable(memory_getter) else memory_getter
        await handle_commit_payment(
            ctx,
            sender,
            msg,
            memory=memory,
            payment_store=store,
            agent_wallet_address=wallet_address,
            plan_builder=plan_builder,
        )

    @proto.on_message(RejectPayment)
    async def on_reject_payment(ctx: Any, sender: str, msg: RejectPayment):
        memory = memory_getter() if callable(memory_getter) else memory_getter
        await handle_reject_payment(
            ctx, sender, msg, memory=memory, payment_store=store
        )

    return proto
