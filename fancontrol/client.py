"""Unix-socket IPC client with strictly read-only direct hardware fallback."""

from __future__ import annotations

import json
import os
import socket
import sys
from typing import Any, Dict, List, Optional

from .config import ConfigManager
from .curves import FanCurveManager, percent_to_rpm
from .hardware import HardwareManager


def candidate_sockets(explicit: Optional[str] = None) -> List[str]:
    paths: List[str] = []
    if explicit:
        paths.append(explicit)
    env_sock = os.environ.get("FANCONTROL_SOCKET")
    if env_sock:
        paths.append(env_sock)
    if sys.platform == "darwin":
        paths.extend(
            [
                "/var/run/fancontrol/daemon.sock",
                os.path.expanduser("~/Library/Caches/FanControl/daemon.sock"),
            ]
        )
    else:
        paths.append("/run/linux-fan-control/daemon.sock")
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        if runtime_dir:
            paths.append(os.path.join(runtime_dir, "linux-fan-control", "daemon.sock"))
        paths.append(os.path.expanduser("~/.cache/linux-fan-control/daemon.sock"))
    return paths


class FanClient:
    """Communicates with the privileged daemon; falls back to read-only sensor reads."""

    def __init__(self, socket_path: Optional[str] = None, hardware: Optional[HardwareManager] = None):
        self.socket_path = socket_path
        self.last_error: Optional[str] = None
        self._config_mgr = ConfigManager()
        self._fallback_hw: Optional[HardwareManager] = hardware
        self._fallback_curves: Optional[FanCurveManager] = None

    def _ensure_fallback(self) -> None:
        if self._fallback_hw is None:
            self._fallback_hw = HardwareManager()
        if self._fallback_curves is None:
            self._config_mgr.config = self._config_mgr.load()
            tuning = self._config_mgr.get("tuning", {})
            alerts = self._config_mgr.get("alerts", {})
            self._fallback_curves = FanCurveManager(
                custom_points=self._config_mgr.get("custom_curve"),
                hysteresis_deadband=tuning.get("hysteresis_deadband", 2.0),
                step_down_rate=tuning.get("step_down_rate", 3.0),
                smoothing_window_sec=tuning.get("smoothing_window_sec", 2),
                critical_temp=alerts.get("crit_temp_threshold", 84.0),
            )
            self._fallback_curves.set_profile(self._config_mgr.get("active_profile", "balanced"))

    def _get_active_socket(self) -> Optional[str]:
        for path in candidate_sockets(self.socket_path):
            if os.path.exists(path):
                return path
        return None

    def send_request(self, payload: Dict[str, Any], timeout: float = 1.0) -> Optional[Dict[str, Any]]:
        self.last_error = None
        sock_path = self._get_active_socket()
        if not sock_path:
            self.last_error = "Daemon socket not found"
            return None

        client_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client_sock.settimeout(timeout)
            client_sock.connect(sock_path)
            raw_req = (json.dumps(payload) + "\n").encode("utf-8")
            client_sock.sendall(raw_req)

            chunks: List[bytes] = []
            while True:
                chunk = client_sock.recv(16384)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
            raw_resp = b"".join(chunks).split(b"\n", 1)[0]
            if not raw_resp:
                self.last_error = "Empty response from daemon"
                return None
            parsed = json.loads(raw_resp.decode("utf-8"))
            if isinstance(parsed, dict) and parsed.get("status") != "ok":
                self.last_error = parsed.get("message", "Request failed")
            return parsed
        except (OSError, json.JSONDecodeError) as e:
            self.last_error = str(e)
            return None
        finally:
            try:
                client_sock.close()
            except OSError:
                pass

    def is_daemon_running(self) -> bool:
        resp = self.send_request({"action": "status"})
        return resp is not None and resp.get("status") == "ok"

    def get_status(self) -> Dict[str, Any]:
        resp = self.send_request({"action": "status"})
        if resp and resp.get("status") == "ok":
            data = resp.get("data", {})
            data["daemon_connected"] = True
            return data

        # Strictly read-only hardware monitoring when daemon is unavailable.
        self._ensure_fallback()
        assert self._fallback_hw is not None
        assert self._fallback_curves is not None

        source = self._config_mgr.get("sensor_source", "max")
        temps = self._fallback_hw.get_temperatures(source=source)
        fans = self._fallback_hw.get_fan_statuses()
        conflicts = self._fallback_hw.check_conflicting_services()
        control_temp = temps["control_temp"]
        active_profile = self._fallback_curves.active_profile

        if active_profile == "firmware":
            preview_pct: Optional[float] = None
            preview_rpm: Optional[int] = None
        else:
            preview_pct = round(self._fallback_curves.preview_percent(control_temp), 1)
            preview_rpm = (
                percent_to_rpm(preview_pct, fans[0]["min_rpm"], fans[0]["max_rpm"])
                if fans
                else None
            )

        return {
            "platform": "macos" if sys.platform == "darwin" else "linux",
            "machine_model": self._fallback_hw.get_machine_model(),
            "daemon_connected": False,
            "authorized": False,
            "mode": "firmware" if active_profile == "firmware" else "curve",
            "temperatures": temps,
            "fans": fans,
            "sensor_source": source,
            "sensor_sources": self._fallback_hw.get_sensor_sources(temps.get("gpu_temps")),
            "curve": self._fallback_curves.to_dict(),
            "calculated_target_pct": preview_pct,
            "calculated_target_rpm": preview_rpm,
            "manual_overrides": {},
            "conflicts": conflicts,
            "can_control": False,
            "alerts": self._config_mgr.get("alerts", {}),
            "active_alerts": [],
            "history": [],
        }

    def set_profile(self, profile_name: str) -> bool:
        resp = self.send_request({"action": "set_profile", "profile": profile_name})
        return resp is not None and resp.get("status") == "ok"

    def set_sensor_source(self, source: str) -> bool:
        resp = self.send_request({"action": "set_sensor_source", "source": source})
        return resp is not None and resp.get("status") == "ok"

    def set_custom_curve(self, points: List[Any]) -> bool:
        resp = self.send_request({"action": "set_custom_curve", "points": points})
        return resp is not None and resp.get("status") == "ok"

    def set_tuning(self, tuning: Dict[str, Any]) -> bool:
        resp = self.send_request({"action": "set_tuning", "tuning": tuning})
        return resp is not None and resp.get("status") == "ok"

    def set_alerts(self, alerts: Dict[str, Any]) -> bool:
        resp = self.send_request({"action": "set_alerts", "alerts": alerts})
        return resp is not None and resp.get("status") == "ok"

    def get_history(self) -> List[Dict[str, Any]]:
        resp = self.send_request({"action": "get_history"})
        if resp and resp.get("status") == "ok":
            return resp.get("history", [])
        return []

    def set_manual_rpm(self, fan_id: str, rpm: int) -> bool:
        resp = self.send_request({"action": "set_manual", "fan_id": fan_id, "rpm": int(rpm)})
        return resp is not None and resp.get("status") == "ok"

    def set_manual_percent(self, fan_id: str, percent: float) -> bool:
        resp = self.send_request({"action": "set_manual", "fan_id": fan_id, "percent": float(percent)})
        return resp is not None and resp.get("status") == "ok"

    def reset_auto(self) -> bool:
        resp = self.send_request({"action": "reset_auto"})
        return resp is not None and resp.get("status") == "ok"
