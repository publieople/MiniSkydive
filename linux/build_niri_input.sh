#!/usr/bin/env bash
# Build the wlr virtual-pointer helper used by LinuxExecutor on niri.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LINUX_DIR="$ROOT/linux"
OUT="$LINUX_DIR/skydive-niri-input"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

wayland-scanner client-header \
    "$LINUX_DIR/wlr-virtual-pointer-unstable-v1.xml" \
    "$TMP/wlr-virtual-pointer-unstable-v1-client-protocol.h"
wayland-scanner private-code \
    "$LINUX_DIR/wlr-virtual-pointer-unstable-v1.xml" \
    "$TMP/wlr-virtual-pointer-unstable-v1-protocol.c"

gcc -O2 -Wall -Wextra -Wno-unused-parameter \
    -I"$TMP" \
    "$LINUX_DIR/skydive_niri_input.c" \
    "$TMP/wlr-virtual-pointer-unstable-v1-protocol.c" \
    -o "$OUT" \
    $(pkg-config --cflags --libs wayland-client) -lm

chmod +x "$OUT"
echo "built $OUT"
