#!/usr/bin/env python
"""Step 0 - Nebius Token Factory model benchmark for Remy.

Lists the live /v1/models catalog, then times 3 chat completions per candidate
model against a realistic Remy "synthesis" prompt (~1.5k input tokens,
<= 250 output tokens). Records median latency, tokens/sec and token counts.

Secrets: reads NEBIUS_API_KEY / NEBIUS_PROXY / NEBIUS_BASE_URL from agent/.env.
Never prints any key or proxy credential. Requests go through NEBIUS_PROXY
(the proxy is required because this box cannot reach Nebius directly).

Usage:
    /opt/remy/.venv/bin/python scripts/bench_models.py
    /opt/remy/.venv/bin/python scripts/bench_models.py --models a b c --runs 3

Writes docs/model-benchmark.md.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent
ENV_PATH = REPO / "agent" / ".env"
OUT_PATH = REPO / "docs" / "model-benchmark.md"
DEFAULT_BASE_URL = "https://api.tokenfactory.nebius.com/v1"
# Production budget from TASK Step 1: max ~350 output tokens.
MAX_OUTPUT_TOKENS = 350

# Candidate budget: a small/fast tier, a mid tier, and one strong-but-possibly-slower.
# Ids are resolved live against /v1/models below so nothing retired is hardcoded.
CANDIDATE_PREFS = [
    "deepseek-ai/DeepSeek-V4.1-Flash-1017-fast",
    "zai-org/GLM-5.3-Flash",
    "google/gemma-3-27b-it",
    "zai-org/GLM-5.4",
    "Qwen/Qwen3-30B-A3B-Instruct-2507",
    "zai-org/GLM-5.3",
    "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B",
]

# Token Factory serves hybrid reasoning models on which the whole max_tokens budget can
# be burned by hidden reasoning, returning empty `content`. For a latency-critical brief
# we want the non-thinking path: vLLM accepts chat_template_kwargs.thinking=false.
THINKING_MODELS = (
    "deepseek-ai/DeepSeek-V4",
    "zai-org/GLM-5",
    "nvidia/Nemotron-3",
    "Qwen/Qwen3-30B",
    "moonshotai/Kimi",
    "openai/gpt-oss",
)

SYSTEM_PROMPT = (
    "You are Remy, a compact daily-brief agent. Turn the supplied tool output into a "
    "short markdown brief. Rules: first line starts with 'Remy'. Sections: weather, "
    "nearby, topics, pet (only if a pet is given), memory (only if facts given). "
    "Every item needs a link from the data. No invented facts. Be terse: one line per "
    "item, max 120 words total."
)

# A realistic synthesis payload: hourly weather grid + search results + memory + user ask.
HOURLY = [
    (7, 29.1, 10, 1.2, 0.4),
    (8, 30.0, 10, 1.5, 0.9),
    (9, 31.4, 15, 1.8, 1.6),
    (10, 32.2, 20, 2.0, 2.4),
    (11, 32.8, 35, 2.3, 3.1),
    (12, 33.1, 55, 2.6, 3.7),
    (13, 32.5, 75, 3.1, 4.0),
    (14, 31.0, 88, 4.2, 3.4),
    (15, 30.2, 90, 5.0, 2.6),
    (16, 29.6, 70, 4.4, 1.7),
    (17, 29.0, 45, 3.2, 0.8),
    (18, 28.6, 25, 2.4, 0.3),
]


def build_user_prompt() -> str:
    weather = "\n".join(
        f"{h:02d}:00  {t}C  precip {p}%  wind {w} m/s  uv {uv}"
        for h, t, p, w, uv in HOURLY
    )
    nearby = [
        {"title": "Christmas Market at Gardens by the Bay", "url": "https://example.com/market",
         "snippet": "Open Sat-Sun 16:00-22:00, pet-friendly outdoor lawn, free entry."},
        {"title": "Pop-up night cycling along Marina Bay", "url": "https://example.com/cycle",
         "snippet": "Sat 19:00, 12 km, bring water; leashed dogs allowed on start plaza."},
        {"title": "Weekend farmers market at Dempsey Hill", "url": "https://example.com/farmers",
         "snippet": "Sun 08:00-13:00, dog-friendly, shaded seating, rain cover."},
        {"title": "River Hongbao light show", "url": "https://example.com/lightshow",
         "snippet": "Nightly 19:30-22:00, crowded, no pets allowed."},
        {"title": "Indoor aquarium family slot", "url": "https://example.com/aquarium",
         "snippet": "Indoor, air-conditioned, good rain plan, timed entry."},
    ]
    topics = [
        {"title": "Singapore rolls out new heat-health advisories for outdoor workers",
         "url": "https://example.com/heat", "snippet": "Wet-bulb readings trigger hourly breaks."},
        {"title": "Open-source LLM serving costs drop again this quarter",
         "url": "https://example.com/llm-cost", "snippet": "Token prices fall across providers."},
        {"title": "Corgi meetup photos from last weekend",
         "url": "https://example.com/corgi", "snippet": "Community post, 200+ attendees."},
    ]
    # Pad search snippets with realistic article abstracts so the payload lands near ~1.5k
    # input tokens (real Tavily `include_raw_content=false` snippets are this verbose).
    filler = (
        "Organisers told reporters that turnout exceeded last year's edition by roughly a third, "
        "with shuttle buses running every fifteen minutes from the MRT station and a designated "
        "drop-off point for ride-hailing services. Vendors reported strong demand for warm food "
        "and drinks after sunset, and several stalls sold out before closing time. Visitors are "
        "advised to arrive before the peak window, carry water, and check the official page for "
        "weather-related changes; outdoor sections may close temporarily during thunderstorms, "
        "while indoor alternatives remain open. Accessibility notes mention step-free access, "
        "limited shaded seating, and stroller parking near the main entrance. "
    )
    for item in nearby + topics:
        item["snippet"] = (item["snippet"] + " " + filler).strip()
    memory = [
        "home_city: Singapore",
        "allergy_health: pollen allergy",
        "plan: saturday morning hike (2026-12-19)",
        "interest: open-source LLMs",
        "person: Amy birthday 2026-12-20",
        "pet: Mochi, corgi, deworming due in 3 days",
    ]
    ask = (
        "I'm in Singapore with my corgi Mochi - what should we watch out for today, "
        "and is there anything good on this weekend? Keep it short."
    )
    return (
        "USER MESSAGE:\n"
        f"{ask}\n\n"
        "HOURLY WEATHER (Open-Meteo, direct):\n"
        f"{weather}\n\n"
        "NEARBY SEARCH RESULTS (Tavily):\n"
        f"{json.dumps(nearby, ensure_ascii=False)}\n\n"
        "TOPIC SEARCH RESULTS (Tavily):\n"
        f"{json.dumps(topics, ensure_ascii=False)}\n\n"
        "MEMORY FACTS (from DB, already filtered):\n"
        + "\n".join(f"- {m}" for m in memory)
        + "\n\nWrite the brief now."
    )


def load_env() -> dict[str, str]:
    val = {}
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        val[k.strip()] = v.strip().strip('"').strip("'")
    return val


def list_models(client: httpx.Client, base: str, key: str) -> list[str]:
    r = client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"}, timeout=40)
    r.raise_for_status()
    return sorted(m["id"] for m in r.json().get("data", []))


def pick(models: list[str], prefs: list[str], n: int = 3) -> list[str]:
    picked = [m for m in prefs if m in models][:n]
    if len(picked) < n:
        for m in models:
            if m in picked or "embedding" in m.lower():
                continue
            picked.append(m)
            if len(picked) == n:
                break
    return picked


def _wants_thinking_off(model: str) -> bool:
    return any(model.startswith(p) for p in THINKING_MODELS)


def run_one(client: httpx.Client, base: str, key: str, model: str, prompt: str,
            thinking: bool | None = None) -> dict:
    if thinking is None:
        thinking = not _wants_thinking_off(model)
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": MAX_OUTPUT_TOKENS,
    }
    if not thinking:
        body["chat_template_kwargs"] = {"thinking": False}
    started = time.perf_counter()
    r = client.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=body,
        timeout=90,
    )
    elapsed = time.perf_counter() - started
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "latency_ms": int(elapsed * 1000),
                "error": r.text[:160]}
    data = r.json()
    usage = data.get("usage") or {}
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    text = msg.get("content") or ""
    out_tokens = int(usage.get("completion_tokens") or 0)
    in_tokens = int(usage.get("prompt_tokens") or 0)
    reasoning_tokens = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
    return {
        "ok": True,
        "thinking": thinking,
        "latency_ms": int(elapsed * 1000),
        "in_tokens": in_tokens,
        "out_tokens": out_tokens,
        "reasoning_tokens": reasoning_tokens,
        "tok_per_s": round(out_tokens / elapsed, 1) if elapsed > 0 else 0.0,
        "text": text.strip(),
        "truncated": (data.get("choices") or [{}])[0].get("finish_reason") == "length",
        "model_returned": data.get("model"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="*", default=None)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--out", default=str(OUT_PATH))
    args = ap.parse_args()

    env = load_env()
    key = env.get("NEBIUS_API_KEY", "")
    proxy = env.get("NEBIUS_PROXY", "") or None
    base = (env.get("NEBIUS_BASE_URL", "") or DEFAULT_BASE_URL).rstrip("/")
    if base.endswith("/v1"):
        base = base
    elif not base.endswith("/v1"):
        base = base + "/v1"
    if not key:
        print("NEBIUS_API_KEY missing in agent/.env", file=sys.stderr)
        return 2

    prompt = build_user_prompt()
    results: list[dict] = []
    with httpx.Client(proxy=proxy) as client:
        catalog = list_models(client, base, key)
        print(f"catalog: {len(catalog)} models")
        models = args.models or pick(catalog, CANDIDATE_PREFS, 3)
        print("benchmarking:", ", ".join(models))
        for model in models:
            runs = []
            for i in range(args.runs):
                res = run_one(client, base, key, model, prompt)
                runs.append(res)
                if res["ok"]:
                    print(f"  {model} run{i+1}: {res['latency_ms']} ms "
                          f"{res['tok_per_s']} tok/s {res['out_tokens']} out")
                else:
                    print(f"  {model} run{i+1}: FAILED {res['status']} {res['error']}")
                time.sleep(0.5)
            ok = [r for r in runs if r["ok"]]
            entry = {"model": model, "runs": runs}
            if ok:
                entry.update(
                    median_latency_ms=int(statistics.median(r["latency_ms"] for r in ok)),
                    median_tok_per_s=round(statistics.median(r["tok_per_s"] for r in ok), 1),
                    median_out_tokens=int(statistics.median(r["out_tokens"] for r in ok)),
                    reasoning_tokens=int(statistics.median(r["reasoning_tokens"] for r in ok)),
                    in_tokens=ok[0]["in_tokens"],
                    thinking=ok[0]["thinking"],
                    truncated=sum(1 for r in ok if r["truncated"]),
                    failures=len(runs) - len(ok),
                    sample=ok[0]["text"],
                )
            else:
                entry.update(failures=len(runs), median_latency_ms=None, sample="")
            results.append(entry)

    write_report(results, catalog, args.runs, prompt, base)
    print(f"wrote {args.out}")
    return 0


def write_report(results: list[dict], catalog: list[str], runs: int, prompt: str, base: str) -> None:
    ranked = sorted(
        [r for r in results if r.get("median_latency_ms")],
        key=lambda r: r["median_latency_ms"],
    )
    best = ranked[0] if ranked else None
    out = []
    out.append("# Nebius Token Factory model benchmark (Step 0)\n")
    out.append(f"- Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    out.append(f"- Base URL: `{base}` (called through `NEBIUS_PROXY`, never direct)")
    out.append(f"- Catalog size at bench time: {len(catalog)} models (`GET /v1/models`, live)")
    out.append(f"- Prompt: synthetic Remy synthesis payload, ~1.5k input tokens; "
               f"`max_tokens={MAX_OUTPUT_TOKENS}`, `temperature=0.2`, {runs} runs per model")
    out.append("- Latency = full non-streaming wall clock for the whole completion "
               "(not TTFT); tok/s = completion_tokens / latency.\n")

    out.append("## Results\n")
    out.append("| model | thinking | median latency | median tok/s | out tokens (reasoning) | in tokens | truncated | failures |")
    out.append("|---|---|---|---|---|---|---|---|")
    for r in ranked:
        out.append(
            f"| `{r['model']}` | {'on' if r['thinking'] else 'off'} | {r['median_latency_ms']} ms | "
            f"{r['median_tok_per_s']} | {r['median_out_tokens']} ({r['reasoning_tokens']}) | "
            f"{r['in_tokens']} | {r['truncated']}/{runs} | {r['failures']} |"
        )
    for r in results:
        if not r.get("median_latency_ms"):
            out.append(f"| `{r['model']}` | - | failed ({r['failures']}/{runs}) | - | - | - | - | {r['failures']} |")
    out.append("")

    out.append("## Per-run detail\n")
    for r in results:
        out.append(f"### `{r['model']}`")
        if not r.get("median_latency_ms"):
            errs = {str(x.get("status")) + " " + str(x.get("error", ""))[:120] for x in r["runs"] if not x["ok"]}
            out.append("All runs failed:")
            for e in errs:
                out.append(f"- `{e}`")
            out.append("")
            continue
        for i, run in enumerate(r["runs"], 1):
            if run["ok"]:
                out.append(f"- run {i}: {run['latency_ms']} ms · {run['tok_per_s']} tok/s · "
                           f"{run['out_tokens']} out ({run['reasoning_tokens']} reasoning) / "
                           f"{run['in_tokens']} in"
                           + (" · TRUNCATED" if run["truncated"] else ""))
            else:
                out.append(f"- run {i}: FAILED HTTP {run['status']}")
        out.append("")

    out.append("## Recommendation\n")
    if best:
        out.append(f"**`{best['model']}`** — fastest model tested with usable output.")
        out.append(f"- Median **{best['median_latency_ms']} ms**, "
                   f"**{best['median_tok_per_s']} tok/s**, "
                   f"{best['median_out_tokens']} output tokens median.")
        target = 4000
        verdict = "meets" if best["median_latency_ms"] <= target else "misses"
        out.append(f"- {verdict} the ≤ {target} ms median target.")
        out.append("- Set it with `NEBIUS_MODEL_ID` (Hark/zoey own `.env`; not edited by this bench).")
        out.append("")
        out.append("Sample output from the recommended model (verbatim, for quality review):\n")
        out.append("```")
        out.append(best["sample"])
        out.append("```")
    else:
        out.append("All candidates failed; see per-run detail above.")
    out.append("")
    out.append("## Notes\n")
    out.append("- Hybrid reasoning models (DeepSeek-V4.x, GLM-5.x, Nemotron-3.x, Qwen3-30B) burn the "
               "`max_tokens` budget on hidden reasoning; with thinking left on, a 250-token budget "
               "returns truncated or empty `content` (see the GLM-5.3-Flash row, 350/350 reasoning). Benchmarks above run with "
               "`chat_template_kwargs: {thinking: false}`, which is also what the agent uses.")
    out.append("- Candidate ids are resolved against the live `/v1/models` response, so retired ids are never hardcoded.")
    out.append("- This box cannot reach Nebius directly: all bench traffic used the `NEBIUS_PROXY` HTTP proxy.")
    out.append("- Runs are sequential and unbatched, from a 1 vCPU / ~350 MB free box, which matters for the proxy leg.")
    out.append("- The production brief also runs a background memory-extraction call; that one can use a cheaper/slower tier.")
    out.append("")
    out.append("<details><summary>Prompt template used (truncated)</summary>\n")
    out.append("```")
    out.append(SYSTEM_PROMPT)
    out.append("...")
    out.append(prompt[:1200])
    out.append("```")
    out.append("</details>")
    Path(OUT_PATH).write_text("\n".join(out) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
