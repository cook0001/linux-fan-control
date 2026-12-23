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

"""Background daemon managing hardware control, IPC authorization, telemetry, and alerts."""

from __future__ import annotations

import grp
import json
import os
import pwd
import select
import signal
import socket
import struct
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from .config import ConfigManager
from .curves import VALID_PROFILES, FanCurveManager, clamp, percent_to_rpm, rpm_to_percent
from .hardware import HardwareManager
from .power import SystemSleepMonitor, read_power_source

MAX_IPC_BYTES = 65536
READ_ONLY_ACTIONS = frozenset({"status", "summary", "get_history"})
LINUX_ALLOWED_GROUPS = ("fancontrol", "sudo", "wheel", "adm")
MACOS_ALLOWED_GROUPS = ("admin", "wheel")
AUTHORIZED_UIDS_FILE = "/etc/linux-fan-control/authorized_uids"


def default_socket_path() -> str:
    env_sock = os.environ.get("FANCONTROL_SOCKET")
    if env_sock:
        return env_sock
    if sys.platform == "darwin":
        if os.geteuid() == 0:
            return "/var/run/fancontrol/daemon.sock"
        return os.path.expanduser("~/Library/Caches/FanControl/daemon.sock")
    if os.geteuid() == 0:
        return "/run/linux-fan-control/daemon.sock"
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return os.path.join(runtime_dir, "linux-fan-control", "daemon.sock")
    return os.path.expanduser("~/.cache/linux-fan-control/daemon.sock")


def get_peer_uid(conn: socket.socket) -> Optional[int]:
    """Return peer effective UID using SO_PEERCRED (Linux) or LOCAL_PEERCRED (macOS)."""
    try:
        if sys.platform == "linux":
            so_peercred = getattr(socket, "SO_PEERCRED", 17)
            raw = conn.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
            return int(uid)
        if sys.platform == "darwin":
            # SOL_LOCAL = 0, LOCAL_PEERCRED = 1 -> struct xucred { u_int cr_version; uid_t cr_uid; ... }
            raw = conn.getsockopt(0, 1, 76)
            if len(raw) >= 8:
                _version, uid = struct.unpack("II", raw[:8])
                return int(uid)
    except OSError:
        return None
    return None


def _load_allowed_uids() -> Set[int]:
    uids: Set[int] = set()
    env_uids = os.environ.get("FANCONTROL_ALLOWED_UIDS", "")
    for token in env_uids.replace(",", " ").split():
        if token.isdigit():
            uids.add(int(token))
    if sys.platform == "linux" and os.path.exists(AUTHORIZED_UIDS_FILE):
        try:
            with open(AUTHORIZED_UIDS_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    token = line.strip()
                    if token.isdigit():
                        uids.add(int(token))
        except OSError:
            pass
    return uids


def is_uid_authorized(peer_uid: Optional[int], daemon_uid: int) -> bool:
    if peer_uid is None:
        return False
    if peer_uid == 0 or peer_uid == daemon_uid:
        return True
    if peer_uid in _load_allowed_uids():
        return True

    try:
        pw = pwd.getpwuid(peer_uid)
    except KeyError:
        return False

    username = pw.pw_name
    primary_gid = pw.pw_gid
    allowed_groups = MACOS_ALLOWED_GROUPS if sys.platform == "darwin" else LINUX_ALLOWED_GROUPS
    for gname in allowed_groups:
        try:
            gr = grp.getgrnam(gname)
            if primary_gid == gr.gr_gid or username in gr.gr_mem:
                return True
        except KeyError:
            continue
    return False


class FanDaemon:
    def __init__(
        self,
        socket_path: Optional[str] = None,
        config_path: Optional[str] = None,
        hardware: Optional[HardwareManager] = None,
    ):
        self.hw = hardware or HardwareManager()
        primary_fan = self.hw.fans[0] if self.hw.fans else None
        min_rpm = primary_fan["min_rpm"] if primary_fan else 790
        max_rpm = primary_fan["max_rpm"] if primary_fan else 1900

        self.config_mgr = ConfigManager(config_path=config_path, min_rpm=min_rpm, max_rpm=max_rpm)
        self.config = self.config_mgr.config

        tuning = self.config.get("tuning", {})
        alerts_cfg = self.config.get("alerts", {})

        self.curves = FanCurveManager(
            custom_points=self.config.get("custom_curve"),
            hysteresis_deadband=tuning.get("hysteresis_deadband", 2.0),
            step_down_rate=tuning.get("step_down_rate", 3.0),
            smoothing_window_sec=tuning.get("smoothing_window_sec", 2),
            critical_temp=alerts_cfg.get("crit_temp_threshold", 84.0),
        )
        saved_profile = self.config.get("active_profile", "balanced")
        if not self.curves.set_profile(saved_profile):
            self.curves.set_profile("balanced")

        self.sensor_source: str = self.config.get("sensor_source", "max")
        # Manual overrides map fan_id -> normalized percent (0..100).
        self.manual_override: Dict[str, float] = {}

        self.history: Deque[Dict[str, Any]] = deque(maxlen=60)
        self.alerts_cfg: Dict[str, Any] = dict(alerts_cfg)
        self.power_cfg: Dict[str, Any] = dict(
            self.config.get("power", {"battery_auto_profile_enabled": False, "battery_profile": "quiet"})
        )
        self.ac_profile: str = self.curves.active_profile
        self.power_source: str = read_power_source(self.hw.sysfs_root)
        self.sleep_state: str = "awake"
        self._session_battery_override: bool = False
        self._last_power_check_at: float = 0.0
        self.active_alerts: List[Dict[str, Any]] = []
        self.last_crit_alert_time: float = 0.0
        self.last_stall_alert_time: float = 0.0
        self.last_fan_targets_rpm: Dict[str, int] = {}

        self._last_temps: Optional[Dict[str, Any]] = None
        self._prev_control_temp: Optional[float] = None
        self._last_all_sensors_temps: Optional[Dict[str, Any]] = None
        self._last_all_sensors_at: float = 0.0
        self._last_fans: List[Dict[str, Any]] = []
        self._last_full_status_at: float = 0.0
        self._needs_immediate_step: bool = False

        self.socket_path = socket_path or default_socket_path()
        self._running = False
        self.server_sock: Optional[socket.socket] = None
        self._wake_r: Optional[int] = None
        self._wake_w: Optional[int] = None
        self._sleep_monitor: Optional[SystemSleepMonitor] = None
        self._lock = threading.Lock()
        self._daemon_uid = os.geteuid()

        if self.power_cfg.get("battery_auto_profile_enabled") and self.power_source == "battery":
            self.curves.set_profile(str(self.power_cfg.get("battery_profile", "quiet")))

    @property
    def running(self) -> bool:
        return self._running

    @running.setter
    def running(self, value: bool) -> None:
        self._running = bool(value)
        if not self._running:
            self._wake_loop()

    def _wake_loop(self) -> None:
        fd = self._wake_w
        if fd is not None:
            try:
                os.write(fd, b"\x01")
            except OSError:
                pass

    def _auto_profile_active(self) -> bool:
        return bool(
            self.power_cfg.get("battery_auto_profile_enabled")
            and self.power_source == "battery"
            and not self._session_battery_override
            and not self.manual_override
        )

    def on_will_sleep(self) -> None:
        with self._lock:
            self.sleep_state = "sleeping"
            self.hw.restore_failsafe()
            self.hw.invalidate_write_cache()
        self._wake_loop()

    def on_did_wake(self) -> None:
        with self._lock:
            self.hw.rescan_hardware()
            self.hw.invalidate_write_cache()
            self.curves.reset_for_wake()
            self.power_source = read_power_source(self.hw.sysfs_root)
            self._last_power_check_at = time.monotonic()
            if (
                self.power_cfg.get("battery_auto_profile_enabled")
                and not self.manual_override
                and not self._session_battery_override
            ):
                target = (
                    str(self.power_cfg.get("battery_profile", "quiet"))
                    if self.power_source == "battery"
                    else self.ac_profile
                )
                self.curves.set_profile(target)
            self.sleep_state = "awake"
            self._needs_immediate_step = True
        self._wake_loop()

    def _refresh_power_source_locked(self, now: float) -> None:
        if (now - self._last_power_check_at) < 10.0:
            return
        self._last_power_check_at = now
        next_src = read_power_source(self.hw.sysfs_root)
        if next_src != self.power_source:
            self.power_source = next_src
            self._session_battery_override = False
            if self.power_cfg.get("battery_auto_profile_enabled") and not self.manual_override:
                target = (
                    str(self.power_cfg.get("battery_profile", "quiet"))
                    if next_src == "battery"
                    else self.ac_profile
                )
                self.curves.set_profile(target)
                self._needs_immediate_step = True

    def compute_control_interval(self, now: Optional[float] = None) -> float:
        ts = time.monotonic() if now is None else float(now)
        if self.sleep_state == "sleeping":
            return 30.0
        temp = float((self._last_temps or {}).get("control_temp", 0.0))
        delta = abs(temp - self._prev_control_temp) if self._prev_control_temp is not None else 99.0
        crit = float(self.alerts_cfg.get("crit_temp_threshold", 84.0))
        on_battery = self.power_source == "battery"
        if self.curves.emergency_active or temp >= (crit - 10.0) or delta >= 2.0:
            return 1.0
        if self._current_mode() == "firmware" and temp < (crit - 15.0):
            return 4.0 if on_battery else 3.0
        if temp < 58.0 and delta < 1.5:
            if on_battery:
                return 2.5
            return 1.0 if (ts - self._last_full_status_at) < 5.0 else 1.5
        return 1.5 if on_battery else 1.0

    def _setup_socket(self) -> None:
        sock_dir = os.path.dirname(self.socket_path)
        if sock_dir:
            Path(sock_dir).mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(sock_dir, 0o755 if self._daemon_uid == 0 else 0o700)
            except OSError:
                pass

        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass

        self.server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server_sock.bind(self.socket_path)
        try:
            # Root daemon allows local clients to connect for read-only status while
            # enforcing SO_PEERCRED / LOCAL_PEERCRED authorization on mutating actions.
            os.chmod(self.socket_path, 0o666 if self._daemon_uid == 0 else 0o600)
        except OSError:
            pass
        self.server_sock.listen(16)
        self.server_sock.setblocking(False)

    def _current_mode(self) -> str:
        if self.curves.emergency_active:
            return "emergency"
        if self.manual_override:
            return "manual"
        if self.curves.active_profile == "firmware":
            return "firmware"
        return "curve"

    def _handle_request(self, data: str, authorized: bool) -> str:
        try:
            req = json.loads(data)
            if not isinstance(req, dict):
                return json.dumps({"status": "error", "message": "Request must be a JSON object"})
            action = req.get("action")
            if not isinstance(action, str):
                return json.dumps({"status": "error", "message": "Missing action"})

            if action not in READ_ONLY_ACTIONS and not authorized:
                return json.dumps(
                    {
                        "status": "error",
                        "code": "unauthorized",
                        "message": "Permission denied: peer user is not authorized to change fan settings",
                    }
                )

            with self._lock:
                if action == "status":
                    include_sensors = bool(req.get("include_sensors", True))
                    include_history = bool(req.get("include_history", True))
                    include_conflicts = bool(req.get("include_conflicts", True))
                    data_obj = self._build_status(
                        authorized,
                        include_sensors=include_sensors,
                        include_history=include_history,
                        include_conflicts=include_conflicts,
                    )
                    return json.dumps({"status": "ok", "data": data_obj})

                if action == "summary":
                    return json.dumps({"status": "ok", "summary": self._build_summary(authorized)})

                if action == "get_history":
                    return json.dumps({"status": "ok", "history": list(self.history)})

                if action == "set_profile":
                    profile = req.get("profile")
                    if not isinstance(profile, str) or profile not in VALID_PROFILES:
                        return json.dumps({"status": "error", "message": f"Invalid profile: {profile}"})
                    self.curves.set_profile(profile)
                    self.manual_override.clear()
                    if self.power_cfg.get("battery_auto_profile_enabled") and self.power_source == "battery":
                        self._session_battery_override = True
                    else:
                        self.ac_profile = profile
                        self._session_battery_override = False
                        self.config_mgr.set("active_profile", profile)
                    self._control_step()
                    return json.dumps(
                        {
                            "status": "ok",
                            "active_profile": self.curves.active_profile,
                            "mode": self._current_mode(),
                        }
                    )

                if action == "set_sensor_source":
                    source = req.get("source")
                    if not isinstance(source, str) or not source:
                        return json.dumps({"status": "error", "message": "Invalid sensor source"})
                    self.sensor_source = source
                    self._last_all_sensors_temps = None
                    self.config_mgr.set("sensor_source", source)
                    self._control_step()
                    return json.dumps({"status": "ok", "sensor_source": self.sensor_source})

                if action == "set_custom_curve":
                    points = req.get("points")
                    if not isinstance(points, list) or not self.curves.set_custom_points(points):
                        return json.dumps(
                            {
                                "status": "error",
                                "message": "Custom curve requires at least two valid [temp, percent] points",
                            }
                        )
                    self.manual_override.clear()
                    saved_pts = [[t, p] for t, p in self.curves.custom_points]
                    if self.power_cfg.get("battery_auto_profile_enabled") and self.power_source == "battery":
                        self._session_battery_override = True
                        self.config_mgr.set("custom_curve", saved_pts, auto_save=True)
                    else:
                        self.ac_profile = "custom"
                        self._session_battery_override = False
                        self.config_mgr.set("custom_curve", saved_pts, auto_save=False)
                        self.config_mgr.set("active_profile", "custom", auto_save=True)
                    self._control_step()
                    return json.dumps({"status": "ok", "active_profile": "custom"})

                if action == "set_tuning":
                    tuning = req.get("tuning")
                    if not isinstance(tuning, dict):
                        return json.dumps({"status": "error", "message": "Invalid tuning payload"})
                    self.curves.update_tuning(tuning)
                    curr = {
                        "hysteresis_deadband": self.curves.hysteresis_deadband,
                        "step_down_rate": self.curves.step_down_rate,
                        "smoothing_window_sec": self.curves.smoothing_window_sec,
                    }
                    self.config_mgr.set("tuning", curr)
                    return json.dumps({"status": "ok", "tuning": curr})

                if action == "set_alerts":
                    alerts = req.get("alerts")
                    if not isinstance(alerts, dict):
                        return json.dumps({"status": "error", "message": "Invalid alerts payload"})
                    if "enabled" in alerts:
                        self.alerts_cfg["enabled"] = bool(alerts["enabled"])
                    if "crit_temp_threshold" in alerts:
                        val = clamp(float(alerts["crit_temp_threshold"]), 50.0, 110.0)
                        self.alerts_cfg["crit_temp_threshold"] = val
                        self.curves.critical_temp_threshold = val
                    if "fan_stall_rpm" in alerts:
                        self.alerts_cfg["fan_stall_rpm"] = int(clamp(float(alerts["fan_stall_rpm"]), 0.0, 5000.0))
                    self.config_mgr.set("alerts", self.alerts_cfg)
                    return json.dumps({"status": "ok", "alerts": self.alerts_cfg})

                if action == "set_power":
                    power = req.get("power")
                    if not isinstance(power, dict):
                        return json.dumps({"status": "error", "message": "Invalid power payload"})
                    if "battery_profile" in power:
                        bprof = power["battery_profile"]
                        if not isinstance(bprof, str) or bprof not in VALID_PROFILES:
                            return json.dumps({"status": "error", "message": f"Invalid battery profile: {bprof}"})
                        self.power_cfg["battery_profile"] = bprof
                    if "battery_auto_profile_enabled" in power:
                        self.power_cfg["battery_auto_profile_enabled"] = bool(power["battery_auto_profile_enabled"])
                    self.config_mgr.set("active_profile", self.ac_profile, auto_save=False)
                    self.config_mgr.set("power", self.power_cfg, auto_save=True)
                    self._session_battery_override = False
                    if self.power_source == "battery" and not self.manual_override:
                        target = (
                            str(self.power_cfg.get("battery_profile", "quiet"))
                            if self.power_cfg.get("battery_auto_profile_enabled")
                            else self.ac_profile
                        )
                        self.curves.set_profile(target)
                        self._control_step()
                    return json.dumps(
                        {
                            "status": "ok",
                            "active_profile": self.curves.active_profile,
                            "mode": self._current_mode(),
                            "power": dict(self.power_cfg),
                        }
                    )

                if action == "set_manual":
                    fan_id = req.get("fan_id") or "all"
                    rpm = req.get("rpm")
                    pct = req.get("percent")
                    if rpm is None and pct is None:
                        return json.dumps({"status": "error", "message": "Missing percent or rpm"})

                    targets = self.hw.fans if fan_id == "all" else [f for f in self.hw.fans if f["id"] == fan_id]
                    if not targets:
                        return json.dumps({"status": "error", "message": f"Unknown fan_id: {fan_id}"})

                    for fan in targets:
                        if pct is not None:
                            target_pct = round(clamp(float(pct), 0.0, 100.0), 1)
                        else:
                            target_pct = round(rpm_to_percent(float(rpm), fan["min_rpm"], fan["max_rpm"]), 1)
                        self.manual_override[fan["id"]] = target_pct

                    self._control_step()
                    return json.dumps({"status": "ok", "manual_overrides": dict(self.manual_override)})

                if action == "reset_auto":
                    self.manual_override.clear()
                    self.curves.set_profile("firmware")
                    if self.power_cfg.get("battery_auto_profile_enabled") and self.power_source == "battery":
                        self._session_battery_override = True
                    else:
                        self.ac_profile = "firmware"
                        self._session_battery_override = False
                        self.config_mgr.set("active_profile", "firmware")
                    self._control_step()
                    return json.dumps({"status": "ok", "mode": "firmware", "active_profile": "firmware"})

                return json.dumps({"status": "error", "message": f"Unknown action: {action}"})

        except Exception as e:
            return json.dumps({"status": "error", "message": str(e)})

    def _build_status(
        self,
        authorized: bool,
        include_sensors: bool = True,
        include_history: bool = True,
        include_conflicts: bool = True,
    ) -> Dict[str, Any]:
        now = time.monotonic()
        if include_sensors or include_history:
            self._last_full_status_at = now

        if include_sensors:
            if self._last_all_sensors_temps is not None and (now - self._last_all_sensors_at) < 1.0:
                temps = self._last_all_sensors_temps
            else:
                temps = self.hw.get_temperatures(source=self.sensor_source, include_all_sensors=True)
                self._last_all_sensors_temps = temps
                self._last_all_sensors_at = now
        elif self._last_temps is not None:
            temps = self._last_temps
        else:
            temps = self.hw.get_temperatures(source=self.sensor_source, include_all_sensors=False)
            self._last_temps = temps

        if self._last_fans:
            fans = self._last_fans
        else:
            fans = self.hw.get_fan_statuses()
            self._last_fans = fans

        conflicts = self.hw.check_conflicting_services() if include_conflicts else []

        primary_fan = fans[0] if fans else None
        target_pct = self.curves.last_target_pct
        if primary_fan and target_pct is not None:
            target_rpm: Optional[int] = percent_to_rpm(
                target_pct, primary_fan["min_rpm"], primary_fan["max_rpm"]
            )
        else:
            target_rpm = None

        return {
            "platform": "macos" if sys.platform == "darwin" else "linux",
            "machine_model": self.hw.get_machine_model(),
            "daemon_connected": True,
            "authorized": authorized,
            "mode": self._current_mode(),
            "power_source": self.power_source,
            "sleep_state": self.sleep_state,
            "power": {
                "battery_auto_profile_enabled": bool(self.power_cfg.get("battery_auto_profile_enabled", False)),
                "battery_profile": str(self.power_cfg.get("battery_profile", "quiet")),
                "ac_profile": self.ac_profile,
                "auto_profile_active": self._auto_profile_active(),
            },
            "temperatures": temps,
            "fans": fans,
            "sensor_source": self.sensor_source,
            "sensor_sources": self.hw.get_sensor_sources(temps.get("gpu_temps")),
            "curve": self.curves.to_dict(),
            "calculated_target_pct": target_pct,
            "calculated_target_rpm": target_rpm,
            "manual_overrides": dict(self.manual_override),
            "conflicts": conflicts,
            "can_control": any(f["can_write"] for f in fans),
            "alerts": dict(self.alerts_cfg),
            "active_alerts": list(self.active_alerts),
            "history": list(self.history) if include_history else [],
        }

    def _build_summary(self, authorized: bool) -> Dict[str, Any]:
        if self._last_temps is not None:
            temps = self._last_temps
        else:
            temps = self.hw.get_temperatures(source=self.sensor_source, include_all_sensors=False)
            self._last_temps = temps

        if self._last_fans:
            fans = self._last_fans
        else:
            fans = self.hw.get_fan_statuses()
            self._last_fans = fans

        return {
            "daemon_connected": True,
            "authorized": authorized,
            "mode": self._current_mode(),
            "active_profile": self.curves.active_profile,
            "power_source": self.power_source,
            "sleep_state": self.sleep_state,
            "auto_profile_active": self._auto_profile_active(),
            "control_temp": temps.get("control_temp", 0.0),
            "cpu_temp": temps.get("cpu_temp", 0.0),
            "gpu_temps": temps.get("gpu_temps", []),
            "fans": fans,
            "manual_overrides": dict(self.manual_override),
            "active_alerts": list(self.active_alerts),
        }

    def _check_safety_alerts(self, temps: Dict[str, Any], fans: List[Dict[str, Any]]) -> None:
        if not self.alerts_cfg.get("enabled", True):
            self.active_alerts = []
            return

        now = time.monotonic()
        new_alerts: List[Dict[str, Any]] = []
        ctrl_temp = float(temps.get("control_temp", 0.0))
        crit_thresh = float(self.alerts_cfg.get("crit_temp_threshold", 84.0))

        if ctrl_temp >= crit_thresh:
            new_alerts.append(
                {
                    "type": "critical_temp",
                    "level": "critical",
                    "title": "Critical Temperature",
                    "message": (
                        f"Control temperature reached {ctrl_temp:.1f}°C "
                        f"(limit {crit_thresh:.1f}°C). Fans forced to 100%."
                    ),
                }
            )
            if now - self.last_crit_alert_time > 60.0:
                self.last_crit_alert_time = now
                print(
                    f"[Daemon Alert] Critical temperature: {ctrl_temp:.1f}°C >= {crit_thresh:.1f}°C",
                    file=sys.stderr,
                    flush=True,
                )

        stall_rpm = int(self.alerts_cfg.get("fan_stall_rpm", 250))
        if stall_rpm > 0:
            for fan in fans:
                curr_rpm = fan.get("current_rpm")
                expected_rpm = self.last_fan_targets_rpm.get(fan["id"], fan.get("target_rpm"))
                if (
                    curr_rpm is not None
                    and expected_rpm is not None
                    and expected_rpm > stall_rpm
                    and curr_rpm < stall_rpm
                ):
                    new_alerts.append(
                        {
                            "type": "fan_stall",
                            "level": "warning",
                            "title": "Fan Stall Detected",
                            "message": (
                                f"{fan.get('label', fan['id'])} reads {curr_rpm} RPM "
                                f"(target {expected_rpm} RPM)."
                            ),
                        }
                    )
                    if now - self.last_stall_alert_time > 60.0:
                        self.last_stall_alert_time = now
                        print(
                            f"[Daemon Alert] Fan stall on {fan['id']}: {curr_rpm} RPM < {stall_rpm} RPM",
                            file=sys.stderr,
                            flush=True,
                        )

        self.active_alerts = new_alerts

    def _control_step(self, now: Optional[float] = None) -> None:
        if self.sleep_state == "sleeping":
            return
        temps = self.hw.get_temperatures(source=self.sensor_source, include_all_sensors=False)
        if self._last_temps is not None:
            self._prev_control_temp = float(self._last_temps.get("control_temp", 0.0))
        self._last_temps = temps
        control_temp = float(temps.get("control_temp", 0.0))

        curve_pct = self.curves.evaluate(control_temp, now=now)
        self.last_fan_targets_rpm = {}

        for fan in self.hw.fans:
            fan_id = fan["id"]
            if not fan.get("can_write"):
                continue

            if self.curves.emergency_active:
                self.hw.set_fan_percent(fan_id, 100.0)
                self.last_fan_targets_rpm[fan_id] = fan["max_rpm"]
            elif fan_id in self.manual_override:
                pct = self.manual_override[fan_id]
                self.hw.set_fan_percent(fan_id, pct)
                self.last_fan_targets_rpm[fan_id] = percent_to_rpm(pct, fan["min_rpm"], fan["max_rpm"])
            elif curve_pct is None:
                self.hw.set_fan_firmware_auto(fan_id)
            else:
                self.hw.set_fan_percent(fan_id, curve_pct)
                self.last_fan_targets_rpm[fan_id] = percent_to_rpm(curve_pct, fan["min_rpm"], fan["max_rpm"])

        fans = self.hw.get_fan_statuses()
        self._last_fans = fans
        self._check_safety_alerts(temps, fans)

        primary_fan = fans[0] if fans else {}
        curr_rpm = primary_fan.get("current_rpm") or 0
        gpus = temps.get("gpu_temps", [])
        self.history.append(
            {
                "t": int(time.time()),
                "cpu": temps.get("cpu_temp", 0.0),
                "gpu1": gpus[0]["temp"] if len(gpus) > 0 else None,
                "gpu2": gpus[1]["temp"] if len(gpus) > 1 else None,
                "ctrl": control_temp,
                "rpm": curr_rpm,
                "target_pct": curve_pct,
            }
        )

    def _read_framed_request(self, conn: socket.socket) -> Optional[str]:
        conn.settimeout(1.0)
        chunks: List[bytes] = []
        total = 0
        try:
            while total < MAX_IPC_BYTES:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if b"\n" in chunk:
                    break
        except socket.timeout:
            if not chunks:
                return None
        except OSError:
            return None
        if not chunks:
            return None
        raw = b"".join(chunks).split(b"\n", 1)[0]
        return raw.decode("utf-8", errors="replace").strip() or None

    def serve_once(self, conn: socket.socket) -> None:
        try:
            peer_uid = get_peer_uid(conn)
            authorized = is_uid_authorized(peer_uid, self._daemon_uid)
            data = self._read_framed_request(conn)
            if data:
                resp = self._handle_request(data, authorized=authorized)
                conn.sendall((resp + "\n").encode("utf-8"))
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _setup_wake_pipe(self) -> None:
        if self._wake_r is not None:
            return
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        os.set_blocking(w_fd, False)
        self._wake_r = r_fd
        self._wake_w = w_fd

    def _drain_wake_pipe(self) -> None:
        if self._wake_r is None:
            return
        try:
            while os.read(self._wake_r, 64):
                pass
        except BlockingIOError:
            pass
        except OSError:
            pass

    def run(self, enable_sleep_monitor: bool = True) -> None:
        self.running = True
        try:
            self._setup_wake_pipe()
            self._setup_socket()

            if enable_sleep_monitor and sys.platform == "linux":
                self._sleep_monitor = SystemSleepMonitor(self.on_will_sleep, self.on_did_wake)
                self._sleep_monitor.start()

            if threading.current_thread() is threading.main_thread():
                def _handle_exit(_sig: int, _frame: Any) -> None:
                    self.running = False

                signal.signal(signal.SIGINT, _handle_exit)
                signal.signal(signal.SIGTERM, _handle_exit)

            print(f"[Daemon] Active on {self.socket_path} (profile={self.curves.active_profile})", flush=True)
            last_control_time = 0.0
            last_wall_time = time.time()
            last_mono_time = time.monotonic()

            while self.running:
                wall_now = time.time()
                now = time.monotonic()
                if (wall_now - last_wall_time) - (now - last_mono_time) > 10.0:
                    if self.sleep_state == "awake":
                        self.on_did_wake()
                last_wall_time = wall_now
                last_mono_time = now

                with self._lock:
                    self._refresh_power_source_locked(now)
                    sleeping = self.sleep_state == "sleeping"
                    immediate = self._needs_immediate_step
                    interval = self.compute_control_interval(now=now)

                if not sleeping and (immediate or last_control_time == 0.0 or (now - last_control_time) >= interval):
                    try:
                        with self._lock:
                            self._control_step(now=now)
                            self._needs_immediate_step = False
                    except Exception as e:
                        print(f"[Daemon] Control step error: {e}", file=sys.stderr, flush=True)
                    last_control_time = now

                if self.server_sock is None:
                    break

                with self._lock:
                    next_interval = self.compute_control_interval(now=time.monotonic())
                remaining = max(0.05, min(30.0, (last_control_time + next_interval) - time.monotonic()))
                watch_fds: List[Any] = [self.server_sock]
                if self._wake_r is not None:
                    watch_fds.append(self._wake_r)

                try:
                    readable, _, _ = select.select(watch_fds, [], [], remaining)
                except (InterruptedError, OSError):
                    continue

                for s in readable:
                    if s == self._wake_r:
                        self._drain_wake_pipe()
                        continue
                    try:
                        conn, _ = s.accept()
                    except OSError:
                        continue
                    self.serve_once(conn)
        finally:
            self.stop()

    def stop(self) -> None:
        if not self._running and self.server_sock is None and self._wake_r is None:
            return
        print("[Daemon] Stopping and restoring hardware firmware fan control...", flush=True)
        self._running = False
        if self._sleep_monitor is not None:
            try:
                self._sleep_monitor.stop()
            except Exception:
                pass
            self._sleep_monitor = None
        try:
            self.hw.restore_failsafe()
        except Exception:
            pass
        for fd_attr in ("_wake_r", "_wake_w"):
            fd = getattr(self, fd_attr, None)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, fd_attr, None)
        if self.server_sock is not None:
            try:
                self.server_sock.close()
            except OSError:
                pass
            self.server_sock = None
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass


def main() -> None:
    daemon = FanDaemon()
    daemon.run()


if __name__ == "__main__":
    main()
