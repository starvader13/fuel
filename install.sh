#!/bin/sh
# Installs the `fuel` command: downloads the single script and puts it on
# your PATH. Nothing else is installed. Re-run to update.
#
#   curl -fsSL https://raw.githubusercontent.com/starvader13/fuel/main/install.sh | sh
#
# Set FUEL_INSTALL_DIR to install somewhere other than ~/.local/bin.
set -eu

# The script comes from the latest GitHub release.
URL="https://github.com/starvader13/fuel/releases/latest/download/fuel.py"
DIR="${FUEL_INSTALL_DIR:-$HOME/.local/bin}"

if ! command -v python3 >/dev/null 2>&1; then
    echo "fuel needs Python 3.9 or newer, and python3 was not found." >&2
    exit 1
fi
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    echo "fuel needs Python 3.9 or newer; found $(python3 --version 2>&1)." >&2
    exit 1
fi

mkdir -p "$DIR"
TMP="$(mktemp "$DIR/.fuel.XXXXXX")"
trap 'rm -f "$TMP"' EXIT

if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$URL" -o "$TMP"
elif command -v wget >/dev/null 2>&1; then
    wget -qO "$TMP" "$URL"
else
    echo "Need curl or wget to download fuel." >&2
    exit 1
fi

# Make sure what arrived is the real script, not an empty or error page.
if ! python3 "$TMP" --version 2>/dev/null | grep -q '^fuel '; then
    echo "The download does not look like fuel; nothing was installed." >&2
    exit 1
fi

chmod 755 "$TMP"
mv -f "$TMP" "$DIR/fuel"
trap - EXIT

echo "Installed fuel to $DIR/fuel"
case ":$PATH:" in
    *":$DIR:"*) echo "Run: fuel" ;;
    *) echo "$DIR is not on your PATH. Add this to your shell profile:"
       echo "  export PATH=\"$DIR:\$PATH\"" ;;
esac
