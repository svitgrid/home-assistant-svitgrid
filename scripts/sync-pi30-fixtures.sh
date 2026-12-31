#!/usr/bin/env bash
# Copy the monorepo's PI30 fixtures, and the frames of the Anern SPI, into this
# repo's test fixtures (svitgrid D-3743). Run after one of them changes there:
# the phone and the ED board are held to the same files. The settings catalogue
# is one of them, and ships in the integration.
set -euo pipefail
INVERTER_PROTOCOL_DIR="${1:-$HOME/git/svitgrid/packages/inverter_protocol}"
FIXTURES_DIR="$(cd "$(dirname "$0")/.." && pwd)/tests/fixtures"
mkdir -p "$FIXTURES_DIR"

for SRC_REL in \
  fixtures/anern_charge_lists.json \
  fixtures/anern_evo_captures.json \
  fixtures/anern_held_values.json \
  fixtures/anern_identity.json \
  fixtures/anern_input_2.json \
  fixtures/anern_larger_hosts.json \
  fixtures/anern_mock_units.json \
  fixtures/anern_rule_commands.json \
  fixtures/anern_rule_vectors.json \
  fixtures/eybond_binary_pi30_captures.json \
  fixtures/pi30_12v_unit.json \
  fixtures/pi30_qpigs_vectors.json \
  fixtures/spi_frames.json \
  test/protocol/pi30/fixtures/pi30-framing-vectors.json; do
  SRC="$INVERTER_PROTOCOL_DIR/$SRC_REL"
  DEST="$FIXTURES_DIR/$(basename "$SRC_REL")"
  [ -f "$SRC" ] || { echo "source not found: $SRC" >&2; exit 1; }
  cp "$SRC" "$DEST"
  echo "vendored $SRC -> $DEST"
done

SRC="$INVERTER_PROTOCOL_DIR/anern-evo-settings.json"
DEST="$FIXTURES_DIR/../../custom_components/svitgrid/eybond_at/anern_evo_settings.json"
[ -f "$SRC" ] || { echo "source not found: $SRC" >&2; exit 1; }
cp "$SRC" "$DEST"
echo "vendored $SRC -> $DEST"
