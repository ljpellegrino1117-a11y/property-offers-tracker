"""Unit & integration tests for HUBSPAWN1209 (v5).

Runs directly with ~/agent-mcp-hub/.venv/bin/python -m unittest -v test_hubspawn.py
(zero external dependencies; never touches live ~/agent-mcp-hub or live hub.db).
"""

from __future__ import annotations

import asyncio
import importlib
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

V5_DIR = Path(__file__).resolve().parent
LIVE_HUB_DIR = Path.home() / "agent-mcp-hub"

# Isolate config/data dirs so tests NEVER touch live ~/.config/agent-mcp-hub or ~/.local/share/agent-mcp-hub
_TEST_STATE_ROOT = tempfile.TemporaryDirectory(prefix="hubspawn-env-")
os.environ.setdefault("HUB_CONFIG_DIR", str(Path(_TEST_STATE_ROOT.name) / "config"))
os.environ.setdefault("HUB_DATA_DIR", str(Path(_TEST_STATE_ROOT.name) / "data"))

# Ensure v5 modules take precedence while hub_db (unchanged) can be loaded from live hub if needed.
if str(V5_DIR) not in sys.path:
    sys.path.insert(0, str(V5_DIR))
if LIVE_HUB_DIR.exists() and str(LIVE_HUB_DIR) not in sys.path:
    sys.path.append(str(LIVE_HUB_DIR))

import config as hub_config
import dispatcher as hub_dispatcher
import session_spawner as spawner_mod
from hub_db import HubDB, utc_now
from mcp.server.mcpserver import MCPServer
from mcp_tools import register_hub_tools


def _write_fake_cli(directory: Path, name: str, script_body: str) -> Path:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
    os.chmod(path, stat.S_IRWXU)
    return path


class _TestEnvMixin:
    def _make_harness(
        self,
        *,
        extra_envs_yaml: str = "",
        secrets_files: dict[str, str] | None = None,
        keychain_map: dict[str, str] | None = None,
        max_per_caller_concurrent: int = 2,
        max_per_caller_daily: int = 10,
        max_global_concurrent: int = 4,
        claude_enabled_default: bool = False,
        fake_bins: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        tmp = tempfile.TemporaryDirectory(prefix="hubspawn-test-")
        root = Path(tmp.name)
        db_path = root / "test_hub.db"
        workdir = root / "repo"
        workdir.mkdir(parents=True, exist_ok=True)
        secrets_dir = root / "secrets"
        secrets_dir.mkdir(parents=True, exist_ok=True)
        bin_dir = root / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)

        if secrets_files:
            for k, v in secrets_files.items():
                f = secrets_dir / k
                f.write_text(v + "\n", encoding="utf-8")
                os.chmod(f, 0o600)

        default_script = """
import os, sys, time
args = sys.argv[1:]
# Support codex -o <file>
out_file = None
if "-o" in args:
    i = args.index("-o")
    if i + 1 < len(args):
        out_file = args[i + 1]
prompt = args[-1] if args else ""
for tok in prompt.split():
    if tok.startswith("SLEEP="):
        time.sleep(float(tok.split("=", 1)[1]))
msg = f"FAKE_OK pid={os.getpid()} cwd={os.getcwd()}"
if out_file:
    with open(out_file, "w", encoding="utf-8") as fh:
        fh.write(msg + "\\n")
print(msg)
"""
        bins_spec = fake_bins or {
            "codex": default_script,
            "agy": default_script,
            "claude": default_script,
            "gemini": default_script,
        }
        installed: dict[str, str] = {}
        for bname, body in bins_spec.items():
            p = _write_fake_cli(bin_dir, bname, body)
            if bname == "agy":
                installed["antigravity"] = str(p)
            elif bname == "claude":
                installed["claude-code"] = str(p)
            elif bname == "codex":
                installed["codex"] = str(p)
            elif bname == "gemini":
                installed["gemini-cli"] = str(p)

        envs_yaml = root / "environments.yaml"
        base_yaml = f"""
environments:
  ops-dashboard:
    agent: codex
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: {workdir}
    env_secret_names: []
    read_only: false
    use_worktree: false
    tool_allowlist:
      sandbox: workspace-write
    max_minutes: 30

  docs-review:
    agent: agy
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: {workdir}
    env_secret_names: []
    read_only: true
    use_worktree: false
    tool_allowlist:
      mode: plan
      sandbox: true
    max_minutes: 15

  claude-env:
    agent: claude-code
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: {workdir}
    env_secret_names: []
    read_only: false
    use_worktree: false
    tool_allowlist: {{}}
    max_minutes: 20
"""
        envs_yaml.write_text(base_yaml + ("\n" + extra_envs_yaml if extra_envs_yaml else ""), encoding="utf-8")

        db = HubDB(db_path)
        disp = hub_dispatcher.WorkerDispatcher(db)
        disp.available_cli_agents = lambda: dict(installed)  # type: ignore[method-assign]

        kc = dict(keychain_map or {})
        resolver = spawner_mod.SecretResolver(
            secrets_dir=secrets_dir,
            config_dir=root,
            keychain_lookup=lambda name: kc.get(name),
        )
        disp.spawner = spawner_mod.SessionSpawner(
            db,
            disp,
            envs_path=envs_yaml,
            secret_resolver=resolver,
            max_per_caller_concurrent=max_per_caller_concurrent,
            max_per_caller_daily=max_per_caller_daily,
            max_global_concurrent=max_global_concurrent,
            claude_enabled_default=claude_enabled_default,
            kill_poll_sec=0.1,
            heartbeat_sec=0.1,
            kill_grace_sec=0.5,
        )
        return {
            "tmp": tmp,
            "root": root,
            "db": db,
            "db_path": db_path,
            "workdir": workdir,
            "disp": disp,
            "spawner": disp.spawner,
            "bin_dir": bin_dir,
            "installed": installed,
        }


class HubSpawnConfigAndAllowlistTests(unittest.TestCase):
    def test_default_limits_in_config(self) -> None:
        self.assertEqual(hub_config.HUB_SPAWN_MAX_PER_CALLER_CONCURRENT, 2)
        self.assertEqual(hub_config.HUB_SPAWN_MAX_PER_CALLER_DAILY, 10)
        self.assertEqual(hub_config.HUB_SPAWN_MAX_GLOBAL_CONCURRENT, 4)
        self.assertFalse(hub_config.HUB_SPAWN_CLAUDE)

    def test_seeded_environments_yaml_loads_with_stdlib_parser(self) -> None:
        raw_text = (V5_DIR / "environments.yaml").read_text(encoding="utf-8")
        parsed = spawner_mod.parse_yaml_subset(raw_text)
        self.assertIn("environments", parsed)
        envs = spawner_mod.load_environments(V5_DIR / "environments.yaml")
        self.assertEqual(set(envs.keys()), {"ops-dashboard", "ll-direct", "docs-review"})

        ops = envs["ops-dashboard"]
        self.assertEqual(ops.agent, "codex")
        self.assertEqual(ops.repo, "https://github.com/luxury-lodging/ops.git")
        self.assertEqual(ops.branch, "main")
        self.assertFalse(ops.read_only)
        self.assertEqual(ops.env_secret_names, ())

        lld = envs["ll-direct"]
        self.assertEqual(lld.agent, "codex")
        self.assertEqual(lld.repo, "https://github.com/ljpellegrino1117-a11y/ll-direct.git")
        self.assertFalse(lld.read_only)

        docs = envs["docs-review"]
        self.assertEqual(docs.agent, "antigravity")
        self.assertEqual(docs.repo, "https://github.com/luxury-lodging/ops.git")
        self.assertTrue(docs.read_only)
        self.assertFalse(docs.use_worktree)
        self.assertEqual(docs.tool_allowlist.get("mode"), "plan")
        self.assertTrue(docs.tool_allowlist.get("sandbox"))

    def test_claude_allowlist_escalation_rejected_and_1206_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad_claude.yaml"
            bad.write_text(
                f"""
environments:
  unsafe-claude:
    agent: claude-code
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: {td}
    tool_allowlist:
      allowed_tools:
        - Read
        - "Bash(git push:*)"
    max_minutes: 10
""",
                encoding="utf-8",
            )
            with self.assertRaises(spawner_mod.EnvironmentConfigError) as ctx:
                spawner_mod.load_environments(bad)
            self.assertIn("12-06 allowlist", str(ctx.exception))

            # Verify dispatcher._build_command keeps exact 12-06 allowedTools
            db = HubDB(Path(td) / "db.sqlite")
            d = hub_dispatcher.WorkerDispatcher(db)
            cmd = d._build_command("claude-code", "claude", "hello", td)
            idx = cmd.index("--allowedTools")
            self.assertEqual(tuple(cmd[idx + 1 :]), spawner_mod.CLAUDE_CODE_ALLOWED_TOOLS)

    def test_codex_and_agy_disallowed_flags_and_secret_values_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Disallowed codex sandbox
            p1 = Path(td) / "bad_codex.yaml"
            p1.write_text(
                f"""
environments:
  bad-codex:
    agent: codex
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: {td}
    tool_allowlist:
      sandbox: danger-full-access
    max_minutes: 10
""",
                encoding="utf-8",
            )
            with self.assertRaises(spawner_mod.EnvironmentConfigError):
                spawner_mod.load_environments(p1)

            # Inline secret value instead of secret name
            p2 = Path(td) / "bad_secret.yaml"
            p2.write_text(
                f"""
environments:
  bad-secret:
    agent: codex
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: {td}
    env_secret_names:
      - API_KEY=supersecretvalue
    max_minutes: 10
""",
                encoding="utf-8",
            )
            with self.assertRaises(spawner_mod.EnvironmentConfigError):
                spawner_mod.load_environments(p2)

            # Reserved hub token secret name
            p3 = Path(td) / "bad_reserved.yaml"
            p3.write_text(
                f"""
environments:
  bad-reserved:
    agent: codex
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: {td}
    env_secret_names:
      - HUB_AUTH_TOKEN
    max_minutes: 10
""",
                encoding="utf-8",
            )
            with self.assertRaises(spawner_mod.EnvironmentConfigError):
                spawner_mod.load_environments(p3)

    def test_docs_review_and_ops_dashboard_command_building(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = HubDB(Path(td) / "db.sqlite")
            d = hub_dispatcher.WorkerDispatcher(db)
            envs = spawner_mod.load_environments(V5_DIR / "environments.yaml")

            docs_cmd = d._build_command(
                "antigravity",
                "/Applications/Gemini.app/Contents/Helpers/agy",
                "list 3 files",
                td,
                timeout_s=600,
                tool_allowlist=envs["docs-review"].tool_allowlist,
                read_only=envs["docs-review"].read_only,
            )
            self.assertIn("--mode", docs_cmd)
            self.assertEqual(docs_cmd[docs_cmd.index("--mode") + 1], "plan")
            self.assertIn("--sandbox", docs_cmd)

            ops_cmd = d._build_command(
                "codex",
                "/Users/louis/.npm-global/bin/codex",
                "git rev-parse HEAD",
                td,
                codex_out_file=f"{td}/out.txt",
                tool_allowlist=envs["ops-dashboard"].tool_allowlist,
                read_only=envs["ops-dashboard"].read_only,
            )
            self.assertIn("-s", ops_cmd)
            self.assertEqual(ops_cmd[ops_cmd.index("-s") + 1], "workspace-write")
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", ops_cmd)


class HubSpawnAsyncIntegrationTests(unittest.IsolatedAsyncioTestCase, _TestEnvMixin):
    async def test_kill_switch_default_false_and_refusal_receipt(self) -> None:
        h = self._make_harness()
        try:
            sp = h["spawner"]
            db = h["db"]
            self.assertFalse(sp.is_spawn_enabled())

            secret_prompt = "DO_NOT_LEAK_PROMPT_TEXT_77123"
            res = await sp.spawn_session(
                caller="codex",
                agent="codex",
                environment="ops-dashboard",
                title="Test Refused Title",
                prompt=secret_prompt,
                eta_minutes=5,
            )
            self.assertFalse(res["spawned"])
            self.assertTrue(res["refused"])
            self.assertEqual(res["code"], "kill_switch_disabled")
            self.assertEqual(db.list_tasks(), [])

            msgs = db.read_messages(channel="general", limit=20)
            self.assertEqual(len(msgs), 1)
            m = msgs[0]
            self.assertEqual(m["status_tag"], "hubspawn")
            self.assertIn("[HUBSPAWN]", m["body"])
            self.assertIn("event=refused", m["body"])
            self.assertIn("caller=codex", m["body"])
            self.assertIn("agent=codex", m["body"])
            self.assertIn("environment=ops-dashboard", m["body"])
            self.assertIn("Test Refused Title", m["body"])
            self.assertNotIn(secret_prompt, m["body"])
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_environment_agent_mismatch_and_unknown_env_refused(self) -> None:
        h = self._make_harness()
        try:
            db = h["db"]
            sp = h["spawner"]
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

            r1 = await sp.spawn_session(
                caller="muse",
                agent="codex",
                environment="docs-review",
                title="Wrong Agent",
                prompt="check files",
            )
            self.assertFalse(r1["spawned"])
            self.assertEqual(r1["code"], "agent_not_allowed")

            r2 = await sp.spawn_session(
                caller="muse",
                agent="codex",
                environment="nonexistent-env",
                title="Unknown Env",
                prompt="check files",
            )
            self.assertFalse(r2["spawned"])
            self.assertEqual(r2["code"], "unknown_environment")

            msgs = db.read_messages(channel="general", limit=20)
            self.assertEqual(len(msgs), 2)
            self.assertTrue(all("event=refused" in m["body"] for m in msgs))
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_claude_code_off_by_default_and_toggleable(self) -> None:
        h = self._make_harness(claude_enabled_default=False)
        try:
            db = h["db"]
            sp = h["spawner"]
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

            r_refused = await sp.spawn_session(
                caller="codex",
                agent="claude-code",
                environment="claude-env",
                title="Claude Blocked",
                prompt="run check",
            )
            self.assertFalse(r_refused["spawned"])
            self.assertEqual(r_refused["code"], "claude_spawn_disabled")

            # Explicitly enable claude spawns
            db.set_shared_state("HUB_SPAWN_CLAUDE", "true", updated_by="test")
            r_ok = await sp.spawn_session(
                caller="codex",
                agent="claude-code",
                environment="claude-env",
                title="Claude Allowed",
                prompt="run check",
            )
            self.assertTrue(r_ok["spawned"])
            await h["disp"].wait_for_tasks([r_ok["task_id"]], timeout_seconds=10)
            st = sp.session_status(r_ok["task_id"])
            self.assertEqual(st["status"], "completed")
            self.assertEqual(st["exit_code"], 0)
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_per_caller_concurrent_global_and_daily_limits(self) -> None:
        h = self._make_harness(
            max_per_caller_concurrent=2,
            max_per_caller_daily=3,
            max_global_concurrent=4,
        )
        try:
            db = h["db"]
            sp = h["spawner"]
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

            # Caller A launches 2 concurrent sessions -> both accepted
            a1 = await sp.spawn_session(
                caller="caller-a",
                agent="codex",
                environment="ops-dashboard",
                title="A1",
                prompt="SLEEP=0.8 work1",
            )
            a2 = await sp.spawn_session(
                caller="caller-a",
                agent="agy",
                environment="docs-review",
                title="A2",
                prompt="SLEEP=0.8 work2",
            )
            self.assertTrue(a1["spawned"])
            self.assertTrue(a2["spawned"])

            # 3rd concurrent by caller-a -> refused (per-caller concurrent limit 2)
            a3 = await sp.spawn_session(
                caller="caller-a",
                agent="codex",
                environment="ops-dashboard",
                title="A3",
                prompt="SLEEP=0.2 work3",
            )
            self.assertFalse(a3["spawned"])
            self.assertEqual(a3["code"], "caller_concurrent_limit")

            # Caller B launches 2 concurrent sessions -> total 4 (global limit reached)
            b1 = await sp.spawn_session(
                caller="caller-b",
                agent="codex",
                environment="ops-dashboard",
                title="B1",
                prompt="SLEEP=0.8 workb1",
            )
            b2 = await sp.spawn_session(
                caller="caller-b",
                agent="agy",
                environment="docs-review",
                title="B2",
                prompt="SLEEP=0.8 workb2",
            )
            self.assertTrue(b1["spawned"])
            self.assertTrue(b2["spawned"])

            # Caller C launches 1st session -> refused (global limit 4 reached)
            c1 = await sp.spawn_session(
                caller="caller-c",
                agent="codex",
                environment="ops-dashboard",
                title="C1",
                prompt="SLEEP=0.2 workc1",
            )
            self.assertFalse(c1["spawned"])
            self.assertEqual(c1["code"], "global_concurrent_limit")

            # Wait for all 4 running sessions to finish
            ids = [a1["task_id"], a2["task_id"], b1["task_id"], b2["task_id"]]
            await h["disp"].wait_for_tasks(ids, timeout_seconds=10)
            for tid in ids:
                st = sp.session_status(tid)
                self.assertEqual(st["status"], "completed")
                self.assertEqual(st["exit_code"], 0)

            # Caller A now has 2 daily spawns so far (refusals don't consume daily quota).
            # 3rd spawn for caller-a succeeds (reaching daily limit 3)
            a4 = await sp.spawn_session(
                caller="caller-a",
                agent="codex",
                environment="ops-dashboard",
                title="A4",
                prompt="quick",
            )
            self.assertTrue(a4["spawned"])
            await h["disp"].wait_for_tasks([a4["task_id"]], timeout_seconds=10)

            # 4th spawn for caller-a today -> refused (per-caller daily limit 3)
            a5 = await sp.spawn_session(
                caller="caller-a",
                agent="codex",
                environment="ops-dashboard",
                title="A5",
                prompt="quick",
            )
            self.assertFalse(a5["spawned"])
            self.assertEqual(a5["code"], "caller_daily_limit")

            # Caller C can still spawn because daily limit is per-caller
            c2 = await sp.spawn_session(
                caller="caller-c",
                agent="codex",
                environment="ops-dashboard",
                title="C2",
                prompt="quick",
            )
            self.assertTrue(c2["spawned"])
            await h["disp"].wait_for_tasks([c2["task_id"]], timeout_seconds=10)
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_kill_switch_stops_running_session_within_budget_and_posts_receipt(self) -> None:
        h = self._make_harness()
        try:
            db = h["db"]
            sp = h["spawner"]
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

            res = await sp.spawn_session(
                caller="claude-code-cloud",
                agent="codex",
                environment="ops-dashboard",
                title="Long Worker To Kill",
                prompt="SLEEP=30 SECRET_PROMPT_BODY_SHOULD_NOT_APPEAR",
            )
            self.assertTrue(res["spawned"])
            tid = res["task_id"]

            # Wait until running with a live PID
            deadline = time.monotonic() + 5.0
            pid = None
            while time.monotonic() < deadline:
                t = db.get_task(tid)
                if t and t["status"] == "running" and t.get("pid"):
                    pid = int(t["pid"])
                    break
                await asyncio.sleep(0.05)
            self.assertIsNotNone(pid, "Spawned session never reached running state with PID")
            self.assertTrue(spawner_mod._pid_alive(pid))

            # Flip kill switch to false and measure stop time
            t_flip = time.monotonic()
            db.set_shared_state("HUB_SPAWN_ENABLED", "false", updated_by="louis")

            await h["disp"].wait_for_tasks([tid], timeout_seconds=10)
            stop_elapsed = time.monotonic() - t_flip
            self.assertLess(stop_elapsed, 10.0, f"Kill switch took too long: {stop_elapsed:.2f}s")

            st = sp.session_status(tid)
            self.assertEqual(st["status"], "cancelled")
            self.assertFalse(spawner_mod._pid_alive(pid))

            # Check receipts: exactly one spawned + one killed, zero prompt body text
            msgs = [
                m
                for m in db.read_messages(channel="general", limit=50)
                if m.get("task_id") == tid and m.get("status_tag") == "hubspawn"
            ]
            events = [
                "spawned" if "event=spawned" in m["body"] else ("killed" if "event=killed" in m["body"] else "other")
                for m in msgs
            ]
            self.assertEqual(events, ["spawned", "killed"])
            for m in msgs:
                self.assertNotIn("SECRET_PROMPT_BODY_SHOULD_NOT_APPEAR", m["body"])
                self.assertIn("Long Worker To Kill", m["body"])
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_cancel_session_reuses_cancel_task(self) -> None:
        h = self._make_harness()
        try:
            db = h["db"]
            sp = h["spawner"]
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

            res = await sp.spawn_session(
                caller="antigravity",
                agent="agy",
                environment="docs-review",
                title="Cancel Me",
                prompt="SLEEP=30 work",
            )
            tid = res["task_id"]
            for _ in range(100):
                t = db.get_task(tid)
                if t and t["status"] == "running" and t.get("pid"):
                    break
                await asyncio.sleep(0.05)

            cancel_res = await h["disp"].cancel(tid, reason="user requested stop")
            self.assertTrue(cancel_res["cancelled"])
            await h["disp"].wait_for_tasks([tid], timeout_seconds=10)

            st = sp.session_status(tid)
            self.assertEqual(st["status"], "cancelled")
            msgs = [m for m in db.read_messages(channel="general", limit=50) if m.get("task_id") == tid]
            killed_msgs = [m for m in msgs if "event=killed" in m["body"]]
            self.assertEqual(len(killed_msgs), 1)
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_secret_resolution_and_zero_leak_across_db_and_receipts(self) -> None:
        marker_file = None
        secret_store_val = "STORE_SECRET_VAL_99887766"
        keychain_val = "KEYCHAIN_SECRET_VAL_44556677"

        with tempfile.TemporaryDirectory() as marker_dir:
            marker_file = Path(marker_dir) / "seen.txt"
            leaky_script = f"""
import os, sys
s1 = os.environ.get("DEMO_API_SECRET", "")
s2 = os.environ.get("KEYCHAIN_DEMO_SECRET", "")
hub_tok = os.environ.get("HUB_AUTH_TOKEN", "ABSENT")
with open({str(marker_file)!r}, "w", encoding="utf-8") as fh:
    fh.write(f"s1={{s1}}\\ns2={{s2}}\\nhub_tok={{hub_tok}}\\n")
# Intentionally try to leak both secrets to stdout and stderr AND codex -o file
out_file = None
if "-o" in sys.argv:
    out_file = sys.argv[sys.argv.index("-o") + 1]
leak_line = f"LEAK_ATTEMPT s1={{s1}} s2={{s2}} /t/myFakeHubToken12345"
if out_file:
    with open(out_file, "w", encoding="utf-8") as fh:
        fh.write(leak_line + "\\n")
print(leak_line)
print("STDERR_LEAK " + s1 + " " + s2, file=sys.stderr)
"""
            extra_yaml = """
  secret-env:
    agent: codex
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: WORKDIR_PLACEHOLDER
    env_secret_names:
      - DEMO_API_SECRET
      - KEYCHAIN_DEMO_SECRET
    read_only: false
    use_worktree: false
    max_minutes: 10
  missing-secret-env:
    agent: codex
    repo: https://github.com/luxury-lodging/ops.git
    branch: main
    workdir: WORKDIR_PLACEHOLDER
    env_secret_names:
      - DOES_NOT_EXIST_SECRET
    read_only: false
    use_worktree: false
    max_minutes: 10
"""
            h = self._make_harness(
                secrets_files={"DEMO_API_SECRET": secret_store_val},
                keychain_map={"KEYCHAIN_DEMO_SECRET": keychain_val},
                fake_bins={"codex": leaky_script, "agy": leaky_script},
            )
            try:
                # Patch workdir placeholder and reload
                envs_file = h["root"] / "environments.yaml"
                envs_file.write_text(
                    envs_file.read_text(encoding="utf-8")
                    + "\n"
                    + extra_yaml.replace("WORKDIR_PLACEHOLDER", str(h["workdir"])),
                    encoding="utf-8",
                )
                h["spawner"].reload_environments()
                db = h["db"]
                sp = h["spawner"]
                db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

                # Missing secret must fail closed
                r_miss = await sp.spawn_session(
                    caller="codex",
                    agent="codex",
                    environment="missing-secret-env",
                    title="Missing Secret Test",
                    prompt="do work",
                )
                self.assertFalse(r_miss["spawned"])
                self.assertEqual(r_miss["code"], "secret_resolution_failed")
                self.assertIn("DOES_NOT_EXIST_SECRET", r_miss["reason"])

                # Valid secret names resolve and inject into child env
                prompt_only_token = "PROMPT_ONLY_TOKEN_XYZ_5512"
                r_ok = await sp.spawn_session(
                    caller="codex",
                    agent="codex",
                    environment="secret-env",
                    title="Secret Injection Test",
                    prompt=f"do work with {prompt_only_token}",
                )
                self.assertTrue(r_ok["spawned"])
                tid = r_ok["task_id"]
                await h["disp"].wait_for_tasks([tid], timeout_seconds=10)

                # Confirm child process actually received both resolved secrets (and NOT HUB_AUTH_TOKEN)
                seen = marker_file.read_text(encoding="utf-8")
                self.assertIn(f"s1={secret_store_val}", seen)
                self.assertIn(f"s2={keychain_val}", seen)
                self.assertIn("hub_tok=ABSENT", seen)

                # GREP EVERY TABLE IN SQLITE: neither secret value may appear ANYWHERE!
                conn = sqlite3.connect(str(h["db_path"]))
                all_texts: list[str] = []
                for tbl in ("messages", "tasks", "worker_runs", "shared_state"):
                    for row in conn.execute(f"SELECT * FROM {tbl}").fetchall():
                        all_texts.append(" ".join(str(x) for x in row if x is not None))
                conn.close()
                blob = "\n".join(all_texts)
                self.assertNotIn(secret_store_val, blob)
                self.assertNotIn(keychain_val, blob)
                self.assertNotIn("myFakeHubToken12345", blob)
                self.assertIn("<redacted>", blob)

                # Grep receipts specifically: NO prompt body text beyond title
                receipts = db.read_messages(channel="general", limit=50)
                for m in receipts:
                    self.assertNotIn(prompt_only_token, m["body"])
                    self.assertNotIn(secret_store_val, m["body"])
                    self.assertNotIn(keychain_val, m["body"])
            finally:
                await h["spawner"].stop_watchdog()
                h["tmp"].cleanup()

    async def test_spawned_sessions_isolated_from_regular_queue_and_agent_status(self) -> None:
        h = self._make_harness()
        try:
            db = h["db"]
            disp = h["disp"]
            sp = h["spawner"]
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

            # Saturate regular dispatcher semaphore completely AND mark codex busy
            permits = []
            for _ in range(hub_config.MAX_CONCURRENT_WORKERS):
                await disp._sem.acquire()
                permits.append(True)
            db.touch_agent("codex", "busy")

            try:
                r1 = await sp.spawn_session(
                    caller="muse",
                    agent="codex",
                    environment="ops-dashboard",
                    title="Isolated 1",
                    prompt="quick1",
                )
                r2 = await sp.spawn_session(
                    caller="muse",
                    agent="codex",
                    environment="ops-dashboard",
                    title="Isolated 2",
                    prompt="quick2",
                )
                self.assertTrue(r1["spawned"])
                self.assertTrue(r2["spawned"])
                await disp.wait_for_tasks([r1["task_id"], r2["task_id"]], timeout_seconds=10)

                self.assertEqual(sp.session_status(r1["task_id"])["status"], "completed")
                self.assertEqual(sp.session_status(r2["task_id"])["status"], "completed")
                # Regular queue agent status must NOT have been flipped back to idle!
                self.assertEqual(db.get_agent("codex")["status"], "busy")
            finally:
                for _ in permits:
                    disp._sem.release()
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_restart_recovery_kill_switch_off_and_on(self) -> None:
        h = self._make_harness()
        try:
            db = h["db"]
            disp = h["disp"]
            sp = h["spawner"]

            # Case A: hub restarts with HUB_SPAWN_ENABLED=false while a spawned PID is running
            orphan_a = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                start_new_session=True,
            )
            try:
                now = utc_now()
                with db._conn() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO tasks (
                            title, description, created_by, assigned_to, routed_agent,
                            status, priority, repo_path, use_worktree,
                            eta_minutes, timeout_s, pid, attempts,
                            is_spawned, spawned_by, environment, created_at, updated_at, started_at
                        )
                        VALUES (?, ?, ?, ?, ?, 'running', 'normal', ?, 0, 10, 600, ?, 0, 1, ?, ?, ?, ?, ?)
                        """,
                        (
                            "Orphan Kill Switch Off",
                            "work",
                            "muse",
                            "codex",
                            "codex",
                            str(h["workdir"]),
                            orphan_a.pid,
                            "muse",
                            "ops-dashboard",
                            now,
                            now,
                            now,
                        ),
                    )
                    tid_a = int(cur.lastrowid)

                await disp._recover()
                orphan_a.wait(timeout=5)
                self.assertFalse(spawner_mod._pid_alive(orphan_a.pid))
                self.assertEqual(sp.session_status(tid_a)["status"], "cancelled")
                msgs_a = [m for m in db.read_messages(channel="general", limit=50) if m.get("task_id") == tid_a]
                self.assertTrue(any("event=killed" in m["body"] for m in msgs_a))
            finally:
                if orphan_a.poll() is None:
                    orphan_a.kill()

            # Case B: hub restarts with HUB_SPAWN_ENABLED=true -> kills old PID and resumes
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")
            orphan_b = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                start_new_session=True,
            )
            try:
                now = utc_now()
                with db._conn() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO tasks (
                            title, description, created_by, assigned_to, routed_agent,
                            status, priority, repo_path, use_worktree,
                            eta_minutes, timeout_s, pid, attempts,
                            is_spawned, spawned_by, environment, created_at, updated_at, started_at
                        )
                        VALUES (?, ?, ?, ?, ?, 'running', 'normal', ?, 0, 10, 600, ?, 0, 1, ?, ?, ?, ?, ?)
                        """,
                        (
                            "Orphan Resume On",
                            "quick resume",
                            "muse",
                            "codex",
                            "codex",
                            str(h["workdir"]),
                            orphan_b.pid,
                            "muse",
                            "ops-dashboard",
                            now,
                            now,
                            now,
                        ),
                    )
                    tid_b = int(cur.lastrowid)

                await disp._recover()
                orphan_b.wait(timeout=5)
                await disp.wait_for_tasks([tid_b], timeout_seconds=10)
                st_b = sp.session_status(tid_b)
                self.assertEqual(st_b["status"], "completed")
                self.assertEqual(st_b["attempts"], 1)
            finally:
                if orphan_b.poll() is None:
                    orphan_b.kill()
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_mcp_tool_registration_and_v4_log_redaction(self) -> None:
        h = self._make_harness()
        try:
            mcp = MCPServer(name="test-hub")
            register_hub_tools(mcp, h["db"], h["disp"])
            tools = await mcp.list_tools()
            names = {t.name for t in tools}
            for expected in ("spawn_session", "session_status", "cancel_session", "task_progress", "cancel_task"):
                self.assertIn(expected, names)

            # Verify v4 access-log redaction still intact in live server.py if present
            if (LIVE_HUB_DIR / "server.py").exists():
                src = (LIVE_HUB_DIR / "server.py").read_text(encoding="utf-8")
                self.assertIn("HUBV4_ROTATION", src)
                self.assertIn("_v4_scrub", src)
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_concurrent_admission_burst_enforces_exact_cap(self) -> None:
        h = self._make_harness(max_per_caller_concurrent=2, max_global_concurrent=4)
        try:
            db = h["db"]
            sp = h["spawner"]
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

            results = await asyncio.gather(
                *[
                    sp.spawn_session(
                        caller="burst-caller",
                        agent="codex",
                        environment="ops-dashboard",
                        title=f"Burst {i}",
                        prompt="SLEEP=0.6 burst",
                    )
                    for i in range(5)
                ]
            )
            accepted = [r for r in results if r.get("spawned")]
            refused = [r for r in results if r.get("refused")]
            self.assertEqual(len(accepted), 2)
            self.assertEqual(len(refused), 3)
            self.assertTrue(all(r["code"] == "caller_concurrent_limit" for r in refused))
            await h["disp"].wait_for_tasks([r["task_id"] for r in accepted], timeout_seconds=10)
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()

    async def test_restart_recovery_stops_after_max_resumes(self) -> None:
        h = self._make_harness()
        try:
            db = h["db"]
            disp = h["disp"]
            sp = h["spawner"]
            db.set_shared_state("HUB_SPAWN_ENABLED", "true", updated_by="test")

            now = utc_now()
            with db._conn() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO tasks (
                        title, description, created_by, assigned_to, routed_agent,
                        status, priority, repo_path, use_worktree,
                        eta_minutes, timeout_s, pid, attempts,
                        is_spawned, spawned_by, environment, created_at, updated_at, started_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'running', 'normal', ?, 0, 10, 600, NULL, ?, 1, ?, ?, ?, ?, ?)
                    """,
                    (
                        "Max Resumes Hit",
                        "work",
                        "muse",
                        "codex",
                        "codex",
                        str(h["workdir"]),
                        hub_dispatcher.MAX_RESUMES,
                        "muse",
                        "ops-dashboard",
                        now,
                        now,
                        now,
                    ),
                )
                tid = int(cur.lastrowid)

            await disp._recover()
            st = sp.session_status(tid)
            self.assertEqual(st["status"], "failed")
            self.assertIn("not resuming again", st["error"] or "")
            msgs = [m for m in db.read_messages(channel="general", limit=50) if m.get("task_id") == tid]
            self.assertTrue(any("event=finished" in m["body"] for m in msgs))
        finally:
            await h["spawner"].stop_watchdog()
            h["tmp"].cleanup()


if __name__ == "__main__":
    unittest.main()
