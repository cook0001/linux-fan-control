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

"""Theme-aware Gtk.DrawingArea charts for fan curves and rolling thermal telemetry."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from .curves import DEFAULT_PROFILES, percent_to_rpm, rpm_to_percent


def _palette() -> Dict[str, Tuple[float, float, float, float]]:
    dark = Adw.StyleManager.get_default().get_dark()
    if dark:
        return {
            "bg": (0.14, 0.15, 0.17, 1.0),
            "grid": (1.0, 1.0, 1.0, 0.08),
            "text": (1.0, 1.0, 1.0, 0.58),
            "accent": (0.21, 0.52, 0.89, 1.0),
            "accent_fill": (0.21, 0.52, 0.89, 0.16),
            "point_center": (0.95, 0.96, 0.98, 1.0),
            "marker": (0.90, 0.45, 0.16, 1.0),
            "cpu": (0.21, 0.52, 0.89, 1.0),
            "gpu1": (0.85, 0.47, 0.14, 0.92),
            "gpu2": (0.62, 0.42, 0.80, 0.90),
            "rpm": (0.22, 0.68, 0.46, 0.80),
        }
    return {
        "bg": (0.96, 0.96, 0.97, 1.0),
        "grid": (0.0, 0.0, 0.0, 0.09),
        "text": (0.0, 0.0, 0.0, 0.58),
        "accent": (0.11, 0.44, 0.84, 1.0),
        "accent_fill": (0.11, 0.44, 0.84, 0.12),
        "point_center": (1.0, 1.0, 1.0, 1.0),
        "marker": (0.80, 0.34, 0.08, 1.0),
        "cpu": (0.11, 0.44, 0.84, 1.0),
        "gpu1": (0.78, 0.37, 0.06, 0.92),
        "gpu2": (0.48, 0.27, 0.68, 0.90),
        "rpm": (0.15, 0.56, 0.35, 0.80),
    }


class CurveChart(Gtk.DrawingArea):
    """Live fan curve plot rendered directly via Gtk.DrawingArea without PNG round-trips."""

    def __init__(self):
        super().__init__()
        self.set_content_height(220)
        self.set_hexpand(True)
        self.add_css_class("chart-frame")
        self._points: List[Tuple[float, float]] = list(DEFAULT_PROFILES["balanced"])
        self._firmware_mode: bool = False
        self._current_temp: Optional[float] = None
        self._current_pct: Optional[float] = None
        self._min_rpm: int = 790
        self._max_rpm: int = 1900
        self.set_draw_func(self._draw)

    def update_data(
        self,
        points: List[Tuple[float, float]],
        firmware_mode: bool,
        current_temp: Optional[float],
        current_rpm: Optional[int],
        min_rpm: int,
        max_rpm: int,
    ) -> None:
        self._points = list(points)
        self._firmware_mode = firmware_mode
        self._current_temp = current_temp
        self._min_rpm = min_rpm
        self._max_rpm = max_rpm
        if current_rpm is not None:
            self._current_pct = rpm_to_percent(current_rpm, min_rpm, max_rpm)
        else:
            self._current_pct = None
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        if width <= 20 or height <= 20:
            return

        pal = _palette()
        cr.set_source_rgba(*pal["bg"])
        cr.rectangle(0, 0, width, height)
        cr.fill()

        mx, my, mr, mb = 64.0, 18.0, 22.0, 32.0
        pw = max(10.0, width - mx - mr)
        ph = max(10.0, height - my - mb)

        cr.set_line_width(1.0)
        cr.set_font_size(10.5)

        for temp in range(20, 101, 20):
            x = mx + (temp / 100.0) * pw
            cr.set_source_rgba(*pal["grid"])
            cr.move_to(x, my)
            cr.line_to(x, my + ph)
            cr.stroke()

            cr.set_source_rgba(*pal["text"])
            cr.move_to(x - 13, my + ph + 18)
            cr.show_text(f"{temp}°C")

        for step in (0, 25, 50, 75, 100):
            y = my + ph - (step / 100.0) * ph
            cr.set_source_rgba(*pal["grid"])
            cr.move_to(mx, y)
            cr.line_to(mx + pw, y)
            cr.stroke()

            rpm_lbl = percent_to_rpm(step, self._min_rpm, self._max_rpm)
            cr.set_source_rgba(*pal["text"])
            cr.move_to(8, y + 4)
            cr.show_text(f"{step}% ({rpm_lbl})")

        def coord(temp_c: float, pct: float) -> Tuple[float, float]:
            cx = mx + max(0.0, min(1.0, temp_c / 100.0)) * pw
            cy = my + ph - max(0.0, min(1.0, pct / 100.0)) * ph
            return cx, cy

        if self._firmware_mode:
            cr.set_source_rgba(*pal["text"])
            cr.set_font_size(12.0)
            msg = "Hardware firmware controls fan speed automatically"
            ext = cr.text_extents(msg)
            cr.move_to(mx + (pw - ext.width) / 2.0, my + ph / 2.0)
            cr.show_text(msg)
        elif self._points:
            pts = sorted(self._points, key=lambda p: p[0])
            _, first_y = coord(pts[0][0], pts[0][1])
            _, last_y = coord(pts[-1][0], pts[-1][1])

            cr.move_to(mx, my + ph)
            cr.line_to(mx, first_y)
            for t_val, p_val in pts:
                px, py = coord(t_val, p_val)
                cr.line_to(px, py)
            cr.line_to(mx + pw, last_y)
            cr.line_to(mx + pw, my + ph)
            cr.close_path()
            cr.set_source_rgba(*pal["accent_fill"])
            cr.fill()

            cr.set_source_rgba(*pal["accent"])
            cr.set_line_width(2.2)
            cr.move_to(mx, first_y)
            for t_val, p_val in pts:
                px, py = coord(t_val, p_val)
                cr.line_to(px, py)
            cr.line_to(mx + pw, last_y)
            cr.stroke()

            for t_val, p_val in pts:
                px, py = coord(t_val, p_val)
                cr.set_source_rgba(*pal["accent"])
                cr.arc(px, py, 4.2, 0, 2 * math.pi)
                cr.fill()
                cr.set_source_rgba(*pal["point_center"])
                cr.arc(px, py, 2.0, 0, 2 * math.pi)
                cr.fill()

        if self._current_temp is not None and self._current_pct is not None:
            ox, oy = coord(self._current_temp, self._current_pct)
            cr.set_source_rgba(*pal["marker"])
            cr.arc(ox, oy, 5.0, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(*pal["point_center"])
            cr.arc(ox, oy, 2.0, 0, 2 * math.pi)
            cr.fill()


class TelemetryChart(Gtk.DrawingArea):
    """Rolling 60-second temperature and fan speed chart."""

    def __init__(self):
        super().__init__()
        self.set_content_height(240)
        self.set_hexpand(True)
        self.add_css_class("chart-frame")
        self._history: List[Dict[str, Any]] = []
        self._min_rpm: int = 790
        self._max_rpm: int = 1900
        self.set_draw_func(self._draw)

    def update_data(self, history: List[Dict[str, Any]], min_rpm: int, max_rpm: int) -> None:
        self._history = list(history)
        self._min_rpm = min_rpm
        self._max_rpm = max_rpm
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        if width <= 20 or height <= 20:
            return

        pal = _palette()
        cr.set_source_rgba(*pal["bg"])
        cr.rectangle(0, 0, width, height)
        cr.fill()

        mx, my, mr, mb = 48.0, 18.0, 22.0, 32.0
        pw = max(10.0, width - mx - mr)
        ph = max(10.0, height - my - mb)

        cr.set_line_width(1.0)
        cr.set_font_size(10.0)

        for temp in (30, 50, 70, 90):
            y = my + ph - ((temp - 20.0) / 80.0) * ph
            cr.set_source_rgba(*pal["grid"])
            cr.move_to(mx, y)
            cr.line_to(mx + pw, y)
            cr.stroke()

            cr.set_source_rgba(*pal["text"])
            cr.move_to(10, y + 3.5)
            cr.show_text(f"{temp}°C")

        for sec, label in ((-60, "-60s"), (-45, "-45s"), (-30, "-30s"), (-15, "-15s"), (0, "Now")):
            x = mx + ((sec + 60.0) / 60.0) * pw
            cr.set_source_rgba(*pal["grid"])
            cr.move_to(x, my)
            cr.line_to(x, my + ph)
            cr.stroke()

            cr.set_source_rgba(*pal["text"])
            cr.move_to(x - 10, my + ph + 18)
            cr.show_text(label)

        n = len(self._history)
        if n < 2:
            return

        def x_at(idx: int) -> float:
            return mx + (idx / max(1, n - 1)) * pw

        def y_temp(val: float) -> float:
            norm = max(0.0, min(1.0, (val - 20.0) / 80.0))
            return my + ph - norm * ph

        def y_rpm(val: float) -> float:
            norm = rpm_to_percent(val, self._min_rpm, self._max_rpm) / 100.0
            return my + ph - norm * ph

        def plot_series(key: str, color: Tuple[float, float, float, float], width_px: float, dashed: bool = False, is_rpm: bool = False) -> None:
            pts: List[Tuple[float, float]] = []
            for idx, sample in enumerate(self._history):
                raw = sample.get(key)
                if raw is None:
                    continue
                val = float(raw)
                if not is_rpm and val <= 0.0:
                    continue
                pts.append((x_at(idx), y_rpm(val) if is_rpm else y_temp(val)))
            if len(pts) < 2:
                return
            cr.save()
            cr.set_source_rgba(*color)
            cr.set_line_width(width_px)
            if dashed:
                cr.set_dash([5.0, 4.0])
            cr.move_to(pts[0][0], pts[0][1])
            for px, py in pts[1:]:
                cr.line_to(px, py)
            cr.stroke()
            cr.restore()

        plot_series("rpm", pal["rpm"], 1.8, dashed=True, is_rpm=True)
        plot_series("gpu2", pal["gpu2"], 2.0)
        plot_series("gpu1", pal["gpu1"], 2.0)
        plot_series("cpu", pal["cpu"], 2.4)
