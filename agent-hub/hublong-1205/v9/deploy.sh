#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")"
shasum -a 256 --check SHA256SUMS >/dev/null
exec "$HOME/agent-mcp-hub/.venv/bin/python" -E -B deploy.py
