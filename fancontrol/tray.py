"""GNOME/Ayatana system tray indicator for Linux Fan Control."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from typing import Any, Dict

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, GLib, Gtk

from .client import FanClient


class FanTrayIndicator:
    def __init__(self):
        self.client = FanClient()
        self._updating_ui = False
        self._poll_in_flight = False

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

        self._trigger_refresh()
        GLib.timeout_add_seconds(2, self._on_timer)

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
        item_quit.connect("activate", lambda _w: Gtk.main_quit())
        self.menu.append(item_quit)
        self.menu.show_all()

    def _make_profile_toggled(self, profile_name: str):
        def _handler(item: Gtk.RadioMenuItem) -> None:
            if item.get_active() and not self._updating_ui:
                threading.Thread(
                    target=self.client.set_profile,
                    args=(profile_name,),
                    daemon=True,
                ).start()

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
        if self._poll_in_flight:
            return
        self._poll_in_flight = True

        def _worker() -> None:
            status = self.client.get_status()
            GLib.idle_add(self._apply_status, status)

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_status(self, status: Dict[str, Any]) -> bool:
        self._poll_in_flight = False
        try:
            fans = status.get("fans", [])
            primary_fan = fans[0] if fans else {}
            rpm = primary_fan.get("current_rpm")
            target = primary_fan.get("target_rpm")
            temps = status.get("temperatures", {})
            ctrl_temp = float(temps.get("control_temp", 0.0))
            cpu_temp = float(temps.get("cpu_temp", 0.0))
            gpus = temps.get("gpu_temps", [])

            rpm_s = f"{rpm}" if rpm is not None else "--"
            tgt_s = f"{target}" if target is not None else "--"
            self.indicator.set_label(f"{rpm_s} RPM  {ctrl_temp:.0f}°C", "9999 RPM  99°C")

            if len(fans) > 1:
                summary = " | ".join(
                    f"{f.get('label', 'Fan')}: {f.get('current_rpm') if f.get('current_rpm') is not None else '--'} RPM"
                    for f in fans[:3]
                )
                self.item_fan_info.set_label(summary)
            else:
                self.item_fan_info.set_label(f"Fan: {rpm_s} RPM (Target: {tgt_s} RPM)")

            gpu_part = f" | GPU: {gpus[0]['temp']:.0f}°C" if gpus else ""
            self.item_temp_info.set_label(f"CPU: {cpu_temp:.0f}°C{gpu_part} (Control: {ctrl_temp:.0f}°C)")

            daemon_tag = "Active" if status.get("daemon_connected") else "Read-Only"
            active_key = status.get("curve", {}).get("active_profile", "balanced")
            self.item_daemon_info.set_label(f"Daemon: {daemon_tag} | Profile: {active_key.capitalize()}")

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
