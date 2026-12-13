# TASK for pi: build Remy v1 (Merry Shipmas · Fetch.ai + Nebius)

Read `docs/design.md` (Chinese, the full design) before you start. This file is the build order and the hard rules. When the two disagree, this file wins.

## Where you are

- Work only in `/opt/remy/remy-agent` (this repo, will be pushed to github.com/jiusilab/remy-agent, MIT).
- `agent/` started as a copy of the official starter `nerdconf/shipmas-starter/fetch-agent`. Keep its structure, ack, SLA guard and telemetry; replace the stub logic.
- Reference only (read, never edit): `/opt/remy/shipmas-starter/` (official starter, incl. `nebius-open/python/nebius_client.py`).
- The LIVE agent runs from `/opt/remy/shipmas-starter/fetch-agent` as `remy.service`. **Do not stop, restart or edit `remy.service` or that folder.** Hark will cut over after review.
- Python venv: `/opt/remy/.venv` (uagents 0.26.1). Add deps to `agent/requirements.txt` and install into that venv. Stdlib + httpx/aiohttp is fine; no heavy frameworks (box has 1 vCPU, ~350 MB free RAM).
- `.env`: `agent/.env` is a symlink to the live `.env`. **Never print, log, commit or echo any value from it** (AGENT_SEED, keys). `.env` must stay in `.gitignore`.

## Hard rules (disqualification risks)

1. Reply `ChatAcknowledgement` immediately on every ChatMessage.
2. Full structured reply in under 20 s. Keep the starter's `asyncio.wait_for` 15 s guard; on timeout send a useful template fallback, never silence.
3. First line of every reply starts with `Remy`.
4. Must make real external calls (weather + search + LLM). No pure chat wrapper.
5. Telemetry: keep `fetch_users_ping.py` behaviour (channel `fetch`, `u_` + 24 hex of HMAC-SHA256 of sender). Fire-and-forget, never blocks the reply.
6. Nebius: base URL `https://api.tokenfactory.nebius.com/v1`, model from `NEBIUS_MODEL_ID`. Every reply ends with a badge from the REAL response: `model | <latency> ms | <tok/s> tok/s | <total> tokens`.
7. **Network:** this box cannot reach Nebius directly. Use the HTTP proxy in env `NEBIUS_PROXY` for Nebius calls ONLY. Open-Meteo, Tavily, Agentverse and telemetry go direct (no proxy).
8. No secrets in code, logs or git. Logs record lengths and timings only, never message text.
9. No mental-health inference, no medical or vet advice (suggest a vet for symptoms).

## Build order

### Step 0 · Model benchmark (do first, report numbers)
- `GET /v1/models` via proxy. Pick 2–3 current instruct models (a small fast one, a mid one, e.g. Llama/Qwen/Gemma families as listed live; never hardcode retired IDs).
- For each: 3 runs of a realistic synthesis prompt (~1.5k input tokens, ~250 output). Record median latency, tok/s, tokens.
- Write results to `docs/model-benchmark.md`. Recommend the fastest one whose output is good; target ≤ 4 s median. Do NOT edit `.env`; put the chosen ID in the report and Hark/zoey will set `NEBIUS_MODEL_ID`. For local testing, export it in your shell.

### Step 1 · v1 brief pipeline (no memory yet)
- Intent (rule-based first): `brief` (default), `remember`, `recall`, `forget`, `help`.
- City: from the message ("I'm in Singapore") via Open-Meteo geocoding API (no key). If no city, ask for one in a short reply.
- Parallel (asyncio.gather, each with its own timeout ≈ 5 s): Open-Meteo hourly forecast (temp, precip prob, UV, wind) · Tavily search for events/things to do in the city this week (`pet-friendly` added when a pet is known) · Tavily search for 1–2 topics the user mentioned.
- One Nebius call (timeout `LLM_TIMEOUT_SECONDS`, max ~350 output tokens) turns tool results into the reply. If it fails or times out, build the reply from a code template using the raw tool data (still useful, still has Remy header; badge says `fallback`).
- Reply format (markdown, short):
  ```
  Remy · Daily brief for <City>, <Day Mon DD>
  🌤 Weather: ... (what to watch out for, best time to be outside)
  📍 Nearby: 2–3 items with links
  📰 Your topics: 1–3 items with links
  🐾 Pet: ... (only if a pet is known)
  🧠 Used from memory: 1) ... 2) ...   (omit when none)
  <badge>
  ```

### Step 2 · Memory v1 (SQLite) — write fresh, do not copy code from other projects
- `data/memory.db` (gitignored), WAL. User key `uid = HMAC-SHA256(MEMORY_KEY, sender)`; never store the raw sender address. If `MEMORY_KEY` is missing in env, generate one into `data/memory.key` (600) on first run.
- Tables per design §4: `facts(uid, kind, subject, value, date, created_at, expires_at)`, `pets`, `pet_events`, `turns` (last 6 short summaries, purge after 7 days). kinds: home_city, plan, allergy_health, preference, interest, person, routine, pet.
- Extraction: after the reply is sent (background task, never blocks), one Nebius call returns strict JSON `{"upsert":[...],"delete":[...]}`; validate, drop on failure. Same kind+subject overwrites. `plan` expires the day after its date.
- Recall in code (no LLM): today/tomorrow plans + home city + allergies + birthdays this week + relevant interests, max 8 facts into the prompt, and list them under `🧠 Used from memory`, numbered.
- Commands: "what do you remember about me" lists facts with numbers; `forget <n>`; `forget everything`.
- Pets are opt-in: if the user mentions a pet not in the DB, add ONE gentle line at the end ("Want me to remember Mochi's vaccine and deworming dates? I'll remind you when they're due."). Ask once per pet; if they say no or ignore it, store a `declined` flag and never ask again unless they bring it up. Only create the pet record after they say yes. Due dates computed in code; show items due within 7 days.

### Step 3 · Tests
- Extend `test_smoke.py`: ack sent, header line, fallback on LLM timeout, memory remember/recall/forget, pet ask-once/decline, no raw sender in DB, telemetry payload shape.
- A local script `scripts/try_local.py "<prompt>"` that runs the pipeline without uAgents and prints the reply + timing. Every example prompt in README must finish < 20 s end to end.

## Repo hygiene
- `README.md` (English): what Remy is, architecture, how to run, env vars (names only), Nebius usage (base URL + NEBIUS_MODEL_ID + badge), privacy, and a line: "Memory design inspired by the author's earlier project Threadloom; code written fresh for this hackathon."
- `.env.example` with names only. `.gitignore`: `.env`, `data/`, `__pycache__/`, `.venv/`.
- Small commits with clear messages. **Do not push** and do not add git remotes; Hark pushes after review.

## When you finish or get stuck
Write a short status at the top of `docs/STATUS.md`: done / not done / benchmark numbers / how to run / known issues. If something loops more than twice, stop and write the blocker there.
