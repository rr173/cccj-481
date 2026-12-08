#!/usr/bin/env bash
# Run static compilation, unit/service tests and the full HTTP scenario.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "==> Python compile"
python3 -m py_compile paper_carpet/*.py scenario.py scenario_recall.py

echo "==> Unit and service tests"
PYTHONPATH="$ROOT" python3 -m unittest discover -s tests -v

echo "==> Real HTTP scenario (two makers + install, independent restarts)"
python3 scenario.py

echo "==> Real HTTP recall scenario (追缴办理：开案/断线/隔离/结案)"
python3 scenario_recall.py
