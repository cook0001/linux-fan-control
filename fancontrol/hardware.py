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

"""Linux sysfs hardware discovery, telemetry reads, and fan control."""

from __future__ import annotations

import glob
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from .curves import clamp, percent_to_rpm, rpm_to_percent

CONFLICTING_LINUX_SERVICES = (
    "mbpfan.service",
    "macfanctl.service",
    "fancontrol.service",
    "thinkfan.service",
    "coolercontrol.service",
)


class HardwareManager:
    """Interfaces with Linux sysfs (/sys/class/hwmon and /sys/devices/platform/applesmc.*)."""

    def __init__(self, sysfs_root: str = "/sys"):
        self.sysfs_root = sysfs_root
        self.applesmc_path: Optional[str] = None
        self.hwmon_paths: List[str] = []
        self.fans: List[Dict[str, Any]] = []
        self._temp_sensors: List[Dict[str, Any]] = []
        self._control_temp_sensors: List[Dict[str, Any]] = []
        self._machine_model: str = self._read_machine_model()
        self._last_fan_write: Dict[str, Tuple[bool, Optional[int], float]] = {}
        self._write_verify_interval: float = 15.0
        self._conflicts_cache: List[str] = []
        self._conflicts_checked_at: float = 0.0
        self._conflicts_ttl: float = 60.0
        self.rescan_hardware()

    def rescan_hardware(self) -> None:
        self.applesmc_path = self._find_applesmc()
        self.hwmon_paths = sorted(
            glob.glob(os.path.join(self.sysfs_root, "class", "hwmon", "hwmon*"))
        )
        self._scan_fans()
        self._scan_temp_sensors()
        self.invalidate_write_cache()

    def invalidate_write_cache(self) -> None:
        self._last_fan_write.clear()

    def _find_applesmc(self) -> Optional[str]:
        candidates = sorted(
            glob.glob(os.path.join(self.sysfs_root, "devices", "platform", "applesmc.*"))
        )
        for path in candidates:
            if os.path.isdir(path):
                return path
        return None

    def _read_file(self, path: str) -> Optional[str]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return None

    def _read_int(self, path: str) -> Optional[int]:
        val = self._read_file(path)
        if val is not None:
            try:
                return int(val)
            except ValueError:
                return None
        return None

    def _write_file(self, path: str, value: str) -> bool:
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"{value.strip()}\n")
                f.flush()
            return True
        except OSError:
            return False

    def _fan_is_writable(self, fan: Dict[str, Any]) -> bool:
        out_path = fan.get("output_path")
        if not out_path or not os.access(out_path, os.W_OK):
            return False
        manual_path = fan.get("manual_path")
        if manual_path and not os.access(manual_path, os.W_OK):
            return False
        return True

    def _scan_fans(self) -> None:
        self.fans = []

        if self.applesmc_path:
            fan_inputs = sorted(glob.glob(os.path.join(self.applesmc_path, "fan*_input")))
            for inp in fan_inputs:
                base = inp[:-6]
                idx_str = os.path.basename(base).replace("fan", "")
                idx = int(idx_str) if idx_str.isdigit() else 1

                label = self._read_file(f"{base}_label") or f"Fan {idx}"
                min_rpm_raw = self._read_int(f"{base}_min")
                max_rpm_raw = self._read_int(f"{base}_max")
                min_rpm = min_rpm_raw if min_rpm_raw is not None and min_rpm_raw >= 0 else 790
                max_rpm = max_rpm_raw if max_rpm_raw is not None and max_rpm_raw > min_rpm else 1900

                output_path = f"{base}_output"
                manual_path = f"{base}_manual"
                fan = {
                    "id": f"applesmc_fan{idx}",
                    "index": idx,
                    "driver": "applesmc",
                    "label": label.strip() or f"Fan {idx}",
                    "input_path": inp,
                    "output_path": output_path,
                    "manual_path": manual_path if os.path.exists(manual_path) else None,
                    "min_rpm": min_rpm,
                    "max_rpm": max_rpm,
                }
                fan["can_write"] = self._fan_is_writable(fan)
                self.fans.append(fan)

        for hw in self.hwmon_paths:
            name = self._read_file(os.path.join(hw, "name")) or os.path.basename(hw)
            if "applesmc" in name.lower():
                continue

            pwm_files = sorted(
                glob.glob(os.path.join(hw, "pwm[0-9]"))
                + glob.glob(os.path.join(hw, "pwm[0-9][0-9]"))
            )
            for pwm in pwm_files:
                idx = os.path.basename(pwm).replace("pwm", "")
                fan_input = os.path.join(hw, f"fan{idx}_input")
                enable_file = f"{pwm}_enable"

                label = self._read_file(os.path.join(hw, f"fan{idx}_label")) or f"{name} Fan {idx}"
                min_rpm_raw = self._read_int(os.path.join(hw, f"fan{idx}_min"))
                max_rpm_raw = self._read_int(os.path.join(hw, f"fan{idx}_max"))
                min_pwm_raw = self._read_int(os.path.join(hw, f"pwm{idx}_min"))
                max_pwm_raw = self._read_int(os.path.join(hw, f"pwm{idx}_max"))

                min_rpm = min_rpm_raw if min_rpm_raw is not None and min_rpm_raw >= 0 else 0
                max_rpm = max_rpm_raw if max_rpm_raw is not None and max_rpm_raw > min_rpm else 2500
                min_pwm = min_pwm_raw if min_pwm_raw is not None and min_pwm_raw >= 0 else 0
                max_pwm = max_pwm_raw if max_pwm_raw is not None and max_pwm_raw > min_pwm else 255

                fan = {
                    "id": f"{os.path.basename(hw)}_pwm{idx}",
                    "index": int(idx) if idx.isdigit() else 1,
                    "driver": "hwmon_pwm",
                    "chip": name,
                    "label": label.strip() or f"{name} Fan {idx}",
                    "input_path": fan_input if os.path.exists(fan_input) else None,
                    "output_path": pwm,
                    "manual_path": enable_file if os.path.exists(enable_file) else None,
                    "min_rpm": min_rpm,
                    "max_rpm": max_rpm,
                    "min_pwm": min_pwm,
                    "max_pwm": max_pwm,
                }
                fan["can_write"] = self._fan_is_writable(fan)
                self.fans.append(fan)

    def _scan_temp_sensors(self) -> None:
        self._temp_sensors = []
        self._control_temp_sensors = []

        for hw in self.hwmon_paths:
            chip_name = self._read_file(os.path.join(hw, "name")) or "unknown"
            chip_lower = chip_name.lower()
            hw_base = os.path.basename(hw)
            power_status_path = os.path.join(hw, "device", "power", "runtime_status")
            has_power_status = os.path.exists(power_status_path)

            temp_inputs = sorted(glob.glob(os.path.join(hw, "temp*_input")))
            for t_in in temp_inputs:
                base = t_in[:-6]
                sensor_id = f"{hw_base}_{os.path.basename(base)}"
                label = self._read_file(f"{base}_label") or os.path.basename(base)
                label_lower = label.lower()
                crit_raw = self._read_int(f"{base}_crit")
                crit_c = round(crit_raw / 1000.0, 1) if crit_raw is not None and crit_raw > 0 else None

                if any(k in chip_lower for k in ("coretemp", "k10temp", "zenpower", "cpu_thermal")):
                    if any(k in label_lower for k in ("package", "tctl", "tdie")):
                        role = "cpu_pkg"
                    else:
                        role = "cpu_core"
                elif any(k in chip_lower for k in ("amdgpu", "nouveau", "nvidia", "i915", "xe")):
                    if "edge" in label_lower or "junction" in label_lower or label_lower.startswith("temp"):
                        role = "gpu"
                    else:
                        role = "other"
                else:
                    role = "other"

                desc = {
                    "id": sensor_id,
                    "chip": chip_name,
                    "label": label,
                    "input_path": t_in,
                    "crit": crit_c,
                    "role": role,
                    "power_status_path": power_status_path if has_power_status else None,
                }
                self._temp_sensors.append(desc)
                if role in ("cpu_pkg", "cpu_core", "gpu"):
                    self._control_temp_sensors.append(desc)

        if not self._control_temp_sensors and self._temp_sensors:
            self._control_temp_sensors.append(self._temp_sensors[0])

    def _read_machine_model(self) -> str:
        vendor = self._read_file(os.path.join(self.sysfs_root, "class", "dmi", "id", "sys_vendor")) or ""
        product = self._read_file(os.path.join(self.sysfs_root, "class", "dmi", "id", "product_name")) or ""
        if vendor and product:
            return f"{vendor} {product}"
        return product or vendor or ("macOS Host" if sys.platform == "darwin" else "Linux Host")

    def get_machine_model(self) -> str:
        return self._machine_model

    def get_fan_statuses(self) -> List[Dict[str, Any]]:
        statuses: List[Dict[str, Any]] = []
        for fan in self.fans:
            fan["can_write"] = self._fan_is_writable(fan)
            rpm = self._read_int(fan["input_path"]) if fan.get("input_path") else None
            raw_target = self._read_int(fan["output_path"]) if fan.get("output_path") else None
            manual = False
            if fan.get("manual_path"):
                manual_val = self._read_int(fan["manual_path"])
                manual = manual_val == 1

            min_rpm = fan["min_rpm"]
            max_rpm = fan["max_rpm"]

            if fan["driver"] == "hwmon_pwm":
                min_pwm = fan.get("min_pwm", 0)
                max_pwm = fan.get("max_pwm", 255)
                if raw_target is not None and max_pwm > min_pwm:
                    target_pct = clamp((raw_target - min_pwm) / (max_pwm - min_pwm) * 100.0, 0.0, 100.0)
                    target_rpm: Optional[int] = percent_to_rpm(target_pct, min_rpm, max_rpm)
                else:
                    target_pct = 0.0
                    target_rpm = None

                if rpm is not None and max_rpm > min_rpm:
                    pct = round(rpm_to_percent(rpm, min_rpm, max_rpm), 1)
                else:
                    pct = round(target_pct, 1)
            else:
                target_rpm = raw_target
                if rpm is not None and max_rpm > min_rpm:
                    pct = round(rpm_to_percent(rpm, min_rpm, max_rpm), 1)
                elif target_rpm is not None and max_rpm > min_rpm:
                    pct = round(rpm_to_percent(target_rpm, min_rpm, max_rpm), 1)
                else:
                    pct = 0.0

            statuses.append(
                {
                    "id": fan["id"],
                    "label": fan["label"],
                    "driver": fan["driver"],
                    "current_rpm": rpm,
                    "target_rpm": target_rpm,
                    "raw_target": raw_target,
                    "min_rpm": min_rpm,
                    "max_rpm": max_rpm,
                    "percent": pct,
                    "manual_mode": manual,
                    "can_write": fan["can_write"],
                }
            )
        return statuses

    def get_temperatures(self, source: str = "max", include_all_sensors: bool = True) -> Dict[str, Any]:
        sensors: List[Dict[str, Any]] = []
        cpu_package_temp: Optional[float] = None
        cpu_label = "CPU"
        cpu_core_temps: List[float] = []
        gpu_temps: List[Dict[str, Any]] = []
        first_valid: Optional[Tuple[float, str, str]] = None
        runtime_status_cache: Dict[str, Optional[str]] = {}

        sensor_list = self._temp_sensors if include_all_sensors else self._control_temp_sensors
        for desc in sensor_list:
            pwr_path = desc.get("power_status_path")
            if pwr_path:
                if pwr_path not in runtime_status_cache:
                    runtime_status_cache[pwr_path] = self._read_file(pwr_path)
                if runtime_status_cache[pwr_path] == "suspended":
                    continue

            raw = self._read_int(desc["input_path"])
            if raw is None or raw <= 0 or raw > 150000:
                continue

            temp_c = round(raw / 1000.0, 1)
            chip_name = desc["chip"]
            label = desc["label"]
            role = desc["role"]

            if first_valid is None:
                first_valid = (temp_c, label, chip_name)

            if include_all_sensors:
                sensors.append(
                    {
                        "id": desc["id"],
                        "chip": chip_name,
                        "label": label,
                        "temp": temp_c,
                        "crit": desc["crit"],
                    }
                )

            if role == "cpu_pkg":
                cpu_package_temp = temp_c
                cpu_label = f"{label} ({chip_name})"
            elif role == "cpu_core":
                cpu_core_temps.append(temp_c)
            elif role == "gpu":
                gpu_temps.append(
                    {
                        "id": f"gpu{len(gpu_temps) + 1}",
                        "name": f"{chip_name} ({label})",
                        "temp": temp_c,
                    }
                )

        if cpu_package_temp is None:
            if cpu_core_temps:
                cpu_package_temp = max(cpu_core_temps)
                cpu_label = "CPU Peak Core"
            elif first_valid is not None:
                cpu_package_temp = first_valid[0]
                cpu_label = f"{first_valid[1]} ({first_valid[2]})"
            else:
                cpu_package_temp = 0.0
                cpu_label = "Unavailable"

        all_key_temps = ([cpu_package_temp] if cpu_package_temp > 0 else []) + [
            g["temp"] for g in gpu_temps
        ]

        if source == "cpu":
            control_temp = cpu_package_temp
        elif source.startswith("gpu") and source[3:].isdigit():
            idx = int(source[3:]) - 1
            if 0 <= idx < len(gpu_temps):
                control_temp = gpu_temps[idx]["temp"]
            else:
                control_temp = max(all_key_temps) if all_key_temps else cpu_package_temp
        elif source == "average" and all_key_temps:
            control_temp = round(sum(all_key_temps) / len(all_key_temps), 1)
        else:
            control_temp = max(all_key_temps) if all_key_temps else cpu_package_temp

        return {
            "control_temp": control_temp,
            "source": source,
            "cpu_temp": cpu_package_temp,
            "cpu_label": cpu_label,
            "cpu_cores": cpu_core_temps,
            "gpu_temps": gpu_temps,
            "sensors": sensors,
        }

    def get_sensor_sources(self, gpu_temps: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, str]]:
        sources = [
            {
                "id": "max",
                "name": "Peak Component",
                "desc": "Tracks the hottest detected CPU or GPU sensor",
            },
            {
                "id": "cpu",
                "name": "CPU Only",
                "desc": "Tracks the CPU package or peak core temperature",
            },
        ]
        gpus = gpu_temps or []
        for idx, gpu in enumerate(gpus, start=1):
            sources.append(
                {
                    "id": f"gpu{idx}",
                    "name": f"GPU {idx} ({gpu.get('name', 'GPU')})",
                    "desc": f"Tracks {gpu.get('name', f'GPU {idx}')} temperature",
                }
            )
        if gpus:
            sources.append(
                {
                    "id": "average",
                    "name": "Thermal Average",
                    "desc": "Averages detected CPU and GPU temperatures",
                }
            )
        return sources

    def _ensure_manual_mode(self, fan: Dict[str, Any], manual: bool) -> bool:
        manual_path = fan.get("manual_path")
        if not manual_path:
            return True
        desired = "1" if manual else ("0" if fan["driver"] == "applesmc" else "2")
        current = self._read_file(manual_path)
        if current == desired:
            return True
        return self._write_file(manual_path, desired)

    def _write_fan_target(self, fan: Dict[str, Any], target_val: int) -> bool:
        fan_id = fan["id"]
        now = time.monotonic()
        cached = self._last_fan_write.get(fan_id)
        if cached is not None and cached[0] and cached[1] == target_val:
            if (now - cached[2]) < self._write_verify_interval:
                return True
            manual_path = fan.get("manual_path")
            manual_ok = (manual_path is None) or (self._read_file(manual_path) == "1")
            out_ok = self._read_int(fan["output_path"]) == target_val
            if manual_ok and out_ok:
                self._last_fan_write[fan_id] = (True, target_val, now)
                return True

        if cached is None or not cached[0] or (now - cached[2]) >= self._write_verify_interval:
            if not self._ensure_manual_mode(fan, True):
                self._last_fan_write.pop(fan_id, None)
                return False

        if self._write_file(fan["output_path"], str(target_val)):
            self._last_fan_write[fan_id] = (True, target_val, now)
            return True
        self._last_fan_write.pop(fan_id, None)
        return False

    def set_fan_percent(self, fan_id: str, percent: float) -> bool:
        fan = next((f for f in self.fans if f["id"] == fan_id), None)
        if not fan:
            return False

        pct = clamp(float(percent), 0.0, 100.0)
        if fan["driver"] == "applesmc":
            rpm = percent_to_rpm(pct, fan["min_rpm"], fan["max_rpm"])
            return self._write_fan_target(fan, rpm)
        if fan["driver"] == "hwmon_pwm":
            min_pwm = fan.get("min_pwm", 0)
            max_pwm = fan.get("max_pwm", 255)
            pwm = int(round(min_pwm + (pct / 100.0) * (max_pwm - min_pwm)))
            return self._write_fan_target(fan, int(clamp(pwm, min_pwm, max_pwm)))
        return False

    def set_fan_rpm(self, fan_id: str, rpm: int) -> bool:
        fan = next((f for f in self.fans if f["id"] == fan_id), None)
        if not fan:
            return False
        if fan["driver"] == "applesmc":
            clamped = int(clamp(rpm, fan["min_rpm"], fan["max_rpm"]))
            return self._write_fan_target(fan, clamped)
        pct = rpm_to_percent(rpm, fan["min_rpm"], fan["max_rpm"])
        return self.set_fan_percent(fan_id, pct)

    def set_fan_firmware_auto(self, fan_id: str) -> bool:
        fan = next((f for f in self.fans if f["id"] == fan_id), None)
        if not fan:
            return False
        now = time.monotonic()
        cached = self._last_fan_write.get(fan_id)
        if cached is not None and not cached[0] and (now - cached[2]) < self._write_verify_interval:
            return True
        if self._ensure_manual_mode(fan, False):
            self._last_fan_write[fan_id] = (False, None, now)
            return True
        self._last_fan_write.pop(fan_id, None)
        return False

    def restore_failsafe(self) -> None:
        now = time.monotonic()
        self._last_fan_write.clear()
        for fan in self.fans:
            if self._ensure_manual_mode(fan, False):
                self._last_fan_write[fan["id"]] = (False, None, now)

    def check_conflicting_services(self, force: bool = False) -> List[str]:
        if sys.platform != "linux":
            return []
        now = time.monotonic()
        if not force and (now - self._conflicts_checked_at) < self._conflicts_ttl:
            return list(self._conflicts_cache)
        self._conflicts_checked_at = now
        conflicts: List[str] = []
        try:
            res = subprocess.run(
                ["systemctl", "is-active", *CONFLICTING_LINUX_SERVICES],
                capture_output=True,
                text=True,
                check=False,
                timeout=2.0,
            )
            lines = res.stdout.splitlines()
            for service, state in zip(CONFLICTING_LINUX_SERVICES, lines):
                if state.strip() == "active":
                    conflicts.append(service)
        except (OSError, subprocess.SubprocessError):
            pass
        self._conflicts_cache = conflicts
        return list(conflicts)
