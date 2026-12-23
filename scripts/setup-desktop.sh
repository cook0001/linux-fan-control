#!/usr/bin/env bash
# SPDX-License-Identifier: CPAL-1.0
# Copyright (c) 2026 Daniel Cook (cook0001), d/b/a PatchCraft. All Rights Reserved.
#
# The contents of this file are subject to the Common Public Attribution License
# Version 1.0 (the "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
# https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla
# Public License Version 1.1 but Sections 14 and 15 have been added to cover use
# of software over a computer network and provide for limited attribution for
# the Original Developer. In addition, Exhibit A has been modified to be
# consistent with Exhibit B.
#
# Software distributed under the License is distributed on an "AS IS" basis,
# WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for
# the specific language governing rights and limitations under the License.
#
# The Original Code is Linux Fan Control.
# The Initial Developer of the Original Code is Daniel Cook (cook0001).
# Commercial dual-licensing is available at https://patchcraft.dev/licensing/.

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
