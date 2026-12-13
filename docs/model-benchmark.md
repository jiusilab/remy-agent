# Nebius Token Factory model benchmark (Step 0)

- Generated: 2026-12-13 13:06 UTC
- Base URL: `https://api.tokenfactory.nebius.com/v1` (called through `NEBIUS_PROXY`, never direct)
- Catalog size at bench time: 24 models (`GET /v1/models`, live)
- Prompt: synthetic Remy synthesis payload, ~1.5k input tokens; `max_tokens=350`, `temperature=0.2`, 3 runs per model
- Latency = full non-streaming wall clock for the whole completion (not TTFT); tok/s = completion_tokens / latency.

## Results

| model | thinking | median latency | median tok/s | out tokens (reasoning) | in tokens | truncated | failures |
|---|---|---|---|---|---|---|---|
| `deepseek-ai/DeepSeek-V4.1-Flash-1017-fast` | off | 1139 ms | 258.0 | 294 (0) | 1902 | 0/3 | 0 |
| `zai-org/GLM-5.3-Flash` | off | 3600 ms | 97.2 | 350 (350) | 1913 | 3/3 | 0 |
| `google/gemma-3-27b-it` | on | 3749 ms | 56.7 | 212 (0) | 2009 | 0/3 | 0 |
| `zai-org/GLM-5.4` | off | 4389 ms | 71.8 | 332 (0) | 1914 | 0/3 | 0 |

## Per-run detail

### `deepseek-ai/DeepSeek-V4.1-Flash-1017-fast`
- run 1: 1028 ms · 246.9 tok/s · 254 out (0 reasoning) / 1902 in
- run 2: 1249 ms · 268.1 tok/s · 335 out (0 reasoning) / 1902 in
- run 3: 1139 ms · 258.0 tok/s · 294 out (0 reasoning) / 1902 in

### `zai-org/GLM-5.3-Flash`
- run 1: 3600 ms · 97.2 tok/s · 350 out (350 reasoning) / 1913 in · TRUNCATED
- run 2: 3992 ms · 87.7 tok/s · 350 out (350 reasoning) / 1913 in · TRUNCATED
- run 3: 3047 ms · 114.9 tok/s · 350 out (350 reasoning) / 1913 in · TRUNCATED

### `google/gemma-3-27b-it`
- run 1: 3749 ms · 64.3 tok/s · 241 out (0 reasoning) / 2009 in
- run 2: 5016 ms · 42.3 tok/s · 212 out (0 reasoning) / 2009 in
- run 3: 3719 ms · 56.7 tok/s · 211 out (0 reasoning) / 2009 in

### `zai-org/GLM-5.4`
- run 1: 4812 ms · 71.1 tok/s · 342 out (0 reasoning) / 1914 in
- run 2: 4389 ms · 75.6 tok/s · 332 out (0 reasoning) / 1914 in
- run 3: 4384 ms · 71.8 tok/s · 315 out (0 reasoning) / 1914 in

## Recommendation

**`deepseek-ai/DeepSeek-V4.1-Flash-1017-fast`** — fastest model tested with usable output.
- Median **1139 ms**, **258.0 tok/s**, 294 output tokens median.
- meets the ≤ 4000 ms median target.
- Set it with `NEBIUS_MODEL_ID` (Hark/zoey own `.env`; not edited by this bench).

Sample output from the recommended model (verbatim, for quality review):

```
Remy brief

**Weather**
- Hot and humid morning, then storms: 88–90% rain 14:00–15:00, UV peaks ~4.0 at 13:00 ([forecast](https://open-meteo.com/))

**Nearby**
- [Christmas Market, Gardens by the Bay](https://example.com/market): Sat–Sun 16:00–22:00, pet-friendly lawn, free
- [Dempsey Hill farmers market](https://example.com/farmers): Sun 08:00–13:00, dog-friendly, rain cover
- [Indoor aquarium](https://example.com/aquarium): air-conditioned rain plan
- [River Hongbao](https://example.com/lightshow): no pets allowed

**Topics**
- [Heat-health advisories](https://example.com/heat) for outdoor workers
- [Open-source LLM serving costs](https://example.com/llm-cost) down again

**Pet**
- Mochi: avoid midday heat, walk early; deworming due in 3 days

**Memory**
- Pollen allergy — check air quality
- Saturday morning hike planned; Amy's birthday Sunday
```

## Notes

- Hybrid reasoning models (DeepSeek-V4.x, GLM-5.x, Nemotron-3.x, Qwen3-30B) burn the `max_tokens` budget on hidden reasoning; with thinking left on, a 250-token budget returns truncated or empty `content`. Benchmarks above run with `chat_template_kwargs: {thinking: false}`, which is also what the agent uses.
- Candidate ids are resolved against the live `/v1/models` response, so retired ids are never hardcoded.
- This box cannot reach Nebius directly: all bench traffic used the `NEBIUS_PROXY` HTTP proxy.
- Runs are sequential and unbatched, from a 1 vCPU / ~350 MB free box, which matters for the proxy leg.
- The production brief also runs a background memory-extraction call; that one can use a cheaper/slower tier.

<details><summary>Prompt template used (truncated)</summary>

```
You are Remy, a compact daily-brief agent. Turn the supplied tool output into a short markdown brief. Rules: first line starts with 'Remy'. Sections: weather, nearby, topics, pet (only if a pet is given), memory (only if facts given). Every item needs a link from the data. No invented facts. Be terse: one line per item, max 120 words total.
...
USER MESSAGE:
I'm in Singapore with my corgi Mochi - what should we watch out for today, and is there anything good on this weekend? Keep it short.

HOURLY WEATHER (Open-Meteo, direct):
07:00  29.1C  precip 10%  wind 1.2 m/s  uv 0.4
08:00  30.0C  precip 10%  wind 1.5 m/s  uv 0.9
09:00  31.4C  precip 15%  wind 1.8 m/s  uv 1.6
10:00  32.2C  precip 20%  wind 2.0 m/s  uv 2.4
11:00  32.8C  precip 35%  wind 2.3 m/s  uv 3.1
12:00  33.1C  precip 55%  wind 2.6 m/s  uv 3.7
13:00  32.5C  precip 75%  wind 3.1 m/s  uv 4.0
14:00  31.0C  precip 88%  wind 4.2 m/s  uv 3.4
15:00  30.2C  precip 90%  wind 5.0 m/s  uv 2.6
16:00  29.6C  precip 70%  wind 4.4 m/s  uv 1.7
17:00  29.0C  precip 45%  wind 3.2 m/s  uv 0.8
18:00  28.6C  precip 25%  wind 2.4 m/s  uv 0.3

NEARBY SEARCH RESULTS (Tavily):
[{"title": "Christmas Market at Gardens by the Bay", "url": "https://example.com/market", "snippet": "Open Sat-Sun 16:00-22:00, pet-friendly outdoor lawn, free entry. Organisers told reporters that turnout exceeded last year's edition by roughly a third, with shuttle buses running every fifteen minutes from the MRT station and a designated drop-off point for ride-hailing services. Vendors reported strong demand fo
```
</details>
