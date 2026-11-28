#!/usr/bin/env bash
# Lance le serveur MCP parcoursup-sql avec l'environnement Python du dépôt,
# quel que soit le dossier courant de Claude Code.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
exec "$PY" -m mcp_server
