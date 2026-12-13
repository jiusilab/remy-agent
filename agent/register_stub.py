"""
Agentverse registration helper.
Prints your agent1q... address, canonical Agentverse profile URL, optional @handle link,
and readiness checks.
"""

from __future__ import annotations

import os
from urllib.parse import quote

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from agent import is_placeholder_seed
from llm_client import resolve_llm_config


def get_agent_address() -> str:
    seed = os.getenv("AGENT_SEED", "").strip()
    if is_placeholder_seed(seed):
        return "(set a unique AGENT_SEED in .env first)"
    name = os.getenv("AGENT_NAME", "shipmas-specialist")
    try:
        from uagents import Agent

        agent = Agent(name=name, seed=seed)
        return str(agent.address)
    except ImportError:
        return "(install requirements.txt to derive your live agent1q... address)"


def main() -> None:
    seed = os.getenv("AGENT_SEED", "").strip()
    handle = os.getenv("NEXT_PUBLIC_FETCH_HANDLE", "").strip().lstrip("@")
    address = get_agent_address()
    project_id = os.getenv("MS_PROJECT_ID", "").strip()
    ingest_key = os.getenv("MS_INGEST_KEY", "").strip()
    llm_cfg = resolve_llm_config()
    has_live_address = address.startswith("agent1")
    profile_url = (
        f"https://agentverse.ai/agents/details/{address}/profile"
        if has_live_address
        else "(derived once AGENT_SEED is set and requirements.txt is installed)"
    )

    print("=== Fetch.ai Registration Card ===")
    print(f"Agent name:         {os.getenv('AGENT_NAME', 'shipmas-specialist')}")
    print(f"Agentverse address: {address}")
    print(f"Public profile URL: {profile_url}")
    if handle and handle != "your-agent-handle":
        print(f"ASI:One handle:     @{handle} (claim on Agentverse first)")
        print(f"Direct ASI:One URL: https://asi1.ai/ai/{quote(handle, safe='')}")
    print(
        f"LLM provider/model: {llm_cfg['provider']} | "
        f"{llm_cfg['model_id'] or 'MISSING (set NEBIUS_API_KEY + NEBIUS_MODEL_ID, or OPENAI_API_KEY)'}"
    )
    print(
        f"Shipmas telemetry:  {'READY' if (project_id and ingest_key) else 'MISSING MS_PROJECT_ID / MS_INGEST_KEY'}"
    )
    print("")
    if is_placeholder_seed(seed):
        print("ACTION REQUIRED: generate a unique AGENT_SEED before running agent.py:")
        print('  python3 -c "import secrets; print(secrets.token_hex(24))"')
        print("")
    print("Next steps (3 minutes):")
    print("1. Run `python3 agent.py` and open the Agent Inspector URL printed in your terminal.")
    print("2. Click Connect -> Mailbox in Agentverse, then fill in your Agentverse profile README/description so ASI:One indexes it.")
    print("3. Test your agent via the Inspector or https://asi1.ai (verify a <15s reply).")
    print("4. Paste your Agentverse Public profile URL into https://app.merryshipmas.com/ms/build.")
    print("5. Click 'Connect your app' on /ms/build and copy MS_PROJECT_ID + MS_INGEST_KEY into .env.")


if __name__ == "__main__":
    main()
