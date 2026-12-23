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

"""Normalized fan curve interpolation, smoothing, hysteresis, and safety clamp engine."""

from __future__ import annotations

import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

VALID_PROFILES = ("firmware", "quiet", "balanced", "performance", "maximum", "custom")

# Built-in profiles store (temperature_c, effort_percent) pairs mapped dynamically
# to each fan's hardware min/max RPM or PWM bounds.
DEFAULT_PROFILES: Dict[str, List[Tuple[float, float]]] = {
    "quiet": [
        (40.0, 0.0),
        (58.0, 5.0),
        (68.0, 28.0),
        (78.0, 64.0),
        (85.0, 100.0),
    ],
    "balanced": [
        (40.0, 5.0),
        (55.0, 19.0),
        (65.0, 42.0),
        (75.0, 73.0),
        (82.0, 100.0),
    ],
    "performance": [
        (35.0, 28.0),
        (50.0, 50.0),
        (62.0, 73.0),
        (72.0, 95.0),
        (80.0, 100.0),
    ],
    "maximum": [
        (0.0, 100.0),
        (100.0, 100.0),
    ],
}


def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def interpolate_curve(temp: float, points: List[Tuple[float, float]]) -> float:
    """Pure piecewise-linear interpolation returning effort percentage in [0, 100]."""
    if not points:
        return 0.0
    if temp <= points[0][0]:
        return clamp(points[0][1], 0.0, 100.0)
    if temp >= points[-1][0]:
        return clamp(points[-1][1], 0.0, 100.0)

    for i in range(len(points) - 1):
        t1, p1 = points[i]
        t2, p2 = points[i + 1]
        if t1 <= temp <= t2:
            if t2 == t1:
                return clamp(p2, 0.0, 100.0)
            factor = (temp - t1) / (t2 - t1)
            return clamp(p1 + factor * (p2 - p1), 0.0, 100.0)
    return clamp(points[-1][1], 0.0, 100.0)


def percent_to_rpm(percent: float, min_rpm: int, max_rpm: int) -> int:
    pct = clamp(percent, 0.0, 100.0)
    if max_rpm <= min_rpm:
        return min_rpm
    return int(round(min_rpm + (pct / 100.0) * (max_rpm - min_rpm)))


def rpm_to_percent(rpm: float, min_rpm: int, max_rpm: int) -> float:
    if max_rpm <= min_rpm:
        return 0.0
    return clamp(((rpm - min_rpm) / (max_rpm - min_rpm)) * 100.0, 0.0, 100.0)


class FanCurveManager:
    """Stateful curve evaluator called once per control tick."""

    def __init__(
        self,
        custom_points: Optional[List[Any]] = None,
        hysteresis_deadband: float = 2.0,
        step_down_rate: float = 3.0,
        smoothing_window_sec: int = 2,
        critical_temp: float = 84.0,
    ):
        self.active_profile: str = "balanced"
        self.custom_points: List[Tuple[float, float]] = list(DEFAULT_PROFILES["balanced"])
        if custom_points:
            self.set_custom_points(custom_points, activate=False)

        self.hysteresis_deadband: float = clamp(float(hysteresis_deadband), 0.0, 20.0)
        self.step_down_rate: float = clamp(float(step_down_rate), 0.1, 100.0)
        self.smoothing_window_sec: int = max(1, int(smoothing_window_sec))
        self.critical_temp_threshold: float = clamp(float(critical_temp), 50.0, 110.0)

        self.last_target_pct: Optional[float] = None
        self.last_peak_temp: Optional[float] = None
        self.last_eval_time: Optional[float] = None
        self.emergency_active: bool = False
        self.temp_history: Deque[Tuple[float, float]] = deque()

    def reset_state(self) -> None:
        self.last_target_pct = None
        self.last_peak_temp = None
        self.last_eval_time = None
        self.emergency_active = False

    def reset_for_wake(self) -> None:
        self.reset_state()
        self.temp_history.clear()

    def update_tuning(self, tuning: Dict[str, Any]) -> None:
        if "hysteresis_deadband" in tuning:
            self.hysteresis_deadband = clamp(float(tuning["hysteresis_deadband"]), 0.0, 20.0)
        if "step_down_rate" in tuning:
            self.step_down_rate = clamp(float(tuning["step_down_rate"]), 0.1, 100.0)
        if "smoothing_window_sec" in tuning:
            self.smoothing_window_sec = max(1, int(tuning["smoothing_window_sec"]))
        if "critical_temp" in tuning:
            self.critical_temp_threshold = clamp(float(tuning["critical_temp"]), 50.0, 110.0)

    def get_profile_curve(self, profile_name: str) -> List[Tuple[float, float]]:
        if profile_name == "custom":
            return list(self.custom_points)
        if profile_name == "firmware":
            return []
        return list(DEFAULT_PROFILES.get(profile_name, DEFAULT_PROFILES["balanced"]))

    def set_profile(self, profile_name: str) -> bool:
        if profile_name not in VALID_PROFILES:
            return False
        self.active_profile = profile_name
        self.reset_state()
        return True

    def set_custom_points(self, points: List[Any], activate: bool = True) -> bool:
        converted: List[Tuple[float, float]] = []
        for p in points:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                t, pct = float(p[0]), float(p[1])
            elif isinstance(p, dict) and "temp" in p and "percent" in p:
                t, pct = float(p["temp"]), float(p["percent"])
            else:
                continue
            converted.append((round(clamp(t, 0.0, 110.0), 1), round(clamp(pct, 0.0, 100.0), 1)))

        if len(converted) < 2:
            return False

        converted.sort(key=lambda x: x[0])
        self.custom_points = converted
        if activate:
            self.active_profile = "custom"
            self.reset_state()
        return True

    def _record_temp(self, current_temp: float, now: float) -> float:
        self.temp_history.append((now, current_temp))
        cutoff = now - float(self.smoothing_window_sec)
        while len(self.temp_history) > 1 and self.temp_history[0][0] < cutoff:
            self.temp_history.popleft()
        return sum(val for _, val in self.temp_history) / len(self.temp_history)

    def evaluate(self, current_temp: float, now: Optional[float] = None) -> Optional[float]:
        """Advance control state once and return target effort (0..100) or None for firmware."""
        ts = time.monotonic() if now is None else float(now)
        avg_temp = self._record_temp(current_temp, ts)

        if current_temp >= self.critical_temp_threshold:
            self.emergency_active = True
            self.last_target_pct = 100.0
            self.last_peak_temp = current_temp
            self.last_eval_time = ts
            return 100.0

        self.emergency_active = False

        if self.active_profile == "firmware":
            self.last_target_pct = None
            self.last_peak_temp = None
            self.last_eval_time = ts
            return None

        if self.last_peak_temp is not None and current_temp > self.last_peak_temp:
            effective_temp = max(current_temp, avg_temp)
        else:
            effective_temp = avg_temp

        points = self.get_profile_curve(self.active_profile)
        raw_pct = interpolate_curve(effective_temp, points)

        dt = 1.0 if self.last_eval_time is None else max(0.0, ts - self.last_eval_time)

        if self.last_target_pct is None or self.last_peak_temp is None:
            target_pct = raw_pct
            self.last_peak_temp = effective_temp
        elif raw_pct < self.last_target_pct:
            if effective_temp > (self.last_peak_temp - self.hysteresis_deadband):
                target_pct = self.last_target_pct
            else:
                max_drop = self.step_down_rate * dt
                target_pct = max(raw_pct, self.last_target_pct - max_drop)
                if target_pct <= raw_pct:
                    self.last_peak_temp = effective_temp
        else:
            target_pct = raw_pct
            if raw_pct > self.last_target_pct:
                self.last_peak_temp = effective_temp
            else:
                self.last_peak_temp = max(self.last_peak_temp, effective_temp)

        target_pct = round(clamp(target_pct, 0.0, 100.0), 2)
        self.last_target_pct = target_pct
        self.last_eval_time = ts
        return target_pct

    def preview_percent(self, temp: float, profile_name: Optional[str] = None) -> float:
        """Stateless lookup for UI plotting without mutating hysteresis or history."""
        name = profile_name or self.active_profile
        if name == "firmware":
            return 0.0
        return interpolate_curve(temp, self.get_profile_curve(name))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "active_profile": self.active_profile,
            "tuning": {
                "hysteresis_deadband": self.hysteresis_deadband,
                "step_down_rate": self.step_down_rate,
                "smoothing_window_sec": self.smoothing_window_sec,
                "critical_temp": self.critical_temp_threshold,
            },
            "profiles": {
                k: [{"temp": p[0], "percent": p[1]} for p in v]
                for k, v in DEFAULT_PROFILES.items()
            },
            "custom_points": [
                {"temp": p[0], "percent": p[1]} for p in self.custom_points
            ],
        }
