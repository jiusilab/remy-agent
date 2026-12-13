"""Automated unit + HTTP smoke tests for fetch-agent/."""

from __future__ import annotations

import asyncio
import io
import json
import os
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import agent
import fetch_users_ping


class _MockServer:
    def __init__(self) -> None:
        self.ingest_calls: list[dict] = []
        self.llm_calls: list[dict] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw or "{}")

                if self.path == "/api/v1/public/users":
                    parent.ingest_calls.append(
                        {
                            "ingest_key": self.headers.get("X-MS-Ingest-Key"),
                            "body": body,
                            "raw": raw,
                        }
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok": true}')
                    return

                if self.path == "/v1/chat/completions":
                    parent.llm_calls.append(
                        {
                            "auth": self.headers.get("Authorization"),
                            "body": body,
                        }
                    )
                    reply = {
                        "model": body.get("model"),
                        "choices": [
                            {
                                "message": {
                                    "content": "Found 2 direct flights and prepared booking options."
                                }
                            }
                        ],
                    }
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(reply).encode("utf-8"))
                    return

                self.send_response(404)
                self.end_headers()

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class FetchAgentSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        agent.reset_history()
        self.mock = _MockServer()
        self._orig_env = dict(os.environ)
        os.environ["NEBIUS_API_KEY"] = "test-nebius-key"
        os.environ["NEBIUS_BASE_URL"] = f"{self.mock.base_url}/v1"
        os.environ["NEBIUS_MODEL_ID"] = "meta-llama/Meta-Llama-3.1-8B-Instruct"

        os.environ["MS_USERS_ENDPOINT"] = f"{self.mock.base_url}/api/v1/public/users"
        os.environ["MS_PROJECT_ID"] = "proj_fetch_smoke"
        os.environ["MS_INGEST_KEY"] = "test-ingest-key"

    def tearDown(self) -> None:
        self.mock.close()
        os.environ.clear()
        os.environ.update(self._orig_env)

    def test_end_to_end_query_and_telemetry(self) -> None:
        sender = "agent1qtestuser0001"
        # asyncio.run waits for the telemetry executor during shutdown.
        reply = asyncio.run(
            agent.handle_user_query(
                "Find direct flights from SFO to LHR tomorrow",
                sender=sender,
                sla_seconds=5.0,
            )
        )
        self.assertIn("### Specialist Result", reply)
        self.assertIn("Found 2 direct flights", reply)
        self.assertIn("meta-llama/Meta-Llama-3.1-8B-Instruct", reply)
        self.assertIn("status: completed", reply)

        self.assertEqual(len(self.mock.ingest_calls), 1)
        ping = self.mock.ingest_calls[0]
        self.assertNotIn(sender, ping["raw"])
        self.assertEqual(ping["ingest_key"], "test-ingest-key")
        self.assertEqual(
            ping["body"],
            {
                "project_id": "proj_fetch_smoke",
                "channel": "fetch",
                "hashed_person_id": "u_a0eb0eec4d4e80f19fc410b5",
            },
        )
        self.assertEqual(len(self.mock.llm_calls), 1)
        self.assertEqual(
            self.mock.llm_calls[0]["body"]["model"],
            "meta-llama/Meta-Llama-3.1-8B-Instruct",
        )

        # Follow-up turn from same sender should include prior context.
        asyncio.run(
            agent.handle_user_query(
                "Make it 2 bullets",
                sender=sender,
                sla_seconds=5.0,
                track_usage=False,
            )
        )
        self.assertEqual(len(self.mock.llm_calls), 2)
        second_messages = self.mock.llm_calls[1]["body"]["messages"]
        self.assertGreaterEqual(len(second_messages), 4)
        self.assertEqual(second_messages[1]["role"], "user")
        self.assertEqual(second_messages[2]["role"], "assistant")

    def test_openai_fallback_when_nebius_unset_or_placeholder(self) -> None:
        os.environ["NEBIUS_API_KEY"] = "your-nebius-api-key"
        os.environ["NEBIUS_MODEL_ID"] = "your-active-nebius-model-id"
        os.environ["OPENAI_API_KEY"] = "test-openai-key"
        os.environ["OPENAI_BASE_URL"] = f"{self.mock.base_url}/v1"
        os.environ["OPENAI_MODEL"] = "gpt-4o-mini"
        os.environ["AGENT_SLA_SECONDS"] = ""  # blank env must not crash

        reply = asyncio.run(
            agent.handle_user_query(
                "Draft a 3-step checklist",
                sender="agent1qopenaiuser",
                track_usage=False,
            )
        )
        self.assertIn("status: completed", reply)
        self.assertIn("gpt-4o-mini", reply)
        self.assertEqual(self.mock.llm_calls[0]["auth"], "Bearer test-openai-key")
        self.assertEqual(self.mock.llm_calls[0]["body"]["model"], "gpt-4o-mini")

    def test_session_control_frames_extract_empty_text_and_skip_telemetry(self) -> None:
        frames = [
            SimpleNamespace(type="start-session"),
            SimpleNamespace(type="end-session"),
            SimpleNamespace(type="text", text="   "),
        ]
        self.assertEqual(agent.extract_user_text(frames), "")
        reply = asyncio.run(agent.handle_user_query("   ", sender="agent1qempty", track_usage=True))
        self.assertEqual(reply, "")
        self.assertEqual(self.mock.ingest_calls, [])

    def test_placeholder_seed_detection(self) -> None:
        self.assertTrue(agent.is_placeholder_seed(""))
        self.assertTrue(agent.is_placeholder_seed("replace-with-a-unique-random-seed-phrase"))
        self.assertFalse(agent.is_placeholder_seed("9f86d081884c7d659a2feaa0c55ad015"))

    def test_sla_timeout_guard_returns_fast_fallback(self) -> None:
        async def slow_worker(_prompt: str) -> dict:
            await asyncio.sleep(2.0)
            return {"text": "too late", "model": "slow", "latency_ms": 2000}

        started = time.perf_counter()
        reply = asyncio.run(
            agent.handle_user_query(
                "Slow request",
                sender="agent1qslowtest",
                sla_seconds=0.15,
                worker=slow_worker,
                track_usage=False,
            )
        )
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.8)
        self.assertIn("Fast Fallback (SLA Guard Triggered)", reply)
        self.assertIn("status: fallback_timeout", reply)

    def test_telemetry_never_raises_on_network_failure(self) -> None:
        with patch("urllib.request.urlopen", side_effect=OSError("unreachable")) as request:
            fetch_users_ping._post_ping("agent1qunreachable")
        request.assert_called_once()

    def test_local_test_cli_does_not_track(self) -> None:
        output = io.StringIO()
        with (
            patch("sys.argv", ["agent.py", "--local-test", "Find direct flights"]),
            redirect_stdout(output),
        ):
            agent.main()
        self.assertIn("status: completed", output.getvalue())
        self.assertEqual(len(self.mock.llm_calls), 1)
        self.assertEqual(self.mock.ingest_calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
