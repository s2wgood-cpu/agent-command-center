#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
KIT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BIN_DIR="${HOME}/.local/bin"
HOOK_DIR="${HOME}/.local/share/obsidian-kit"

TARGET_VAULT="${1:-${OBSIDIAN_VAULT_DIR:-$HOME/Obsidian/my-vault}}"
# Expand leading ~/
if [[ "$TARGET_VAULT" == "~/"* ]]; then
  TARGET_VAULT="$HOME/${TARGET_VAULT#~/}"
fi

mkdir -p "$BIN_DIR" "$HOOK_DIR"
cp "$SCRIPT_DIR/obsidian-log-append" "$BIN_DIR/obsidian-log-append"
cp "$SCRIPT_DIR/obsidian-guard.py" "$HOOK_DIR/obsidian-guard.py"
cp "$SCRIPT_DIR/vault_auditor.py" "$BIN_DIR/vault-auditor"
chmod +x "$BIN_DIR/obsidian-log-append" "$HOOK_DIR/obsidian-guard.py" "$BIN_DIR/vault-auditor"

echo "[OK] Installed scripts:"
echo "  - $BIN_DIR/obsidian-log-append"
echo "  - $BIN_DIR/vault-auditor"
echo "  - $HOOK_DIR/obsidian-guard.py"

mkdir -p "$TARGET_VAULT/작업-로그/프로젝트" "$TARGET_VAULT/작업-로그/아카이브"
TPL_DIR="$KIT_DIR/vault-template/작업-로그"

if [[ ! -f "$TARGET_VAULT/작업-로그/00_작업로그_종합_인덱스.md" ]]; then
  cp "$TPL_DIR/00_작업로그_종합_인덱스.md" "$TARGET_VAULT/작업-로그/00_작업로그_종합_인덱스.md"
  echo "[OK] Created starter index: $TARGET_VAULT/작업-로그/00_작업로그_종합_인덱스.md"
else
  echo "[SKIP] Index already exists: $TARGET_VAULT/작업-로그/00_작업로그_종합_인덱스.md"
fi

if [[ ! -f "$TARGET_VAULT/작업-로그/프로젝트/샘플_프로젝트.md" ]]; then
  cp "$TPL_DIR/프로젝트/샘플_프로젝트.md" "$TARGET_VAULT/작업-로그/프로젝트/샘플_프로젝트.md"
  echo "[OK] Created starter master: $TARGET_VAULT/작업-로그/프로젝트/샘플_프로젝트.md"
fi

if [[ ":${PATH}:" != *":${BIN_DIR}:"* ]]; then
  echo ""
  echo "[NOTE] Add ~/.local/bin and OBSIDIAN_VAULT_DIR to your shell profile (~/.bashrc or ~/.zshrc):"
  echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
  echo "  export OBSIDIAN_VAULT_DIR=\"$TARGET_VAULT\""
else
  echo ""
  echo "[NOTE] Set OBSIDIAN_VAULT_DIR in ~/.bashrc or ~/.zshrc (or .env):"
  echo "  export OBSIDIAN_VAULT_DIR=\"$TARGET_VAULT\""
fi

echo ""
echo "[Optional] PreToolUse hook snippet (Antigravity ~/.gemini/config/hooks.json or Claude ~/.claude/settings.json):"
cat <<JSON
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "write_file|edit_file|Write|Edit|MultiEdit",
        "hooks": [
          {
            "type": "command",
            "command": "OBSIDIAN_VAULT_DIR=\"$TARGET_VAULT\" python3 \"$HOOK_DIR/obsidian-guard.py\""
          }
        ]
      }
    ]
  }
}
JSON
