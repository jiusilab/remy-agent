# Remy — a daily-brief agent that remembers you

Remy is a [Fetch.ai](https://fetch.ai) uAgent that lives in ASI:One chat and gives you a
short, personal daily brief: **live weather**, **what's on nearby**, and **news on the
topics you actually care about** — plus reminders about your plans, allergies and pets,
because it remembers what you told it last time.

Built for Merry Shipmas (Fetch.ai *Get your agent hired* + Nebius *Run it on open models*).

> Memory design inspired by the author's earlier project **Threadloom**; code written
> fresh for this hackathon.

## What it does

Ask: `I'm in Singapore with my corgi Mochi — what should we watch out for today?`

You get back something like:

```
Remy · Daily brief for Singapore, Sun 13 Dec

***Weather***
Best window outdoors is early morning (6–10am) — dry, low UV. From 1pm rain risk climbs
fast, peaking at 100% around 5pm, UV 8.2 at 1pm.

***Mochi***
- Hot pavement: back-of-hand test for 7 seconds before the walk; walk early or late.
- Carry water and offer it often on a hot, humid day.

***Nearby***
- Free weekend activities incl. pet fair ([SGLIFESTYLE.SG](https://...))
- Night cycling along the bay, leashed dogs welcome ([SG Pet Events](https://...))

***Today in Singapore***
- Two new TEL/DTL stations open 26 Dec ([LTA](https://...))
- Christmas light-up along Orchard Road until 2 Jan ([Newswav](https://...))

Tell me the topics you follow and I'll tailor this section for you.

_Nebius · DeepSeek-V4.1-Flash-1017-fast · 1.8 s · 158 tok/s_
```

Every block is separated by a blank line and starts with its short bold label, so
ASI:One renders sections instead of one run-on paragraph (@yzj5378). Generic transit
news never becomes a "thing to do": a disruption that changes today gets one
`Getting around: …` line inside Weather, and everything else is dropped (@lookli2023).
Events whose dates have already ended are filtered before the model sees them. Pet tips
are chosen in code from today's numbers (heat, UV, humidity, rain) — general care only,
never medical advice.

The last line is the **real usage badge**: it stays, but quiet and compact — Nebius, the
short model name, wall-clock latency in seconds and output tokens/sec, all taken from the
Nebius response for *that* reply. Total token counts stay in the logs and telemetry.

### What ASI:One adds to your message

ASI:One does not always deliver the bare text you typed: it prefixes the agent mention
(`@remy-brief`) and can append context it knows about you, typically a coarse location
derived from your IP. Remy splits every inbound turn (`agent/inbound.py`):

- **the user's own words** — drive intent, city, pets and *every* memory write;
- **platform context** — used for this one brief only and **never saved**.

City priority: city in your current message → city you told Remy earlier → ASI:One
location → ask. When the city came from ASI:One, the brief still arrives immediately and
ends with one soft line: *"Using Los Angeles from your ASI:One location — tell me if
you're somewhere else."* `I'm in X` updates this brief (saved as *current city*),
`I live in X` updates your **home city**.

Parsing assumptions are documented in [`docs/STATUS.md`](docs/STATUS.md); run with
`REMY_DEBUG_INBOUND=1` to see (lengths and labels only — never message text) how a real
sample is being split.
If the model is unavailable the badge says `fallback` and the brief is built from the raw
tool data in code, so you still get a useful, linked answer.

**Freshness.** The nearby search names the current month and year and asks Tavily for
recent results only (last ~14 days); anything whose title, snippet or URL is still
clearly dated in the past is dropped before it reaches the model, and the model is told
to say "nothing current" rather than list an old event. **`📰 Your topics:` appears only
when you have saved interests** — with none, the section is `📰 Today in <City>:` and
favours light, useful local items (transport, weather alerts, openings, events) plus one
line inviting you to name the topics you follow.

## Architecture

```
ASI:One ──Chat Protocol──► Agentverse mailbox ──► agent.py (systemd)
                                                   │ ① ChatAcknowledgement, immediately
                                                   │ ② rule-based intent (no LLM)
                                                   │ ③ asyncio.gather, ~5 s each
                                                   │    ├ memory.db (SQLite, WAL)
                                                   │    ├ Open-Meteo geocoding + hourly forecast
                                                   │    ├ Tavily: nearby events (pet-friendly if pet known)
                                                   │    └ Tavily: your topics / city news
                                                   │ ④ ONE Nebius call → structured brief
                                                   │ ⑤ ChatMessage reply + real badge
                                                   │ ⑥ background: Nebius → JSON facts → memory.db
                                                   └ ⑦ fire-and-forget telemetry ping
```

Every reply is inside a hard 15 s `asyncio.wait_for` guard; on timeout the agent sends a
template fallback rather than silence.

| File | Role |
|---|---|
| `agent/agent.py` | uAgents wiring: ack, SLA guard, telemetry, mailbox, entry point |
| `agent/pipeline.py` | Intent routing, parallel tool fan-out, prompt building, template fallback |
| `agent/tools.py` | Open-Meteo (geocoding + hourly forecast) and Tavily search, direct, 5 s each |
| `agent/intent.py` | Rule-based intent + city/pet-name extraction (zero LLM on the hot path) |
| `agent/inbound.py` | Splits the ASI:One turn into user words vs. platform-supplied context |
| `agent/llm_client.py` | Async Nebius client, proxy handling, badge from real usage |
| `agent/memory.py` | SQLite memory: facts, pets, pet events, turns, HMAC user keys |
| `agent/extract.py` | Background JSON fact extraction (`{"upsert": [...], "delete": [...]}`) |
| `agent/fetch_users_ping.py` | Merry Shipmas telemetry (unchanged from the starter) |
| `scripts/try_local.py` | Run the whole pipeline locally without uAgents |
| `scripts/bench_models.py` | Step 0 model benchmark (latency / tok/s / tokens) |

### Intents

| Intent | Examples | Effect |
|---|---|---|
| `brief` (default) | "what's today like", "I'm in Singapore, anything on?" | full pipeline |
| `remember` | "remember that I'm allergic to pollen", "I live in Singapore" | written to memory, confirmed |
| `recall` | "what do you remember about me" | numbered list, deletable |
| `forget` | "forget 2", "forget everything" | delete by number or all |
| `help` | "help", "what can you do", "what do you do", "who are you", "你是做什么的" | static **sample brief** (what Remy produces), memory and how to start |

Every reply's first line starts with `Remy`. The full sample brief is shown only on your
first-ever message (or whenever you ask with `help` / "what do you do"); after that, a
message without a city gets a short ask for the city, with a plain acknowledgement first
if you're pointing out that the replies repeat.

## Memory and privacy

- **Nothing about you is stored unless you say it.** Extraction runs as a background task
  *after* the reply is sent, and only durable facts pass a strict schema check.
- The database is keyed by `uid = HMAC-SHA256(MEMORY_KEY, sender_address)`. **The raw
  Agentverse address is never written to disk.** With no `MEMORY_KEY` in the environment,
  one is generated into `data/memory.key` with mode `600`.
- Facts are `home_city`, `current_city`, `plan`, `allergy_health`, `preference`, `interest`,
  `person`, `routine`, `pet`. A new fact with the same kind+subject overwrites the old one;
  a `plan` expires the day after its date.
- **A location ASI:One supplies is never stored.** Only your own words save a city, and a
  city is only saved as *home* when you say it is home.
- Recall is pure code, not an LLM: at most 8 facts (today/tomorrow plans, home city,
  allergies, birthdays within 7 days, relevant interests) go into the prompt and are shown
  back under `🧠 Used from memory:`.
- You can always see and delete: `what do you remember about me`, `forget <n>`,
  `forget everything`.
- **Pets are opt-in.** If you mention a pet that isn't on file, Remy asks *once* before
  creating a record. Decline (or ignore it) and it won't ask again.
- No medical, mental-health or veterinary advice. Symptoms → "see a vet / doctor".
- Logs record lengths and timings only — never message text, never secrets.

## Nebius

- Base URL: `https://api.tokenfactory.nebius.com/v1` (OpenAI-compatible).
- Model: whatever is in `NEBIUS_MODEL_ID` — resolved live from `GET /v1/models`, never a
  hardcoded retired id.
- See [`docs/model-benchmark.md`](docs/model-benchmark.md) for the measured candidates.
  Current pick: **`deepseek-ai/DeepSeek-V4.1-Flash-1017-fast`** — 1139 ms median,
  258 tok/s, 0/3 truncated on a ~1.9k-token synthesis prompt.
- Hybrid reasoning models are called with `chat_template_kwargs: {thinking: false}`,
  otherwise hidden reasoning can consume the whole `max_tokens` budget and return empty
  content.
- If the host can't reach Nebius directly, set `NEBIUS_PROXY`. That proxy is used for
  **Nebius calls only** — Open-Meteo, Tavily and telemetry always go direct
  (`trust_env=False`).

## Run it

```bash
cp agent/.env.example agent/.env      # then fill it in; never commit it
/opt/remy/.venv/bin/pip install -r agent/requirements.txt

# local, no uAgents, no telemetry
/opt/remy/.venv/bin/python scripts/try_local.py "I'm in Singapore with my corgi Mochi - what should we watch out for today?"

# tests (offline; tools and the LLM are faked)
cd agent && /opt/remy/.venv/bin/python test_smoke.py

# the live agent
cd agent && /opt/remy/.venv/bin/python agent.py
```

`scripts/try_local.py` prints the reply and the end-to-end milliseconds with an `OK` /
`TOO SLOW` verdict against the 20 s ceiling. `--loop` reads one prompt per line from stdin
(useful to see memory working across turns); `--intent` prints just the classification.

## Environment variables (names only)

| Name | Required | Purpose |
|---|---|---|
| `AGENT_SEED` | yes | uAgents identity seed |
| `AGENT_NAME`, `AGENT_PORT`, `AGENT_MAILBOX` | no | agent identity / mailbox |
| `AGENT_SLA_SECONDS` | no | reply guard, default 15 |
| `LLM_TIMEOUT_SECONDS` | no | single Nebius call timeout, default 8 |
| `TOOL_TIMEOUT_SECONDS` | no | per-tool timeout, default 5 |
| `EXTRACT_TIMEOUT_SECONDS` | no | background extraction timeout, default 12 |
| `LLM_MAX_TOKENS` | no | brief output cap, default 350 |
| `NEBIUS_API_KEY` | yes | Token Factory key |
| `NEBIUS_BASE_URL` | no | defaults to the Token Factory URL |
| `NEBIUS_MODEL_ID` | yes | active model id |
| `NEBIUS_PROXY` | no | HTTP proxy for Nebius only |
| `TAVILY_API_KEY` | yes | search |
| `MEMORY_KEY` | no | HMAC key for user ids; generated if absent |
| `REMY_DATA_DIR` | no | data directory, default `data/` |
| `REMY_DEBUG_INBOUND` | no | `1` = DEBUG-log how each inbound turn was split (lengths + labels only) |
| `REMY_DEBUG_INBOUND_TEXT` | no | `1` with the above = also append raw turns to `data/inbound-debug.log` (0600, gitignored) |
| `MS_PROJECT_ID`, `MS_INGEST_KEY`, `MS_USERS_ENDPOINT` | no | Shipmas telemetry |

## Known limitations (v1)

- Replies happen when you ask; no scheduled push to ASI:One yet.
- Air quality / pollen is not fetched yet (design §5 lists it as optional).
- Pollen-free cities simply don't show an allergy line — Remy never fabricates one.
- The live deployment runs `remy.service` from a separate folder; this repo is the source.

MIT licensed. Starter scaffolding from `nerdconf/shipmas-starter/fetch-agent`.
