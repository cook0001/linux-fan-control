#!/usr/bin/env bash
# Install and enable the root-owned Linux Fan Control systemd daemon.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "This script must be run as root (for example via sudo or pkexec)." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="/usr/bin/python3"

echo "Stopping conflicting fan control services..."
for svc in mbpfan macfanctl fancontrol thinkfan coolercontrol; do
    if systemctl is-active --quiet "$svc" 2>/dev/null; then
        echo "  stopping $svc"
        systemctl stop "$svc" || true
        systemctl disable "$svc" || true
    fi
done

# Remove legacy world-writable udev rules from v1 installs.
if [ -f /etc/udev/rules.d/99-linux-fan-control.rules ]; then
    rm -f /etc/udev/rules.d/99-linux-fan-control.rules
    udevadm control --reload-rules 2>/dev/null || true
fi

if ! getent group fancontrol >/dev/null 2>&1; then
    groupadd --system fancontrol
fi

install -d -m 0755 -o root -g root /etc/linux-fan-control

AUTH_UID=""
if [ -n "${PKEXEC_UID:-}" ] && [[ "${PKEXEC_UID}" =~ ^[0-9]+$ ]]; then
    AUTH_UID="$PKEXEC_UID"
elif [ -n "${SUDO_UID:-}" ] && [[ "${SUDO_UID}" =~ ^[0-9]+$ ]]; then
    AUTH_UID="$SUDO_UID"
fi

if [ -n "$AUTH_UID" ] && [ "$AUTH_UID" -ne 0 ]; then
    AUTH_USER="$(id -nu "$AUTH_UID" 2>/dev/null || true)"
    if [ -n "$AUTH_USER" ]; then
        usermod -aG fancontrol "$AUTH_USER" 2>/dev/null || true
    fi
    if ! grep -qx "$AUTH_UID" /etc/linux-fan-control/authorized_uids 2>/dev/null; then
        echo "$AUTH_UID" >> /etc/linux-fan-control/authorized_uids
    fi
    chown root:root /etc/linux-fan-control/authorized_uids
    chmod 0644 /etc/linux-fan-control/authorized_uids
fi

ENV_LINE=""
if [ -f "$SCRIPT_DIR/fancontrol/__init__.py" ]; then
    ENV_LINE="Environment=PYTHONPATH=$SCRIPT_DIR"
elif [ -d "/snap/linux-fan-control/current/lib/python3/dist-packages/fancontrol" ]; then
    ENV_LINE="Environment=PYTHONPATH=/snap/linux-fan-control/current/lib/python3/dist-packages"
fi

cat <<EOF > /etc/systemd/system/linux-fan-controld.service
[Unit]
Description=Linux Fan Control Hardware Daemon
Documentation=https://github.com/cook0001/linux-fan-control
After=multi-user.target

[Service]
Type=simple
${ENV_LINE}
Environment=PYTHONUNBUFFERED=1
ExecStart=${PYTHON_BIN} -u -m fancontrol.daemon
Restart=always
RestartSec=2
KillSignal=SIGTERM
TimeoutStopSec=5
RuntimeDirectory=linux-fan-control
RuntimeDirectoryMode=0755
ConfigurationDirectory=linux-fan-control
ConfigurationDirectoryMode=0755
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=read-only

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable linux-fan-controld.service
systemctl restart linux-fan-controld.service

sleep 1
if systemctl is-active --quiet linux-fan-controld.service; then
    echo "linux-fan-controld.service is active."
else
    echo "linux-fan-controld.service failed to start:" >&2
    journalctl -u linux-fan-controld.service -n 20 --no-pager >&2 || true
    exit 1
fi
