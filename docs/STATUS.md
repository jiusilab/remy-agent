# STATUS

**Last updated:** 2026-12-20 · pi (auto-coder) — v2 peer review: readable blocks, quiet
footer, weather-linked pet tips, stricter freshness, transit news out of Nearby

## v2 · Two peer reviews (@yzj5378 readability + dog tips + footer noise · @lookli2023 stale events + relevance + footer noise) — DONE (local commit only, not pushed)

Both reviewers hit the same two nerves: the brief reads as one wall of text, and the last
line is a loud `⚡ … 2024 tokens` bill. @lookli2023 also caught a stale event and transit
news sitting under "Nearby". All of it is fixed in code, not by asking the model nicely.

| # | feedback | what changed | where |
|---|---|---|---|
| 1 | one run-on paragraph, emoji headings | every block is now separated by **one blank line** and starts with its short label (`***Weather***`, `***Nearby***`, `***Mochi***`, `***Today in Singapore***`); bullets stay `- ` inside their block. Structure is reflowed in code (`_relabel_sections` + `_blank_line_sections`) whatever the model outputs, so it survives ASI:One's markdown renderer | `agent/pipeline.py` |
| 2 | footer is noisy | kept, but one quiet italic line: `_Nebius · DeepSeek-V4.1-Flash-1017-fast · 1.9 s · 176 tok/s_` — Nebius, short model name, latency in seconds (1 decimal), output tok/s. Token counts leave the user-facing line and stay in logs/telemetry. No live model → `fallback` form | `agent/llm_client.py` |
| 3 | pet tips were generic | tips are **chosen in code from today's numbers** (max temp ≥ 30 °C or UV ≥ 6 → hot-pavement test; hot/humid ≥ 80 % → carry water; rain after dawn → paw check; otherwise one mild line). The model never invents them. General care only — no diagnosis/dosage/vet advice; anything symptom-like says "check with a vet". Cats/other pets get at most one generic line | `agent/pet_tips.py` (new) |
| 4 | stale events still slip through | items whose **date range has ended** are dropped before the model sees them: `20-24 Dec`, `6-13 Dec 2026`, `25 Nov to 3 Dec`, `Dec 6-13`, `until 13 December`, `28 Dec - 3 Jan` (cross-year); plus finished wording ("has ended", "wrapped up"). Today is read in the **user's city timezone** when we know it | `agent/freshness.py` |
| 5 | transit/news squatting in Nearby | `relevance()` sorts results into *event* / *alert* / *junk*: generic transit, fare hikes, politics, crime and disease news are dropped; a disruption that changes **today** becomes exactly one `Getting around: …` line inside Weather and is removed from Nearby | `agent/freshness.py`, `agent/pipeline.py` |
| 6 | no tests | **26 new tests** (readability, footer, pet tips, freshness ranges, relevance) | `agent/test_smoke.py` |

### Verification this session

| check | result |
|---|---|
| `agent/test_smoke.py` | **137/137 pass**, offline, ~2 s (was 111) |
| live brief, Singapore + corgi Mochi (`scripts/try_local.py`) | **5.4 s** end to end (ceiling 20 s): weather window, 2 Nearby links, `***Mochi***` = hot-pavement + after-rain paw check, topics, memory line, footer `_Nebius · DeepSeek-V4.1-Flash-1017-fast · 1.9 s · 176 tok/s_` |
| slower live run, same prompt | 6.9 s end to end, footer 2.3 s / 123 tok/s — still well inside the SLA |
| memory privacy, `remy.service`, `/opt/remy/shipmas-starter`, `agent/.env` | untouched |

### Bugs found and fixed while verifying live

- **"market" is not March.** `_RE_MONTH_FIRST_RANGE` matched the `mar` inside
  "Christmas market 20-24 Dec", so the item was read as a March 2027 event. A month name
  now has to be a whole word (nothing but space/dot after it). Regression test added.
- **`_closest_year` picked the wrong year.** An unqualified month is now read as the date
  nearest today: "until 2 Jan" in December means *next* January. Added `day` to the
  signature and covered `28 Dec - 3 Jan`, `until 2 Jan`, `February 3-10`.
- **The pet block could render as an empty heading, or twice.** When the model wrote
  `***Mochi***` with no bullets under it, the tips were appended as a *second* Mochi
  block. The block is now filled in place and never duplicated.
- **A pet's name does not name a species.** `is_dog("Mochi")` is false, so a user who
  said "my corgi Mochi" got no tips. The user's own words and remembered facts are now
  part of the check — that is what the live 5.4 s run above confirms.
- **`Getting around` was lost when the forecast failed.** A transit alert that changes
  today now renders even without weather data, and never appears in Nearby as well.

### Design notes worth a reviewer's eye

- **Code owns the layout, not the prompt.** The system prompt asks for blank lines and
  short labels; `_relabel_sections` / `_blank_line_sections` enforce them afterwards. A
  model that ignores the instructions still produces a readable brief.
- **The footer stays.** The Nebius power-up is a real model with real numbers, so the
  footer is the proof — it is short and quiet, not removed. Token counts still go to
  telemetry and the logs.
- **Freshness only fires on an explicit range.** An undated "things to do this week"
  link is kept; a range that clearly ended is dropped. `range_end` is deliberately
  narrow so it never guesses.
- **Alerts are capped at one line.** Two transit disruptions do not become a list; the
  first one wins. Events are still capped at 3 in the template and 4 in the prompt.

---


## fix4 · Chat naturally without a city; infer location, confirm once — DONE (local commit only, not pushed)

**Owner's decision.** Remy must stop demanding a city. When the user gives none, it should
chat naturally, learn from what they say, and — when their own words imply a city — offer
it **once** and only save it on a yes. A city ask every turn made Remy read like a form.

**What changed.**

1. **New "chat" path for no-city messages** (`pipeline.handle_chat`, `CHAT_SYSTEM_PROMPT`).
   - Replaces fix3b's short city ask. Persona: Remy, warm but restrained, ≤ ~600 chars,
     first line starts with `Remy` (code repairs the header if the model forgets).
   - Same Nebius model, same proxy, same real-usage badge (`model · ms · tok/s · tokens`).
   - Personal: remembered facts + last few turn summaries go into the prompt.
   - Hard rules in the system prompt: no medical / mental-health / vet advice or diagnosis
     (symptoms → see a doctor or vet), never infer mental-health conditions, never claim
     live weather without a city, never invent facts/links/prices.
   - **No per-turn city demand.** A soft, code-added line
     (`If you tell me your city, I can unlock live weather and nearby events.`) appears at
     most once per ~5 turns, never together with a location-guess question. Unchanged:
     explicit city → full brief; remembered city → brief; pets opt-in; payments; telemetry;
     ChatAck; SLA.
2. **Real tool use, not a Q&A wrapper.** `chat_search_query()` (code, no LLM): a message that
   mentions an interest/topic, asks about news, or meets a stored interest together with a
   "what's new" ask triggers **one Tavily search on that topic, in parallel with the LLM
   prep**; 1–3 results (title + url) go into the prompt so the reply cites 1–2 with links.
   If the model still drops the links, `_ensure_chat_links` appends up to 2 from the real
   results — never an invented URL. Whole path stays under the 15 s guard; an LLM timeout
   returns a short template reply that still starts with `Remy` and carries the `fallback`
   badge (never hangs).
3. **Complaint/meta wording** (same `looks_like_complaint` list as fix3b) now gets a plain
   one-sentence acknowledgement as the first line, then a normal chat reply — no city line.
4. **Sample brief rules.** Help/intro asks → sample on any turn. A first-ever turn that is
   only a greeting/empty → sample. A first-ever turn with real content → chat plus one short
   closing line `Say "what do you do" to see a sample brief.` (that hint appears only on the
   first turn).
5. **Location inference with confirm-once** (`memory.location_guesses`, `parse_city_guess`).
   - The existing extractor prompt now also returns an optional
     `"city_guess": {"city", "reason", "home"}`. It is fed **only the user's own words**
     (never the assistant reply, the location line or platform metadata) and is asked to
     infer from landmarks, neighbourhoods, local terms, local time/timezone or a home
     statement — and to return `null` when the user already named a city.
   - The guess is stored as a **pending** row. It is **never** written to `home_city` /
     `current_city` and **never** used to fetch weather.
   - The next reply adds one soft line:
     `Sounds like you might be in <City> — want me to use that for weather? (yes/no)`
     (inserted above the badge, so the badge stays the last line).
   - `yes` → saved as `current_city` (or `home_city` when the user's words were a home
     statement) + an offer of the brief. `no` → the decline is remembered for that city and
     it is never asked about again (even if the extractor proposes it). Ignored → the guess
     is dropped silently on the following turn, never re-asked. One ask per guess, ever.
6. **Turn counter.** `memory.chat_state.turns` (monotonic, not capped by the 6-turn
   retention window) drives first-contact and the 5-turn nudge cadence; existing DBs are
   migrated by seeding it from retained turns.

**Files:** `agent/pipeline.py` (chat path, guess confirm flow, topic search, nudge),
`agent/memory.py` (`location_guesses`, `chat_state`, `parse_city_guess`, forget clears both),
`agent/extract.py` (city_guess prompt + pending-only store), `agent/.env.example`
(`CHAT_LLM_TIMEOUT_SECONDS`), `agent/test_smoke.py`, `docs/STATUS.md`.

**Tests.** `cd agent && /opt/remy/.venv/bin/python test_smoke.py` → **111 tests, all pass**,
fully offline (~2 s; 97 → 111). New `ChatTests`: no-city → LLM chat reply (not the city ask,
not the sample); header repair + ~600-char clip; nudge capped at ~1 per 5 turns (12 turns →
2 nudges, never in the first 5); complaint → ack + normal chat, no city line; topic mention →
Tavily called and a real link in the reply above the badge; stored interest + "what's new" →
Tavily; LLM timeout → fallback < 15 s that still starts with `Remy`; system prompt carries
the medical/vet/weather rules. New `LocationGuessTests`: guess pending and never used for
weather; asked exactly once and dropped if ignored; `yes` saves `current_city` (home
statement → `home_city`) and stops asking; `no` remembered, never asked again; platform
location never becomes a fact *and* never becomes a guess. Existing sample/city/priority
tests were updated to the new behaviour (first greeting → sample, no-city → chat).

**Live measurement** — 3 real no-city chat calls through the pipeline, live Nebius via
`NEBIUS_PROXY` exactly as the app does (`deepseek-ai/DeepSeek-V4.1-Flash-1017-fast`,
temp `NEBIUS_MODEL_ID`; no city anywhere in the prompts):

| run | prompt (no city) | end-to-end | LLM latency | tokens | tok/s | reply | badge |
|---|---|---|---|---|---|---|---|
| 1 | "I had a long day and want to unwind tonight — any ideas?" | **2659 ms** | 2627 ms | 311 | 32.0 | 507 chars, chat | real |
| 2 | "I'm trying to get back into reading — what makes a good evening routine?" | **1920 ms** | 1912 ms | 298 | 36.1 | 457 chars, chat | real |
| 3 | "What's something small I can do to make tomorrow morning smoother?" | **1912 ms** | 1902 ms | 295 | 36.3 | 449 chars, chat | real |

All three started with `Remy`, ended with a real `⚡ Nebius · … tok/s · … tokens` badge and
carried the one-time sample hint. A first attempt with the old 8 s cap hit
`LLM timeout after 8936 ms` on 2 of 3 runs (tokens 0) → chat now uses a 12 s cap (9 s when
the turn also searches), still inside the 15 s guard; all three runs above are real model
answers. Live guess flow spot-check: turn 1 (Alfama, no city) → no ask; turn 2 → the
`Sounds like you might be in Lisbon …` line, guess state `asked`; turn 3 `yes` →
`current_city: Lisbon` saved, nothing else.

**Unchanged:** explicit-city brief, remembered-city brief, pets opt-in, payments/week plan,
telemetry (channel `fetch`, `u_` + 24 hex HMAC), immediate ChatAcknowledgement, 15 s guard,
`Remy` header, real badge, platform location never saved. `remy.service`,
`/opt/remy/shipmas-starter` and `agent/.env` untouched.

## fix3b · Sample brief only on first contact or when asked — DONE (local commit only, not pushed)

**Bug in fix3 (`f62f09d`).** The check for "new user" was `not store.all_facts(uid)`.
A user who never told Remy anything durable but kept chatting therefore had zero facts
forever, and got the **identical 907-char sample brief on every no-city message**. Live
journal: three different messages 13:01–13:05 all got the same sample. It read as robotic.

**Fix.**

1. **First contact is now the `turns` table, not the facts table.**
   - `agent/memory.py`: new `has_any_turn(uid)` and `turn_count(uid)`.
   - `agent/pipeline.py`: `run_pipeline` reads `turn_count` / `first_contact` before the
     brief and records the turn once the reply is final (every intent, best-effort — a
     recording failure only costs a sample, never the reply; the background extractor no
     longer needs to be enabled for this to work).
   - The full sample brief is returned **only** when (a) it is the uid's first-ever turn,
     or (b) the message is an explicit help/intro ask (`help`, `what do you do`, `你是谁`, …),
     which is unchanged and works on any turn.
   - "Zero facts" alone no longer triggers it. Memory off is stateless, so it behaves as
     before: the sample without facts (documented, unchanged).
2. **Later no-city messages get a short city ask** (`SHORT_CITY_ASKS`, 3 phrasings picked
   deterministically by `turn_count % 3`): 191–238 chars, starts with `Remy`, acknowledges
   the message and asks for the city, points at `"what do you do"` for the sample.
   `_city_prompt(first_contact=…, turn_count=…, user_text=…)` replaces the old
   `is_new_user` flag (which conflated "no facts" with "new").
3. **Complaint / meta wording gets a plain acknowledgement first** (`looks_like_complaint`,
   code only, no LLM): `same`, `repeat`, `again`, `why`, `broken`, `bot`, `stupid`,
   `copy-past`, `一样`, `重复`, `为什么`, `为啥`, `傻`, `笨`, `没用`, …
   - repeats → `Remy · fair — I've been repeating myself because I don't know your city yet.`
   - other meta questions → `Remy · fair — I'm missing one thing to be useful: which city you're in.`
   Then one short line: `Tell me a city like "I'm in Singapore" and I'll build it now.`
   Never the sample, never the LLM. All such replies stay under 300 chars.

**Unchanged:** help/intro patterns, sample text, city priority and saving, pets opt-in,
payments, telemetry, ack/SLA, extractor, brief body.

**Tests.** `/opt/remy/.venv/bin/python test_smoke.py` → **97 tests, all pass** (87 → 97).
New `FirstContactTests`: first turn no city → sample (and the turn is recorded); second
and later turns no city → short reply, never the sample, still zero facts; repeated
no-city messages vary and never repeat; help ask on a later turn → sample; complaint
wording → acknowledgement, short, no sample; ordinary messages never match the complaint
detector; `turn_count`/`has_any_turn` track turns per uid. Three existing tests that
relied on "facts stored = returning user" now seed a prior turn, which is the real case.
Live-shape check (memory on, zero facts): `Hi remy` → 907-char sample once, then
`what's the weather like?` → 211 chars, `anything on this weekend?` → 191 chars (different),
`why do you keep sending the same thing` → 138-char acknowledgement, `what do you do` → sample.

## fix3 · Show a sample brief on intro — DONE (local commit only, not pushed)

**Why.** Peer reviewer @duc-34 had no ASI:One account, could only tap "what do you do",
and therefore never saw what Remy actually produces. The suggestion: show a sample brief
right away.

**What changed.**

1. `agent/pipeline.py` — new `sample_brief()`: a static, clearly labelled example brief
   (first line `Remy · here's what a brief looks like (sample)`) for an imagined user in
   Singapore with a corgi Mochi, Saturday hike at MacRitchie, AI news and a pollen allergy.
   Sections: Weather to watch · Nearby (examples, no URLs) · Your topics · Mochi (heartworm
   dose reminder only, no vet advice), then a `Why it's personal: I remembered …` line,
   a sample-only note, the `Try: "I'm in Singapore with my corgi Mochi …"` how-to-start
   line, and one compressed capabilities line (remember / forget / pets opt-in / no
   medical-vet advice). 907 chars, no LLM, no network, instant. `help_text()` returns it;
   the optional Remy Plus line logic is unchanged (still help-only).
2. New help phrasings (`agent/intent.py`): "what do you do", "what are you", "who are
   you", "what is remy", "what is this", "how does this work", "tell me about
   yourself", "你是做什么的", "你是谁" — with or without `?`/trailing punctuation. A real
   ask that merely starts with one of these ("what do you do for my corgi Mochi?") stays
   a brief.
3. New user, no city anywhere: when the brief path would answer `_city_prompt()` and the
   user has **zero** stored facts (or memory is off), the same `sample_brief()` is
   returned instead. Returning users without a city still get the short ask (now with the
   `Try:` line). **Superseded by fix3b below** — zero facts alone was too broad a trigger.

**Unchanged:** city priority, pets opt-in, payments, telemetry, ack/SLA timeouts, extractor.

**Tests.** `/opt/remy/.venv/bin/python -m unittest test_smoke` → **87 tests, all pass**
(79 → 87). New: intro phrasing classification (help vs brief), "what do you do?" → sample
with `Try:`, "你是做什么的" → help, new user no-city → sample, returning user no-city →
short ask, memory-off → sample, `help` performs no LLM/geo/weather/Tavily call and finishes
in < 50 ms, sample stays under 1200 chars and contains no URLs.

## v4 · Optional paid add-on: Remy Plus · week-ahead plan — DONE (local commits only, not pushed)

**Scope.** A strictly optional seller-side add-on using the official Fetch.ai Agent
Payment Protocol with direct testnet FET (`fet_direct`). The free daily brief keeps the
same code path, the same <20 s target and **no payment prompt**. No new keys, no faucet
call, no transaction broadcast, no mainnet, and `remy.service` / `agent/.env` untouched.

### Flow

1. Trigger only on an explicit ask: `plan my week`, `week plan`, `week-ahead plan`,
   `weekly outlook`, `Remy Plus`, `upgrade` (plus Chinese equivalents). Ambiguous text
   such as "what does my week look like?" stays a free brief.
2. Before charging, resolve the city (message > remembered city > ASI:One platform city).
   If none, reply with a short city question and **do not** send a payment request.
3. Store the request per `(HMAC uid, session)`, send a short chat explanation, then send
   `RequestPayment` with `accepted_funds=[Funds(currency="FET", amount="0.1",
   payment_method="fet_direct")]`, `recipient=agent.wallet.address()`,
   `deadline_seconds=300`, `reference=session`, and metadata
   `fet_network="stable-testnet"` / `service="week_plan"`.
4. On `CommitPayment`: verify in a worker thread via `cosmpy`
   `LedgerClient(NetworkConfig.fetchai_stable_testnet()).query_tx()` (10 s timeout).
   A qualifying transfer event must have `recipient == agent wallet`,
   `sender == metadata["buyer_fet_wallet"]` (or `buyer_fet_address`) and
   `amount >= expected` in `atestfet`. Missing wallet / wrong amount / failed tx →
   `CancelPayment` + friendly note; `RejectPayment` → one graceful note, no nagging.
5. Idempotency: transaction hashes are claimed atomically in SQLite before the plan is
   built, so one testnet payment unlocks at most one plan. The raw sender address is never
   stored, only the same HMAC `uid` used by memory.
6. On success: send `CompletePayment` first, then the 7-day plan. The generator reuses the
   free brief tools (Open-Meteo daily/hourly, Tavily weekend events, existing memory/pet
   notes) and has a code-rendered fallback if the LLM is slow. No vet/medical advice.
7. The payment protocol is included with `publish_manifest=True`, role `seller`.
   ChatAcknowledgement remains immediate and happens before any of this.
8. Hard testnet guard: `FET_USE_TESTNET` defaults to `true`; any other value refuses to
   start the payment protocol (warning logged, add-on disabled). The add-on is mentioned
   only in `help`/intro, never in the free brief.

### Files

| file | change |
|---|---|
| `agent/payments.py` | **new** seller protocol, SQLite request/tx store, amount parsing, cosmpy verification, cancel/reject/completion handlers, testnet guard |
| `agent/week_plan.py` | **new** 7-day outlook, best 2-hour outdoor window per day, weekend events, pet notes, template fallback |
| `agent/tools.py` | `fetch_week_weather` (hourly + daily, same never-raise contract) |
| `agent/intent.py` | `week_plan` intent + tight trigger/city patterns |
| `agent/pipeline.py` | help line, non-live week-plan branch, free brief untouched |
| `agent/agent.py` | trigger intercept before pipeline, seller protocol included with manifest |
| `agent/test_smoke.py` | 79 offline tests (20 new): triggers, free-brief purity, RequestPayment fields, verify success/fail/missing wallet, tx idempotency, mainnet guard, privacy, generator |
| `agent/requirements.txt` | `cosmpy>=0.12.2` |
| `agent/.env.example` | `FET_USE_TESTNET`, `FIXED_FET_AMOUNT`, optional `WEEK_PLAN_TIMEOUT_SECONDS` |
| `scripts/try_week_plan.py` | **new** direct week-plan run (no payment/chain), prints timing |
| `agent/README.md` | key features + usage for the optional testnet add-on |

### Verification this session

| check | result |
|---|---|
| `agent/test_smoke.py` | **79/79 pass**, fully offline, **~5.2 s** |
| `scripts/try_local.py` Singapore free brief | **9.8 s** end to end (ceiling 20 s), no payment prompt, no Remy Plus mention |
| `scripts/try_week_plan.py "plan my week in Singapore"` | **4.6 s** end to end, 7 day lines + weekend section + footer badge |
| Trigger without a city | one short city question, no `RequestPayment`, nothing stored as paid |
| Mainnet guard | `FET_USE_TESTNET=false` → protocol returns `None`, verification refuses before any chain query |
| Idempotency | duplicate `CommitPayment` with the same tx → `CancelPayment`, no second plan, no second verification |
| Privacy | payment DB contains only HMAC uid/session text, never the raw sender |
| Hard rules | ack-first, free-brief path unchanged, no secrets/message text in logs, no faucet/broadcast, `remy.service` + `/opt/remy/shipmas-starter` untouched |

Free-brief timing varies with model/network; the measured run was 9.8 s, still below the
20 s ceiling. Earlier sessions measured ~5 s. No new latency was added to the free path.

---

## v3 · Live ASI:One bug (first real chat, 2026-12-14 13:34–13:36 CST) — DONE (local commit `fix(inbound)`, not pushed)

**Symptom.** Inbound text was 68/76/83 chars for prompts the user typed in ~25–40
(`@remy-brief I'm in Singapore`). The user said Singapore, got a **Los Angeles** brief, and
memory saved **"home city: Los Angeles, California"**. Turn 1 also replied
"I need a city first".

**Diagnosis.** ASI:One does not deliver the bare typed text: it prefixes the agent
mention and appends context it derives about the user — on that box a coarse location
from IP (Los Angeles). The old pipeline treated the whole blob as the user's words, so
(a) `extract_city` had no `I'm in X` sentence left to match, and (b) the remembered city
(and later the extractor) picked up "Los Angeles, California".

| # | fix | where |
|---|---|---|
| 1 | Splitter for the inbound turn: user words vs. platform context + `REMY_DEBUG_INBOUND` log | **new** `agent/inbound.py`, wired in `pipeline.run_pipeline` |
| 2 | City priority: current message > user's remembered city > platform location > ask | `pipeline.resolve_city` |
| 3 | Platform location: used for the brief, **never saved**, one soft closing line | `pipeline.platform_notice` / `_append_platform_notice` |
| 4 | Memory: only the user's own words; `I'm in X` → `current_city`, `I live in X` → `home_city` | `pipeline._save_city_from_turn`, `extract.drop_unstated_cities`, `memory.KINDS` |
| 5 | Warmer, one-line city ask (only when no source has a city) | `pipeline._city_prompt` |
| 6 | Badge is one small footer line; `🧠 Used from memory` is one compact line above it | `llm_client.format_badge`, `pipeline._append_memory_line` |
| 7 | 18 new offline tests (59 total) | `agent/test_smoke.py` |

### New badge / footer shape

```
… brief body …
🧠 Used from memory: 1) home city: Singapore · 2) health: allergic to pollen

`⚡ Nebius · deepseek-ai/DeepSeek-V4.1-Flash-1017-fast · 1702 ms · 186.8 tok/s · 2614 tokens`
```

Both numbers still come from the real Nebius response for that reply (`fallback` when the
model did not answer). The pet opt-in question, when present, is appended after the footer
(it is a conversation turn, not part of the brief).

### Inbound parsing: how it works

`agent/inbound.py` returns `user_text`, `platform_city`, `platform_lines` and the
`segments` that matched. Rules, in order:

1. leading agent mention (`@remy-brief`, `@Remy`, `@remy_brief`) → stripped;
2. fenced blocks that parse as JSON or yaml-ish `key: value` with location/context keys;
3. whole lines starting with a platform label (`User location:`, `Location:`,
   `[context]`, `City:`, `Timezone:`, `Coordinates:`, `metadata:` …) or a quoted footer
   (`> Your location: …`, `> You are in …` — only without a `?`, so "You are in
   Singapore, right?" stays the user's);
4. inline `Label: value` fragments, including bracketed lists
   (`[Context: User location: Los Angeles | Timezone: America/Los_Angeles]`);
5. a sentence wrapper (`The following user context is provided for you: …`);
6. **last-resort guess**: a bare `{"location": …}` blob inside prose.

The city is taken from `location`/`city`/`place`/`region`/`address` (JSON, nested JSON, or
`Label: value`), trimmed at the first comma (`Los Angeles, California, United States` →
`Los Angeles`). `unknown`, `n/a`, placeholders and coordinates-only are **not** a city.

**Nothing is ever invented:** if no rule matches, `user_text` is the input unchanged.

### Assumptions — please verify with one real sample (Hark)

No real ASI:One payload was available on this box, so the patterns above are designed from
the character counts and the observed Los Angeles leak, not from a captured sample.

To check how a real turn is being split:

```bash
REMY_DEBUG_INBOUND=1 … python agent.py      # DEBUG log line per turn:
# inbound raw=83 chars user=16 chars stripped=67 segments=mention,line platform_city='Los'(11)
```

The log carries **lengths, matched labels and the first 3 characters of the platform
city only** — never message text (hard rule #8). For a one-off raw capture add
`REMY_DEBUG_INBOUND_TEXT=1`: the raw turn is appended to `data/inbound-debug.log`
(mode 600, `data/` is gitignored, nothing goes to the agent log). Please delete that file
afterwards.

If the real sample does not match, the fix is a single regex/rule in `inbound.py` — the
rest of the pipeline already consumes "user words" and "platform city" separately.

### City priority, verified live

| turn | city used | saved |
|---|---|---|
| `@remy-brief I'm in Singapore` + `User location: Los Angeles, California` | **Singapore** (message) | `current_city: Singapore` |
| later turn `what's today like?` + `User location: Los Angeles, California` | **Singapore** (memory) | unchanged |
| `@remy-brief what's today like?` + `User location: Los Angeles, California` (fresh user) | **Los Angeles** (platform) + soft line | **nothing** |
| `remember that I live in Singapore` | — | `home_city: Singapore` |
| `@remy-brief what should I watch out for today?` (no city anywhere) | none → one-line ask | nothing |

### Bug found while verifying (fixed in the same commit)

The first live loop still stored `current_city: Los Angeles, California`: the background
extractor sees the assistant reply as context, the reply header contains the platform
city, and the model copied it. Two guards now: the extractor only receives the
**user's own words**, and `extract.drop_unstated_cities` drops any `home_city` /
`current_city` whose value does not appear in the user's message (the prompt also states
"a city named in the reply or in a location line is never a user fact"). Re-ran the same
loop: DB holds only `current_city: Singapore`.

### Tests & live runs this session

| check | result |
|---|---|
| `agent/test_smoke.py` | **59/59 pass**, fully offline, **~5 s** (18 new) |
| New tests | platform location used + soft line + **not saved**; user-stated city overrides memory **and** platform; `I live in X` sets home city; `@mention` stripped; no city anywhere → short warm ask; checker of 10 parser shapes; extractor never sees platform text; unstated-city guard; compact memory line + footer badge; platform-only turn saves nothing |
| `scripts/try_local.py` Singapore example | **5.5 s** end to end (ceiling 20 s) |
| `--loop` v1 repro (Singapore + LA metadata, 4 turns) | 5.1 / 4.8 / 4.9 / 5.1 s, every brief **Singapore**, DB = `current_city: Singapore` |
| `--loop` home + platform | `remember that I live in Singapore` → 1.5 s, later briefs Singapore, DB = `home_city: Singapore` |
| `--loop` pure platform (LA only) | 5.3 s, `Using Los Angeles from your ASI:One location — tell me if you're somewhere else.`, DB empty |
| No city anywhere | 1.5 s, `Remy · happy to help — which city are you in? …` |
| Recall/forget/help | 2 ms / 2 ms / 0 ms |
| Hard rules 1–9 | ack-first, 15 s guard + template fallback, `Remy` header, real weather+search+LLM, telemetry, real badge, proxy only for Nebius, no secrets or message text in logs |

Files touched: `agent/inbound.py` (new), `agent/pipeline.py`, `agent/intent.py`,
`agent/memory.py`, `agent/extract.py`, `agent/llm_client.py`, `agent/test_smoke.py`,
`agent/.env.example`, `README.md`, `docs/STATUS.md`. `remy.service`,
`/opt/remy/shipmas-starter` and `agent/.env` untouched.

---


## v2 · Hark's v1 review — DONE (local commits only, not pushed)

All three points from the review are implemented, tested and verified live against the
real APIs. No changes to `remy.service`, `/opt/remy/shipmas-starter` or `agent/.env`.

| # | feedback | what changed |
|---|---|---|
| 1 | December brief linked May/July 2026 events | query names current month+year; Tavily asked for last 14 days (`days`/`time_range`); `agent/freshness.py` drops items whose title/snippet/url is clearly in the past; prompt says drop + "one line if nothing current" |
| 2 | "Your topics" + mpox counts with no saved interests | label is `📰 Today in <City>:` unless interests exist (both prompt and template, code-enforced); light local query (MRT/bus changes, road closures, openings); skip crime/disease; one-line invite to name topics |
| 3 | tests | 41 offline tests (14 new), all pass in ~5 s |

### Verification this session

| check | result |
|---|---|
| `agent/test_smoke.py` | **41/41 pass**, offline, **~5 s** (was 27 tests / ~19 s) |
| `scripts/try_local.py` Singapore example (corgi Mochi) | **5.0 s** end to end, ceiling 20 s |
| `--loop`: brief / remember / recall / forget / help | 4.9 s / 1.5 s / 1 ms / 1 ms / 0 ms |
| Live Singapore brief content | nearby = "Good Pet Fair, ends today", "World Christmas Market"; topics = "new TEL/DTL stations open 26 Dec", "last trains extended past 1am on Christmas Eve". No May/July items, no mpox, label `📰 Today in Singapore:`, invite present |
| Live query strings | `events and things to do in Singapore December 2026 this week pet-friendly` · `Singapore MRT bus service changes, road closures and new shop openings December 2026` |
| Hard rules 1–9 | untouched: ack first, 15 s guard + template fallback, `Remy` header, real weather+search+LLM, telemetry, badge from real usage, proxy only for Nebius, no secrets in logs |

### Design notes worth a reviewer's eye

- **Freshness is conservative.** No date in title/snippet/url → kept. A date today or in
  the future → kept. Only an explicit past date (or `last year` / an earlier year) drops
  the item, so ordinary evergreen "things to do this week" links survive.
- **Tavily freshness knobs.** `days` (documented for `topic=news`) and `time_range`
  (documented for `general`) are both sent; if the upstream ignores one, the code-side
  filter and the query text still do the work.
- **Local-news query is a different sentence on purpose.** Two near-identical queries
  return the same hits, which put identical links under both sections in a live run.
  The local query targets concrete light news, uses `topic=general` (the `news` index
  returned off-city results and near-duplicates), and topics are de-duplicated against
  nearby URLs in code.
- **Label is enforced in code.** If the model writes `📰 Your topics:` while no
  interests are saved, `_force_topics_label` rewrites that line; the invite line is
  appended by code if the model omits it.
- **Unsourced bullets are dropped.** A model bullet matching no supplied result is an
  invented or remembered old event, so `_restore_links` removes it instead of showing a
  link-less line.

### Commits (local, in order)

`feat(freshness)` · `fix(brief)` · `test:` · `docs(readme)` — see `git log`.

---

## TL;DR

Steps 0–3 of `TASK.md` are **done** and committed locally (nothing pushed, no remotes added).
Re-ran everything against the real APIs this session: 27 offline tests pass and every live
prompt comes back inside the SLA. One real bug was found and fixed (duplicate facts when the
rule writer and the LLM extractor disagreed on plurality — see “Fixed this session”).

**Action needed from Hark/zoey:** set `NEBIUS_MODEL_ID` in `agent/.env` (symlink to the live
`.env`). I did not touch `.env`. Recommended value below.

### Verified this session

| check | result |
|---|---|
| `agent/test_smoke.py` | **27/27 pass**, offline (~12 s) |
| Live brief, example prompt | **5.5 s** end to end (ceiling 20 s) |
| Live `remember` → `recall` → `forget` | 1.6 s write, <10 ms reads, dedup correct |
| `help` / no-city / recall-by-number | correct, <10 ms |
| Hard rules 1–9 | spot-checked in code: ack-first, 15 s guard, `Remy` header, real weather+search+LLM, `channel: fetch` + `u_`+24 hex telemetry, Nebius badge from real usage, proxy only for Nebius (`tools.py` uses `trust_env=False`), no secrets in logs |

### Fixed this session

- **Duplicate facts (plural mismatch).** `remember that I'm allergic to peanuts` stored two
  rows: the rule writer wrote subject `peanuts`, the background LLM extractor wrote `peanut`,
  and `ON CONFLICT(uid, kind, subject)` cannot merge different strings. `_norm_subject` now
  folds simple English plurals (`peanuts→peanut`, `allergies→allergy`, but leaves `status`,
  `analysis`, `class` intact), so both writers collide and overwrite. Regression test added:
  `test_plural_and_singular_subject_do_not_duplicate`. Commit `fix(memory): fold simple
  plurals…`.

## Step 0 · Model benchmark — DONE

`docs/model-benchmark.md`, generated by `scripts/bench_models.py` (candidates resolved from
live `GET /v1/models`, so no retired ids). 3 runs each, `max_tokens=350`, ~1.9k input tokens,
all traffic through `NEBIUS_PROXY`.

| model | thinking | median latency | median tok/s | out tokens | truncated |
|---|---|---|---|---|---|
| `deepseek-ai/DeepSeek-V4.1-Flash-1017-fast` | off | **1139 ms** | **258.0** | 294 | 0/3 |
| `zai-org/GLM-5.3-Flash` | off | 3600 ms | 97.2 | 350 | 3/3 |
| `google/gemma-3-27b-it` | on | 3749 ms | 56.7 | 212 | 0/3 |
| `zai-org/GLM-5.4` | off | 4389 ms | 71.8 | 332 | 0/3 |
| `Qwen/Qwen3-30B-A3B-Instruct-2507` | off | 8572 ms | 29.2 | 250 | 3/3 |

**Recommendation: `NEBIUS_MODEL_ID=deepseek-ai/DeepSeek-V4.1-Flash-1017-fast`**
Fastest *and* the only one that both finished naturally and produced a well-formed brief.
Four of five candidates are hybrid reasoning models — with thinking left on, the whole
`max_tokens` budget went to hidden reasoning and `content` came back empty or truncated.
The client therefore sends `chat_template_kwargs: {"thinking": false}` for those families.
Noisy benchmark caveat: run-to-run spread on the 1-vCPU box is real (one DeepSeek run hit
6.5 s); it is still the fastest by a wide margin.

## Step 1 · v1 brief pipeline — DONE

- `agent/tools.py` — Open-Meteo geocoding (population-aware match, so "Lisbon" is Portugal,
  not Ohio) + hourly forecast (temp, precip prob, UV, wind); Tavily nearby + topics.
  **Direct, never proxied** (`trust_env=False`), own 5 s timeout per call, failures degrade
  per section.
- `agent/intent.py` — rule-based intent and city extraction, zero LLM on the hot path.
- `agent/pipeline.py` — `asyncio.gather` fan-out → one Nebius call (`LLM_TIMEOUT_SECONDS`,
  default 8 s, ~350 output tokens) → structured markdown. On any LLM failure a code template
  renders the raw tool data with the same header and a `fallback` badge.
- Reply format matches TASK Step 1 (header line, 🌤 / 📍 / 📰 / 🐾 / 🧠 / badge). A code-side
  `_restore_links` pass re-attaches a URL from the same data row if the model drops one.
- No city → short question, not a broken brief. Unknown city → honest "couldn't find".
- Starter ack, 15 s `asyncio.wait_for` guard, telemetry and mailbox are all preserved.

## Step 2 · Memory v1 (SQLite) — DONE

`agent/memory.py` (written fresh), `agent/extract.py`, wired through `pipeline.run_pipeline`.

- `data/memory.db`, WAL. uid = `HMAC-SHA256(MEMORY_KEY, sender)` truncated to 32 hex;
  test asserts the raw sender never appears in the `.db`/`-wal`/`-shm` bytes.
  `MEMORY_KEY` missing → `data/memory.key` generated once, mode 600.
- Tables `facts`, `pets`, `pet_events`, `turns` per design §4. Same kind+subject overwrites.
  `plan` expires the day after its date (`purge_expired`). `turns` keeps the last 6,
  purged after 7 days.
- Extraction: background task **after** the reply, one Nebius call, strict JSON
  `{"upsert":[...],"delete":[...]}`, schema-validated, dropped silently on failure.
- Recall in code (no LLM), max 8 facts: today/tomorrow plans → home city → allergies →
  birthdays within 7 days → relevant interests. Listed under `🧠 Used from memory:` numbered.
- Commands: recall lists numbered facts; `forget <n>`, `forget <kind>`, `forget <words>`,
  `forget everything`.
- Pets are opt-in: one gentle ask, then `pending` → `active` on yes or `declined` on no/
  ignore; declined pets are never re-asked unless the user brings them up. Due dates are
  computed in code (`last_date + interval_days`), shown when ≤ 7 days away.

## Step 3 · Tests — DONE

- `agent/test_smoke.py`: **41 tests, all pass, fully offline** (~5 s; tools + LLM faked).
  Covers: ack-before-reply ordering, `Remy` header, LLM timeout → template fallback,
  SLA guard, LLM exception safety, remember/recall/forget round-trip, plan expiry,
  overwrite-by-subject, plural/singular dedup, invalid-JSON extraction dropped, pet
  ask-once/decline/yes, no raw sender in DB, telemetry payload shape (`channel: fetch`,
  `u_` + 24 hex, ingest key, no sender), intent + city + pet-name parsing.
- `scripts/try_local.py "<prompt>"` runs the full pipeline without uAgents and prints the
  reply plus end-to-end ms with an OK/TOO SLOW verdict. `--loop`, `--json`, `--intent`.
- Measured locally (real APIs, real Nebius): brief 5.2 s, remember 1.3 s, recall/forget/help
  < 5 ms. Every README example prompt is under 20 s.

## How to run

```bash
cd /opt/remy/remy-agent
/opt/remy/.venv/bin/pip install -r agent/requirements.txt       # already satisfied

# local, no uAgents, no telemetry
REMY_DATA_DIR=/tmp/remy-local NEBIUS_MODEL_ID=deepseek-ai/DeepSeek-V4.1-Flash-1017-fast \
  /opt/remy/.venv/bin/python scripts/try_local.py "I'm in Singapore with my corgi Mochi - what should we watch out for today?"

# tests
cd agent && /opt/remy/.venv/bin/python test_smoke.py

# re-run the benchmark
/opt/remy/.venv/bin/python scripts/bench_models.py
```

## Known issues / not done

1. **`NEBIUS_MODEL_ID` is unset in the live `.env`.** Until Hark/zoey set it, the agent's
   replies use the code-template fallback (still useful, badge says `fallback`). I did not
   edit `.env`, per the rules. `NEBIUS_BASE_URL` in `.env` lacks the `/v1` suffix — the
   client appends it, so that works as-is.
2. Air quality / pollen is not fetched (design §5 marks it optional). The allergy line
   comes from memory only, never from invented pollen data.
3. No scheduled push to ASI:One (design §4.5 / risk table: unverified, deliberately out of scope).
4. `agent/register_stub.py` is still the starter's version — unused by the pipeline, left
   untouched so the cutover keeps the existing agent identity.
5. Pretty-printed logs only carry lengths/timings/error types; verified by grep, but the
   live service folder was not modified (per AGENTS.md).

## Repo notes

- Commits are local only. No remote added, nothing pushed.
- `.env`, `data/`, `*.db`, `*.key`, `__pycache__/`, `.venv/` are gitignored.
- `agent/README.md` is still the starter's file and is stale; the root `README.md` is the
  real one. Left in place so the starter diff stays readable — safe to delete at cutover.
- `LICENSE.starter` retained for attribution; add a top-level MIT `LICENSE` for
  `jiusilab/remy-agent` when Hark publishes.
