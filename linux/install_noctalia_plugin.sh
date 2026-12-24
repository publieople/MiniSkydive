#!/usr/bin/env bash
# Install the MiniSkydive widget into the Noctalia user plugin directory.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/linux/noctalia-skydive"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/noctalia/plugins/skydive"

mkdir -p "$DEST"
install -m 644 "$SRC/plugin.toml" "$DEST/plugin.toml"
sed "s|/home/po/projects/miniskydive|$ROOT|g" "$SRC/widget.luau" > "$DEST/widget.luau"
chmod 644 "$DEST/widget.luau"

echo "Installed Noctalia plugin po/skydive -> $DEST"
echo "Make sure 'linux/skydive-daemon.sh' and 'linux/skydive_input.py' are executable,"
echo "then enable the plugin and add 'skydive' to [bar.default].start in Noctalia settings."
