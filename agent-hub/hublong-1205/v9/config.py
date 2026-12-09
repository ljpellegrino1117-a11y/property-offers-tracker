"""Configuration and secret token management for Agent MCP Hub (v7 / HUBWEBHOOK1209)."""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path

APP_NAME = "agent-mcp-hub"
CONFIG_DIR = Path(os.environ.get("HUB_CONFIG_DIR", str(Path.home() / ".config" / APP_NAME)))
DATA_DIR = Path(os.environ.get("HUB_DATA_DIR", str(Path.home() / ".local" / "share" / APP_NAME)))
DB_PATH = Path(os.environ.get("HUB_DB_PATH", str(DATA_DIR / "hub.db")))
TOKEN_PATH = Path(os.environ.get("HUB_TOKEN_PATH", str(CONFIG_DIR / "secret.token")))
LOG_DIR = DATA_DIR / "logs"

HOST = os.environ.get("HUB_HOST", "127.0.0.1")
PORT = int(os.environ.get("HUB_PORT", "8787"))
MAX_CONCURRENT_WORKERS = int(os.environ.get("HUB_MAX_CONCURRENCY", "4"))
DEFAULT_TASK_TIMEOUT = int(os.environ.get("HUB_TASK_TIMEOUT", "300"))

# HUBSPAWN1209: session spawning limits & kill-switch defaults
HUB_SPAWN_MAX_PER_CALLER_CONCURRENT = int(
    os.environ.get("HUB_SPAWN_MAX_PER_CALLER_CONCURRENT", "2")
)
HUB_SPAWN_MAX_PER_CALLER_DAILY = int(
    os.environ.get("HUB_SPAWN_MAX_PER_CALLER_DAILY", "10")
)
HUB_SPAWN_MAX_GLOBAL_CONCURRENT = int(
    os.environ.get("HUB_SPAWN_MAX_GLOBAL_CONCURRENT", "4")
)
HUB_SPAWN_CLAUDE = (
    os.environ.get("HUB_SPAWN_CLAUDE", "false").strip().lower()
    in {"1", "true", "yes", "on"}
)
HUB_SPAWN_ENVS_PATH = Path(
    os.environ.get(
        "HUB_SPAWN_ENVS_PATH",
        str(Path(__file__).resolve().parent / "environments.yaml"),
    )
)
HUB_SPAWN_SECRETS_DIR = Path(
    os.environ.get("HUB_SPAWN_SECRETS_DIR", str(CONFIG_DIR / "secrets"))
)
HUB_SPAWN_KILL_POLL_SEC = float(os.environ.get("HUB_SPAWN_KILL_POLL_SEC", "5"))
HUB_SPAWN_HEARTBEAT_SEC = float(os.environ.get("HUB_SPAWN_HEARTBEAT_SEC", "15"))
HUB_SPAWN_KILL_GRACE_SEC = float(os.environ.get("HUB_SPAWN_KILL_GRACE_SEC", "5"))

# HUBWEBHOOK1209: outbound webhook push defaults (kill switch HUB_WEBHOOKS_ENABLED defaults to false)
HUB_WEBHOOK_SECRETS_PATH = Path(
    os.environ.get("HUB_WEBHOOK_SECRETS_PATH", str(CONFIG_DIR / "webhooks.json"))
)
HUB_WEBHOOK_EXACT_HOST = "nikvklykfhxaltzamtpw.supabase.co"
HUB_WEBHOOK_ALLOWED_HOSTS: tuple[str, ...] = ("cursor.sh", "grok.com", HUB_WEBHOOK_EXACT_HOST)
HUB_WEBHOOK_TIMEOUT_SEC = float(os.environ.get("HUB_WEBHOOK_TIMEOUT_SEC", "10"))
HUB_WEBHOOK_POLL_SEC = float(os.environ.get("HUB_WEBHOOK_POLL_SEC", "2"))
HUB_WEBHOOK_MAX_PAYLOAD_BYTES = int(os.environ.get("HUB_WEBHOOK_MAX_PAYLOAD_BYTES", "4096"))
HUB_WEBHOOK_BATCH_MAX_ITEMS = int(os.environ.get("HUB_WEBHOOK_BATCH_MAX_ITEMS", "10"))
HUB_WEBHOOK_EXCERPT_CHARS = int(os.environ.get("HUB_WEBHOOK_EXCERPT_CHARS", "300"))
HUB_WEBHOOK_PRUNE_DAYS = int(os.environ.get("HUB_WEBHOOK_PRUNE_DAYS", "30"))

EXTRA_BIN_PATHS = [
    "/Applications/Gemini.app/Contents/Helpers",
    "/opt/homebrew/bin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
    str(Path.home() / ".npm-global" / "bin"),
    str(Path.home() / ".cargo" / "bin"),
]


def ensure_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    LOG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)


def get_or_create_token() -> str:
    """Load the hub auth token from env or ~/.config/agent-mcp-hub/secret.token."""
    env_token = os.environ.get("HUB_AUTH_TOKEN", "").strip()
    if env_token:
        return env_token

    ensure_dirs()
    if TOKEN_PATH.exists():
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
        if token:
            return token

    token = secrets.token_urlsafe(32)
    TOKEN_PATH.write_text(token + "\n", encoding="utf-8")
    os.chmod(TOKEN_PATH, 0o600)
    return token


def build_subprocess_env() -> dict[str, str]:
    """Return an environment with Homebrew, ~/.local/bin, and ~/.npm-global/bin on PATH."""
    env = os.environ.copy()
    current = env.get("PATH", "")
    parts = [p for p in EXTRA_BIN_PATHS if p and p not in current.split(":")]
    env["PATH"] = ":".join(parts + ([current] if current else []))
    return env


def resolve_binary(name: str) -> str | None:
    """Locate a CLI binary using standard macOS user paths."""
    env = build_subprocess_env()
    return shutil.which(name, path=env["PATH"])


DEFAULT_AGENTS = [
    {
        "name": "antigravity",
        "display_name": "Antigravity (Gemini 24/7 CLI)",
        "runner": "cli",
        "role": "orchestrator, full-stack coding, planning, large-context analysis & research via agy",
        "strengths": ["orchestration", "planning", "coding", "review", "research", "analysis"],
    },
    {
        "name": "claude-code",
        "display_name": "Claude Code (CLI)",
        "runner": "cli",
        "role": "deep codebase reasoning, refactoring, multi-file engineering",
        "strengths": ["coding", "refactor", "debugging", "review", "architecture"],
    },
    {
        "name": "claude-desktop",
        "display_name": "Claude Desktop / iPhone",
        "runner": "mcp_client",
        "role": "mobile & desktop interface, synthesis, writing, orchestration",
        "strengths": ["planning", "writing", "synthesis", "mobile"],
    },
    {
        "name": "codex",
        "display_name": "Codex (CLI)",
        "runner": "cli",
        "role": "fast parallel implementation, tests, scripts, code generation",
        "strengths": ["coding", "tests", "fast", "scripts", "debugging"],
    },
    {
        "name": "gemini-cli",
        "display_name": "Gemini CLI",
        "runner": "cli",
        "role": "large-context analysis, research, fast parallel overflow worker",
        "strengths": ["research", "analysis", "fast", "coding", "summary"],
    },
    {
        "name": "muse",
        "display_name": "Muse",
        "runner": "mcp_client",
        "role": "MCP desktop/iPhone collaborator and specialized assistant",
        "strengths": ["creative", "assistant", "mobile", "research"],
    },
    {
        "name": "grokbot",
        "display_name": "Grok Bot",
        "runner": "mcp_client",
        "role": "real-time web/social research, fast second opinions, computer use",
        "strengths": ["research", "realtime", "second-opinion", "mobile"],
    },
    {
        "name": "cos",
        "display_name": "CoS (Grok Bot)",
        "runner": "mcp_client",
        "role": "Chief of Staff Grok Bot (per-bot webhook recipient)",
        "strengths": ["coordination", "ops", "triage", "webhook"],
    },
    {
        "name": "v2",
        "display_name": "V2 (Grok Bot)",
        "runner": "mcp_client",
        "role": "V2 Grok Bot (per-bot webhook recipient)",
        "strengths": ["research", "analysis", "ops", "webhook"],
    },
    {
        "name": "chief-health",
        "display_name": "Chief Health (Grok Bot)",
        "runner": "mcp_client",
        "role": "Chief Health Grok Bot (per-bot webhook recipient)",
        "strengths": ["health", "monitoring", "alerts", "webhook"],
    },
]
