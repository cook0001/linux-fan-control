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

"""GTK4 + Libadwaita desktop GUI for Linux Fan Control."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import __version__
from .charts import CurveChart, TelemetryChart
from .client import FanClient
from .curves import DEFAULT_PROFILES, percent_to_rpm
from .updater import (
    DEFAULT_RELEASES_PAGE,
    UpdatePreferences,
    build_install_command,
    check_for_updates,
    detect_install_method,
    download_and_verify_package,
)

CUSTOM_CSS = """
.hero-rpm-card {
    background-color: alpha(@window_fg_color, 0.04);
    border-radius: 12px;
    padding: 20px 24px;
    border: 1px solid alpha(@window_fg_color, 0.08);
}
.rpm-big-label {
    font-size: 36pt;
    font-weight: 700;
    color: @accent_color;
}
.rpm-unit-label {
    font-size: 14pt;
    font-weight: 600;
    opacity: 0.65;
}
.status-tag {
    padding: 3px 9px;
    border-radius: 6px;
    font-size: 9pt;
    font-weight: 600;
}
.status-tag-ok {
    background-color: alpha(@accent_color, 0.16);
    color: @accent_color;
}
.status-tag-muted {
    background-color: alpha(@window_fg_color, 0.09);
    color: alpha(@window_fg_color, 0.72);
}
.temp-readout {
    font-size: 11pt;
    font-weight: 700;
    padding: 3px 8px;
    border-radius: 6px;
    min-width: 58px;
}
.temp-normal {
    background-color: alpha(@window_fg_color, 0.08);
    color: @window_fg_color;
}
.temp-warm {
    background-color: alpha(#d97706, 0.18);
    color: #d97706;
}
.temp-hot {
    background-color: alpha(#dc2626, 0.18);
    color: #dc2626;
}
.active-profile-row {
    font-weight: 700;
}
.chart-frame {
    border-radius: 10px;
    border: 1px solid alpha(@window_fg_color, 0.10);
}
"""

PROFILE_DEFS = [
    ("firmware", "Firmware Auto", "Let SMC or motherboard firmware manage fan speed", "computer-symbolic"),
    ("quiet", "Quiet", "Low acoustic profile for light desktop workloads", "weather-clear-symbolic"),
    ("balanced", "Balanced", "Default curve balancing noise and temperature", "emblem-ok-symbolic"),
    ("performance", "Performance", "Steeper ramp for sustained CPU or GPU loads", "power-profile-performance-symbolic"),
    ("maximum", "Maximum (100%)", "Runs fans at full rated speed", "weather-windy-symbolic"),
    ("custom", "Custom Curve", "User-defined temperature-to-effort points", "applications-utilities-symbolic"),
]


class FanControlWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="Linux Fan Control")
        self.set_default_size(840, 720)
        self.set_size_request(520, 500)

        self.client = FanClient()
        self.status: Dict[str, Any] = self.client.get_status(
            include_sensors=False, include_history=False, include_conflicts=True
        )
        self.active_profile: str = self.status.get("curve", {}).get("active_profile", "balanced")
        self._syncing_ui: bool = False
        self._poll_in_flight: bool = False
        self._elevation_checks_left: int = 0
        self.local_history: List[Dict[str, Any]] = []
        self.last_alert_time: float = 0.0
        self._executor = ThreadPoolExecutor(max_workers=1)
        self._timer_id: Optional[int] = None
        self._current_interval: Optional[int] = None
        self._is_visible: bool = False
        self._is_minimized: bool = False
        self._is_focused: bool = True
        self._is_sleeping: bool = False
        self._sys_bus: Any = None
        self._sleep_sub_id: Optional[int] = None
        self._temp_label_cache: Dict[int, Tuple[str, str]] = {}

        self.update_prefs = UpdatePreferences()
        self._install_method: str = detect_install_method()
        self._available_update: Optional[Dict[str, Any]] = None
        self._update_dismissed: bool = False
        self._update_busy: bool = False
        self._banner_mode: str = "enable_control"

        self.primary_fan: Dict[str, Any] = self._extract_primary_fan(self.status)
        self.min_rpm: int = int(self.primary_fan.get("min_rpm", 790))
        self.max_rpm: int = int(self.primary_fan.get("max_rpm", 1900))

        self._register_icon_paths()
        self.set_icon_name("fan-control")
        self._setup_css()
        self._build_ui()

        Adw.StyleManager.get_default().connect("notify::dark", self._on_theme_changed)
        self.connect("map", self._on_visibility_changed)
        self.connect("unmap", self._on_visibility_changed)
        self.connect("notify::is-active", self._on_focus_changed)
        self.connect("realize", self._on_realize)
        self.connect("close-request", self._on_close_request)
        self._register_sleep_monitor()
        self._reschedule_timer()
        self._maybe_auto_check_updates()

    def _extract_primary_fan(self, status: Dict[str, Any]) -> Dict[str, Any]:
        fans = status.get("fans", [])
        if fans:
            return fans[0]
        return {
            "id": "none",
            "label": "No Fan Detected",
            "driver": "none",
            "min_rpm": 790,
            "max_rpm": 1900,
            "current_rpm": None,
            "target_rpm": None,
            "percent": 0.0,
        }

    def _register_icon_paths(self) -> None:
        disp = Gdk.Display.get_default()
        if not disp:
            return
        theme = Gtk.IconTheme.get_for_display(disp)
        snap = os.environ.get("SNAP", "")
        candidates = [
            os.path.join(snap, "usr/share/icons/hicolor/scalable/apps") if snap else "",
            "/snap/linux-fan-control/current/usr/share/icons/hicolor/scalable/apps",
            os.path.expanduser("~/.local/share/icons/hicolor/scalable/apps"),
            "/usr/share/icons/hicolor/scalable/apps",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "assets", "icons")),
        ]
        for icon_dir in candidates:
            if icon_dir and os.path.isdir(icon_dir):
                theme.add_search_path(icon_dir)

    def _setup_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_string(CUSTOM_CSS)
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def _on_theme_changed(self, *_args: Any) -> None:
        if hasattr(self, "curve_chart"):
            self.curve_chart.queue_draw()
        if hasattr(self, "telemetry_chart"):
            self.telemetry_chart.queue_draw()

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        self.view_stack = Adw.ViewStack()
        toolbar_view.set_content(self.view_stack)

        view_switcher = Adw.ViewSwitcher(
            stack=self.view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        header.set_title_widget(view_switcher)

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh_btn.set_tooltip_text("Refresh metrics")
        refresh_btn.connect("clicked", lambda _b: self._trigger_async_refresh())
        header.pack_end(refresh_btn)

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", self._on_banner_clicked)
        toolbar_view.add_top_bar(self.banner)

        self.view_stack.add_titled_with_icon(
            self._create_dashboard_page(), "dashboard", "Dashboard", "speedometer-symbolic"
        )
        self.view_stack.add_titled_with_icon(
            self._create_curve_page(), "curve", "Curve", "emblem-shared-symbolic"
        )
        self.view_stack.add_titled_with_icon(
            self._create_telemetry_page(), "telemetry", "Telemetry", "utilities-system-monitor-symbolic"
        )
        self.view_stack.add_titled_with_icon(
            self._create_tuning_page(), "tuning", "Tuning", "preferences-system-symbolic"
        )
        self.view_stack.add_titled_with_icon(
            self._create_sensors_page(), "sensors", "Sensors", "computer-symbolic"
        )
        self.view_stack.connect("notify::visible-child-name", self._on_tab_changed)

        self._apply_status_to_ui()

    def _page_shell(self) -> Tuple[Gtk.ScrolledWindow, Gtk.Box]:
        clamp = Adw.Clamp(maximum_size=740, tightening_threshold=560)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.set_child(clamp)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_margin_top(16)
        box.set_margin_bottom(24)
        box.set_margin_start(16)
        box.set_margin_end(16)
        clamp.set_child(box)
        return scroll, box

    def _create_dashboard_page(self) -> Gtk.Widget:
        scroll, box = self._page_shell()

        hero_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        hero_card.add_css_class("hero-rpm-card")

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        fan_icon = Gtk.Image.new_from_icon_name("fan-control")
        fan_icon.set_pixel_size(18)
        top_row.append(fan_icon)

        self.fan_title = Gtk.Label(halign=Gtk.Align.START)
        self.fan_title.add_css_class("caption")
        self.fan_title.add_css_class("dim-label")
        top_row.append(self.fan_title)

        self.lbl_daemon_tag = Gtk.Label(halign=Gtk.Align.END, hexpand=True)
        self.lbl_daemon_tag.add_css_class("status-tag")
        top_row.append(self.lbl_daemon_tag)
        hero_card.append(top_row)

        rpm_val_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.CENTER)
        self.lbl_big_rpm = Gtk.Label(label="--")
        self.lbl_big_rpm.add_css_class("rpm-big-label")
        unit_lbl = Gtk.Label(label="RPM", valign=Gtk.Align.BASELINE)
        unit_lbl.add_css_class("rpm-unit-label")
        rpm_val_box.append(self.lbl_big_rpm)
        rpm_val_box.append(unit_lbl)
        hero_card.append(rpm_val_box)

        self.lbl_target = Gtk.Label(label="Target: --", halign=Gtk.Align.CENTER)
        self.lbl_target.add_css_class("caption")
        hero_card.append(self.lbl_target)

        self.rpm_progress = Gtk.ProgressBar(hexpand=True)
        hero_card.append(self.rpm_progress)

        limits_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.lbl_min = Gtk.Label(halign=Gtk.Align.START)
        self.lbl_min.add_css_class("caption")
        self.lbl_min.add_css_class("dim-label")
        limits_row.append(self.lbl_min)

        self.lbl_driver = Gtk.Label(halign=Gtk.Align.CENTER, hexpand=True)
        self.lbl_driver.add_css_class("caption")
        self.lbl_driver.add_css_class("dim-label")
        limits_row.append(self.lbl_driver)

        self.lbl_max = Gtk.Label(halign=Gtk.Align.END)
        self.lbl_max.add_css_class("caption")
        self.lbl_max.add_css_class("dim-label")
        limits_row.append(self.lbl_max)
        hero_card.append(limits_row)
        box.append(hero_card)

        self.multi_fan_group = Adw.PreferencesGroup(title="Detected Cooling Fans")
        self.multi_fan_rows: Dict[str, Dict[str, Any]] = {}
        self.multi_fan_group.set_visible(False)
        box.append(self.multi_fan_group)

        self.temp_group = Adw.PreferencesGroup(
            title="Thermal Sensors",
            description="Select which sensor drives the active fan curve",
        )
        box.append(self.temp_group)

        self.source_keys: List[str] = []
        self.source_combo = Adw.ComboRow(
            title="Control Sensor Source",
            subtitle="Temperature input used by the fan curve",
        )
        self.source_combo.connect("notify::selected", self._on_sensor_source_changed)
        self.temp_group.add(self.source_combo)

        self.row_cpu = Adw.ActionRow(title="CPU", subtitle="Detecting sensor")
        self.badge_cpu = Gtk.Label(label="-- °C")
        self.badge_cpu.add_css_class("temp-readout")
        self.row_cpu.add_suffix(self.badge_cpu)
        self.temp_group.add(self.row_cpu)

        self.gpu_rows: List[Tuple[Adw.ActionRow, Gtk.Label]] = []

        self.row_ctrl = Adw.ActionRow(title="Active Control Input", subtitle="Effective temperature driving fan speed")
        self.badge_ctrl = Gtk.Label(label="-- °C")
        self.badge_ctrl.add_css_class("temp-readout")
        self.row_ctrl.add_suffix(self.badge_ctrl)
        self.temp_group.add(self.row_ctrl)

        profile_group = Adw.PreferencesGroup(title="Cooling Profiles")
        box.append(profile_group)
        self.profile_rows: Dict[str, Adw.ActionRow] = {}
        self.profile_badges: Dict[str, Gtk.Label] = {}

        for p_key, p_title, p_desc, p_icon in PROFILE_DEFS:
            row = Adw.ActionRow(title=p_title, subtitle=p_desc)
            row.set_activatable(True)
            row.add_prefix(Gtk.Image.new_from_icon_name(p_icon))
            badge = Gtk.Label(label="Active")
            badge.add_css_class("status-tag")
            badge.add_css_class("status-tag-ok")
            badge.set_visible(False)
            row.add_suffix(badge)
            row.connect("activated", self._make_profile_handler(p_key))
            self.profile_rows[p_key] = row
            self.profile_badges[p_key] = badge
            profile_group.add(row)

        manual_group = Adw.PreferencesGroup(title="Manual Speed Override")
        box.append(manual_group)

        self.manual_switch_row = Adw.SwitchRow(
            title="Lock Fan Speed",
            subtitle="Override the active curve with a fixed effort percentage",
        )
        self.manual_switch_row.connect("notify::active", self._on_manual_switch_toggled)
        manual_group.add(self.manual_switch_row)

        self.manual_fan_keys: List[str] = ["all"]
        self.manual_fan_combo = Adw.ComboRow(
            title="Target Fan",
            model=Gtk.StringList.new(["All Fans"]),
        )
        self.manual_fan_combo.set_visible(False)
        manual_group.add(self.manual_fan_combo)

        slider_row = Adw.ActionRow(title="Manual Speed")
        self.pct_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 100.0, 1.0)
        self.pct_scale.set_hexpand(True)
        self.pct_scale.set_size_request(180, -1)
        self.pct_scale.set_sensitive(False)
        self.pct_scale.connect("value-changed", self._on_manual_scale_changed)
        slider_row.add_suffix(self.pct_scale)

        self.lbl_slider_val = Gtk.Label(label="0% (-- RPM)")
        self.lbl_slider_val.add_css_class("dim-label")
        slider_row.add_suffix(self.lbl_slider_val)
        manual_group.add(slider_row)

        return scroll

    def _create_curve_page(self) -> Gtk.Widget:
        scroll, box = self._page_shell()

        canvas_group = Adw.PreferencesGroup(
            title="Active Fan Curve",
            description="Temperature (°C) versus normalized fan effort (%) with live operating point",
        )
        box.append(canvas_group)

        self.curve_chart = CurveChart()
        canvas_group.add(self.curve_chart)

        self.curve_preset_buttons: Dict[str, Gtk.Button] = {}
        preset_flow = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            max_children_per_line=6,
            min_children_per_line=2,
            column_spacing=8,
            row_spacing=8,
            halign=Gtk.Align.CENTER,
        )
        for p_key, p_title, _desc, p_icon in PROFILE_DEFS:
            btn = Gtk.Button()
            btn.set_child(Adw.ButtonContent(icon_name=p_icon, label=p_title))
            btn.add_css_class("pill")
            btn.connect("clicked", self._make_profile_handler(p_key))
            preset_flow.append(btn)
            self.curve_preset_buttons[p_key] = btn
        box.append(preset_flow)

        self.points_group = Adw.PreferencesGroup(
            title="Active Profile Points",
            description="Effort percentages mapped to the primary fan's RPM range",
        )
        box.append(self.points_group)
        self._point_rows: List[Gtk.Widget] = []
        self._last_points_sig: Any = None

        self.editor_group = Adw.PreferencesGroup(
            title="Custom Curve Editor",
            description="Edit temperature and effort (%) thresholds and save to the daemon",
        )
        box.append(self.editor_group)

        self.custom_points_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.editor_group.add(self.custom_points_container)
        self.custom_edit_widgets: List[Tuple[Gtk.SpinButton, Gtk.SpinButton]] = []
        self._populate_custom_editor()

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.CENTER)
        btn_box.set_margin_top(10)

        add_btn = Gtk.Button()
        add_btn.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Add Point"))
        add_btn.add_css_class("pill")
        add_btn.connect("clicked", self._on_add_custom_point)
        btn_box.append(add_btn)

        save_btn = Gtk.Button()
        save_btn.set_child(Adw.ButtonContent(icon_name="document-save-symbolic", label="Save Custom Curve"))
        save_btn.add_css_class("pill")
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", self._on_save_custom_curve)
        btn_box.append(save_btn)

        reset_btn = Gtk.Button()
        reset_btn.set_child(Adw.ButtonContent(icon_name="view-refresh-symbolic", label="Reset to Balanced"))
        reset_btn.add_css_class("pill")
        reset_btn.connect("clicked", self._on_reset_custom_to_balanced)
        btn_box.append(reset_btn)

        self.editor_group.add(btn_box)
        return scroll

    def _create_telemetry_page(self) -> Gtk.Widget:
        scroll, box = self._page_shell()

        chart_group = Adw.PreferencesGroup(
            title="Rolling 60-Second Telemetry",
            description="Live CPU, GPU, and fan speed samples",
        )
        box.append(chart_group)

        legend_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14, halign=Gtk.Align.CENTER)
        legend_row.set_margin_bottom(8)
        self.leg_cpu = Gtk.Label(label="CPU: -- °C")
        self.leg_gpu1 = Gtk.Label(label="")
        self.leg_gpu2 = Gtk.Label(label="")
        self.leg_fan = Gtk.Label(label="Fan: -- RPM")
        for lbl in (self.leg_cpu, self.leg_gpu1, self.leg_gpu2, self.leg_fan):
            lbl.add_css_class("caption")
            legend_row.append(lbl)
        chart_group.add(legend_row)

        self.telemetry_chart = TelemetryChart()
        chart_group.add(self.telemetry_chart)

        stats_group = Adw.PreferencesGroup(title="60-Second Summary")
        box.append(stats_group)

        peak_row = Adw.ActionRow(title="Peak Temperature", subtitle="Highest sampled CPU or GPU reading")
        self.lbl_peak_stat = Gtk.Label(label="-- °C")
        self.lbl_peak_stat.add_css_class("temp-readout")
        peak_row.add_suffix(self.lbl_peak_stat)
        stats_group.add(peak_row)

        avg_row = Adw.ActionRow(title="Average Fan Speed", subtitle="Mean tachometer reading over recorded samples")
        self.lbl_fan_avg_stat = Gtk.Label(label="-- RPM")
        self.lbl_fan_avg_stat.add_css_class("heading")
        avg_row.add_suffix(self.lbl_fan_avg_stat)
        stats_group.add(avg_row)

        return scroll

    def _create_tuning_page(self) -> Gtk.Widget:
        scroll, box = self._page_shell()

        tuning_data = self.status.get("curve", {}).get("tuning", {})
        tuning_group = Adw.PreferencesGroup(
            title="Acoustic Smoothing and Hysteresis",
            description="Control deadband hold and deceleration speed when cooling down",
        )
        box.append(tuning_group)

        self.spin_deadband = Adw.SpinRow.new_with_range(0.0, 10.0, 0.5)
        self.spin_deadband.set_digits(1)
        self.spin_deadband.set_title("Hysteresis Deadband (°C)")
        self.spin_deadband.set_subtitle("Temperature drop required before stepping fan speed down")
        self.spin_deadband.set_value(float(tuning_data.get("hysteresis_deadband", 2.0)))
        tuning_group.add(self.spin_deadband)

        self.spin_step_down = Adw.SpinRow.new_with_range(0.5, 25.0, 0.5)
        self.spin_step_down.set_digits(1)
        self.spin_step_down.set_title("Ramp-Down Limit (%/s)")
        self.spin_step_down.set_subtitle("Maximum effort percentage decrease per second")
        self.spin_step_down.set_value(float(tuning_data.get("step_down_rate", 3.0)))
        tuning_group.add(self.spin_step_down)

        self.spin_smoothing = Adw.SpinRow.new_with_range(1.0, 10.0, 1.0)
        self.spin_smoothing.set_title("Spike Smoothing Window (s)")
        self.spin_smoothing.set_subtitle("Rolling window used to dampen brief temperature spikes")
        self.spin_smoothing.set_value(float(tuning_data.get("smoothing_window_sec", 2)))
        tuning_group.add(self.spin_smoothing)

        alerts_data = self.status.get("alerts", {})
        alerts_group = Adw.PreferencesGroup(title="Safety Alarms and Protection")
        box.append(alerts_group)

        self.switch_alerts = Adw.SwitchRow(
            title="Enable Safety Notifications",
            subtitle="Display desktop notifications and banners on thermal or stall alerts",
        )
        self.switch_alerts.set_active(bool(alerts_data.get("enabled", True)))
        alerts_group.add(self.switch_alerts)

        self.spin_crit_temp = Adw.SpinRow.new_with_range(70.0, 100.0, 1.0)
        self.spin_crit_temp.set_title("Critical Override Temperature (°C)")
        self.spin_crit_temp.set_subtitle("Forces all fans to 100% regardless of profile or manual lock")
        self.spin_crit_temp.set_value(float(alerts_data.get("crit_temp_threshold", 84.0)))
        alerts_group.add(self.spin_crit_temp)

        self.spin_stall_rpm = Adw.SpinRow.new_with_range(0.0, 1000.0, 25.0)
        self.spin_stall_rpm.set_title("Fan Stall Threshold (RPM)")
        self.spin_stall_rpm.set_subtitle("Alert when tachometer falls below this value while commanded higher")
        self.spin_stall_rpm.set_value(float(alerts_data.get("fan_stall_rpm", 250)))
        alerts_group.add(self.spin_stall_rpm)

        power_data = self.status.get("power", {})
        power_group = Adw.PreferencesGroup(
            title="Laptop Power",
            description="Optional automatic profile switch when running on battery",
        )
        box.append(power_group)

        self.switch_battery_auto = Adw.SwitchRow(
            title="Switch Profile on Battery",
            subtitle="Automatically switch profile when unplugged and restore AC profile when plugged in",
        )
        self.switch_battery_auto.set_active(bool(power_data.get("battery_auto_profile_enabled", False)))
        power_group.add(self.switch_battery_auto)

        self.battery_profile_keys: List[str] = [k for k, *_ in PROFILE_DEFS]
        self.combo_battery_profile = Adw.ComboRow(
            title="Battery Profile",
            model=Gtk.StringList.new([title for _, title, *_ in PROFILE_DEFS]),
        )
        curr_bprof = str(power_data.get("battery_profile", "quiet"))
        if curr_bprof in self.battery_profile_keys:
            self.combo_battery_profile.set_selected(self.battery_profile_keys.index(curr_bprof))
        self.combo_battery_profile.set_sensitive(self.switch_battery_auto.get_active())
        self.switch_battery_auto.connect(
            "notify::active",
            lambda r, _p: self.combo_battery_profile.set_sensitive(r.get_active()),
        )
        power_group.add(self.combo_battery_profile)

        save_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, halign=Gtk.Align.CENTER)
        save_box.set_margin_top(8)
        save_btn = Gtk.Button()
        save_btn.set_child(Adw.ButtonContent(icon_name="emblem-ok-symbolic", label="Apply Tuning and Safety Settings"))
        save_btn.add_css_class("pill")
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", self._on_save_tuning_settings)
        save_box.append(save_btn)
        power_group.add(save_box)

        tray_group = Adw.PreferencesGroup(title="Top Panel Indicator")
        box.append(tray_group)

        self.switch_tray = Adw.SwitchRow(
            title="Run System Tray Indicator",
            subtitle="Display live RPM and temperature in the desktop panel",
        )
        self.switch_tray.set_active(self._is_tray_running())
        self.switch_tray.connect("notify::active", self._on_tray_toggled)
        tray_group.add(self.switch_tray)

        self.switch_autostart = Adw.SwitchRow(
            title="Start Indicator on Login",
            subtitle="Launch tray indicator via ~/.config/autostart",
        )
        self.switch_autostart.set_active(self._is_autostart_enabled())
        self.switch_autostart.connect("notify::active", self._on_autostart_toggled)
        tray_group.add(self.switch_autostart)

        update_group = Adw.PreferencesGroup(
            title="Software Updates",
            description="Non-forced GitHub Releases check (SHA-256 verified)",
        )
        box.append(update_group)

        if self._install_method == "snap":
            snap_row = Adw.ActionRow(
                title=f"Current Version: v{__version__}",
                subtitle="Updates are managed automatically by Snap (snapd).",
            )
            update_group.add(snap_row)
        else:
            self.switch_auto_update = Adw.SwitchRow(
                title="Check for Updates Automatically",
                subtitle="Opt-in check once every 24 hours while awake; never installs automatically",
            )
            self.switch_auto_update.set_active(self.update_prefs.auto_check_enabled)
            self.switch_auto_update.connect("notify::active", self._on_auto_update_toggled)
            update_group.add(self.switch_auto_update)

            self.row_update_status = Adw.ActionRow(
                title=f"Current Version: v{__version__}",
                subtitle=f"Install method: {self._install_method}",
            )
            self.btn_check_update = Gtk.Button(label="Check for Updates", valign=Gtk.Align.CENTER)
            self.btn_check_update.connect("clicked", lambda _b: self._trigger_update_check(user_initiated=True))
            self.row_update_status.add_suffix(self.btn_check_update)
            update_group.add(self.row_update_status)

        return scroll

    def _create_sensors_page(self) -> Gtk.Widget:
        scroll, box = self._page_shell()

        sys_group = Adw.PreferencesGroup(title="System and Hardware")
        box.append(sys_group)

        self.row_machine = Adw.ActionRow(title="Machine Model", subtitle="Detecting...")
        sys_group.add(self.row_machine)

        self.row_drivers = Adw.ActionRow(title="Fan Drivers", subtitle="Detecting...")
        sys_group.add(self.row_drivers)

        self.row_hw_summary = Adw.ActionRow(title="Cooling Hardware", subtitle="Detecting...")
        sys_group.add(self.row_hw_summary)

        self.sensor_group = Adw.PreferencesGroup(
            title="Hardware Temperature Sensors",
            description="Live sensor readings reported by kernel drivers",
        )
        box.append(self.sensor_group)
        self._sensor_rows: Dict[str, Tuple[Adw.ActionRow, Gtk.Label]] = {}

        return scroll

    def _populate_custom_editor(self) -> None:
        while child := self.custom_points_container.get_first_child():
            self.custom_points_container.remove(child)

        curve_data = self.status.get("curve", {})
        points = curve_data.get("custom_points") or [
            {"temp": t, "percent": p} for t, p in DEFAULT_PROFILES["balanced"]
        ]
        self.custom_edit_widgets = []

        for idx, pt in enumerate(points):
            temp_val = float(pt["temp"]) if isinstance(pt, dict) else float(pt[0])
            pct_val = float(pt["percent"]) if isinstance(pt, dict) else float(pt[1])

            row = Adw.ActionRow(title=f"Point {idx + 1}")
            t_spin = Gtk.SpinButton.new_with_range(20.0, 100.0, 1.0)
            t_spin.set_digits(1)
            t_spin.set_value(temp_val)

            p_spin = Gtk.SpinButton.new_with_range(0.0, 100.0, 1.0)
            p_spin.set_digits(0)
            p_spin.set_value(pct_val)

            t_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            t_box.append(Gtk.Label(label="°C:", css_classes=["dim-label", "caption"]))
            t_box.append(t_spin)
            row.add_suffix(t_box)

            p_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            p_box.append(Gtk.Label(label="%:", css_classes=["dim-label", "caption"]))
            p_box.append(p_spin)
            row.add_suffix(p_box)

            del_btn = Gtk.Button(icon_name="user-trash-symbolic")
            del_btn.add_css_class("flat")
            del_btn.add_css_class("destructive-action")
            del_btn.set_sensitive(len(points) > 2)
            del_btn.connect("clicked", self._make_delete_point_handler(idx))
            row.add_suffix(del_btn)

            self.custom_edit_widgets.append((t_spin, p_spin))
            self.custom_points_container.append(row)

    def _make_delete_point_handler(self, idx: int):
        def _handler(_btn: Gtk.Button) -> None:
            pts = [[t.get_value(), p.get_value()] for t, p in self.custom_edit_widgets]
            if len(pts) > 2 and idx < len(pts):
                pts.pop(idx)
                self._run_client_mutation(lambda: self.client.set_custom_curve(pts), rebuild_editor=True)

        return _handler

    def _on_add_custom_point(self, _btn: Gtk.Button) -> None:
        pts = [[t.get_value(), p.get_value()] for t, p in self.custom_edit_widgets]
        if pts:
            new_t = min(95.0, pts[-1][0] + 8.0)
            new_p = min(100.0, pts[-1][1] + 15.0)
        else:
            new_t, new_p = 60.0, 40.0
        pts.append([new_t, new_p])
        self._run_client_mutation(lambda: self.client.set_custom_curve(pts), rebuild_editor=True)

    def _on_save_custom_curve(self, _btn: Gtk.Button) -> None:
        pts = [[t.get_value(), p.get_value()] for t, p in self.custom_edit_widgets]
        self._run_client_mutation(lambda: self.client.set_custom_curve(pts), rebuild_editor=True)

    def _on_reset_custom_to_balanced(self, _btn: Gtk.Button) -> None:
        pts = [[t, p] for t, p in DEFAULT_PROFILES["balanced"]]
        self._run_client_mutation(lambda: self.client.set_custom_curve(pts), rebuild_editor=True)

    def _on_save_tuning_settings(self, _btn: Gtk.Button) -> None:
        tuning = {
            "hysteresis_deadband": self.spin_deadband.get_value(),
            "step_down_rate": self.spin_step_down.get_value(),
            "smoothing_window_sec": int(self.spin_smoothing.get_value()),
        }
        alerts = {
            "enabled": self.switch_alerts.get_active(),
            "crit_temp_threshold": self.spin_crit_temp.get_value(),
            "fan_stall_rpm": int(self.spin_stall_rpm.get_value()),
        }
        bprof_idx = self.combo_battery_profile.get_selected()
        bprof = (
            self.battery_profile_keys[bprof_idx]
            if 0 <= bprof_idx < len(self.battery_profile_keys)
            else "quiet"
        )
        power = {
            "battery_auto_profile_enabled": self.switch_battery_auto.get_active(),
            "battery_profile": bprof,
        }

        def _work() -> bool:
            ok1 = self.client.set_tuning(tuning)
            ok2 = self.client.set_alerts(alerts)
            ok3 = self.client.set_power(power)
            return ok1 and ok2 and ok3

        self._run_client_mutation(_work)

    def _make_profile_handler(self, profile_name: str):
        def _handler(*_args: Any) -> None:
            if self._syncing_ui:
                return
            self._run_client_mutation(lambda: self.client.set_profile(profile_name))

        return _handler

    def _on_sensor_source_changed(self, combo: Adw.ComboRow, _param: Any) -> None:
        if self._syncing_ui:
            return
        idx = combo.get_selected()
        if 0 <= idx < len(self.source_keys):
            source_id = self.source_keys[idx]
            self._run_client_mutation(lambda: self.client.set_sensor_source(source_id))

    def _get_selected_manual_fan_id(self) -> str:
        if self.manual_fan_combo.get_visible():
            idx = self.manual_fan_combo.get_selected()
            if 0 <= idx < len(self.manual_fan_keys):
                return self.manual_fan_keys[idx]
        return "all"

    def _on_manual_switch_toggled(self, row: Adw.SwitchRow, _param: Any) -> None:
        if self._syncing_ui:
            return
        is_manual = row.get_active()
        self.pct_scale.set_sensitive(is_manual)
        if is_manual:
            fan_id = self._get_selected_manual_fan_id()
            pct = self.pct_scale.get_value()
            self._run_client_mutation(lambda: self.client.set_manual_percent(fan_id, pct))
        else:
            profile = self.active_profile
            self._run_client_mutation(lambda: self.client.set_profile(profile))

    def _on_manual_scale_changed(self, scale: Gtk.Scale) -> None:
        pct = scale.get_value()
        rpm = percent_to_rpm(pct, self.min_rpm, self.max_rpm)
        self.lbl_slider_val.set_label(f"{pct:.0f}% ({rpm} RPM)")
        if self._syncing_ui or not self.manual_switch_row.get_active():
            return
        fan_id = self._get_selected_manual_fan_id()
        self._run_client_mutation(lambda: self.client.set_manual_percent(fan_id, pct))

    def _on_realize(self, *_args: Any) -> None:
        surface = self.get_surface()
        if surface is not None:
            surface.connect("notify::state", self._on_surface_state_changed)

    def _on_surface_state_changed(self, surface: Gdk.Surface, _param: Any) -> None:
        try:
            state = surface.get_state()
            suspended = getattr(Gdk.ToplevelState, "SUSPENDED", 0)
            minimized = bool(state & (Gdk.ToplevelState.MINIMIZED | suspended))
        except Exception:
            minimized = False
        if minimized != self._is_minimized:
            self._is_minimized = minimized
            self._reschedule_timer()
            if not minimized and not self._is_sleeping and self._is_visible:
                self._trigger_async_refresh()

    def _on_visibility_changed(self, *_args: Any) -> None:
        visible = self.get_mapped()
        if visible != self._is_visible:
            self._is_visible = visible
            self._reschedule_timer()
            if visible and not self._is_minimized and not self._is_sleeping:
                self._trigger_async_refresh()

    def _on_focus_changed(self, *_args: Any) -> None:
        focused = self.is_active()
        if focused != self._is_focused:
            self._is_focused = focused
            self._reschedule_timer()

    def _on_tab_changed(self, *_args: Any) -> None:
        self._apply_status_to_ui()
        visible = self.view_stack.get_visible_child_name()
        if visible in ("sensors", "telemetry"):
            self._trigger_async_refresh()

    def _on_close_request(self, *_args: Any) -> bool:
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        if self._sys_bus is not None and self._sleep_sub_id is not None:
            try:
                self._sys_bus.signal_unsubscribe(self._sleep_sub_id)
            except Exception:
                pass
            self._sleep_sub_id = None
        self._executor.shutdown(wait=False)
        return False

    def _register_sleep_monitor(self) -> None:
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except Exception:
            return
        self._sys_bus = bus

        def _on_sleep(
            _conn: Any,
            _sender: Optional[str],
            _path: str,
            _iface: str,
            _sig: str,
            params: Any,
        ) -> None:
            try:
                sleeping = bool(params.unpack()[0])
            except Exception:
                return
            self._is_sleeping = sleeping
            self._reschedule_timer()
            if not sleeping and self._is_visible and not self._is_minimized:
                self._trigger_async_refresh()

        self._sleep_sub_id = bus.signal_subscribe(
            "org.freedesktop.login1",
            "org.freedesktop.login1.Manager",
            "PrepareForSleep",
            "/org/freedesktop/login1",
            None,
            Gio.DBusSignalFlags.NONE,
            _on_sleep,
        )

    def _desired_poll_interval(self) -> Optional[int]:
        if not self._is_visible or self._is_minimized or self._is_sleeping:
            return None
        if not self._is_focused:
            return 3
        return 2 if self.status.get("power_source") == "battery" else 1

    def _reschedule_timer(self) -> None:
        interval = self._desired_poll_interval()
        if interval == self._current_interval:
            return
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        self._current_interval = interval
        if interval is not None:
            self._timer_id = GLib.timeout_add_seconds(interval, self._on_timer_tick)

    def _run_client_mutation(self, action, rebuild_editor: bool = False) -> None:
        visible = self.view_stack.get_visible_child_name() or "dashboard"

        def _worker() -> None:
            ok = action()
            err = None if ok else self.client.last_error
            status = self.client.get_status(
                include_sensors=(visible == "sensors"),
                include_history=(visible == "telemetry"),
                include_conflicts=True,
            )
            GLib.idle_add(self._on_mutation_complete, status, err, rebuild_editor)

        self._executor.submit(_worker)

    def _on_mutation_complete(self, status: Dict[str, Any], err: Optional[str], rebuild_editor: bool) -> bool:
        self.status = status
        self._apply_status_to_ui()
        self._reschedule_timer()
        if rebuild_editor:
            self._populate_custom_editor()
        if err:
            self.banner.set_title(f"Control action failed: {err}")
            self.banner.set_button_label("Enable Fan Control" if not status.get("daemon_connected") else None)
            self.banner.set_revealed(True)
        return False

    def _on_timer_tick(self) -> bool:
        self._trigger_async_refresh()
        self._maybe_auto_check_updates()
        return True

    def _trigger_async_refresh(self) -> None:
        if self._poll_in_flight or self._is_sleeping:
            return
        self._poll_in_flight = True
        visible = self.view_stack.get_visible_child_name() or "dashboard"

        def _worker() -> None:
            status = self.client.get_status(
                include_sensors=(visible == "sensors"),
                include_history=(visible == "telemetry"),
                include_conflicts=(visible == "dashboard"),
            )
            GLib.idle_add(self._on_poll_complete, status)

        self._executor.submit(_worker)

    def _on_poll_complete(self, status: Dict[str, Any]) -> bool:
        self._poll_in_flight = False
        self.status = status
        self._apply_status_to_ui()
        self._reschedule_timer()
        return False

    def _apply_status_to_ui(self) -> None:
        self._syncing_ui = True
        try:
            self.active_profile = self.status.get("curve", {}).get("active_profile", self.active_profile)
            self.primary_fan = self._extract_primary_fan(self.status)
            self.min_rpm = int(self.primary_fan.get("min_rpm", 790))
            self.max_rpm = int(self.primary_fan.get("max_rpm", 1900))

            if not self.status.get("history"):
                temps = self.status.get("temperatures", {})
                gpus = temps.get("gpu_temps", [])
                self.local_history.append(
                    {
                        "cpu": temps.get("cpu_temp"),
                        "gpu1": gpus[0]["temp"] if len(gpus) > 0 else None,
                        "gpu2": gpus[1]["temp"] if len(gpus) > 1 else None,
                        "rpm": self.primary_fan.get("current_rpm") or 0,
                    }
                )
                if len(self.local_history) > 60:
                    self.local_history.pop(0)

            self._update_banner()
            visible = self.view_stack.get_visible_child_name() or "dashboard"
            if visible == "dashboard":
                self._update_dashboard()
            elif visible == "curve":
                self._update_curve_page()
            elif visible == "telemetry":
                self._update_telemetry_page()
            elif visible == "sensors":
                self._update_sensors_page()
        finally:
            self._syncing_ui = False

    def _update_banner(self) -> None:
        alerts_enabled = self.status.get("alerts", {}).get("enabled", True)
        alerts = self.status.get("active_alerts", []) if alerts_enabled else []
        if alerts:
            alert = alerts[0]
            self._banner_mode = "alert"
            self.banner.set_title(f"{alert.get('title')}: {alert.get('message')}")
            self.banner.set_button_label(None)
            self.banner.set_revealed(True)
            self._trigger_desktop_notification(alert)
            return

        conflicts = self.status.get("conflicts", [])
        daemon_connected = self.status.get("daemon_connected", False)
        authorized = self.status.get("authorized", False)

        if conflicts:
            self._banner_mode = "enable_control"
            self.banner.set_title(f"Conflicting fan service active: {', '.join(conflicts)}")
            self.banner.set_button_label("Enable Fan Control")
            self.banner.set_revealed(True)
        elif not daemon_connected:
            self._banner_mode = "enable_control"
            self.banner.set_title("Fan daemon is not running. Displaying read-only sensor telemetry.")
            self.banner.set_button_label("Enable Fan Control")
            self.banner.set_revealed(True)
        elif not authorized:
            self._banner_mode = "enable_control"
            self.banner.set_title("Connected read-only: your user is not authorized to change fan speeds.")
            self.banner.set_button_label("Enable Fan Control")
            self.banner.set_revealed(True)
        elif self._available_update and not self._update_dismissed:
            self._banner_mode = "update"
            ver = self._available_update.get("latest_version", "")
            self.banner.set_title(f"Linux Fan Control v{ver} is available.")
            self.banner.set_button_label("Update")
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)

    def _on_banner_clicked(self, banner: Adw.Banner) -> None:
        if self._banner_mode == "update":
            self._show_update_dialog()
        else:
            self._on_enable_control_clicked(banner)

    def _on_auto_update_toggled(self, row: Adw.SwitchRow, _param: Any) -> None:
        self.update_prefs.auto_check_enabled = row.get_active()
        self.update_prefs.save()
        if self.update_prefs.auto_check_enabled:
            self._maybe_auto_check_updates()

    def _maybe_auto_check_updates(self) -> None:
        if self._install_method == "snap" or self._is_sleeping or self._update_busy:
            return
        if self.update_prefs.should_run_auto_check():
            self._trigger_update_check(user_initiated=False)

    def _trigger_update_check(self, user_initiated: bool) -> None:
        if self._update_busy:
            return
        if not user_initiated and self._is_sleeping:
            return
        self._update_busy = True
        if hasattr(self, "btn_check_update"):
            self.btn_check_update.set_sensitive(False)
        if user_initiated and hasattr(self, "row_update_status"):
            self.row_update_status.set_subtitle("Checking GitHub Releases...")

        def _worker() -> None:
            res = check_for_updates(current_version=__version__, install_method=self._install_method)
            GLib.idle_add(self._on_update_check_complete, res, user_initiated)

        self._executor.submit(_worker)

    def _on_update_check_complete(self, res: Dict[str, Any], user_initiated: bool) -> bool:
        self._update_busy = False
        if hasattr(self, "btn_check_update"):
            self.btn_check_update.set_sensitive(True)

        self.update_prefs.last_checked_at = time.time()
        self.update_prefs.save()

        status = res.get("status")
        if status == "update_available":
            ver = str(res.get("latest_version", ""))
            if not user_initiated and self.update_prefs.skipped_version == ver:
                return False
            self._available_update = res
            self._update_dismissed = False
            if hasattr(self, "row_update_status"):
                self.row_update_status.set_subtitle(f"Update available: v{ver}")
            self._update_banner()
            if user_initiated:
                self._show_update_dialog()
        elif status == "up_to_date":
            self._available_update = None
            if hasattr(self, "row_update_status"):
                self.row_update_status.set_subtitle(f"Up to date (v{__version__})")
            self._update_banner()
        elif status == "managed_by_snap":
            if hasattr(self, "row_update_status"):
                self.row_update_status.set_subtitle(str(res.get("message", "Managed by Snap.")))
        else:
            if user_initiated and hasattr(self, "row_update_status"):
                self.row_update_status.set_subtitle(f"Check failed: {res.get('message', 'Unknown error')}")
        return False

    def _show_update_dialog(self) -> None:
        rel = self._available_update
        if not rel:
            return
        ver = rel.get("latest_version", "")
        notes = (rel.get("release_notes") or "").strip()
        if len(notes) > 500:
            notes = notes[:500].rstrip() + "..."
        body = f"Version v{ver} is available (installed: v{__version__})."
        if notes:
            body += f"\n\n{notes}"

        dlg = Adw.MessageDialog(
            transient_for=self,
            heading=f"Update Available: v{ver}",
            body=body,
        )
        dlg.add_response("later", "Later")
        dlg.add_response("skip", "Skip Version")
        dlg.add_response("release", "Release Page")
        can_pkg_install = bool(rel.get("asset_url")) and self._install_method in ("deb", "rpm")
        if can_pkg_install:
            dlg.add_response("install", "Download & Install")
            dlg.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
            dlg.set_default_response("install")
        else:
            dlg.set_response_appearance("release", Adw.ResponseAppearance.SUGGESTED)
            dlg.set_default_response("release")

        dlg.connect("response", self._on_update_dialog_response, rel)
        dlg.present()

    def _on_update_dialog_response(self, _dlg: Adw.MessageDialog, response: str, rel: Dict[str, Any]) -> None:
        ver = str(rel.get("latest_version", ""))
        if response == "later":
            self._update_dismissed = True
            self._update_banner()
        elif response == "skip":
            self.update_prefs.skipped_version = ver
            self.update_prefs.save()
            self._available_update = None
            self._update_dismissed = True
            if hasattr(self, "row_update_status"):
                self.row_update_status.set_subtitle(f"Skipped v{ver}")
            self._update_banner()
        elif response == "release":
            webbrowser.open(str(rel.get("html_url") or DEFAULT_RELEASES_PAGE))
        elif response == "install":
            self._download_and_install_update(rel)

    def _download_and_install_update(self, rel: Dict[str, Any]) -> None:
        if self._update_busy:
            return
        self._update_busy = True
        if hasattr(self, "row_update_status"):
            self.row_update_status.set_subtitle(f"Downloading & verifying v{rel.get('latest_version', '')}...")

        def _worker() -> None:
            try:
                pkg_path = download_and_verify_package(rel)
                cmd = build_install_command(pkg_path, self._install_method)
                GLib.idle_add(self._on_update_downloaded, pkg_path, cmd, None, rel)
            except Exception as e:
                GLib.idle_add(self._on_update_downloaded, None, None, str(e), rel)

        self._executor.submit(_worker)

    def _on_update_downloaded(
        self,
        pkg_path: Optional[str],
        cmd: Optional[List[str]],
        err: Optional[str],
        rel: Dict[str, Any],
    ) -> bool:
        self._update_busy = False
        if err or not pkg_path or not cmd:
            msg = err or "Unable to build installer command."
            if hasattr(self, "row_update_status"):
                self.row_update_status.set_subtitle(f"Update failed: {msg}")
            dlg = Adw.MessageDialog(
                transient_for=self,
                heading="Update Verification Failed",
                body=f"{msg}\n\nYou can inspect and download the release manually on GitHub.",
            )
            dlg.add_response("close", "Close")
            dlg.add_response("open", "Open Release Page")
            dlg.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
            dlg.connect(
                "response",
                lambda _d, r: webbrowser.open(str(rel.get("html_url") or DEFAULT_RELEASES_PAGE)) if r == "open" else None,
            )
            dlg.present()
            return False

        try:
            subprocess.Popen(cmd)
            if hasattr(self, "row_update_status"):
                self.row_update_status.set_subtitle(f"Installer started for v{rel.get('latest_version', '')}")
        except OSError as e:
            if hasattr(self, "row_update_status"):
                self.row_update_status.set_subtitle(f"Failed to launch installer: {e}")
        return False

    def _trigger_desktop_notification(self, alert: Dict[str, Any]) -> None:
        if not self.status.get("alerts", {}).get("enabled", True):
            return
        now = GLib.get_monotonic_time() / 1_000_000.0
        if now - self.last_alert_time > 60.0:
            self.last_alert_time = now
            try:
                subprocess.Popen(
                    [
                        "notify-send",
                        "-u",
                        "critical",
                        "-i",
                        "dialog-warning",
                        alert.get("title", "Fan Alert"),
                        alert.get("message", "Thermal or fan alert triggered."),
                    ]
                )
            except OSError:
                pass

    def _find_enable_script(self) -> Optional[str]:
        snap = os.environ.get("SNAP", "")
        candidates = [
            os.path.join(snap, "share/linux-fan-control/enable-control.sh") if snap else "",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts", "enable-control.sh")),
            "/usr/share/linux-fan-control/enable-control.sh",
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return path
        return None

    def _on_enable_control_clicked(self, _banner: Adw.Banner) -> None:
        script_path = self._find_enable_script()
        if not script_path:
            self.banner.set_title("Install script not found. Run scripts/enable-control.sh as root.")
            self.banner.set_button_label(None)
            return
        try:
            self.banner.set_title("Requesting administrative authorization...")
            self.banner.set_button_label(None)
            subprocess.Popen(["pkexec", script_path])
            self._elevation_checks_left = 20
            GLib.timeout_add(1200, self._check_after_elevation)
        except OSError as e:
            self.banner.set_title(f"Authorization failed: {e}")
            self.banner.set_button_label("Retry")

    def _check_after_elevation(self) -> bool:
        self._trigger_async_refresh()
        if self.status.get("daemon_connected") and self.status.get("authorized"):
            self._elevation_checks_left = 0
            return False
        self._elevation_checks_left -= 1
        if self._elevation_checks_left <= 0:
            self._update_banner()
            return False
        return True

    def _update_dashboard(self) -> None:
        daemon_conn = self.status.get("daemon_connected", False)
        authorized = self.status.get("authorized", False)
        mode = self.status.get("mode", "curve")

        if daemon_conn and authorized:
            self.lbl_daemon_tag.set_label(f"Daemon Active ({mode.capitalize()})")
            self.lbl_daemon_tag.remove_css_class("status-tag-muted")
            self.lbl_daemon_tag.add_css_class("status-tag-ok")
        elif daemon_conn:
            self.lbl_daemon_tag.set_label("Daemon Read-Only")
            self.lbl_daemon_tag.remove_css_class("status-tag-ok")
            self.lbl_daemon_tag.add_css_class("status-tag-muted")
        else:
            self.lbl_daemon_tag.set_label("Read-Only (No Daemon)")
            self.lbl_daemon_tag.remove_css_class("status-tag-ok")
            self.lbl_daemon_tag.add_css_class("status-tag-muted")

        curr_rpm = self.primary_fan.get("current_rpm")
        pct = float(self.primary_fan.get("percent", 0.0))
        self.lbl_big_rpm.set_label(str(curr_rpm) if curr_rpm is not None else "--")
        self.rpm_progress.set_fraction(max(0.0, min(1.0, pct / 100.0)))

        if mode == "firmware":
            self.lbl_target.set_label(f"Firmware automatic control ({pct:.0f}%)")
        elif mode == "manual":
            overrides = self.status.get("manual_overrides", {})
            val_pct = next(iter(overrides.values()), pct)
            tgt_rpm = percent_to_rpm(float(val_pct), self.min_rpm, self.max_rpm)
            self.lbl_target.set_label(f"Manual lock: {val_pct:.0f}% ({tgt_rpm} RPM)")
        else:
            calc_rpm = self.status.get("calculated_target_rpm")
            calc_pct = self.status.get("calculated_target_pct")
            if calc_rpm is not None and calc_pct is not None:
                self.lbl_target.set_label(f"Target: {calc_rpm} RPM ({calc_pct:.0f}%)")
            else:
                self.lbl_target.set_label(f"Current effort: {pct:.0f}%")

        self.fan_title.set_label(str(self.primary_fan.get("label", "Cooling Fan")).upper())
        self.lbl_driver.set_label(f"Driver: {self.primary_fan.get('driver', 'none')}")
        self.lbl_min.set_label(f"Min: {self.min_rpm} RPM")
        self.lbl_max.set_label(f"Max: {self.max_rpm} RPM")

        fans = self.status.get("fans", [])
        is_multi = len(fans) > 1
        self.multi_fan_group.set_visible(is_multi)
        if is_multi:
            for fan in fans:
                f_id = fan["id"]
                f_rpm = fan.get("current_rpm")
                f_pct = float(fan.get("percent", 0.0))
                f_tgt = fan.get("target_rpm")
                rpm_text = f"{f_rpm} RPM ({f_pct:.0f}%)" if f_rpm is not None else f"-- RPM ({f_pct:.0f}%)"
                tgt_text = f"Target: {f_tgt} RPM" if f_tgt is not None else "Target: --"
                if f_id not in self.multi_fan_rows:
                    row = Adw.ActionRow(
                        title=GLib.markup_escape_text(str(fan.get("label", f_id))),
                        subtitle=f"{fan.get('driver', 'unknown')} | {fan.get('min_rpm', 0)}-{fan.get('max_rpm', 0)} RPM",
                    )
                    suf = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
                    lbl_r = Gtk.Label(label=rpm_text, halign=Gtk.Align.END, css_classes=["caption", "heading"])
                    bar = Gtk.ProgressBar()
                    bar.set_size_request(110, -1)
                    bar.set_fraction(max(0.0, min(1.0, f_pct / 100.0)))
                    lbl_t = Gtk.Label(label=tgt_text, halign=Gtk.Align.END, css_classes=["caption", "dim-label"])
                    suf.append(lbl_r)
                    suf.append(bar)
                    suf.append(lbl_t)
                    row.add_suffix(suf)
                    self.multi_fan_group.add(row)
                    self.multi_fan_rows[f_id] = {"lbl_rpm": lbl_r, "bar": bar, "lbl_tgt": lbl_t}
                else:
                    w = self.multi_fan_rows[f_id]
                    w["lbl_rpm"].set_label(rpm_text)
                    w["bar"].set_fraction(max(0.0, min(1.0, f_pct / 100.0)))
                    w["lbl_tgt"].set_label(tgt_text)

            fan_keys = ["all"] + [f["id"] for f in fans]
            if fan_keys != self.manual_fan_keys:
                self.manual_fan_keys = fan_keys
                labels = ["All Fans"] + [str(f.get("label", f["id"])) for f in fans]
                self.manual_fan_combo.set_model(Gtk.StringList.new(labels))
                self.manual_fan_combo.set_selected(0)
        self.manual_fan_combo.set_visible(is_multi)

        sources = self.status.get("sensor_sources", [])
        new_source_keys = [s["id"] for s in sources]
        if new_source_keys and new_source_keys != self.source_keys:
            self.source_keys = new_source_keys
            self.source_combo.set_model(Gtk.StringList.new([s["name"] for s in sources]))
        curr_src = self.status.get("sensor_source", "max")
        if curr_src in self.source_keys:
            self.source_combo.set_selected(self.source_keys.index(curr_src))

        temps = self.status.get("temperatures", {})
        self.row_cpu.set_subtitle(GLib.markup_escape_text(str(temps.get("cpu_label", "CPU"))))
        self._style_temp(self.badge_cpu, temps.get("cpu_temp"))
        self._style_temp(self.badge_ctrl, temps.get("control_temp"))

        gpus = temps.get("gpu_temps", [])
        if len(gpus) != len(self.gpu_rows):
            for old_row, _ in self.gpu_rows:
                self.temp_group.remove(old_row)
            self.gpu_rows = []
            for idx, gpu in enumerate(gpus, start=1):
                g_row = Adw.ActionRow(
                    title=f"GPU {idx}",
                    subtitle=GLib.markup_escape_text(str(gpu.get("name", f"GPU {idx}"))),
                )
                g_lbl = Gtk.Label(label="-- °C", css_classes=["temp-readout"])
                g_row.add_suffix(g_lbl)
                self.temp_group.add(g_row)
                self.gpu_rows.append((g_row, g_lbl))
        for idx, gpu in enumerate(gpus):
            if idx < len(self.gpu_rows):
                g_row, g_lbl = self.gpu_rows[idx]
                g_row.set_subtitle(GLib.markup_escape_text(str(gpu.get("name", f"GPU {idx + 1}"))))
                self._style_temp(g_lbl, gpu.get("temp"))

        overrides = self.status.get("manual_overrides", {})
        is_manual = bool(overrides)
        self.manual_switch_row.set_active(is_manual)
        self.pct_scale.set_sensitive(is_manual and daemon_conn and authorized)
        if is_manual:
            val_pct = float(next(iter(overrides.values())))
            self.pct_scale.set_value(val_pct)
            rpm_eq = percent_to_rpm(val_pct, self.min_rpm, self.max_rpm)
            self.lbl_slider_val.set_label(f"{val_pct:.0f}% ({rpm_eq} RPM)")
        else:
            rpm_eq = percent_to_rpm(self.pct_scale.get_value(), self.min_rpm, self.max_rpm)
            self.lbl_slider_val.set_label(f"{self.pct_scale.get_value():.0f}% ({rpm_eq} RPM)")

        for p_key, row in self.profile_rows.items():
            badge = self.profile_badges[p_key]
            active_now = p_key == self.active_profile and not is_manual
            badge.set_visible(active_now)
            if active_now:
                row.add_css_class("active-profile-row")
            else:
                row.remove_css_class("active-profile-row")

    def _active_curve_points(self) -> List[Tuple[float, float]]:
        if self.active_profile == "firmware":
            return []
        curve_data = self.status.get("curve", {})
        if self.active_profile == "custom":
            raw = curve_data.get("custom_points", [])
        else:
            raw = curve_data.get("profiles", {}).get(self.active_profile, [])
        pts: List[Tuple[float, float]] = []
        for p in raw:
            if isinstance(p, dict) and "temp" in p and "percent" in p:
                pts.append((float(p["temp"]), float(p["percent"])))
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                pts.append((float(p[0]), float(p[1])))
        if not pts and self.active_profile in DEFAULT_PROFILES:
            return list(DEFAULT_PROFILES[self.active_profile])
        return pts

    def _update_curve_page(self) -> None:
        pts = self._active_curve_points()
        ctrl_temp = self.status.get("temperatures", {}).get("control_temp")
        curr_rpm = self.primary_fan.get("current_rpm")
        self.curve_chart.update_data(
            points=pts,
            firmware_mode=(self.active_profile == "firmware"),
            current_temp=float(ctrl_temp) if ctrl_temp is not None else None,
            current_rpm=int(curr_rpm) if curr_rpm is not None else None,
            min_rpm=self.min_rpm,
            max_rpm=self.max_rpm,
        )

        for key, btn in self.curve_preset_buttons.items():
            if key == self.active_profile:
                btn.add_css_class("suggested-action")
            else:
                btn.remove_css_class("suggested-action")

        sig = (self.active_profile, tuple(pts), self.min_rpm, self.max_rpm)
        if sig != self._last_points_sig:
            self._last_points_sig = sig
            for old in self._point_rows:
                self.points_group.remove(old)
            self._point_rows = []
            if self.active_profile == "firmware":
                row = Adw.ActionRow(
                    title="Firmware Control Active",
                    subtitle="Hardware manages fan curves directly (emergency temperature clamp remains active)",
                )
                self.points_group.add(row)
                self._point_rows.append(row)
            else:
                for temp, pct in pts:
                    rpm_eq = percent_to_rpm(pct, self.min_rpm, self.max_rpm)
                    row = Adw.ActionRow(
                        title=f"At {temp:.1f} °C",
                        subtitle=f"{pct:.0f}% effort ({rpm_eq} RPM on primary fan)",
                    )
                    self.points_group.add(row)
                    self._point_rows.append(row)

    def _update_telemetry_page(self) -> None:
        hist = self.status.get("history") or self.local_history
        self.telemetry_chart.update_data(hist, self.min_rpm, self.max_rpm)

        temps = self.status.get("temperatures", {})
        gpus = temps.get("gpu_temps", [])
        cpu_t = temps.get("cpu_temp")
        curr_rpm = self.primary_fan.get("current_rpm")

        self.leg_cpu.set_label(f"CPU: {cpu_t:.1f} °C" if cpu_t is not None else "CPU: -- °C")
        if len(gpus) > 0:
            self.leg_gpu1.set_label(f"GPU 1: {gpus[0]['temp']:.1f} °C")
            self.leg_gpu1.set_visible(True)
        else:
            self.leg_gpu1.set_visible(False)
        if len(gpus) > 1:
            self.leg_gpu2.set_label(f"GPU 2: {gpus[1]['temp']:.1f} °C")
            self.leg_gpu2.set_visible(True)
        else:
            self.leg_gpu2.set_visible(False)
        self.leg_fan.set_label(f"Fan: {curr_rpm} RPM" if curr_rpm is not None else "Fan: -- RPM")

        if hist:
            readings = [
                float(v)
                for h in hist
                for v in (h.get("cpu"), h.get("gpu1"), h.get("gpu2"))
                if v is not None and float(v) > 0.0
            ]
            if readings:
                self._style_temp(self.lbl_peak_stat, max(readings))
            rpms = [int(h["rpm"]) for h in hist if h.get("rpm")]
            if rpms:
                self.lbl_fan_avg_stat.set_label(f"{int(round(sum(rpms) / len(rpms)))} RPM")

    def _update_sensors_page(self) -> None:
        self.row_machine.set_subtitle(GLib.markup_escape_text(str(self.status.get("machine_model", "Unknown"))))
        fans = self.status.get("fans", [])
        drivers = sorted({str(f.get("driver", "unknown")) for f in fans})
        self.row_drivers.set_subtitle(", ".join(drivers) if drivers else "none detected")
        self.row_hw_summary.set_subtitle(
            f"{len(fans)} fan{'s' if len(fans) != 1 else ''} | Primary range {self.min_rpm}-{self.max_rpm} RPM"
        )

        sensors = self.status.get("temperatures", {}).get("sensors", [])
        for s in sensors[:30]:
            sid = str(s.get("id") or f"{s.get('chip')}:{s.get('label')}")
            label = GLib.markup_escape_text(str(s.get("label", sid)))
            chip = GLib.markup_escape_text(str(s.get("chip", "")))
            crit = s.get("crit")
            sub = f"Driver: {chip}" + (f" | Limit: {crit:.1f} °C" if crit is not None else "")
            temp = s.get("temp")

            if sid not in self._sensor_rows:
                row = Adw.ActionRow(title=label, subtitle=sub)
                val_lbl = Gtk.Label(label="-- °C", css_classes=["temp-readout"])
                row.add_suffix(val_lbl)
                self.sensor_group.add(row)
                self._sensor_rows[sid] = (row, val_lbl)
            else:
                row, val_lbl = self._sensor_rows[sid]
                row.set_subtitle(sub)
            self._style_temp(val_lbl, temp)

    def _style_temp(self, label: Gtk.Label, temp: Optional[float]) -> None:
        if temp is None or temp <= 0.0:
            text, target_cls = "-- °C", "temp-normal"
        else:
            text = f"{temp:.1f} °C"
            if temp >= 78.0:
                target_cls = "temp-hot"
            elif temp >= 65.0:
                target_cls = "temp-warm"
            else:
                target_cls = "temp-normal"

        key = id(label)
        if self._temp_label_cache.get(key) == (text, target_cls):
            return
        self._temp_label_cache[key] = (text, target_cls)

        for cls in ("temp-normal", "temp-warm", "temp-hot"):
            label.remove_css_class(cls)
        label.set_label(text)
        label.add_css_class(target_cls)

    def _is_tray_running(self) -> bool:
        try:
            res = subprocess.run(["pgrep", "-f", "fancontrol\\.tray|linux-fan-tray"], capture_output=True)
            return res.returncode == 0
        except OSError:
            return False

    def _on_tray_toggled(self, row: Adw.SwitchRow, _param: Any) -> None:
        should_run = row.get_active()
        running = self._is_tray_running()
        if should_run and not running:
            candidates = [
                "/snap/bin/linux-fan-control.tray",
                os.path.expanduser("~/.local/bin/linux-fan-tray"),
                "linux-fan-control.tray",
                "linux-fan-tray",
            ]
            for cmd in candidates:
                resolved = shutil.which(cmd) or (cmd if os.path.isfile(cmd) else None)
                if resolved:
                    subprocess.Popen(
                        [resolved],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return
            subprocess.Popen(
                [sys.executable, "-m", "fancontrol.tray"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        elif not should_run and running:
            try:
                subprocess.run(["pkill", "-f", "fancontrol\\.tray|linux-fan-tray"], capture_output=True)
            except OSError:
                pass

    def _autostart_path(self) -> str:
        return os.path.expanduser("~/.config/autostart/linux-fan-control-tray.desktop")

    def _is_autostart_enabled(self) -> bool:
        return os.path.exists(self._autostart_path())

    def _on_autostart_toggled(self, row: Adw.SwitchRow, _param: Any) -> None:
        path = self._autostart_path()
        if row.get_active():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            exec_cmd = (
                "linux-fan-control.tray"
                if shutil.which("linux-fan-control.tray")
                else ("linux-fan-tray" if shutil.which("linux-fan-tray") else "linux-fan-control tray")
            )
            content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Linux Fan Control Tray\n"
                "Comment=Fan RPM and temperature indicator\n"
                f"Exec={exec_cmd}\n"
                "Icon=fan-control\n"
                "Terminal=false\n"
                "Categories=System;HardwareSettings;\n"
                "X-GNOME-Autostart-enabled=true\n"
            )
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
            except OSError as e:
                print(f"[GUI] Failed to write autostart entry: {e}", file=sys.stderr)
        elif os.path.exists(path):
            try:
                os.remove(path)
            except OSError as e:
                print(f"[GUI] Failed to remove autostart entry: {e}", file=sys.stderr)


class FanControlApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id="io.github.linux_fan_control.app")

    def do_activate(self) -> None:
        win = self.props.active_window
        if not win:
            win = FanControlWindow(self)
        win.present()


def main(argv: Optional[List[str]] = None) -> int:
    app = FanControlApp()
    return app.run(argv if argv is not None else [])


if __name__ == "__main__":
    sys.exit(main())
