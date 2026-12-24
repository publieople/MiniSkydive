#!/usr/bin/env bash
# Start MiniSkydive local brain & native Linux Floating Companion.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT"

if [ -x "$ROOT/MiniSkydive" ] && [ "$(uname -s)" = "Linux" ]; then
  exec "$ROOT/MiniSkydive" "$@"
fi

if [ ! -x "$ROOT/.venv/bin/python" ]; then
  bash "$ROOT/linux/install_linux.sh"
fi

PORT="${SKYDIVE_PORT:-8790}"
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1

OWNED_FLAG=""
if ! curl -fsS --noproxy '*' "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
  mkdir -p "$ROOT/runs"
  nohup "$ROOT/.venv/bin/python" -m skydive_agent.cli serve \
    --config "$ROOT/config.toml" --target linux --live --host 127.0.0.1 --port "$PORT" \
    >>"$ROOT/runs/brain.log" 2>&1 &
  BRAIN_PID=$!
  READY=0
  for _ in $(seq 1 120); do
    if curl -fsS --noproxy '*' "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
      READY=1
      break
    fi
    sleep 0.25
  done
  if [ "$READY" != "1" ]; then
    kill "$BRAIN_PID" 2>/dev/null || true
    echo "[ERROR] MiniSkydive brain failed to start on 127.0.0.1:${PORT}. Recent log:" >&2
    tail -n 25 "$ROOT/runs/brain.log" >&2 || true
    exit 1
  fi
  OWNED_FLAG="--owns-backend"
fi

# niri/wlroots needs a wlr-virtual-pointer helper for reliable mouse input.
if [ "$(uname -s)" = "Linux" ] && command -v wayland-scanner >/dev/null 2>&1; then
  if [ ! -x "$ROOT/linux/skydive-niri-input" ] || [ "$ROOT/linux/skydive_niri_input.c" -nt "$ROOT/linux/skydive-niri-input" ]; then
    bash "$ROOT/linux/build_niri_input.sh" >/dev/null 2>&1 || \
      echo "[WARN] failed to build skydive-niri-input; Wayland mouse input may fall back to ydotool" >&2
  fi
fi

# ydotool provides keyboard text/key input (and a fallback for pointer input).
# After a fresh login its user socket may not exist yet even when the unit is enabled.
if [ "$(uname -s)" = "Linux" ] && command -v ydotoold >/dev/null 2>&1; then
  YDOTOOL_SOCK="${YDOTOOL_SOCKET:-/run/user/$(id -u)/.ydotool_socket}"
  if [ ! -S "$YDOTOOL_SOCK" ] && command -v systemctl >/dev/null 2>&1; then
    systemctl --user start ydotool.service >/dev/null 2>&1 || true
    for _ in 1 2 3 4 5; do
      [ -S "$YDOTOOL_SOCK" ] && break
      sleep 0.2
    done
  fi
fi

# Prefer the lightweight UI venv when present: it can be backed by a system
# Python whose Tk build has Xft/fontconfig support (the uv-managed Python's
# bundled Tk may only expose the legacy "fixed" X11 font).
UI_PYTHON="$ROOT/.venv-ui/bin/python"
if [ ! -x "$UI_PYTHON" ]; then
  UI_PYTHON="$ROOT/.venv/bin/python"
fi
exec env PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}" \
  "$UI_PYTHON" "$ROOT/linux/miniskydive_linux.py" \
  --url "ws://127.0.0.1:${PORT}/v1/session" $OWNED_FLAG "$@"
