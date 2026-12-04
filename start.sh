#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

# Load .env safely if present (expanding leading ~ in path variables)
if [[ -f "$DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$DIR/.env"
  set +a
  for var in ACC_WORKSPACE_DIR OBSIDIAN_VAULT_DIR HERDR_BIN HERDR_SOCKET_PATH; do
    val="${!var:-}"
    if [[ "$val" == "~/"* ]]; then
      export "$var=$HOME/${val#~/}"
    fi
  done
fi

PORT="${HUB_PORT:-8795}"
PID_FILE="$DIR/data/hub.pid"
LOG_FILE="$DIR/data/hub.log"
mkdir -p "$DIR/data" "$DIR/config"

if [[ ! -f "$DIR/config/agents.json" && -f "$DIR/config/agents.example.json" ]]; then
  cp "$DIR/config/agents.example.json" "$DIR/config/agents.json"
  echo "Initialized config/agents.json from config/agents.example.json"
fi

if [[ -x "$DIR/.venv/bin/python" ]]; then
  PYTHON_BIN="$DIR/.venv/bin/python"
else
  PYTHON_BIN="$(command -v python3 || true)"
fi

if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: python3 not found. Run ./install-wsl.sh first." >&2
  exit 1
fi

stop_existing() {
  if [[ -f "$PID_FILE" ]]; then
    local old_pid
    old_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
      kill "$old_pid" 2>/dev/null || true
      sleep 1
    fi
    rm -f "$PID_FILE"
  fi
  if command -v lsof >/dev/null 2>&1; then
    local pids
    pids="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "$pids" ]]; then
      echo "$pids" | xargs kill 2>/dev/null || true
    fi
  elif command -v fuser >/dev/null 2>&1; then
    fuser -k "${PORT}/tcp" 2>/dev/null || true
  fi
}

MODE="${1:-fg}"

if [[ "$MODE" == "stop" ]]; then
  stop_existing
  echo "Agent Command Center stopped."
  exit 0
fi

stop_existing

TS_IP=""
if command -v tailscale >/dev/null 2>&1; then
  TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
fi

if [[ "$MODE" == "daemon" ]]; then
  nohup "$PYTHON_BIN" -m uvicorn backend.server:app --host 0.0.0.0 --port "$PORT" > "$LOG_FILE" 2>&1 < /dev/null &
  echo $! > "$PID_FILE"
  sleep 1.5
  echo "Agent Command Center running in background (PID $(cat "$PID_FILE"))"
  echo "  Local:     http://127.0.0.1:$PORT"
  if [[ -n "$TS_IP" ]]; then
    echo "  Tailscale: http://$TS_IP:$PORT"
  fi
  echo "  Log:       $LOG_FILE"
else
  echo "Starting Agent Command Center on http://127.0.0.1:$PORT"
  if [[ -n "$TS_IP" ]]; then
    echo "  Tailscale: http://$TS_IP:$PORT"
  fi
  exec "$PYTHON_BIN" -m uvicorn backend.server:app --host 0.0.0.0 --port "$PORT"
fi
