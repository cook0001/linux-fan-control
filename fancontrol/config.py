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

"""Configuration persistence and legacy RPM-to-percent migration."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .curves import VALID_PROFILES

CONFIG_VERSION = 2
LEGACY_MIN_RPM = 790
LEGACY_MAX_RPM = 1900

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": CONFIG_VERSION,
    "active_profile": "balanced",
    "sensor_source": "max",
    "tuning": {
        "hysteresis_deadband": 2.0,
        "step_down_rate": 3.0,
        "smoothing_window_sec": 2,
    },
    "alerts": {
        "enabled": True,
        "crit_temp_threshold": 84.0,
        "fan_stall_rpm": 250,
    },
    "power": {
        "battery_auto_profile_enabled": False,
        "battery_profile": "quiet",
    },
    "custom_curve": [
        [40.0, 5.0],
        [55.0, 19.0],
        [65.0, 42.0],
        [75.0, 73.0],
        [82.0, 100.0],
    ],
}


def default_system_config_path() -> str:
    if sys.platform == "darwin":
        return "/Library/Application Support/FanControl/config.json"
    return "/etc/linux-fan-control/config.json"


def default_user_config_path() -> str:
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/FanControl/config.json")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(xdg, "linux-fan-control", "config.json")


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def migrate_config_data(
    raw: Dict[str, Any],
    min_rpm: int = LEGACY_MIN_RPM,
    max_rpm: int = LEGACY_MAX_RPM,
) -> tuple[Dict[str, Any], bool]:
    """Merge loaded config onto a deep copy of defaults and migrate v1 RPM configs."""
    merged = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return merged, False

    migrated = False
    version = raw.get("version", 1)

    for key in ("active_profile", "sensor_source"):
        if isinstance(raw.get(key), str):
            merged[key] = raw[key]

    if isinstance(raw.get("tuning"), dict):
        for k, v in raw["tuning"].items():
            if k in merged["tuning"] and isinstance(v, (int, float)):
                merged["tuning"][k] = v

    if isinstance(raw.get("alerts"), dict):
        for k, v in raw["alerts"].items():
            if k in merged["alerts"]:
                merged["alerts"][k] = v

    if isinstance(raw.get("power"), dict):
        power_raw = raw["power"]
        if "battery_auto_profile_enabled" in power_raw:
            merged["power"]["battery_auto_profile_enabled"] = bool(power_raw["battery_auto_profile_enabled"])
        if isinstance(power_raw.get("battery_profile"), str) and power_raw["battery_profile"] in VALID_PROFILES:
            merged["power"]["battery_profile"] = power_raw["battery_profile"]

    if isinstance(raw.get("custom_curve"), list) and raw["custom_curve"]:
        span = max(1, max_rpm - min_rpm)
        points: List[List[float]] = []
        looks_like_rpm = version < CONFIG_VERSION and any(
            (p[1] > 100.0 if isinstance(p, (list, tuple)) and len(p) >= 2 else False)
            or (isinstance(p, dict) and float(p.get("rpm", 0)) > 100.0)
            for p in raw["custom_curve"]
        )
        for pt in raw["custom_curve"]:
            temp: Optional[float] = None
            val: Optional[float] = None
            is_rpm_dict = False
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                temp, val = float(pt[0]), float(pt[1])
            elif isinstance(pt, dict):
                if "temp" in pt and "percent" in pt:
                    temp, val = float(pt["temp"]), float(pt["percent"])
                elif "temp" in pt and "rpm" in pt:
                    temp, val = float(pt["temp"]), float(pt["rpm"])
                    is_rpm_dict = True
            if temp is None or val is None:
                continue
            if looks_like_rpm or is_rpm_dict or val > 100.0:
                pct = round(_clamp((val - min_rpm) / span * 100.0, 0.0, 100.0), 1)
                migrated = True
            else:
                pct = round(_clamp(val, 0.0, 100.0), 1)
            points.append([round(_clamp(temp, 0.0, 110.0), 1), pct])
        if points:
            points.sort(key=lambda pair: pair[0])
            merged["custom_curve"] = points

    if version < CONFIG_VERSION:
        step = float(merged["tuning"].get("step_down_rate", 3.0))
        if step > 25.0:
            span = max(1, max_rpm - min_rpm)
            merged["tuning"]["step_down_rate"] = round(
                _clamp((step / span) * 100.0, 0.5, 25.0), 1
            )
            migrated = True
        merged["version"] = CONFIG_VERSION
        migrated = True

    return merged, migrated


class ConfigManager:
    """Loads and atomically persists daemon/user configuration."""

    def __init__(
        self,
        config_path: Optional[str] = None,
        min_rpm: int = LEGACY_MIN_RPM,
        max_rpm: int = LEGACY_MAX_RPM,
    ):
        self._min_rpm = min_rpm
        self._max_rpm = max_rpm
        self.config_path = config_path or self._determine_path()
        self.config: Dict[str, Any] = self.load()

    def _determine_path(self) -> str:
        env_path = os.environ.get("FANCONTROL_CONFIG")
        if env_path:
            return env_path
        if os.geteuid() == 0:
            return default_system_config_path()
        sys_path = default_system_config_path()
        if os.path.exists(sys_path) and os.access(sys_path, os.R_OK):
            return sys_path
        return default_user_config_path()

    def load(self) -> Dict[str, Any]:
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                merged, migrated = migrate_config_data(data, self._min_rpm, self._max_rpm)
                if migrated and os.access(os.path.dirname(self.config_path) or ".", os.W_OK):
                    self.config = merged
                    self.save()
                return merged
            except Exception as e:
                print(f"[Config] Error loading {self.config_path}: {e}", file=sys.stderr)
        return copy.deepcopy(DEFAULT_CONFIG)

    def save(self, new_config: Optional[Dict[str, Any]] = None) -> bool:
        if new_config is not None:
            self.config = copy.deepcopy(new_config)
        self.config["version"] = CONFIG_VERSION
        try:
            target_dir = os.path.dirname(self.config_path) or "."
            Path(target_dir).mkdir(parents=True, exist_ok=True)
            temp_path = f"{self.config_path}.tmp.{os.getpid()}"
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(temp_path, 0o644)
            os.replace(temp_path, self.config_path)
            return True
        except OSError as e:
            print(f"[Config] Error saving {self.config_path}: {e}", file=sys.stderr)
            return False

    def get(self, key: str, default: Any = None) -> Any:
        val = self.config.get(key, default)
        if isinstance(val, (dict, list)):
            return copy.deepcopy(val)
        return val

    def set(self, key: str, value: Any, auto_save: bool = True) -> bool:
        self.config[key] = copy.deepcopy(value)
        if auto_save:
            return self.save()
        return True
