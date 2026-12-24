#!/usr/bin/env bash
# Headless MiniSkydive daemon for the Noctalia top-bar widget.
# Usage: skydive-daemon.sh {start|stop|restart|status}
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PORT="${SKYDIVE_PORT:-8790}"
RUN_DIR="${XDG_RUNTIME_DIR:-/tmp}"
PIDFILE="$RUN_DIR/miniskydive-headless.pid"
LOG="$ROOT/runs/daemon.log"

clean_env() {
  env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy \
    NO_PROXY='127.0.0.1,localhost,::1' "$@"
}

health() {
  clean_env curl -fsS --noproxy '*' --max-time 1 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1
}

running_pid() {
  if [ -f "$PIDFILE" ]; then
    local pid
    pid="$(cat "$PIDFILE" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      echo "$pid"
      return 0
    fi
  fi
  return 1
}

start() {
  if running_pid >/dev/null; then
    echo "running"
    return 0
  fi
  mkdir -p "$ROOT/runs" "$RUN_DIR"
  cd "$ROOT"
  # Reuse start_linux.sh so server startup, ydotool socket, and niri input helper
  # keep one canonical code path. exec inside it makes $! the headless UI process.
  nohup env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy \
    NO_PROXY='127.0.0.1,localhost,::1' \
    "$ROOT/linux/start_linux.sh" --headless >>"$LOG" 2>&1 &
  local pid=$!
  echo "$pid" >"$PIDFILE"
  for _ in $(seq 1 80); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PIDFILE"
      echo "failed" >&2
      tail -n 20 "$LOG" >&2 || true
      return 1
    fi
    if health; then
      # Give the UI a moment to open its WebSocket and register the session.
      for _ in $(seq 1 30); do
        if clean_env curl -fsS --noproxy '*' --max-time 1 "http://127.0.0.1:${PORT}/v1/widget" 2>/dev/null | grep -q '"connected":true'; then
          echo "started"
          return 0
        fi
        sleep 0.2
      done
      echo "started"
      return 0
    fi
    sleep 0.25
  done
  echo "timeout" >&2
  return 1
}

stop() {
  local pid=""
  if pid="$(running_pid)"; then
    kill "$pid" 2>/dev/null || true
    # Wait for the headless client to actually leave its WebSocket so the
    # shutdown request below is not rejected with other_active_sessions.
    for _ in $(seq 1 30); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
  fi
  rm -f "$PIDFILE"
  # Retry briefly: closing a TCP/WebSocket session is asynchronous and the
  # server answers 409 while the just-killed client is still registered.
  for _ in $(seq 1 20); do
    if ! health; then
      break
    fi
    local resp
    resp="$(clean_env curl -sS --noproxy '*' --max-time 2 -X POST \
      -H 'Content-Type: application/json' -d '{}' \
      "http://127.0.0.1:${PORT}/v1/shutdown" 2>/dev/null || true)"
    case "$resp" in
      *'"ok":true'*)
        # /v1/shutdown is accepted before the server actually stops listening.
        # Wait for /health to fail, otherwise start() can see the dying old
        # server as healthy and skip launching a new one.
        for _ in $(seq 1 40); do
          if ! health; then
            break
          fi
          sleep 0.1
        done
        break
        ;;
    esac
    sleep 0.15
  done
  echo "stopped"
}

status() {
  if pid="$(running_pid)"; then
    echo "running pid=$pid"
  elif health; then
    echo "server-only"
  else
    echo "stopped"
  fi
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  *) echo "Usage: $0 {start|stop|restart|status}" >&2; exit 2 ;;
esac
