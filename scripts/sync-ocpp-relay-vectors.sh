#!/usr/bin/env bash
# Copy the monorepo's OCPP relay contract vectors into this repo's test
# fixtures (svitgrid D-3732). The API (ocpp-relay-contract.test.ts), the edge
# board (test_ocpp_contract.c) and tests/test_ocpp_contract.py read the same
# file, so the three hosts cannot drift. Run after the vectors change there.
set -euo pipefail
SVITGRID_DIR="${1:-$HOME/git/svitgrid}"
FIXTURES_DIR="$(cd "$(dirname "$0")/.." && pwd)/tests/fixtures"
SRC="$SVITGRID_DIR/config/contracts/ocpp-relay-vectors.json"
[ -f "$SRC" ] || { echo "source not found: $SRC" >&2; exit 1; }
mkdir -p "$FIXTURES_DIR"
cp "$SRC" "$FIXTURES_DIR/ocpp-relay-vectors.json"
echo "vendored $SRC -> $FIXTURES_DIR/ocpp-relay-vectors.json"
