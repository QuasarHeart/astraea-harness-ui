#!/usr/bin/env bash
# Start the local harness console; open http://localhost:8765 in a browser.
cd "$(dirname "$0")" || exit 1
PYTHON_BIN="${ASTRAEA_UI_PYTHON:-python3}"
exec "$PYTHON_BIN" server.py --host 0.0.0.0 --port 8765
