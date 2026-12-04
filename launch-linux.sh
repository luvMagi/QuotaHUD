#!/usr/bin/env bash
# Launch QuotaHUD TUI in a compact, fixed-size borderless terminal window on Linux (Arch).
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
QUOTA_PY="$SCRIPT_DIR/quotahud.py"

if [[ "${1:-}" == "--inline" ]]; then
    shift
    exec python3 "$QUOTA_PY" --tui "$@"
fi

if command -v kitty >/dev/null 2>&1; then
    exec kitty \
        --title "QuotaHUD" \
        -o hide_window_decorations=yes \
        -o remember_window_size=no \
        -o initial_window_width=86c \
        -o initial_window_height=50c \
        python3 "$QUOTA_PY" --tui "$@"
elif command -v alacritty >/dev/null 2>&1; then
    exec alacritty \
        --title "QuotaHUD" \
        -o 'window.decorations="None"' \
        -o 'window.dimensions.columns=86' \
        -o 'window.dimensions.lines=50' \
        -e python3 "$QUOTA_PY" --tui "$@"
elif command -v foot >/dev/null 2>&1; then
    exec foot \
        --title "QuotaHUD" \
        --window-size-chars=86x50 \
        python3 "$QUOTA_PY" --tui "$@"
elif command -v ghostty >/dev/null 2>&1; then
    exec ghostty \
        --title="QuotaHUD" \
        --window-decoration=false \
        -e python3 "$QUOTA_PY" --tui "$@"
elif command -v wezterm >/dev/null 2>&1; then
    exec wezterm start --always-new-process -- python3 "$QUOTA_PY" --tui "$@"
elif command -v konsole >/dev/null 2>&1; then
    exec konsole --hide-menubar --hide-tabbar -e python3 "$QUOTA_PY" --tui "$@"
elif command -v gnome-terminal >/dev/null 2>&1; then
    exec gnome-terminal --title="QuotaHUD" --geometry=86x50 -- python3 "$QUOTA_PY" --tui "$@"
elif command -v xterm >/dev/null 2>&1; then
    exec xterm -T "QuotaHUD" -geometry 86x50 -e python3 "$QUOTA_PY" --tui "$@"
else
    exec python3 "$QUOTA_PY" --tui "$@"
fi
