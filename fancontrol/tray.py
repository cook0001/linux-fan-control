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

"""GNOME/Ayatana system tray indicator for Linux Fan Control."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, Gio, GLib, Gtk

from .client import FanClient


class FanTrayIndicator:
    def __init__(self):
        self.client = FanClient()
        self._updating_ui = False
        self._poll_in_flight = False
        self._executor = ThreadPoolExecutor(max_workers=1)
        self._timer_id: Optional[int] = None
        self._current_interval: Optional[int] = None
        self._power_source: str = "ac"
        self._is_sleeping: bool = False
        self._is_locked: bool = False
        self._label_cache: Dict[str, str] = {}
        self._sys_bus: Any = None
        self._sess_bus: Any = None
        self._subs: list = []

        self.indicator = AyatanaAppIndicator3.Indicator.new(
            "linux-fan-control-indicator",
            "fan-control",
            AyatanaAppIndicator3.IndicatorCategory.HARDWARE,
        )

        snap = os.environ.get("SNAP", "")
        candidate_icon_dirs = [
            os.path.join(snap, "usr/share/icons/hicolor/scalable/apps") if snap else "",
            "/snap/linux-fan-control/current/usr/share/icons/hicolor/scalable/apps",
            os.path.expanduser("~/.local/share/icons/hicolor/scalable/apps"),
            "/usr/share/icons/hicolor/scalable/apps",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "assets", "icons")),
        ]
        for icon_dir in candidate_icon_dirs:
            if icon_dir and os.path.isdir(icon_dir):
                self.indicator.set_icon_theme_path(icon_dir)
                break

        self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
        self.menu = Gtk.Menu()
        self._build_menu()
        self.indicator.set_menu(self.menu)

        self._register_dbus_monitors()
        self._trigger_refresh()
        self._reschedule_timer()

    def _build_menu(self) -> None:
        item_open = Gtk.MenuItem(label="Open Fan Control")
        item_open.connect("activate", self._on_open_dashboard)
        self.menu.append(item_open)

        self.menu.append(Gtk.SeparatorMenuItem())

        self.item_fan_info = Gtk.MenuItem(label="Fan: --")
        self.item_fan_info.set_sensitive(False)
        self.menu.append(self.item_fan_info)

        self.item_temp_info = Gtk.MenuItem(label="Temps: --")
        self.item_temp_info.set_sensitive(False)
        self.menu.append(self.item_temp_info)

        self.item_daemon_info = Gtk.MenuItem(label="Service: --")
        self.item_daemon_info.set_sensitive(False)
        self.menu.append(self.item_daemon_info)

        self.menu.append(Gtk.SeparatorMenuItem())

        header = Gtk.MenuItem(label="Profile")
        header.set_sensitive(False)
        self.menu.append(header)

        self.profile_radios: Dict[str, Gtk.RadioMenuItem] = {}
        group = None
        profiles = [
            ("firmware", "Firmware Auto"),
            ("quiet", "Quiet"),
            ("balanced", "Balanced"),
            ("performance", "Performance"),
            ("maximum", "Maximum (100%)"),
            ("custom", "Custom Curve"),
        ]
        for key, label in profiles:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            if group is None:
                group = item
            item.connect("toggled", self._make_profile_toggled(key))
            self.profile_radios[key] = item
            self.menu.append(item)

        self.menu.append(Gtk.SeparatorMenuItem())

        item_quit = Gtk.MenuItem(label="Quit Indicator")
        item_quit.connect("activate", self._on_quit)
        self.menu.append(item_quit)
        self.menu.show_all()

    def _on_quit(self, _widget: Any) -> None:
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        for bus, sub_id in self._subs:
            try:
                bus.signal_unsubscribe(sub_id)
            except Exception:
                pass
        self._subs.clear()
        self._executor.shutdown(wait=False)
        Gtk.main_quit()

    def _register_dbus_monitors(self) -> None:
        try:
            self._sys_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

            def _on_sleep(_c: Any, _s: Any, _p: str, _i: str, _sig: str, params: Any) -> None:
                try:
                    sleeping = bool(params.unpack()[0])
                except Exception:
                    return
                self._is_sleeping = sleeping
                self._reschedule_timer()
                if not sleeping and not self._is_locked:
                    self._trigger_refresh()

            sub = self._sys_bus.signal_subscribe(
                "org.freedesktop.login1",
                "org.freedesktop.login1.Manager",
                "PrepareForSleep",
                "/org/freedesktop/login1",
                None,
                Gio.DBusSignalFlags.NONE,
                _on_sleep,
            )
            self._subs.append((self._sys_bus, sub))
        except Exception:
            pass

        try:
            self._sess_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

            def _on_lock(_c: Any, _s: Any, _p: str, _i: str, _sig: str, params: Any) -> None:
                try:
                    locked = bool(params.unpack()[0])
                except Exception:
                    return
                self._is_locked = locked
                self._reschedule_timer()
                if not locked and not self._is_sleeping:
                    self._trigger_refresh()

            sub = self._sess_bus.signal_subscribe(
                "org.gnome.ScreenSaver",
                "org.gnome.ScreenSaver",
                "ActiveChanged",
                "/org/gnome/ScreenSaver",
                None,
                Gio.DBusSignalFlags.NONE,
                _on_lock,
            )
            self._subs.append((self._sess_bus, sub))
        except Exception:
            pass

    def _desired_interval(self) -> Optional[int]:
        if self._is_sleeping or self._is_locked:
            return None
        return 5 if self._power_source == "battery" else 3

    def _reschedule_timer(self) -> None:
        interval = self._desired_interval()
        if interval == self._current_interval:
            return
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        self._current_interval = interval
        if interval is not None:
            self._timer_id = GLib.timeout_add_seconds(interval, self._on_timer)

    def _make_profile_toggled(self, profile_name: str):
        def _handler(item: Gtk.RadioMenuItem) -> None:
            if item.get_active() and not self._updating_ui:
                self._executor.submit(self.client.set_profile, profile_name)

        return _handler

    def _on_open_dashboard(self, _widget: Any) -> None:
        candidates = [
            "/snap/bin/linux-fan-control.gui",
            "/snap/bin/linux-fan-control",
            os.path.expanduser("~/.local/bin/linux-fan-gui"),
            "linux-fan-control.gui",
            "linux-fan-gui",
        ]
        for cmd in candidates:
            resolved = shutil.which(cmd) or (cmd if os.path.isfile(cmd) else None)
            if resolved:
                args = [resolved, "gui"] if resolved.endswith("linux-fan-control") else [resolved]
                subprocess.Popen(args)
                return
        subprocess.Popen([sys.executable, "-m", "fancontrol.gui"])

    def _on_timer(self) -> bool:
        self._trigger_refresh()
        return True

    def _trigger_refresh(self) -> None:
        if self._poll_in_flight or self._is_sleeping or self._is_locked:
            return
        self._poll_in_flight = True

        def _worker() -> None:
            summary = self.client.get_summary()
            GLib.idle_add(self._apply_summary, summary)

        self._executor.submit(_worker)

    def _set_cached_menu_label(self, key: str, widget: Gtk.MenuItem, text: str) -> None:
        if self._label_cache.get(key) != text:
            self._label_cache[key] = text
            widget.set_label(text)

    def _apply_summary(self, summary: Dict[str, Any]) -> bool:
        self._poll_in_flight = False
        try:
            self._power_source = str(summary.get("power_source", "ac"))
            self._reschedule_timer()

            fans = summary.get("fans", [])
            primary_fan = fans[0] if fans else {}
            rpm = primary_fan.get("current_rpm")
            target = primary_fan.get("target_rpm")
            ctrl_temp = float(summary.get("control_temp", 0.0))
            cpu_temp = float(summary.get("cpu_temp", 0.0))
            gpus = summary.get("gpu_temps", [])

            rpm_s = f"{rpm}" if rpm is not None else "--"
            tgt_s = f"{target}" if target is not None else "--"
            ind_label = f"{rpm_s} RPM  {ctrl_temp:.0f}°C"
            if self._label_cache.get("indicator") != ind_label:
                self._label_cache["indicator"] = ind_label
                self.indicator.set_label(ind_label, "9999 RPM  99°C")

            if len(fans) > 1:
                fan_text = " | ".join(
                    f"{f.get('label', 'Fan')}: {f.get('current_rpm') if f.get('current_rpm') is not None else '--'} RPM"
                    for f in fans[:3]
                )
            else:
                fan_text = f"Fan: {rpm_s} RPM (Target: {tgt_s} RPM)"
            self._set_cached_menu_label("fan", self.item_fan_info, fan_text)

            gpu_part = f" | GPU: {gpus[0]['temp']:.0f}°C" if gpus else ""
            self._set_cached_menu_label(
                "temp",
                self.item_temp_info,
                f"CPU: {cpu_temp:.0f}°C{gpu_part} (Control: {ctrl_temp:.0f}°C)",
            )

            daemon_tag = "Active" if summary.get("daemon_connected") else "Read-Only"
            active_key = summary.get("active_profile", "balanced")
            pwr_tag = "Battery" if self._power_source == "battery" else "AC"
            self._set_cached_menu_label(
                "daemon",
                self.item_daemon_info,
                f"Daemon: {daemon_tag} ({pwr_tag}) | Profile: {active_key.capitalize()}",
            )

            self._updating_ui = True
            if active_key in self.profile_radios:
                radio = self.profile_radios[active_key]
                if not radio.get_active():
                    radio.set_active(True)
            self._updating_ui = False
        except Exception as e:
            print(f"[Tray] Refresh error: {e}", file=sys.stderr)
        return False


def main() -> int:
    FanTrayIndicator()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
