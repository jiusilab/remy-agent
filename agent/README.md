# Fetch.ai Agentverse Starter (`fetch-agent/`)

Minimal Python uAgents / Agentverse starter for the **Get your agent hired** challenge.

The starter acknowledges Chat Protocol messages immediately, enforces a 15-second reply deadline with a clean fallback, keeps bounded per-sender multi-turn memory for ASI:One follow-ups, and supports **Nebius Token Factory** (primary) or **OpenAI** (`OPENAI_API_KEY`) out of the box.
The Chat Protocol handler sends a non-blocking server-side telemetry ping with a project-keyed `hashed_person_id` only on real user text turns (never on empty session control frames and never sending raw agent addresses).

## Key features

- **Free daily brief** (default path): live weather, nearby events and topic news, written by Nebius/OpenAI in under 20 s. It never asks for payment and sends no add-on prompt.
- **Multi-turn memory**: cities, interests, people and dates, plus a one-time pet opt-in for vaccine/deworming dates. Raw agent addresses are never stored (HMAC `uid` only).
- **Optional Remy Plus · week-ahead plan**: a 7-day outlook for the user's city with the best 2-hour outdoor window each day, weekend events, and pet notes. This uses the official Fetch.ai **Agent Payment Protocol** (`fet_direct`) on the **stable testnet / Dorado only** for a fixed testnet FET price (default `0.1`).
- **Payment safety**: on-chain verification via `cosmpy` checks recipient, sender and atestfet amount; used transaction hashes are stored so one payment unlocks one plan. Mainnet is never used, and no new private keys are created. The sender is the existing agent wallet derived from `AGENT_SEED`.

## Usage

```bash
# Free daily brief — unchanged, no payment prompt
python3 agent.py --local-test "I'm in Singapore — what should I watch out for today?"

# Optional paid add-on trigger (live chat or local): explicit ask only
#   "plan my week" / "week plan" / "Remy Plus" / "upgrade"
# The agent replies with a short explanation, then a RequestPayment for 0.1 testnet FET.
# After a verified CommitPayment it sends CompletePayment and the week plan.

# Exercise the week-plan generator directly, with no payment or chain calls
python3 ../scripts/try_week_plan.py "plan my week in Singapore"
```

The paid add-on is **disabled unless** `FET_USE_TESTNET` is exactly `true` (the default). Set it to any other value to start the agent with payments refused. `FIXED_FET_AMOUNT` overrides the default price; `WEEK_PLAN_TIMEOUT_SECONDS` caps plan generation. The free brief, `remy.service` and the existing wallet seed are untouched.

## Registration checklist

- [ ] Copy `.env.example` to `.env`, generate a unique `AGENT_SEED` (`python3 -c "import secrets; print(secrets.token_hex(24))"`), and set either `NEBIUS_API_KEY` + `NEBIUS_MODEL_ID` or `OPENAI_API_KEY`.
- [ ] Run `python3 register_stub.py` to print your `agent1q...` address and canonical Agentverse profile URL.
- [ ] Start `python3 agent.py`, open the **Agent Inspector** URL printed in your terminal, and click **Connect -> Mailbox** with [Chat Protocol enabled](https://docs.agentverse.ai/documentation/getting-started/enable-chat-protocol).
- [ ] Add a clear **Agentverse Profile README / description** so ASI:One discovers and indexes your agent early.
- [ ] Test a live query in the Inspector or [ASI:One](https://asi1.ai) (use your direct `agent1q...` address first if your `@handle` is still indexing) and confirm a `<15s` reply.
- [ ] Paste your public Agentverse profile URL (`https://agentverse.ai/agents/details/<address>/profile`) in `app.merryshipmas.com/ms/build`, then click **Connect your app** to copy `MS_PROJECT_ID` and `MS_INGEST_KEY` into `.env`.

> **Keep your agent online for peer tests and judging:** A local `AGENT_MAILBOX=true` process stops replying when your laptop sleeps. Deploy this folder to Railway, Render, Fly.io, or Agentverse Hosted once your local test passes.

## Quickstart

```bash
cp .env.example .env
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt   # includes cosmpy for optional testnet verification

# 1. Generate a unique AGENT_SEED and add it to .env
python3 -c "import secrets; print(secrets.token_hex(24))"

# 2. Print your address, profile URL, and readiness card
python3 register_stub.py

# 3. Test the reply locally without starting uAgents or recording telemetry
python3 agent.py --local-test "Plan a 2-hour sprint to ship a working demo"

# 4. Run the Agentverse uAgent
python3 agent.py
```

## Verify with automated smoke test

```bash
python3 -m py_compile agent.py fetch_users_ping.py llm_client.py register_stub.py test_smoke.py
python3 test_smoke.py
```

## Ship v2 with Builder MCP and Day-7 Graduation

Once your agent is live, copy [`../ai-system/`](../ai-system/) (`AGENTS.md`, `PLAN.md`, `SHIP-LOG.md`, `NEXT-30-DAYS.md`, `.agents/skills/`) into your project root and connect the Merry Shipmas Builder MCP from `/ms/build` so your coding agent logs versions and generates your Day-7 `NEXT-30-DAYS.md` plan.

Need help? Ask in `#help-fetch` at [merryshipmas.com/chat](https://merryshipmas.com/chat).
