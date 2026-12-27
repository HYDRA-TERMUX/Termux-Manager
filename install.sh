#!/data/data/com.termux/files/usr/bin/bash
# Installs the "tmx" command.
set -e
pkg install -y python termux-tools
mkdir -p "$PREFIX/lib/tmx"
cp -r "$(dirname "$0")/termux_manager.py" "$(dirname "$0")/static" "$PREFIX/lib/tmx/"
printf '#!%s/bin/sh\nexec python %s/lib/tmx/termux_manager.py "$@"\n' "$PREFIX" "$PREFIX" > "$PREFIX/bin/tmx"
chmod +x "$PREFIX/bin/tmx"
echo "Done. Type: tmx"
