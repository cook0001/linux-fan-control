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
# Build native Linux .deb, .rpm, wheel, and sdist release packages into dist/.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${VERSION:-$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])' 2>/dev/null || echo "2.1.0")}"
DIST_DIR="${REPO_ROOT}/dist"
STAGE_ROOT="$(mktemp -d)"

cleanup() {
  rm -rf "${STAGE_ROOT}"
}
trap cleanup EXIT

rm -rf "${DIST_DIR}"
mkdir -p "${DIST_DIR}"

echo "==> Building Python wheel and sdist (v${VERSION})..."
(cd "${REPO_ROOT}" && python3 -m build --outdir "${DIST_DIR}")

install_tree() {
  local root="$1"
  install -d -m 0755 \
    "${root}/usr/bin" \
    "${root}/usr/lib/python3/dist-packages/fancontrol" \
    "${root}/usr/share/applications" \
    "${root}/usr/share/icons/hicolor/scalable/apps" \
    "${root}/usr/share/linux-fan-control" \
    "${root}/lib/systemd/system"

  cp "${REPO_ROOT}"/fancontrol/*.py "${root}/usr/lib/python3/dist-packages/fancontrol/"
  cp "${REPO_ROOT}/assets/linux-fan-control.desktop" "${root}/usr/share/applications/linux-fan-control.desktop"
  cp "${REPO_ROOT}/assets/icons/fan-control.svg" "${root}/usr/share/icons/hicolor/scalable/apps/fan-control.svg"
  ln -sf fan-control.svg "${root}/usr/share/icons/hicolor/scalable/apps/io.github.linux_fan_control.app.svg"
  ln -sf fan-control.svg "${root}/usr/share/icons/hicolor/scalable/apps/linux-fan-control.svg"
  install -m 0755 "${REPO_ROOT}/scripts/enable-control.sh" "${root}/usr/share/linux-fan-control/enable-control.sh"
  install -m 0644 "${REPO_ROOT}/scripts/linux-fan-controld.service" "${root}/lib/systemd/system/linux-fan-controld.service"

  cat > "${root}/usr/bin/linux-fan-control" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 -m fancontrol.cli "$@"
EOF
  cat > "${root}/usr/bin/linux-fan-gui" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 -m fancontrol.gui "$@"
EOF
  cat > "${root}/usr/bin/linux-fan-tray" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 -m fancontrol.tray "$@"
EOF
  cat > "${root}/usr/bin/linux-fan-controld" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 -m fancontrol.daemon "$@"
EOF
  chmod 0755 "${root}/usr/bin/linux-fan-control" \
             "${root}/usr/bin/linux-fan-gui" \
             "${root}/usr/bin/linux-fan-tray" \
             "${root}/usr/bin/linux-fan-controld"
}

if command -v dpkg-deb >/dev/null 2>&1; then
  echo "==> Building Debian/Ubuntu .deb package..."
  DEB_ROOT="${STAGE_ROOT}/deb"
  install_tree "${DEB_ROOT}"
  mkdir -p "${DEB_ROOT}/DEBIAN"

  cat > "${DEB_ROOT}/DEBIAN/control" <<EOF
Package: linux-fan-control
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Maintainer: cook0001 <https://github.com/cook0001/linux-fan-control/issues>
Depends: python3 (>= 3.10)
Recommends: python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, gir1.2-ayatanaappindicator3-0.1, python3-cairo
Homepage: https://fancontrol.patchcraft.dev/
Description: Hardware fan controller and thermal monitor for Linux
 Supports Apple SMC and generic Linux hwmon PWM controllers with a root
 systemd daemon, peer-credential IPC, GTK4/Libadwaita GUI, and tray indicator.
EOF

  cat > "${DEB_ROOT}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if ! getent group fancontrol >/dev/null 2>&1; then
  groupadd --system fancontrol || true
fi
if command -v systemctl >/dev/null 2>&1; then
  systemctl daemon-reload >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
EOF
  chmod 0755 "${DEB_ROOT}/DEBIAN/postinst"

  cat > "${DEB_ROOT}/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = "remove" ] && command -v systemctl >/dev/null 2>&1; then
  systemctl stop linux-fan-controld.service >/dev/null 2>&1 || true
  systemctl disable linux-fan-controld.service >/dev/null 2>&1 || true
fi
EOF
  chmod 0755 "${DEB_ROOT}/DEBIAN/prerm"

  dpkg-deb --build --root-owner-group "${DEB_ROOT}" "${DIST_DIR}/linux-fan-control_${VERSION}_all.deb"
fi

if command -v rpmbuild >/dev/null 2>&1; then
  echo "==> Building Fedora/RHEL .rpm package..."
  RPM_TOP="${STAGE_ROOT}/rpmbuild"
  mkdir -p "${RPM_TOP}"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}
  RPM_PAYLOAD="${STAGE_ROOT}/rpm-payload"
  install_tree "${RPM_PAYLOAD}"

  cat > "${RPM_TOP}/SPECS/linux-fan-control.spec" <<EOF
Name:           linux-fan-control
Version:        ${VERSION}
Release:        1
Summary:        Hardware fan controller and thermal monitor for Linux
License:        CPAL-1.0
URL:            https://fancontrol.patchcraft.dev/
BuildArch:      noarch
Requires:       python3 >= 3.10

%description
Hardware fan controller and thermal monitor for Linux supporting Apple SMC
and generic Linux hwmon PWM controllers with a root systemd daemon, GTK4 GUI,
and system tray indicator.

%install
cp -a ${RPM_PAYLOAD}/* %{buildroot}/

%post
getent group fancontrol >/dev/null 2>&1 || groupadd --system fancontrol || true
systemctl daemon-reload >/dev/null 2>&1 || true

%preun
if [ \$1 -eq 0 ]; then
  systemctl stop linux-fan-controld.service >/dev/null 2>&1 || true
  systemctl disable linux-fan-controld.service >/dev/null 2>&1 || true
fi

%files
/usr/bin/linux-fan-control
/usr/bin/linux-fan-gui
/usr/bin/linux-fan-tray
/usr/bin/linux-fan-controld
/usr/lib/python3/dist-packages/fancontrol/
/usr/share/applications/linux-fan-control.desktop
/usr/share/icons/hicolor/scalable/apps/fan-control.svg
/usr/share/icons/hicolor/scalable/apps/io.github.linux_fan_control.app.svg
/usr/share/icons/hicolor/scalable/apps/linux-fan-control.svg
/usr/share/linux-fan-control/enable-control.sh
/lib/systemd/system/linux-fan-controld.service
EOF

  rpmbuild --define "_topdir ${RPM_TOP}" -bb "${RPM_TOP}/SPECS/linux-fan-control.spec"
  cp "${RPM_TOP}"/RPMS/noarch/*.rpm "${DIST_DIR}/"
fi

ls -lh "${DIST_DIR}"
