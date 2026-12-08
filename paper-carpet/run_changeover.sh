#!/usr/bin/env bash
# Run the changeover work-order HTTP scenario (wrong storage choice + restart).
# Allocates free ports and creates a fresh SQLite run directory under
# data/changeover-runs/.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
exec python3 -u scenario_changeover.py "$@"
