"""HUBSPAWN1209 (v5): isolated session spawning with environments.yaml, kill switch,
per-caller/global limits, secret-name resolution + redaction, and HUBSPAWN receipts.

Zero external dependencies beyond Python 3.12 stdlib (works in ~/agent-mcp-hub/.venv
without PyYAML).
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from config import (
    CONFIG_DIR,
    DEFAULT_TASK_TIMEOUT,
    HUB_SPAWN_CLAUDE,
    HUB_SPAWN_ENVS_PATH,
    HUB_SPAWN_HEARTBEAT_SEC,
    HUB_SPAWN_KILL_GRACE_SEC,
    HUB_SPAWN_KILL_POLL_SEC,
    HUB_SPAWN_MAX_GLOBAL_CONCURRENT,
    HUB_SPAWN_MAX_PER_CALLER_CONCURRENT,
    HUB_SPAWN_MAX_PER_CALLER_DAILY,
    HUB_SPAWN_SECRETS_DIR,
    build_subprocess_env,
)
from hub_db import HubDB, utc_now

logger = logging.getLogger("agent-mcp-hub.spawner")

# Louis 2026-12-06 (card): exact worker allowlist for claude-code.
# Read/edit, local git, tests only. No push, rm, curl, sudo, launchctl, or npm run.
CLAUDE_CODE_ALLOWED_TOOLS: tuple[str, ...] = (
    "Read",
    "Grep",
    "Glob",
    "Edit",
    "Write",
    "Bash(scutil --get ComputerName)",
    "Bash(date:*)",
    "Bash(pwd)",
    "Bash(ls:*)",
    "Bash(cat:*)",
    "Bash(git status:*)",
    "Bash(git diff:*)",
    "Bash(git log:*)",
    "Bash(git add:*)",
    "Bash(git commit:*)",
    "Bash(npm test:*)",
    "Bash(npx tsc:*)",
    "Bash(pytest:*)",
    "Bash(python3 -m pytest:*)",
)
CLAUDE_CODE_READ_ONLY_EXCLUDED: frozenset[str] = frozenset(
    {"Edit", "Write", "Bash(git add:*)", "Bash(git commit:*)"}
)

ALLOWED_CODEX_SANDBOXES: frozenset[str] = frozenset({"read-only", "workspace-write"})
ALLOWED_AGY_MODES: frozenset[str] = frozenset({"plan", "accept-edits", "auto"})

SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
RESERVED_SECRET_NAMES: frozenset[str] = frozenset(
    {"HUB_AUTH_TOKEN", "HUB_TOKEN_PATH", "SECRET_TOKEN"}
)
ENV_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CALLER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:@/-]{0,63}$")

SPAWN_AGENT_ALIASES: dict[str, str] = {
    "codex": "codex",
    "codex-cli": "codex",
    "openai": "codex",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "agy/gemini": "antigravity",
    "gemini": "antigravity",
    "claude-code": "claude-code",
    "claude_code": "claude-code",
    "claude": "claude-code",
    "claudecode": "claude-code",
    "gemini-cli": "gemini-cli",
    "gemini_cli": "gemini-cli",
}
CANONICAL_SPAWN_AGENTS: frozenset[str] = frozenset(
    {"codex", "antigravity", "claude-code", "gemini-cli"}
)

TRUTHY_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})


class EnvironmentConfigError(ValueError):
    """Raised when environments.yaml is malformed or violates security policy."""


class SecretResolutionError(RuntimeError):
    """Raised when a secret name is invalid or cannot be resolved (never includes values)."""


def canonicalize_spawn_agent(name: str) -> str | None:
    if not name:
        return None
    key = name.strip().lower()
    canon = SPAWN_AGENT_ALIASES.get(key)
    return canon if canon in CANONICAL_SPAWN_AGENTS else None


# ── Strict dependency-free YAML subset parser ────────────────────────────────


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _split_inline_items(text: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    for ch in text:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if in_double and ch == "\\":
            cur.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
                cur.append(ch)
            elif ch in "]}":
                depth -= 1
                cur.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_yaml_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if s == "[]":
        return []
    if s == "{}":
        return {}
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(item) for item in _split_inline_items(inner)]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for item in _split_inline_items(inner):
            if ":" not in item:
                raise EnvironmentConfigError(f"Invalid inline mapping entry: {item!r}")
            k, v = item.split(":", 1)
            key = str(_parse_yaml_scalar(k))
            if key in out:
                raise EnvironmentConfigError(f"Duplicate key in inline map: {key!r}")
            out[key] = _parse_yaml_scalar(v)
        return out
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if len(s) >= 2 and s[0] == '"':
            return bytes(s[1:-1], "utf-8").decode("unicode_escape")
        return s[1:-1].replace("''", "'")
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in {"null", "~"}:
        return None
    if re.fullmatch(r"-?[0-9]+", s):
        return int(s)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", s):
        return float(s)
    return s


def _split_key_value(content: str) -> tuple[str, str]:
    in_single = False
    in_double = False
    for idx, ch in enumerate(content):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(content) or content[idx + 1].isspace():
                return content[:idx].strip(), content[idx + 1 :].strip()
    raise EnvironmentConfigError(f"Expected 'key: value' line, got: {content!r}")


def parse_yaml_subset(text: str) -> Any:
    """Parse the YAML subset used by environments.yaml without PyYAML."""
    lines: list[tuple[int, int, str]] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        if "\t" in cleaned[:indent]:
            raise EnvironmentConfigError(f"Line {lineno}: tabs are not allowed for indentation")
        lines.append((lineno, indent, cleaned[indent:]))

    if not lines:
        return {}

    def _parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        lineno, base_indent, content = lines[idx]
        if base_indent < min_indent:
            raise EnvironmentConfigError(f"Line {lineno}: unexpected indentation")
        if content.startswith("- ") or content == "-":
            arr: list[Any] = []
            while idx < len(lines):
                ln, ind, txt = lines[idx]
                if ind < base_indent:
                    break
                if ind > base_indent:
                    raise EnvironmentConfigError(f"Line {ln}: unexpected list indentation")
                if not (txt.startswith("- ") or txt == "-"):
                    break
                rest = txt[2:].strip() if txt.startswith("- ") else ""
                idx += 1
                if rest:
                    arr.append(_parse_yaml_scalar(rest))
                elif idx < len(lines) and lines[idx][1] > base_indent:
                    val, idx = _parse_block(idx, base_indent + 1)
                    arr.append(val)
                else:
                    arr.append(None)
            return arr, idx

        mapping: dict[str, Any] = {}
        while idx < len(lines):
            ln, ind, txt = lines[idx]
            if ind < base_indent:
                break
            if ind > base_indent:
                raise EnvironmentConfigError(f"Line {ln}: unexpected mapping indentation")
            if txt.startswith("- "):
                raise EnvironmentConfigError(f"Line {ln}: list item inside mapping")
            raw_key, raw_val = _split_key_value(txt)
            key = str(_parse_yaml_scalar(raw_key))
            if key in mapping:
                raise EnvironmentConfigError(f"Line {ln}: duplicate key {key!r}")
            idx += 1
            if raw_val:
                mapping[key] = _parse_yaml_scalar(raw_val)
            elif idx < len(lines) and lines[idx][1] > base_indent:
                val, idx = _parse_block(idx, base_indent + 1)
                mapping[key] = val
            else:
                mapping[key] = {}
        return mapping, idx

    result, next_idx = _parse_block(0, 0)
    if next_idx != len(lines):
        raise EnvironmentConfigError(f"Line {lines[next_idx][0]}: trailing content")
    return result


def load_yaml_document(text: str) -> Any:
    try:
        import yaml  # type: ignore[import-not-found]

        data = yaml.safe_load(text)
        return {} if data is None else data
    except ImportError:
        return parse_yaml_subset(text)


# ── Environment schema & validation ──────────────────────────────────────────


@dataclass(frozen=True)
class EnvironmentConfig:
    name: str
    agent: str  # canonical agent name
    raw_agent: str
    repo: str
    branch: str
    workdir: str
    env_secret_names: tuple[str, ...] = ()
    tool_allowlist: dict[str, Any] = field(default_factory=dict)
    max_minutes: float = 30.0
    read_only: bool = False
    use_worktree: bool = False

    def resolved_workdir(self) -> Path:
        return Path(self.workdir).expanduser().resolve()

    def to_summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "agent": self.agent,
            "repo": self.repo,
            "branch": self.branch,
            "workdir": self.workdir,
            "env_secret_names": list(self.env_secret_names),
            "read_only": self.read_only,
            "use_worktree": self.use_worktree,
            "max_minutes": self.max_minutes,
        }


def _validate_tool_allowlist(
    env_name: str,
    agent: str,
    allowlist: dict[str, Any],
    read_only: bool,
) -> dict[str, Any]:
    if not isinstance(allowlist, dict):
        raise EnvironmentConfigError(
            f"Environment '{env_name}': tool_allowlist must be a mapping"
        )
    clean = dict(allowlist)

    if agent == "claude-code":
        allowed_set = set(CLAUDE_CODE_ALLOWED_TOOLS)
        tools = clean.get("allowed_tools")
        if tools is not None:
            if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
                raise EnvironmentConfigError(
                    f"Environment '{env_name}': allowed_tools must be a list of strings"
                )
            disallowed = [t for t in tools if t not in allowed_set]
            if disallowed:
                raise EnvironmentConfigError(
                    f"Environment '{env_name}': claude-code tools outside 12-06 allowlist: {disallowed}"
                )
            if read_only:
                tools = [t for t in tools if t not in CLAUDE_CODE_READ_ONLY_EXCLUDED]
            clean["allowed_tools"] = list(tools)
        else:
            base = [
                t
                for t in CLAUDE_CODE_ALLOWED_TOOLS
                if not (read_only and t in CLAUDE_CODE_READ_ONLY_EXCLUDED)
            ]
            clean["allowed_tools"] = base

    elif agent == "codex":
        sandbox = clean.get("sandbox")
        if sandbox is not None:
            if not isinstance(sandbox, str) or sandbox not in ALLOWED_CODEX_SANDBOXES:
                raise EnvironmentConfigError(
                    f"Environment '{env_name}': codex sandbox must be one of {sorted(ALLOWED_CODEX_SANDBOXES)}"
                )
        if read_only:
            clean["sandbox"] = "read-only"
        elif "sandbox" not in clean:
            clean["sandbox"] = "workspace-write"
        for forbidden in ("dangerously_bypass", "danger_full_access", "bypass_approvals"):
            if clean.get(forbidden):
                raise EnvironmentConfigError(
                    f"Environment '{env_name}': forbidden codex option {forbidden!r}"
                )

    elif agent == "antigravity":
        mode = clean.get("mode")
        if mode is not None:
            if not isinstance(mode, str) or mode not in ALLOWED_AGY_MODES:
                raise EnvironmentConfigError(
                    f"Environment '{env_name}': agy mode must be one of {sorted(ALLOWED_AGY_MODES)}"
                )
        if read_only:
            clean["mode"] = "plan"
            clean["sandbox"] = True
        if clean.get("dangerously_skip_permissions"):
            raise EnvironmentConfigError(
                f"Environment '{env_name}': dangerously_skip_permissions is forbidden"
            )

    elif agent == "gemini-cli":
        if read_only:
            clean["sandbox"] = True

    return clean


def load_environments(path: Path | None = None) -> dict[str, EnvironmentConfig]:
    """Load and strictly validate environments.yaml."""
    cfg_path = Path(path) if path is not None else HUB_SPAWN_ENVS_PATH
    if not cfg_path.exists():
        raise EnvironmentConfigError(f"environments.yaml not found at {cfg_path}")

    raw = load_yaml_document(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise EnvironmentConfigError("environments.yaml root must be a mapping")

    entries = raw.get("environments", raw)
    if not isinstance(entries, dict) or not entries:
        raise EnvironmentConfigError("environments.yaml must define at least one environment")

    parsed: dict[str, EnvironmentConfig] = {}
    for env_name, spec in entries.items():
        if not isinstance(env_name, str) or not ENV_NAME_RE.fullmatch(env_name):
            raise EnvironmentConfigError(f"Invalid environment name: {env_name!r}")
        if not isinstance(spec, dict):
            raise EnvironmentConfigError(f"Environment '{env_name}' must be a mapping")

        raw_agent = str(spec.get("agent", "")).strip()
        canon_agent = canonicalize_spawn_agent(raw_agent)
        if not canon_agent:
            raise EnvironmentConfigError(
                f"Environment '{env_name}': unsupported agent {raw_agent!r}"
            )

        repo = str(spec.get("repo", "")).strip()
        branch = str(spec.get("branch", "main")).strip() or "main"
        if isinstance(spec.get("repo"), dict):
            repo_obj = spec["repo"]
            repo = str(repo_obj.get("url", "")).strip()
            branch = str(repo_obj.get("branch", branch)).strip() or "main"
        if not repo or not (
            repo.startswith("https://") or repo.startswith("git@") or repo.startswith("/")
        ):
            raise EnvironmentConfigError(
                f"Environment '{env_name}': repo must be an https://, git@, or absolute git URL"
            )

        workdir = str(spec.get("workdir", "")).strip()
        if not workdir:
            raise EnvironmentConfigError(f"Environment '{env_name}': workdir is required")

        raw_secrets = spec.get("env_secret_names", [])
        if raw_secrets is None:
            raw_secrets = []
        if not isinstance(raw_secrets, list):
            raise EnvironmentConfigError(
                f"Environment '{env_name}': env_secret_names must be a list of secret names"
            )
        secret_names: list[str] = []
        for sname in raw_secrets:
            if not isinstance(sname, str) or not SECRET_NAME_RE.fullmatch(sname):
                raise EnvironmentConfigError(
                    f"Environment '{env_name}': invalid secret name {sname!r} "
                    "(must match ^[A-Z][A-Z0-9_]{0,127}$; never embed values)"
                )
            if sname in RESERVED_SECRET_NAMES:
                raise EnvironmentConfigError(
                    f"Environment '{env_name}': reserved hub secret name {sname!r} cannot be injected"
                )
            secret_names.append(sname)

        read_only = bool(spec.get("read_only", False))
        use_worktree = bool(spec.get("use_worktree", not read_only))
        if read_only:
            use_worktree = False

        raw_allowlist = spec.get("tool_allowlist", {})
        if raw_allowlist is None:
            raw_allowlist = {}
        allowlist = _validate_tool_allowlist(env_name, canon_agent, raw_allowlist, read_only)

        max_minutes_raw = spec.get("max_minutes", 30)
        try:
            max_minutes = float(max_minutes_raw)
        except (TypeError, ValueError) as exc:
            raise EnvironmentConfigError(
                f"Environment '{env_name}': max_minutes must be numeric"
            ) from exc
        if max_minutes <= 0 or max_minutes > 240:
            raise EnvironmentConfigError(
                f"Environment '{env_name}': max_minutes must be in (0, 240]"
            )

        parsed[env_name] = EnvironmentConfig(
            name=env_name,
            agent=canon_agent,
            raw_agent=raw_agent,
            repo=repo,
            branch=branch,
            workdir=workdir,
            env_secret_names=tuple(secret_names),
            tool_allowlist=allowlist,
            max_minutes=max_minutes,
            read_only=read_only,
            use_worktree=use_worktree,
        )

    return parsed


# ── Secret name resolution & defense-in-depth redaction ──────────────────────


class SecretRedactor:
    """In-memory scrubber that strips resolved secret values and hub tokens before persistence/posting."""

    _TOKEN_PATTERNS = (
        (re.compile(r"/t/[^/\s\"?]+"), "/t/<redacted>"),
        (
            re.compile(
                r"(?i)([?&](?:token|key|auth|access_token|secret|api_key|sig)=)[^&\s\"]+"
            ),
            r"\1<redacted>",
        ),
    )

    def __init__(self, secret_values: list[str] | None = None) -> None:
        self._secrets: list[str] = []
        if secret_values:
            self.add_values(secret_values)

    def add_values(self, values: list[str]) -> None:
        for val in values:
            if isinstance(val, str) and len(val) >= 4 and val not in self._secrets:
                self._secrets.append(val)
        # Longest first so partial substrings don't defeat longer secret scrubbing
        self._secrets.sort(key=len, reverse=True)

    def scrub(self, text: str) -> str:
        if not text:
            return text
        out = text
        for rx, rep in self._TOKEN_PATTERNS:
            out = rx.sub(rep, out)
        for sec in self._secrets:
            if sec in out:
                out = out.replace(sec, "<redacted>")
        return out


class SecretResolver:
    """Resolves secret NAMES at spawn time from the hub secret store or macOS Keychain.

    Lookup order:
      1. <secrets_dir>/<NAME> (individual 0600 file in ~/.config/agent-mcp-hub/secrets/)
      2. <secrets_dir>/secrets.env or ~/.config/agent-mcp-hub/secrets.env (KEY=VALUE lines)
      3. macOS Keychain via `security find-generic-password -s agent-mcp-hub -a <NAME> -w`
         (fallback `-s <NAME> -w`)
    Never logs or includes secret values in exceptions.
    """

    def __init__(
        self,
        secrets_dir: Path | None = None,
        config_dir: Path | None = None,
        keychain_lookup: Callable[[str], str | None] | None = None,
    ) -> None:
        self.secrets_dir = Path(secrets_dir) if secrets_dir is not None else HUB_SPAWN_SECRETS_DIR
        self.config_dir = Path(config_dir) if config_dir is not None else CONFIG_DIR
        self._keychain_lookup = keychain_lookup or self._default_keychain_lookup

    @staticmethod
    def _default_keychain_lookup(name: str) -> str | None:
        for args in (
            ["security", "find-generic-password", "-s", "agent-mcp-hub", "-a", name, "-w"],
            ["security", "find-generic-password", "-s", name, "-w"],
        ):
            try:
                proc = subprocess.run(
                    args,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
            except (FileNotFoundError, subprocess.SubprocessError, OSError):
                continue
        return None

    def _lookup_env_file(self, path: Path, name: str) -> str | None:
        if not path.is_file():
            return None
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                if k.strip() == name:
                    val = v.strip()
                    if (val.startswith('"') and val.endswith('"')) or (
                        val.startswith("'") and val.endswith("'")
                    ):
                        val = val[1:-1]
                    if val:
                        return val
        except OSError:
            return None
        return None

    def resolve_one(self, name: str) -> str:
        if not isinstance(name, str) or not SECRET_NAME_RE.fullmatch(name):
            raise SecretResolutionError(f"Invalid secret name {name!r}")
        if name in RESERVED_SECRET_NAMES:
            raise SecretResolutionError(f"Reserved secret name {name!r} is not allowed")

        # 1. Per-secret file in hub secret store
        candidate_file = self.secrets_dir / name
        if candidate_file.is_file():
            try:
                val = candidate_file.read_text(encoding="utf-8").strip()
                if val:
                    return val
            except OSError as exc:
                raise SecretResolutionError(f"Failed reading hub secret store entry '{name}'") from exc

        # 2. secrets.env in hub secret store or config dir
        for env_file in (self.secrets_dir / "secrets.env", self.config_dir / "secrets.env"):
            val = self._lookup_env_file(env_file, name)
            if val:
                return val

        # 3. macOS Keychain
        kc_val = self._keychain_lookup(name)
        if kc_val:
            return kc_val

        raise SecretResolutionError(
            f"Secret '{name}' not found in hub secret store or macOS Keychain"
        )

    def resolve_all(self, names: tuple[str, ...] | list[str]) -> dict[str, str]:
        resolved: dict[str, str] = {}
        for name in names:
            resolved[name] = self.resolve_one(name)
        return resolved


# ── Spawned session manager ──────────────────────────────────────────────────


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, PermissionError, ValueError):
        return False


def _kill_tree(pid: int | None, sig: int = signal.SIGTERM) -> None:
    if not pid:
        return
    try:
        os.killpg(int(pid), sig)
    except (ProcessLookupError, PermissionError, ValueError):
        try:
            os.kill(int(pid), sig)
        except (ProcessLookupError, PermissionError, ValueError):
            pass


class SessionSpawner:
    """Manages isolated spawned worker sessions independent of regular agent queue slots."""

    def __init__(
        self,
        db: HubDB,
        dispatcher: Any,
        *,
        envs_path: Path | None = None,
        secret_resolver: SecretResolver | None = None,
        max_per_caller_concurrent: int | None = None,
        max_per_caller_daily: int | None = None,
        max_global_concurrent: int | None = None,
        claude_enabled_default: bool | None = None,
        kill_poll_sec: float | None = None,
        heartbeat_sec: float | None = None,
        kill_grace_sec: float | None = None,
    ) -> None:
        self.db = db
        self.dispatcher = dispatcher
        self.envs_path = Path(envs_path) if envs_path is not None else HUB_SPAWN_ENVS_PATH
        self.secret_resolver = secret_resolver or SecretResolver()

        self.max_per_caller_concurrent = (
            HUB_SPAWN_MAX_PER_CALLER_CONCURRENT
            if max_per_caller_concurrent is None
            else int(max_per_caller_concurrent)
        )
        self.max_per_caller_daily = (
            HUB_SPAWN_MAX_PER_CALLER_DAILY
            if max_per_caller_daily is None
            else int(max_per_caller_daily)
        )
        self.max_global_concurrent = (
            HUB_SPAWN_MAX_GLOBAL_CONCURRENT
            if max_global_concurrent is None
            else int(max_global_concurrent)
        )
        self.claude_enabled_default = (
            HUB_SPAWN_CLAUDE if claude_enabled_default is None else bool(claude_enabled_default)
        )
        self.kill_poll_sec = (
            HUB_SPAWN_KILL_POLL_SEC if kill_poll_sec is None else float(kill_poll_sec)
        )
        self.heartbeat_sec = (
            HUB_SPAWN_HEARTBEAT_SEC if heartbeat_sec is None else float(heartbeat_sec)
        )
        self.kill_grace_sec = (
            HUB_SPAWN_KILL_GRACE_SEC if kill_grace_sec is None else float(kill_grace_sec)
        )

        self._environments: dict[str, EnvironmentConfig] = {}
        self._env_load_error: str | None = None
        self.reload_environments()

        # Independent process/task tracking — NEVER uses dispatcher._sem
        self._running: dict[int, asyncio.Task[None]] = {}
        self._procs: dict[int, Any] = {}
        self._kill_reasons: dict[int, str] = {}
        self._terminal_lock = threading.Lock()
        self._terminal_receipt_sent: set[int] = set()
        self._watchdog_task: asyncio.Task[None] | None = None

    def reload_environments(self) -> dict[str, EnvironmentConfig]:
        try:
            self._environments = load_environments(self.envs_path)
            self._env_load_error = None
        except Exception as exc:
            self._environments = {}
            self._env_load_error = str(exc)
            logger.error("Failed to load environments.yaml (%s): %s", self.envs_path, exc)
        return self._environments

    def list_environments(self) -> list[dict[str, Any]]:
        return [env.to_summary() for env in self._environments.values()]

    # ── Kill switch & policy gates ───────────────────────────────────────────

    def is_spawn_enabled(self) -> bool:
        """Fail-closed read of shared_state['HUB_SPAWN_ENABLED'] (default False)."""
        row = self.db.get_shared_state("HUB_SPAWN_ENABLED")
        if not isinstance(row, dict):
            return False
        val = str(row.get("value", "")).strip().lower()
        return val in TRUTHY_STRINGS

    def is_claude_spawn_enabled(self) -> bool:
        """Fail-closed read of HUB_SPAWN_CLAUDE (shared_state override, else config default False)."""
        row = self.db.get_shared_state("HUB_SPAWN_CLAUDE")
        if isinstance(row, dict):
            val = str(row.get("value", "")).strip().lower()
            return val in TRUTHY_STRINGS
        return bool(self.claude_enabled_default)

    # ── Receipts ─────────────────────────────────────────────────────────────

    def _post_receipt(
        self,
        *,
        event: str,
        caller: str,
        agent: str,
        environment: str,
        task_id: int | None,
        title: str,
        start: str | None,
        end: str | None,
        exit_status: int | str | None,
        reason: str = "",
        redactor: SecretRedactor | None = None,
    ) -> dict[str, Any]:
        """Post one neutral HUBSPAWN receipt to channel='general'. Never includes prompt text."""
        scrub = redactor.scrub if redactor else (lambda s: s)
        safe_title = scrub(" ".join((title or "").split()))[:160]
        parts = [
            f"[HUBSPAWN] event={event}",
            f"caller={caller or 'unknown'}",
            f"agent={agent or 'unknown'}",
            f"environment={environment or 'unknown'}",
            f"task_id={task_id if task_id is not None else 'none'}",
            f"title={safe_title!r}",
            f"start={start or 'none'}",
            f"end={end or 'none'}",
            f"exit_status={exit_status if exit_status is not None else 'none'}",
        ]
        if reason:
            safe_reason = scrub(" ".join(reason.split()))[:200]
            parts.append(f"reason={safe_reason!r}")
        body = " ".join(parts)
        return self.db.post_message(
            sender="hub",
            recipient=(caller or "all").strip().lower(),
            channel="general",
            task_id=task_id,
            status_tag="HUBSPAWN",
            body=body,
        )

    def _post_terminal_receipt_once(self, task_id: int, **kwargs: Any) -> bool:
        with self._terminal_lock:
            if task_id in self._terminal_receipt_sent:
                return False
            self._terminal_receipt_sent.add(task_id)
        self._post_receipt(task_id=task_id, **kwargs)
        return True

    def _refuse(
        self,
        *,
        caller: str,
        agent: str,
        environment: str,
        title: str,
        code: str,
        reason: str,
    ) -> dict[str, Any]:
        now = utc_now()
        self._post_receipt(
            event="refused",
            caller=caller,
            agent=agent,
            environment=environment,
            task_id=None,
            title=title,
            start=now,
            end=now,
            exit_status="refused",
            reason=f"{code}: {reason}",
        )
        return {
            "spawned": False,
            "refused": True,
            "code": code,
            "reason": reason,
            "caller": caller,
            "agent": agent,
            "environment": environment,
        }

    # ── Watchdog (guarantees kill-switch stop within 60 s) ───────────────────

    def ensure_watchdog(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = loop.create_task(
                self._watchdog_loop(), name="hub-spawn-kill-watchdog"
            )

    async def stop_watchdog(self) -> None:
        task = self._watchdog_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._watchdog_task = None

    async def _watchdog_loop(self) -> None:
        poll = max(0.05, min(self.kill_poll_sec, 15.0))
        while True:
            try:
                await asyncio.sleep(poll)
                if not self.is_spawn_enabled():
                    await self.enforce_kill_switch()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("spawn kill-switch watchdog iteration failed")

    async def enforce_kill_switch(self) -> list[int]:
        """Stop all queued or running spawned sessions when HUB_SPAWN_ENABLED is false."""
        if self.is_spawn_enabled():
            return []
        with self.db._conn() as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE is_spawned = 1 AND status IN ('queued', 'running')"
            ).fetchall()
        active_ids = {int(r["id"]) for r in rows} | set(self._procs.keys())
        stopped: list[int] = []
        reason = "Stopped by kill switch (HUB_SPAWN_ENABLED=false)"
        for tid in sorted(active_ids):
            res = await self.cancel_session(tid, reason=reason)
            if res.get("cancelled"):
                stopped.append(tid)
        return stopped

    # ── Atomic admission & spawn ─────────────────────────────────────────────

    def _atomic_reserve_task(
        self,
        *,
        caller: str,
        agent: str,
        env_cfg: EnvironmentConfig,
        title: str,
        prompt: str,
        eta_min: float,
        timeout_s: int,
        parent_task_id: int | None,
    ) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
        """Atomically verify kill switch + limits and insert the spawned task row under BEGIN IMMEDIATE."""
        now = utc_now()
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
        with self.db._lock:
            conn = sqlite3.connect(str(self.db.db_path), timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout=15000;")
                conn.execute("BEGIN IMMEDIATE;")

                # Re-verify kill switch inside the serialized transaction
                ks = conn.execute(
                    "SELECT value FROM shared_state WHERE key = 'HUB_SPAWN_ENABLED'"
                ).fetchone()
                if not ks or str(ks["value"]).strip().lower() not in TRUTHY_STRINGS:
                    conn.execute("ROLLBACK;")
                    return None, (
                        "kill_switch_disabled",
                        "Session spawning is disabled (shared_state HUB_SPAWN_ENABLED is not true)",
                    )

                # Re-verify claude-code toggle inside transaction
                if agent == "claude-code":
                    cs = conn.execute(
                        "SELECT value FROM shared_state WHERE key = 'HUB_SPAWN_CLAUDE'"
                    ).fetchone()
                    claude_ok = (
                        str(cs["value"]).strip().lower() in TRUTHY_STRINGS
                        if cs is not None
                        else bool(self.claude_enabled_default)
                    )
                    if not claude_ok:
                        conn.execute("ROLLBACK;")
                        return None, (
                            "claude_spawn_disabled",
                            "claude-code spawns are disabled (HUB_SPAWN_CLAUDE=false)",
                        )

                global_active = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM tasks WHERE is_spawned = 1 AND status IN ('queued', 'running')"
                    ).fetchone()["c"]
                )
                if global_active >= self.max_global_concurrent:
                    conn.execute("ROLLBACK;")
                    return None, (
                        "global_concurrent_limit",
                        f"Global concurrent spawned session limit reached ({global_active}/{self.max_global_concurrent})",
                    )

                caller_active = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM tasks WHERE is_spawned = 1 AND spawned_by = ? AND status IN ('queued', 'running')",
                        (caller,),
                    ).fetchone()["c"]
                )
                if caller_active >= self.max_per_caller_concurrent:
                    conn.execute("ROLLBACK;")
                    return None, (
                        "caller_concurrent_limit",
                        f"Per-caller concurrent limit reached for '{caller}' ({caller_active}/{self.max_per_caller_concurrent})",
                    )

                caller_daily = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM tasks WHERE is_spawned = 1 AND spawned_by = ? AND created_at >= ?",
                        (caller, today_prefix),
                    ).fetchone()["c"]
                )
                if caller_daily >= self.max_per_caller_daily:
                    conn.execute("ROLLBACK;")
                    return None, (
                        "caller_daily_limit",
                        f"Per-caller daily limit reached for '{caller}' ({caller_daily}/{self.max_per_caller_daily})",
                    )

                cur = conn.execute(
                    """
                    INSERT INTO tasks (
                        title, description, created_by, assigned_to, routed_agent,
                        status, priority, repo_path, use_worktree,
                        eta_minutes, timeout_s, is_spawned, spawned_by, environment,
                        parent_task_id, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'queued', 'normal', ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                    """,
                    (
                        title.strip(),
                        prompt.strip(),
                        caller,
                        agent,
                        agent,
                        str(env_cfg.resolved_workdir()),
                        1 if env_cfg.use_worktree else 0,
                        eta_min,
                        timeout_s,
                        caller,
                        env_cfg.name,
                        parent_task_id,
                        now,
                        now,
                    ),
                )
                task_id = int(cur.lastrowid)  # type: ignore[arg-type]
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

        return self.db.get_task(task_id), None

    async def spawn_session(
        self,
        caller: str,
        agent: str,
        environment: str,
        title: str,
        prompt: str,
        eta_minutes: float = 15,
        parent_task_id: int | None = None,
    ) -> dict[str, Any]:
        """Validate policy/limits, resolve secret names, create task row, and start an isolated worker process."""
        caller_clean = (caller or "").strip().lower()
        env_name = (environment or "").strip()
        raw_agent = (agent or "").strip()
        canon_agent = canonicalize_spawn_agent(raw_agent) or raw_agent.lower()
        safe_title = (title or "Untitled Spawned Session").strip()

        if not caller_clean or not CALLER_RE.fullmatch(caller_clean):
            return self._refuse(
                caller=caller_clean or "unknown",
                agent=canon_agent,
                environment=env_name,
                title=safe_title,
                code="invalid_caller",
                reason="caller must be a non-empty identifier (alphanumeric, -, _, ., :, @, /)",
            )

        if not prompt or not prompt.strip():
            return self._refuse(
                caller=caller_clean,
                agent=canon_agent,
                environment=env_name,
                title=safe_title,
                code="empty_prompt",
                reason="prompt must be non-empty",
            )

        # 1. Kill switch check (first gate)
        if not self.is_spawn_enabled():
            return self._refuse(
                caller=caller_clean,
                agent=canon_agent,
                environment=env_name,
                title=safe_title,
                code="kill_switch_disabled",
                reason="Session spawning is disabled (shared_state HUB_SPAWN_ENABLED is not true)",
            )

        # 2. Environment allowlist check
        if self._env_load_error:
            return self._refuse(
                caller=caller_clean,
                agent=canon_agent,
                environment=env_name,
                title=safe_title,
                code="environments_unavailable",
                reason=f"environments.yaml failed to load: {self._env_load_error}",
            )

        env_cfg = self._environments.get(env_name)
        if env_cfg is None:
            return self._refuse(
                caller=caller_clean,
                agent=canon_agent,
                environment=env_name,
                title=safe_title,
                code="unknown_environment",
                reason=f"Environment '{env_name}' is not in environments.yaml (allowed: {sorted(self._environments)})",
            )

        # 3. Agent allowlist & claude-code gate
        resolved_agent = canonicalize_spawn_agent(raw_agent)
        if not resolved_agent:
            return self._refuse(
                caller=caller_clean,
                agent=raw_agent,
                environment=env_name,
                title=safe_title,
                code="unsupported_agent",
                reason=f"Unsupported agent '{raw_agent}' (allowed: codex, agy/antigravity, claude-code, gemini-cli)",
            )

        if resolved_agent != env_cfg.agent:
            return self._refuse(
                caller=caller_clean,
                agent=resolved_agent,
                environment=env_name,
                title=safe_title,
                code="agent_not_allowed",
                reason=f"Agent '{resolved_agent}' is not permitted in environment '{env_name}' (requires '{env_cfg.agent}')",
            )

        if resolved_agent == "claude-code" and not self.is_claude_spawn_enabled():
            return self._refuse(
                caller=caller_clean,
                agent=resolved_agent,
                environment=env_name,
                title=safe_title,
                code="claude_spawn_disabled",
                reason="claude-code spawns are disabled (HUB_SPAWN_CLAUDE=false)",
            )

        # 4. Binary & workdir existence check
        avail = self.dispatcher.available_cli_agents()
        if resolved_agent not in avail:
            return self._refuse(
                caller=caller_clean,
                agent=resolved_agent,
                environment=env_name,
                title=safe_title,
                code="binary_not_found",
                reason=f"CLI binary for '{resolved_agent}' is not installed on this host",
            )

        workdir_path = env_cfg.resolved_workdir()
        if not workdir_path.exists() or not workdir_path.is_dir():
            return self._refuse(
                caller=caller_clean,
                agent=resolved_agent,
                environment=env_name,
                title=safe_title,
                code="workdir_not_found",
                reason=f"Environment workdir does not exist: {workdir_path}",
            )

        # 5. Secret-name resolution BEFORE reserving a task slot (fail closed, no values in errors)
        try:
            resolved_secrets = self.secret_resolver.resolve_all(env_cfg.env_secret_names)
        except SecretResolutionError as exc:
            return self._refuse(
                caller=caller_clean,
                agent=resolved_agent,
                environment=env_name,
                title=safe_title,
                code="secret_resolution_failed",
                reason=str(exc),
            )

        # 6. Budget clamped by environment max_minutes
        req_eta = float(eta_minutes or 0)
        if req_eta <= 0:
            req_eta = min(15.0, env_cfg.max_minutes)
        clamped_eta = min(req_eta, env_cfg.max_minutes)
        hard_cap_s = max(60, int(env_cfg.max_minutes * 60))
        budget_s = int(min(hard_cap_s, max(60, clamped_eta * 3 * 60)))

        # 7. Atomic admission gate + DB row insert
        task, refusal = self._atomic_reserve_task(
            caller=caller_clean,
            agent=resolved_agent,
            env_cfg=env_cfg,
            title=safe_title,
            prompt=prompt,
            eta_min=clamped_eta,
            timeout_s=budget_s,
            parent_task_id=parent_task_id,
        )
        if refusal is not None or task is None:
            code, reason = refusal or ("admission_failed", "Failed to reserve spawned session")
            return self._refuse(
                caller=caller_clean,
                agent=resolved_agent,
                environment=env_name,
                title=safe_title,
                code=code,
                reason=reason,
            )

        tid = int(task["id"])
        self.ensure_watchdog()
        self._launch_task(tid, env_cfg, resolved_secrets)

        return {
            "spawned": True,
            "refused": False,
            "session_id": tid,
            "task_id": tid,
            "caller": caller_clean,
            "agent": resolved_agent,
            "environment": env_name,
            "parent_task_id": parent_task_id,
            "status": "queued",
            "eta_minutes": clamped_eta,
            "timeout_s": budget_s,
            "read_only": env_cfg.read_only,
            "task": self.db.get_task(tid),
        }

    def _launch_task(
        self,
        task_id: int,
        env_cfg: EnvironmentConfig,
        resolved_secrets: dict[str, str],
    ) -> None:
        bg = asyncio.create_task(
            self._run_session(task_id, env_cfg, resolved_secrets),
            name=f"hub-spawn-{task_id}-{env_cfg.agent}",
        )
        self._running[task_id] = bg
        bg.add_done_callback(lambda _t, tid=task_id: self._running.pop(tid, None))

    # ── Status & cancel ──────────────────────────────────────────────────────

    def session_status(self, session_id: int) -> dict[str, Any]:
        """Return structured status for a spawned session (or task)."""
        now = time.time()
        with self.db._conn() as conn:
            row = conn.execute(
                """
                SELECT id, title, status, routed_agent, assigned_to,
                       is_spawned, spawned_by, environment, parent_task_id,
                       eta_minutes, timeout_s, started_at, completed_at,
                       heartbeat_at, progress, attempts, exit_code, error,
                       worktree_path, branch_name,
                       substr(result, 1, 600) AS result_head
                FROM tasks WHERE id = ?
                """,
                (int(session_id),),
            ).fetchone()
        if not row:
            return {"error": f"Session #{session_id} not found", "id": session_id}
        d = dict(row)
        d["is_spawned"] = bool(d.get("is_spawned"))
        d["agent"] = d.get("routed_agent") or d.get("assigned_to")
        if d.get("started_at") and d["status"] == "running":
            started = calendar.timegm(time.strptime(d["started_at"], "%Y-%m-%dT%H:%M:%SZ"))
            d["elapsed_min"] = round((now - started) / 60.0, 2)
        d["progress"] = (d.get("progress") or "")[-600:]
        d["kill_switch_enabled"] = self.is_spawn_enabled()
        return d

    async def cancel_session(
        self,
        session_id: int,
        reason: str = "cancelled by request",
    ) -> dict[str, Any]:
        """Cancel a queued or running spawned session, stop its process tree, and ensure a HUBSPAWN kill receipt."""
        task = self.db.get_task(session_id)
        if not task:
            return {"error": f"Session #{session_id} not found"}
        if task["status"] not in {"queued", "running"}:
            return {"cancelled": False, "task_id": session_id, "status": task["status"]}

        now = utc_now()
        self._kill_reasons[session_id] = reason
        self.db.update_task(session_id, status="cancelled", error=reason, completed_at=now)
        self.dispatcher._set(session_id, exit_code=-15)

        proc = self._procs.get(session_id)
        pid = getattr(proc, "pid", None) or task.get("pid")
        if pid:
            _kill_tree(pid, signal.SIGTERM)

        running_task = self._running.get(session_id)
        if running_task is not None and not running_task.done():
            # Wait for _run_session to finish process termination & post its single kill receipt
            try:
                await asyncio.wait_for(
                    asyncio.shield(running_task),
                    timeout=min(self.kill_grace_sec + 3.0, 10.0),
                )
            except asyncio.TimeoutError:
                if pid and _pid_alive(pid):
                    _kill_tree(pid, signal.SIGKILL)
        else:
            if pid and _pid_alive(pid):
                await asyncio.sleep(min(self.kill_grace_sec, 2.0))
                if _pid_alive(pid):
                    _kill_tree(pid, signal.SIGKILL)
            self.dispatcher._set(session_id, pid=None)

        # Guarantee a single HUBSPAWN kill receipt is committed before cancel_session returns
        self._post_terminal_receipt_once(
            session_id,
            event="killed",
            caller=str(task.get("spawned_by") or task.get("created_by") or "unknown"),
            agent=str(task.get("routed_agent") or task.get("assigned_to") or "unknown"),
            environment=str(task.get("environment") or "unknown"),
            title=str(task.get("title") or ""),
            start=task.get("started_at") or task.get("created_at"),
            end=now,
            exit_status=-15,
            reason=reason,
        )

        return {"cancelled": True, "task_id": session_id, "session_id": session_id, "reason": reason}

    # ── Restart recovery ─────────────────────────────────────────────────────

    async def recover_session(self, task: dict[str, Any], max_resumes: int) -> None:
        """Recover or stop an interrupted spawned session on hub restart."""
        tid = int(task["id"])
        agent = str(task.get("routed_agent") or task.get("assigned_to") or "").lower()
        caller = str(task.get("spawned_by") or task.get("created_by") or "unknown")
        env_name = str(task.get("environment") or "")
        title = str(task.get("title") or "")

        if task["status"] == "running" and _pid_alive(task.get("pid")):
            _kill_tree(task.get("pid"), signal.SIGTERM)
            await asyncio.sleep(min(self.kill_grace_sec, 2.0))
            if _pid_alive(task.get("pid")):
                _kill_tree(task.get("pid"), signal.SIGKILL)
        self.dispatcher._set(tid, pid=None)

        def _stop_on_recovery(reason: str) -> None:
            now = utc_now()
            self.db.update_task(tid, status="cancelled", error=reason, completed_at=now)
            self.dispatcher._set(tid, exit_code=-15, pid=None)
            self._post_terminal_receipt_once(
                tid,
                event="killed",
                caller=caller,
                agent=agent,
                environment=env_name,
                title=title,
                start=task.get("started_at") or task.get("created_at"),
                end=now,
                exit_status=-15,
                reason=reason,
            )

        if not self.is_spawn_enabled():
            _stop_on_recovery("Stopped on startup recovery: kill switch disabled (HUB_SPAWN_ENABLED=false)")
            return

        if agent == "claude-code" and not self.is_claude_spawn_enabled():
            _stop_on_recovery("Stopped on startup recovery: claude-code spawns disabled (HUB_SPAWN_CLAUDE=false)")
            return

        env_cfg = self._environments.get(env_name)
        if env_cfg is None or env_cfg.agent != agent:
            _stop_on_recovery(f"Stopped on startup recovery: environment '{env_name}' no longer valid")
            return

        if task["status"] == "running":
            attempts = int(task.get("attempts") or 0) + 1
            self.dispatcher._set(tid, attempts=attempts)
            if attempts > max_resumes:
                now = utc_now()
                err = f"Interrupted by hub restart {attempts} times; not resuming again"
                self.db.update_task(tid, status="failed", error=err, completed_at=now)
                self.dispatcher._set(tid, exit_code=-1, pid=None)
                self._post_terminal_receipt_once(
                    tid,
                    event="finished",
                    caller=caller,
                    agent=agent,
                    environment=env_name,
                    title=title,
                    start=task.get("started_at") or task.get("created_at"),
                    end=now,
                    exit_status=-1,
                    reason=err,
                )
                return
            self.db.update_task(tid, status="queued")

        try:
            resolved_secrets = self.secret_resolver.resolve_all(env_cfg.env_secret_names)
        except SecretResolutionError as exc:
            _stop_on_recovery(f"Stopped on startup recovery: {exc}")
            return

        self.ensure_watchdog()
        self._launch_task(tid, env_cfg, resolved_secrets)

    # ── Prompt & isolated execution ──────────────────────────────────────────

    def _build_spawn_prompt(self, task: dict[str, Any], env_cfg: EnvironmentConfig) -> str:
        ro_note = (
            "ENVIRONMENT MODE: READ-ONLY. Do NOT modify, create, or delete files or run git write commands.\n"
            if env_cfg.read_only
            else f"ENVIRONMENT MODE: WORKSPACE-WRITE (repo={env_cfg.repo}, branch={env_cfg.branch}).\n"
        )
        eta = float(task.get("eta_minutes") or env_cfg.max_minutes)
        timeout_s = int(task.get("timeout_s") or int(env_cfg.max_minutes * 60))
        resume_note = ""
        if int(task.get("attempts") or 0) > 0:
            resume_note = (
                "RESUMED: a hub restart interrupted an earlier run of this spawned session. "
                "Keep existing work and continue cleanly.\n"
            )
        parent_note = (
            f", parent_task=#{task['parent_task_id']}" if task.get("parent_task_id") else ""
        )
        return (
            f"You are `{env_cfg.agent}` executing an isolated spawned hub session "
            f"(Session #{task['id']}, spawned_by=`{task.get('spawned_by')}`, environment=`{env_cfg.name}`{parent_note}).\n"
            f"{ro_note}"
            f"Time budget: estimate {eta:g} min; hard stop at {max(1, timeout_s // 60)} min.\n"
            f"{resume_note}"
            f"Title: {task['title']}\n"
            f"Task Specification:\n{task['description']}\n"
            "Be concise, direct, and return your result cleanly."
        )

    async def _run_session(
        self,
        task_id: int,
        env_cfg: EnvironmentConfig,
        resolved_secrets: dict[str, str],
    ) -> None:
        """Execute a spawned session in its own process group, isolated from regular agent queues."""
        redactor = SecretRedactor(list(resolved_secrets.values()))
        # Clear secret dict reference from caller once we build child env
        task = self.db.get_task(task_id)
        if not task or task["status"] == "cancelled":
            return

        caller = str(task.get("spawned_by") or task.get("created_by") or "unknown")
        agent = env_cfg.agent
        title = str(task.get("title") or "")
        started_at = utc_now()

        # Re-check kill switch right before launching OS process
        if not self.is_spawn_enabled():
            reason = "Stopped before launch: kill switch disabled (HUB_SPAWN_ENABLED=false)"
            self.db.update_task(task_id, status="cancelled", error=reason, completed_at=started_at)
            self.dispatcher._set(task_id, exit_code=-15, pid=None)
            self._post_terminal_receipt_once(
                task_id,
                event="killed",
                caller=caller,
                agent=agent,
                environment=env_cfg.name,
                title=title,
                start=started_at,
                end=started_at,
                exit_status=-15,
                reason=reason,
                redactor=redactor,
            )
            return

        avail = self.dispatcher.available_cli_agents()
        binary = avail.get(agent)
        if not binary:
            err = f"CLI binary for {agent} not found"
            self.db.update_task(task_id, status="failed", error=err, completed_at=started_at)
            self.dispatcher._set(task_id, exit_code=-1, pid=None)
            self._post_terminal_receipt_once(
                task_id,
                event="finished",
                caller=caller,
                agent=agent,
                environment=env_cfg.name,
                title=title,
                start=started_at,
                end=started_at,
                exit_status=-1,
                reason=err,
                redactor=redactor,
            )
            return

        workdir = str(env_cfg.resolved_workdir())
        wt_path: str | None = None
        branch_name: str | None = None
        if env_cfg.use_worktree and not env_cfg.read_only:
            workdir, wt_path, branch_name = await self.dispatcher._prepare_worktree(
                task_id, agent, workdir
            )

        self.db.update_task(
            task_id,
            status="running",
            routed_agent=agent,
            worktree_path=wt_path,
            branch_name=branch_name,
            started_at=started_at,
        )

        # Spawn receipt (exactly one, no prompt text)
        self._post_receipt(
            event="spawned",
            caller=caller,
            agent=agent,
            environment=env_cfg.name,
            task_id=task_id,
            title=title,
            start=started_at,
            end=None,
            exit_status="running",
            redactor=redactor,
        )

        prompt = self._build_spawn_prompt(task, env_cfg)
        codex_out_file: str | None = None
        if agent == "codex":
            fd, codex_out_file = tempfile.mkstemp(prefix=f"hub-spawn-codex-{task_id}-", suffix=".txt")
            os.close(fd)

        timeout_s = int(task.get("timeout_s") or max(60, int(env_cfg.max_minutes * 60)))
        cmd = self.dispatcher._build_command(
            agent,
            binary,
            prompt,
            workdir,
            codex_out_file=codex_out_file,
            timeout_s=timeout_s,
            tool_allowlist=env_cfg.tool_allowlist,
            read_only=env_cfg.read_only,
        )
        cmd_preview = redactor.scrub(shlex.join(cmd[:-1] + ["<prompt>"]))
        run_id = self.db.record_worker_start(task_id, agent, cmd_preview)

        env = build_subprocess_env()
        env.pop("CLAUDECODE", None)
        # Never leak hub auth token into child environment
        env.pop("HUB_AUTH_TOKEN", None)
        for s_name, s_val in resolved_secrets.items():
            env[s_name] = s_val
        env["HUB_SPAWN_SESSION_ID"] = str(task_id)
        env["HUB_SPAWN_ENVIRONMENT"] = env_cfg.name

        self.dispatcher._set(
            task_id,
            timeout_s=timeout_s,
            heartbeat_at=utc_now(),
            progress="",
        )

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=workdir,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            self._procs[task_id] = proc
            self.dispatcher._set(task_id, pid=proc.pid)

            out_buf: list[str] = []
            err_buf: list[str] = []
            tail: list[str] = [""]

            async def _pump(stream: Any, buf: list[str]) -> None:
                while True:
                    chunk = await stream.read(4096)
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", errors="replace")
                    buf.append(text)
                    tail[0] = (tail[0] + text)[-2000:]

            pumps = asyncio.gather(_pump(proc.stdout, out_buf), _pump(proc.stderr, err_buf))
            t0 = time.monotonic()
            timed_out = False
            killed_by_switch = False
            cancelled = False
            hb = max(0.05, min(self.heartbeat_sec, 15.0))

            while True:
                try:
                    await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=hb)
                    break
                except asyncio.TimeoutError:
                    pass

                elapsed = time.monotonic() - t0
                # Check kill switch on EVERY heartbeat
                if not self.is_spawn_enabled():
                    killed_by_switch = True
                    self._kill_reasons.setdefault(
                        task_id, "Stopped by kill switch (HUB_SPAWN_ENABLED=false)"
                    )
                    _kill_tree(proc.pid, signal.SIGTERM)
                    break

                current = self.db.get_task(task_id)
                if current and current["status"] == "cancelled":
                    cancelled = True
                    _kill_tree(proc.pid, signal.SIGTERM)
                    break

                self.dispatcher._set(
                    task_id,
                    heartbeat_at=utc_now(),
                    progress=redactor.scrub(tail[0]),
                )

                if elapsed > timeout_s:
                    timed_out = True
                    _kill_tree(proc.pid, signal.SIGTERM)
                    break

            if not cancelled and not killed_by_switch:
                current = self.db.get_task(task_id)
                if current and current["status"] == "cancelled":
                    cancelled = True

            if timed_out or cancelled or killed_by_switch:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=max(0.2, self.kill_grace_sec))
                except asyncio.TimeoutError:
                    _kill_tree(proc.pid, signal.SIGKILL)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass

            try:
                await asyncio.wait_for(pumps, timeout=5.0)
            except asyncio.TimeoutError:
                pass

            raw_out = redactor.scrub("".join(out_buf)).strip()
            raw_err = redactor.scrub("".join(err_buf)).strip()
            scrubbed_tail = redactor.scrub(tail[0])
            finished_at = utc_now()
            self.dispatcher._set(task_id, heartbeat_at=finished_at, progress=scrubbed_tail, pid=None)

            if killed_by_switch or cancelled:
                reason = self._kill_reasons.pop(
                    task_id,
                    "Stopped by kill switch (HUB_SPAWN_ENABLED=false)"
                    if killed_by_switch
                    else "cancelled by request",
                )
                rc = int(proc.returncode) if proc.returncode is not None else -15
                self.db.record_worker_finish(run_id, rc, raw_out, redactor.scrub(reason))
                self.db.update_task(
                    task_id,
                    status="cancelled",
                    error=redactor.scrub(reason),
                    completed_at=finished_at,
                )
                self.dispatcher._set(task_id, exit_code=rc)
                self._post_terminal_receipt_once(
                    task_id,
                    event="killed",
                    caller=caller,
                    agent=agent,
                    environment=env_cfg.name,
                    title=title,
                    start=started_at,
                    end=finished_at,
                    exit_status=rc,
                    reason=reason,
                    redactor=redactor,
                )
                return

            if timed_out:
                reason = f"Stopped at environment hard limit ({timeout_s}s)"
                self.db.record_worker_finish(run_id, -1, raw_out, reason)
                self.db.update_task(
                    task_id,
                    status="failed",
                    error=reason,
                    completed_at=finished_at,
                )
                self.dispatcher._set(task_id, exit_code=-1)
                self._post_terminal_receipt_once(
                    task_id,
                    event="killed",
                    caller=caller,
                    agent=agent,
                    environment=env_cfg.name,
                    title=title,
                    start=started_at,
                    end=finished_at,
                    exit_status=-1,
                    reason=reason,
                    redactor=redactor,
                )
                return

            exit_code = int(proc.returncode or 0)
            final_text = raw_out
            if codex_out_file and Path(codex_out_file).exists():
                file_text = redactor.scrub(
                    Path(codex_out_file).read_text(encoding="utf-8", errors="replace").strip()
                )
                if file_text:
                    final_text = file_text

            self.db.record_worker_finish(run_id, exit_code, raw_out, raw_err)
            self.dispatcher._set(task_id, exit_code=exit_code)

            if exit_code != 0:
                parts = [p for p in (raw_out, raw_err) if p]
                err_msg = redactor.scrub(
                    ("\n---\n".join(parts) if parts else f"Exited with status {exit_code}")[:2000]
                )
                self.db.update_task(
                    task_id,
                    status="failed",
                    result=final_text,
                    error=err_msg,
                    completed_at=finished_at,
                )
                self._post_terminal_receipt_once(
                    task_id,
                    event="finished",
                    caller=caller,
                    agent=agent,
                    environment=env_cfg.name,
                    title=title,
                    start=started_at,
                    end=finished_at,
                    exit_status=exit_code,
                    reason=f"status=failed exit_code={exit_code}",
                    redactor=redactor,
                )
                return

            self.db.update_task(
                task_id,
                status="completed",
                result=final_text or "(no output)",
                error=None,
                completed_at=finished_at,
            )
            self._post_terminal_receipt_once(
                task_id,
                event="finished",
                caller=caller,
                agent=agent,
                environment=env_cfg.name,
                title=title,
                start=started_at,
                end=finished_at,
                exit_status=0,
                reason="status=completed",
                redactor=redactor,
            )

        except Exception as exc:
            logger.exception("Error executing spawned session %s on %s", task_id, agent)
            finished_at = utc_now()
            safe_exc = redactor.scrub(str(exc))
            self.db.record_worker_finish(run_id, -1, "", safe_exc)
            self.db.update_task(
                task_id,
                status="failed",
                error=safe_exc,
                completed_at=finished_at,
            )
            self.dispatcher._set(task_id, exit_code=-1, pid=None)
            self._post_terminal_receipt_once(
                task_id,
                event="finished",
                caller=caller,
                agent=agent,
                environment=env_cfg.name,
                title=title,
                start=started_at,
                end=finished_at,
                exit_status=-1,
                reason=f"crashed: {safe_exc[:160]}",
                redactor=redactor,
            )
        finally:
            self._procs.pop(task_id, None)
            self._kill_reasons.pop(task_id, None)
            if codex_out_file:
                try:
                    Path(codex_out_file).unlink(missing_ok=True)
                except OSError:
                    pass
