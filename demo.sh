#!/usr/bin/env bash
# One-command SIC + LlamaIndex demo: fresh local Anvil, upstream MockUSDC + SICEscrow
# deploy, then two role-scoped LlamaIndex toolkits (poster and worker) run
# post -> claim -> submit -> accept through `npx -y sic-escrow-mcp`.
#
# Requirements: Python 3.11+, Node 20+ (npx), git, and Foundry (anvil/forge/cast)
# on PATH. The first run clones the pinned upstream repo into .cache/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PY=".venv/bin/python"
if [[ ! -x "$PY" ]]; then
  PY=".venv/Scripts/python.exe"
fi

if [[ ! -x "$PY" ]]; then
  echo "Creating .venv and installing sic-escrow-llamaindex"
  if command -v python3 >/dev/null 2>&1; then
    python3 -m venv .venv
  else
    python -m venv .venv
  fi
  PY=".venv/bin/python"
  [[ -x "$PY" ]] || PY=".venv/Scripts/python.exe"
  "$PY" -m pip install -q -e .
fi

if [[ "${1:-}" == "--dry-run" ]]; then
  exec "$PY" examples/two_agent_demo.py --dry-run
fi

exec "$PY" examples/two_agent_demo.py --execute "$@"
