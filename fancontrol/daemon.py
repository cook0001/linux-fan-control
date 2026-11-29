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

MAX_IPC_BYTES = 65536
READ_ONLY_ACTIONS = frozenset({"status", "get_history"})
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
        self.active_alerts: List[Dict[str, Any]] = []
        self.last_crit_alert_time: float = 0.0
        self.last_stall_alert_time: float = 0.0
        self.last_fan_targets_rpm: Dict[str, int] = {}

        self.socket_path = socket_path or default_socket_path()
        self.running = False
        self.server_sock: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self._daemon_uid = os.geteuid()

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
                    return json.dumps({"status": "ok", "data": self._build_status(authorized)})

                if action == "get_history":
                    return json.dumps({"status": "ok", "history": list(self.history)})

                if action == "set_profile":
                    profile = req.get("profile")
                    if not isinstance(profile, str) or profile not in VALID_PROFILES:
                        return json.dumps({"status": "error", "message": f"Invalid profile: {profile}"})
                    self.curves.set_profile(profile)
                    self.manual_override.clear()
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
                    self.config_mgr.set("active_profile", "firmware")
                    self._control_step()
                    return json.dumps({"status": "ok", "mode": "firmware", "active_profile": "firmware"})

                return json.dumps({"status": "error", "message": f"Unknown action: {action}"})

        except Exception as e:
            return json.dumps({"status": "error", "message": str(e)})

    def _build_status(self, authorized: bool) -> Dict[str, Any]:
        temps = self.hw.get_temperatures(source=self.sensor_source)
        fans = self.hw.get_fan_statuses()
        conflicts = self.hw.check_conflicting_services()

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
            "history": list(self.history),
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
                        )

        self.active_alerts = new_alerts

    def _control_step(self, now: Optional[float] = None) -> None:
        temps = self.hw.get_temperatures(source=self.sensor_source)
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

    def run(self) -> None:
        self.running = True
        try:
            self._setup_socket()

            if threading.current_thread() is threading.main_thread():
                def _handle_exit(_sig: int, _frame: Any) -> None:
                    self.running = False

                signal.signal(signal.SIGINT, _handle_exit)
                signal.signal(signal.SIGTERM, _handle_exit)

            print(f"[Daemon] Active on {self.socket_path} (profile={self.curves.active_profile})")
            last_control_time = 0.0

            while self.running:
                now = time.monotonic()
                if now - last_control_time >= 1.0:
                    try:
                        with self._lock:
                            self._control_step(now=now)
                    except Exception as e:
                        print(f"[Daemon] Control step error: {e}", file=sys.stderr)
                    last_control_time = now

                if self.server_sock is None:
                    break
                try:
                    readable, _, _ = select.select([self.server_sock], [], [], 0.2)
                except (InterruptedError, OSError):
                    continue

                for s in readable:
                    try:
                        conn, _ = s.accept()
                    except OSError:
                        continue
                    self.serve_once(conn)
        finally:
            self.stop()

    def stop(self) -> None:
        if not self.running and self.server_sock is None:
            return
        print("[Daemon] Stopping and restoring hardware firmware fan control...")
        self.running = False
        try:
            self.hw.restore_failsafe()
        except Exception:
            pass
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
