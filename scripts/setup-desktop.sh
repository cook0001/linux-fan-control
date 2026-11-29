#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

mkdir -p "$HOME/.local/share/applications"
mkdir -p "$HOME/.local/share/icons/hicolor/scalable/apps"
mkdir -p "$HOME/.local/bin"

cp "$SCRIPT_DIR/assets/icons/fan-control.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/fan-control.svg"
ln -sf fan-control.svg "$HOME/.local/share/icons/hicolor/scalable/apps/io.github.linux_fan_control.app.svg"

cat <<EOF > "$HOME/.local/bin/linux-fan-control"
#!/usr/bin/env bash
export PYTHONPATH="$SCRIPT_DIR:\${PYTHONPATH:-}"
exec /usr/bin/python3 -m fancontrol.cli "\$@"
EOF
chmod +x "$HOME/.local/bin/linux-fan-control"

cat <<EOF > "$HOME/.local/bin/linux-fan-gui"
#!/usr/bin/env bash
export PYTHONPATH="$SCRIPT_DIR:\${PYTHONPATH:-}"
exec /usr/bin/python3 -m fancontrol.gui "\$@"
EOF
chmod +x "$HOME/.local/bin/linux-fan-gui"

cat <<EOF > "$HOME/.local/bin/linux-fan-tray"
#!/usr/bin/env bash
export PYTHONPATH="$SCRIPT_DIR:\${PYTHONPATH:-}"
exec /usr/bin/python3 -m fancontrol.tray "\$@"
EOF
chmod +x "$HOME/.local/bin/linux-fan-tray"

sed "s|Exec=linux-fan-control|Exec=$HOME/.local/bin/linux-fan-control|g" \
    "$SCRIPT_DIR/assets/linux-fan-control.desktop" > "$HOME/.local/share/applications/linux-fan-control.desktop"

update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
gtk-update-icon-cache "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

echo "Desktop launcher and CLI wrappers installed to ~/.local."
