#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

WITH_OBSIDIAN=0
VAULT_ARG=""
for arg in "$@"; do
  case "$arg" in
    --with-obsidian) WITH_OBSIDIAN=1 ;;
    --vault=*) VAULT_ARG="${arg#--vault=}" ; WITH_OBSIDIAN=1 ;;
    -h|--help)
      echo "Usage: ./install-wsl.sh [--with-obsidian] [--vault=/path/to/ObsidianVault]"
      exit 0
      ;;
  esac
done

echo "=== Agent Command Center Portable Installer (WSL2 / Linux / macOS) ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 is required. On Ubuntu/WSL2 run: sudo apt update && sudo apt install -y python3 python3-venv python3-pip" >&2
  exit 1
fi

PY_OK="$(python3 -c 'import sys; print(int(sys.version_info >= (3, 10)))')"
if [[ "$PY_OK" != "1" ]]; then
  echo "[ERROR] Python 3.10+ required (found: $(python3 --version))." >&2
  exit 1
fi

if [[ ! -d "$DIR/.venv" ]]; then
  echo "[1/4] Creating Python virtualenv (.venv)..."
  python3 -m venv "$DIR/.venv" || {
    echo "[ERROR] Failed to create venv. On Ubuntu/WSL2 run: sudo apt install -y python3-venv" >&2
    exit 1
  }
fi

echo "[2/4] Installing Python dependencies..."
"$DIR/.venv/bin/python" -m pip install --upgrade pip >/dev/null
"$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"

echo "[3/4] Initializing runtime config & env..."
mkdir -p "$DIR/data" "$DIR/config"
if [[ ! -f "$DIR/.env" && -f "$DIR/.env.example" ]]; then
  cp "$DIR/.env.example" "$DIR/.env"
  echo "  -> Created .env from .env.example"
fi
if [[ ! -f "$DIR/config/agents.json" && -f "$DIR/config/agents.example.json" ]]; then
  cp "$DIR/config/agents.example.json" "$DIR/config/agents.json"
  echo "  -> Created config/agents.json from config/agents.example.json"
fi

echo "[4/4] Checking Herdr & CLI agents..."
if command -v herdr >/dev/null 2>&1; then
  echo "  [OK] herdr: $(command -v herdr)"
else
  echo "  [WARN] 'herdr' not found in PATH."
  echo "         Web Hub starts normally, but live terminal pane orchestration needs Herdr."
  echo "         See INSTALL_WINDOWS.md for Herdr setup."
fi

for cli in agy claude codex; do
  if command -v "$cli" >/dev/null 2>&1; then
    echo "  [OK] $cli: $(command -v "$cli")"
  else
    echo "  [INFO] $cli: not installed (optional)"
  fi
done

if [[ "$WITH_OBSIDIAN" == "1" ]]; then
  echo ""
  echo "=== Installing Obsidian v3.11 Kit ==="
  if [[ -n "$VAULT_ARG" ]]; then
    bash "$DIR/obsidian-kit/scripts/install-obsidian-kit.sh" "$VAULT_ARG"
  else
    bash "$DIR/obsidian-kit/scripts/install-obsidian-kit.sh"
  fi
elif [[ -t 0 ]]; then
  echo ""
  read -r -p "Install Obsidian v3.11 Work-Log Kit to ~/.local/bin as well? [y/N] " ans
  if [[ "$ans" =~ ^[Yy]$ ]]; then
    bash "$DIR/obsidian-kit/scripts/install-obsidian-kit.sh"
  fi
fi

echo ""
echo "Installation complete!"
echo "Next steps:"
echo "  1) (Optional) Edit .env to set ACC_WORKSPACE_DIR and OBSIDIAN_VAULT_DIR"
echo "  2) Start Hub in background: ./start.sh daemon"
echo "  3) Open in browser:        http://localhost:8795"
