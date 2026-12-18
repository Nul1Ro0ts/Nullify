#!/usr/bin/env bash
# Nullify installer — copies the CLI, modules, icon and desktop entry into ~/.local
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local}"
BIN="$PREFIX/bin"
LIB="$PREFIX/share/nullify"
APPS="$PREFIX/share/applications"
ICONS="$PREFIX/share/icons/hicolor/scalable/apps"

mkdir -p "$BIN" "$LIB" "$APPS" "$ICONS"
install -m 0755 "$SRC/nullify.py" "$BIN/nullify"
install -m 0644 "$SRC/nullify_vis.py" "$LIB/nullify_vis.py"
install -m 0644 "$SRC/nullify_dl.py" "$LIB/nullify_dl.py"
install -m 0644 "$SRC/nullify.svg" "$ICONS/nullify.svg"
install -m 0644 "$SRC/nullify.desktop" "$APPS/nullify.desktop"

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS" >/dev/null 2>&1 || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t "$PREFIX/share/icons/hicolor" >/dev/null 2>&1 || true

echo "installed: $BIN/nullify"
echo "modules:   $LIB/nullify_vis.py  $LIB/nullify_dl.py"
echo "desktop:   $APPS/nullify.desktop"
echo "icon:      $ICONS/nullify.svg"

missing=()
for c in python3 yt-dlp mpv; do command -v "$c" >/dev/null 2>&1 || missing+=("$c"); done
if ((${#missing[@]})); then
    echo "warning: missing runtime deps: ${missing[*]}  (sudo pacman -S ${missing[*]})"
else
    extra=""
    python3 -c 'import numpy' >/dev/null 2>&1 && extra=" + numpy"
    echo "deps ok: python3 yt-dlp mpv$extra"
fi
case ":$PATH:" in
    *":$BIN:"*) ;;
    *) echo "note: add $BIN to PATH" ;;
esac
echo "run: nullify    (or: nullify --help)"
