#!/usr/bin/env bash
# Install the Claude Discord hub from this folder: a local venv with discord.py, the claude-hub command in
# ~/.local/bin, and a .pth file so `import claude_hub` works in your own scripts. Run it yourself; it installs
# nothing system-wide.
set -euo pipefail
here="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
python="${PYTHON:-python3}"
"$python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else "Python 3.10 or newer is needed")'
if [ ! -x "$here/venv/bin/python" ]; then
    echo "Creating $here/venv with discord.py ..."
    "$python" -m venv "$here/venv"
    "$here/venv/bin/python" -m pip install --quiet --upgrade pip
    "$here/venv/bin/python" -m pip install --quiet -r "$here/requirements.txt"
fi
mkdir -p "$HOME/.local/bin" "$here/data" "$here/plugins"
chmod 700 "$here/data"
ln -sfn "$here/claude-hub" "$HOME/.local/bin/claude-hub"
site="$("$python" -c 'import site; print(site.getusersitepackages())')"
mkdir -p "$site"
echo "$here/lib" > "$site/claude_hub.pth"
echo "Installed. claude-hub is in ~/.local/bin (make sure it is on your PATH)."
echo "Next: claude-hub set-token   (paste your bot token at the hidden prompt)"
echo "      claude-hub up && claude-hub handshake"
