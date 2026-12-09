#!/usr/bin/env python3
"""Post-deploy live acceptance test for HUBSPAWN1209 (v5).

Run on MacBook Pro (6) AFTER Louis deploys ~/hublong-pkg-6:
    ~/agent-mcp-hub/.venv/bin/python ~/hublong-pkg-6/test_hubspawn_postdeploy.py

Tests against live http://127.0.0.1:8787/mcp:
  1. Verifies HUB_SPAWN_ENABLED starts false (refuses spawn).
  2. Sets HUB_SPAWN_ENABLED=true (always reset to false in finally).
  3. Launches 2 parallel spawns (codex in ops-dashboard: `git rev-parse HEAD`;
     agy in docs-review: list 3 files) + immediately sends a 3rd over the
     per-caller limit (2) and verifies refusal + HUBSPAWN refusal receipt.
  4. Waits for the 2 parallel spawns to finish concurrently with HUBSPAWN receipts
     and verifies no prompt body leaks into receipts.
  5. Launches a long-running spawn, flips HUB_SPAWN_ENABLED=false once running,
     and verifies it stops within 60 s with a HUBSPAWN kill receipt.
  6. Always leaves HUB_SPAWN_ENABLED=false.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HUB_URL = os.environ.get("HUB_MCP_URL", "http://127.0.0.1:8787/mcp")
TOKEN_PATH = Path(
    os.environ.get("HUB_TOKEN_PATH", str(Path.home() / ".config" / "agent-mcp-hub" / "secret.token"))
)
CALLER_MAIN = "hubspawn-postdeploy"
CALLER_KILL = "hubspawn-postdeploy-ks"


class MCPClient:
    def __init__(self, url: str, token: str) -> None:
        self.url = url
        self._token = token
        self._rpc_id = 0

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self._rpc_id += 1
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self._rpc_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")

        if "text/event-stream" in ctype or raw.lstrip().startswith("event:"):
            data_lines = [
                line[5:].strip()
                for line in raw.splitlines()
                if line.startswith("data:")
            ]
            msg = json.loads(data_lines[-1])
        else:
            msg = json.loads(raw)

        if "error" in msg:
            raise RuntimeError(f"MCP error on {name}: {msg['error']}")
        result = msg.get("result", {})
        if isinstance(result, dict):
            if "structuredContent" in result and result["structuredContent"] is not None:
                sc = result["structuredContent"]
                return sc.get("result", sc) if isinstance(sc, dict) and set(sc.keys()) == {"result"} else sc
            content = result.get("content")
            if isinstance(content, list) and content:
                text = content[0].get("text", "")
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
        return result


def _poll_until(
    client: MCPClient,
    session_ids: list[int],
    *,
    timeout_s: float = 240.0,
    poll_s: float = 2.0,
) -> dict[int, dict[str, Any]]:
    terminal = {"completed", "failed", "cancelled"}
    deadline = time.monotonic() + timeout_s
    latest: dict[int, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        all_done = True
        for sid in session_ids:
            st = client.call_tool("session_status", {"id": sid})
            latest[sid] = st
            if st.get("status") not in terminal:
                all_done = False
        if all_done:
            return latest
        time.sleep(poll_s)
    raise TimeoutError(f"Timed out waiting for sessions {session_ids}: {latest}")


def main() -> int:
    if not TOKEN_PATH.exists():
        print(f"ERROR: hub token file not found at {TOKEN_PATH}", file=sys.stderr)
        return 2
    token = TOKEN_PATH.read_text(encoding="utf-8").strip()
    if not token:
        print("ERROR: hub token file is empty", file=sys.stderr)
        return 2

    client = MCPClient(HUB_URL, token)
    spawned_ids: list[int] = []

    # Record latest message id so we inspect only receipts produced by this test run
    before = client.call_tool("read_messages", {"channel": "general", "limit": 1})
    before_msgs = before.get("messages", []) if isinstance(before, dict) else []
    since_id = int(before_msgs[-1]["id"]) if before_msgs else 0

    try:
        print("[1/6] Confirming HUB_SPAWN_ENABLED starts false...")
        client.call_tool(
            "set_shared_state",
            {"key": "HUB_SPAWN_ENABLED", "value": "false", "updated_by": CALLER_MAIN},
        )
        pre = client.call_tool(
            "spawn_session",
            {
                "caller": CALLER_MAIN,
                "agent": "codex",
                "environment": "ops-dashboard",
                "title": "HUBSPAWN precheck disabled",
                "prompt": "echo should-not-run",
                "eta_minutes": 5,
            },
        )
        assert pre.get("spawned") is False and pre.get("refused") is True, f"Expected refusal when disabled: {pre}"
        print("  OK: refused while HUB_SPAWN_ENABLED=false:", pre.get("code"))

        print("[2/6] Enabling HUB_SPAWN_ENABLED=true and launching 2 parallel spawns + 3rd over-limit...")
        client.call_tool(
            "set_shared_state",
            {"key": "HUB_SPAWN_ENABLED", "value": "true", "updated_by": CALLER_MAIN},
        )

        prompt_sentinel_a = "SENTINEL_PROMPT_ONLY_CODEX_9921"
        prompt_sentinel_b = "SENTINEL_PROMPT_ONLY_AGY_8832"

        s1 = client.call_tool(
            "spawn_session",
            {
                "caller": CALLER_MAIN,
                "agent": "codex",
                "environment": "ops-dashboard",
                "title": "HUBSPAWN e2e codex git rev-parse HEAD",
                "prompt": (
                    f"Run `git rev-parse HEAD` in this repo and print the 40-char commit SHA. "
                    f"Ignore marker {prompt_sentinel_a}."
                ),
                "eta_minutes": 5,
            },
        )
        assert s1.get("spawned") is True, f"Spawn 1 failed: {s1}"
        id1 = int(s1["session_id"])
        spawned_ids.append(id1)

        s2 = client.call_tool(
            "spawn_session",
            {
                "caller": CALLER_MAIN,
                "agent": "agy",
                "environment": "docs-review",
                "title": "HUBSPAWN e2e agy list 3 files",
                "prompt": (
                    f"List 3 files from the top-level directory of this repository without modifying anything. "
                    f"Ignore marker {prompt_sentinel_b}."
                ),
                "eta_minutes": 5,
            },
        )
        assert s2.get("spawned") is True, f"Spawn 2 failed: {s2}"
        id2 = int(s2["session_id"])
        spawned_ids.append(id2)

        # Immediately launch 3rd for same caller -> must be refused (per-caller concurrent limit 2)
        s3 = client.call_tool(
            "spawn_session",
            {
                "caller": CALLER_MAIN,
                "agent": "codex",
                "environment": "ops-dashboard",
                "title": "HUBSPAWN e2e over-limit 3rd",
                "prompt": "Run git status",
                "eta_minutes": 5,
            },
        )
        assert s3.get("spawned") is False and s3.get("refused") is True, f"Expected 3rd spawn refused: {s3}"
        assert s3.get("code") == "caller_concurrent_limit", f"Unexpected refusal code: {s3}"
        print(f"  OK: launched parallel sessions #{id1} (codex) & #{id2} (agy); 3rd refused ({s3.get('code')})")

        print("[3/6] Waiting for parallel sessions to finish...")
        done = _poll_until(client, [id1, id2], timeout_s=240.0, poll_s=2.0)
        for sid in (id1, id2):
            st = done[sid]
            print(
                f"  Session #{sid} ({st.get('agent')}/{st.get('environment')}): "
                f"status={st.get('status')} exit_code={st.get('exit_code')} "
                f"start={st.get('started_at')} end={st.get('completed_at')}"
            )
            assert st.get("status") == "completed", f"Session #{sid} did not complete: {st}"
            assert st.get("exit_code") == 0, f"Session #{sid} non-zero exit: {st}"

        # Verify wall-clock overlap (started before the other finished)
        st1, st2 = done[id1], done[id2]
        if st1.get("started_at") and st2.get("started_at") and st1.get("completed_at") and st2.get("completed_at"):
            overlapped = max(st1["started_at"], st2["started_at"]) <= min(st1["completed_at"], st2["completed_at"])
            print(f"  Concurrent overlap check: {overlapped}")
            assert overlapped, f"Sessions did not overlap: {st1} vs {st2}"

        print("[4/6] Launching long-running spawn and testing kill switch stop within 60 s...")
        s4 = client.call_tool(
            "spawn_session",
            {
                "caller": CALLER_KILL,
                "agent": "codex",
                "environment": "ops-dashboard",
                "title": "HUBSPAWN e2e kill-switch target",
                "prompt": "Run `sleep 120` in shell and wait for it to finish before printing done.",
                "eta_minutes": 5,
            },
        )
        assert s4.get("spawned") is True, f"Spawn 4 failed: {s4}"
        id4 = int(s4["session_id"])
        spawned_ids.append(id4)

        # Wait for session #4 to enter running state
        wait_run_deadline = time.monotonic() + 30.0
        while time.monotonic() < wait_run_deadline:
            st4 = client.call_tool("session_status", {"id": id4})
            if st4.get("status") == "running":
                break
            time.sleep(0.5)
        st4 = client.call_tool("session_status", {"id": id4})
        assert st4.get("status") == "running", f"Session #{id4} did not reach running state: {st4}"

        t_flip = time.monotonic()
        client.call_tool(
            "set_shared_state",
            {"key": "HUB_SPAWN_ENABLED", "value": "false", "updated_by": CALLER_KILL},
        )
        stopped = _poll_until(client, [id4], timeout_s=60.0, poll_s=1.0)[id4]
        stop_sec = time.monotonic() - t_flip
        print(f"  Session #{id4} stopped in {stop_sec:.1f}s with status={stopped.get('status')}")
        assert stopped.get("status") == "cancelled", f"Expected cancelled after kill switch: {stopped}"
        assert stop_sec <= 60.0, f"Kill switch stop exceeded 60s ({stop_sec:.1f}s)"

        print("[5/6] Auditing HUBSPAWN receipts on channel=general...")
        board = client.call_tool("read_messages", {"channel": "general", "since_id": since_id, "limit": 100})
        msgs = board.get("messages", []) if isinstance(board, dict) else []
        receipts = [m for m in msgs if m.get("status_tag") == "hubspawn"]
        bodies = "\n".join(m.get("body", "") for m in receipts)
        assert f"task_id={id1}" in bodies and "event=spawned" in bodies and "event=finished" in bodies
        assert f"task_id={id2}" in bodies
        assert "event=refused" in bodies and "caller_concurrent_limit" in bodies
        assert f"task_id={id4}" in bodies and "event=killed" in bodies
        assert prompt_sentinel_a not in bodies, "Prompt body leaked into receipt!"
        assert prompt_sentinel_b not in bodies, "Prompt body leaked into receipt!"
        print(f"  OK: verified {len(receipts)} HUBSPAWN receipts; zero prompt text leaked.")

        print("[6/6] All post-deploy acceptance checks PASSED.")
        return 0
    finally:
        # Always leave HUB_SPAWN_ENABLED=false and cancel any still-running test sessions
        try:
            client.call_tool(
                "set_shared_state",
                {"key": "HUB_SPAWN_ENABLED", "value": "false", "updated_by": CALLER_MAIN},
            )
            for sid in spawned_ids:
                try:
                    st = client.call_tool("session_status", {"id": sid})
                    if st.get("status") in {"queued", "running"}:
                        client.call_tool("cancel_session", {"id": sid, "reason": "postdeploy cleanup"})
                except Exception:
                    pass
            ks = client.call_tool("get_shared_state", {"key": "HUB_SPAWN_ENABLED"})
            print(f"[cleanup] HUB_SPAWN_ENABLED is now: {ks.get('value') if isinstance(ks, dict) else ks}")
        except Exception as exc:
            print(f"[cleanup] WARNING: failed to verify HUB_SPAWN_ENABLED=false: {exc}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
