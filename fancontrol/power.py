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

"""Linux power source detection and systemd-logind sleep/wake integration."""

from __future__ import annotations

import os
import threading
from typing import Any, Callable, Optional


def read_power_source(sysfs_root: str = "/sys") -> str:
    """Return 'battery' when running on battery power, otherwise 'ac'."""
    ps_dir = os.path.join(sysfs_root, "class", "power_supply")
    if not os.path.isdir(ps_dir):
        return "ac"

    saw_mains = False
    saw_discharging_battery = False

    try:
        entries = sorted(os.listdir(ps_dir))
    except OSError:
        return "ac"

    for name in entries:
        base = os.path.join(ps_dir, name)
        ptype = _read_trimmed(os.path.join(base, "type"))
        if ptype == "Mains":
            saw_mains = True
            online = _read_trimmed(os.path.join(base, "online"))
            if online == "1":
                return "ac"
        elif ptype == "Battery":
            status = _read_trimmed(os.path.join(base, "status"))
            if status and status.lower() == "discharging":
                saw_discharging_battery = True

    if saw_mains or saw_discharging_battery:
        return "battery"
    return "ac"


def _read_trimmed(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


class SystemSleepMonitor:
    """Subscribes to logind PrepareForSleep(bool) with a delay inhibitor lock."""

    def __init__(
        self,
        on_will_sleep: Callable[[], None],
        on_did_wake: Callable[[], None],
    ) -> None:
        self._on_will_sleep = on_will_sleep
        self._on_did_wake = on_did_wake
        self._inhibitor_fd: Optional[int] = None
        self._loop: Any = None
        self._thread: Optional[threading.Thread] = None
        self._sub_id: Optional[int] = None
        self._conn: Any = None
        self._lock = threading.Lock()
        self._stopped = False

    def start(self) -> bool:
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception:
            return False

        try:
            conn = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except Exception:
            return False

        self._conn = conn
        self._acquire_inhibitor()

        def _on_signal(
            _conn: Any,
            _sender: Optional[str],
            _obj_path: str,
            _iface: str,
            _signal_name: str,
            params: Any,
        ) -> None:
            try:
                going_to_sleep = bool(params.unpack()[0])
            except Exception:
                return
            if going_to_sleep:
                try:
                    self._on_will_sleep()
                finally:
                    self._release_inhibitor()
            else:
                self._acquire_inhibitor()
                self._on_did_wake()

        self._sub_id = conn.signal_subscribe(
            "org.freedesktop.login1",
            "org.freedesktop.login1.Manager",
            "PrepareForSleep",
            "/org/freedesktop/login1",
            None,
            Gio.DBusSignalFlags.NONE,
            _on_signal,
        )

        self._loop = GLib.MainLoop()
        self._thread = threading.Thread(target=self._run_loop, name="fancontrol-sleep", daemon=True)
        self._thread.start()
        return True

    def _run_loop(self) -> None:
        if self._loop is not None:
            try:
                self._loop.run()
            except Exception:
                pass

    def _acquire_inhibitor(self) -> None:
        with self._lock:
            if self._stopped or self._conn is None or self._inhibitor_fd is not None:
                return
            try:
                from gi.repository import Gio, GLib

                res, fd_list = self._conn.call_with_unix_fd_list_sync(
                    "org.freedesktop.login1",
                    "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager",
                    "Inhibit",
                    GLib.Variant(
                        "(ssss)",
                        (
                            "sleep",
                            "linux-fan-control",
                            "Restore hardware fan control before sleep",
                            "delay",
                        ),
                    ),
                    GLib.VariantType.new("(h)"),
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                    None,
                )
                if fd_list is not None and res is not None:
                    fd_idx = int(res.unpack()[0])
                    self._inhibitor_fd = fd_list.steal_fds()[fd_idx]
            except Exception:
                self._inhibitor_fd = None

    def _release_inhibitor(self) -> None:
        with self._lock:
            fd = self._inhibitor_fd
            self._inhibitor_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
        self._release_inhibitor()
        if self._conn is not None and self._sub_id is not None:
            try:
                self._conn.signal_unsubscribe(self._sub_id)
            except Exception:
                pass
            self._sub_id = None
        if self._loop is not None:
            try:
                self._loop.quit()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._loop = None
        self._thread = None
