#!/usr/bin/env bash
# Launch a relay + two GUI clients for a local demo.
# Run each command in its own terminal.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
PY="${ROOT}/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  echo "Create the venv first: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  exit 1
fi

echo "Start relay:"
echo "  $PY $ROOT/server/relay.py --port 9473"
echo
echo "Alice:"
echo "  $PY $ROOT/client/gui_flet.py --user Alice --port 9473"
echo
echo "Bob:"
echo "  $PY $ROOT/client/gui_flet.py --user Bob --port 9473"
