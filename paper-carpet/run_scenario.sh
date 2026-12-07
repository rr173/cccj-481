#!/usr/bin/env bash
# Start the end-to-end HTTP scenario. It allocates free ports and creates a
# fresh SQLite run directory under data/scenario-runs/.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
exec python3 -u scenario.py "$@"
