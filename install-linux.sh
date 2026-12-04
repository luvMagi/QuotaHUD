#!/usr/bin/env bash
# Install quotahud CLI symlink, desktop entry, and official Claude statusLine hook on Linux (Arch).
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
QUOTA_PY="$SCRIPT_DIR/quotahud.py"
HOOK_PY="$SCRIPT_DIR/claude_statusline_hook.py"
LAUNCH_SH="$SCRIPT_DIR/launch-linux.sh"

chmod +x "$QUOTA_PY" "$HOOK_PY" "$LAUNCH_SH"

# 1. CLI command in ~/.local/bin/quotahud
mkdir -p "$HOME/.local/bin"
ln -sf "$QUOTA_PY" "$HOME/.local/bin/quotahud"
echo "Linked CLI command: $HOME/.local/bin/quotahud"

# 2. Desktop application shortcut (~/.local/share/applications/quotahud.desktop)
APP_DIR="$HOME/.local/share/applications"
mkdir -p "$APP_DIR"
cat > "$APP_DIR/quotahud.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=QuotaHUD
Comment=Multi-CLI AI 5h/7d Quota Pacing HUD (Antigravity, Codex, Claude)
Exec=$LAUNCH_SH
Icon=utilities-system-monitor
Terminal=false
Categories=Utility;Development;
EOF
echo "Created desktop entry: $APP_DIR/quotahud.desktop"

# 3. Wire official Claude Code statusLine hook into ~/.claude/settings.json
if [[ "${1:-}" != "--skip-claude-hook" ]]; then
    python3 - "$HOOK_PY" <<'PY'
import json
import os
import pathlib
import sys
import tempfile

hook_py = sys.argv[1]
settings_path = pathlib.Path.home() / ".claude" / "settings.json"
settings_path.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
if not isinstance(data, dict):
    raise SystemExit("~/.claude/settings.json is not a JSON object")

data["statusLine"] = {
    "type": "command",
    "command": f'python3 "{hook_py}"',
    "padding": 0,
}

fd, tmp = tempfile.mkstemp(prefix="claude_settings_", suffix=".tmp", dir=str(settings_path.parent))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(tmp, settings_path)
except Exception:
    os.unlink(tmp)
    raise
print(f"Updated Claude statusLine in {settings_path}")
PY
fi

echo "Done. Ensure ~/.local/bin is in your PATH, or launch 'QuotaHUD' from your app launcher."
