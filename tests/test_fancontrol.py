"""Comprehensive test suite for fancontrol core, hardware, daemon IPC, client, and CLI."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fancontrol.cli import format_status, main as cli_main
from fancontrol.client import FanClient
from fancontrol.config import CONFIG_VERSION, DEFAULT_CONFIG, ConfigManager, migrate_config_data
from fancontrol.curves import FanCurveManager, percent_to_rpm, rpm_to_percent
from fancontrol.daemon import FanDaemon, get_peer_uid
from fancontrol.hardware import HardwareManager

FIXTURES_PATH = Path(__file__).parent / "fixtures" / "curve_vectors.json"


def build_fake_sysfs(root: Path) -> None:
    smc = root / "devices" / "platform" / "applesmc.768"
    smc.mkdir(parents=True)
    (smc / "fan1_label").write_text("Main\n")
    (smc / "fan1_input").write_text("1100\n")
    (smc / "fan1_min").write_text("790\n")
    (smc / "fan1_max").write_text("1900\n")
    (smc / "fan1_output").write_text("1100\n")
    (smc / "fan1_manual").write_text("0\n")

    hw0 = root / "class" / "hwmon" / "hwmon0"
    hw0.mkdir(parents=True)
    (hw0 / "name").write_text("coretemp\n")
    (hw0 / "temp1_label").write_text("Package id 0\n")
    (hw0 / "temp1_input").write_text("62000\n")
    (hw0 / "temp1_crit").write_text("95000\n")
    (hw0 / "temp2_label").write_text("Core 0\n")
    (hw0 / "temp2_input").write_text("60000\n")

    hw1 = root / "class" / "hwmon" / "hwmon1"
    hw1.mkdir(parents=True)
    (hw1 / "name").write_text("amdgpu\n")
    (hw1 / "temp1_label").write_text("edge\n")
    (hw1 / "temp1_input").write_text("54000\n")

    hw2 = root / "class" / "hwmon" / "hwmon2"
    hw2.mkdir(parents=True)
    (hw2 / "name").write_text("nct6775\n")
    (hw2 / "pwm1").write_text("128\n")
    (hw2 / "pwm1_enable").write_text("2\n")
    (hw2 / "pwm1_min").write_text("0\n")
    (hw2 / "pwm1_max").write_text("255\n")
    (hw2 / "fan1_label").write_text("Chassis 1\n")
    (hw2 / "fan1_input").write_text("1200\n")
    (hw2 / "fan1_min").write_text("0\n")
    (hw2 / "fan1_max").write_text("2400\n")

    dmi = root / "class" / "dmi" / "id"
    dmi.mkdir(parents=True)
    (dmi / "sys_vendor").write_text("Apple Inc.\n")
    (dmi / "product_name").write_text("MacPro6,1\n")


class TestSharedCurveVectors(unittest.TestCase):
    def test_shared_curve_vectors(self) -> None:
        data = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
        for case in data["cases"]:
            with self.subTest(case=case["name"]):
                tuning = case["tuning"]
                mgr = FanCurveManager(
                    custom_points=case.get("custom_points"),
                    hysteresis_deadband=tuning["hysteresis_deadband"],
                    step_down_rate=tuning["step_down_rate"],
                    smoothing_window_sec=tuning["smoothing_window_sec"],
                    critical_temp=tuning["critical_temp"],
                )
                self.assertTrue(mgr.set_profile(case["profile"]))
                for step in case["steps"]:
                    got = mgr.evaluate(step["temp"], now=step["t"])
                    expected = step["expected_pct"]
                    if expected is None:
                        self.assertIsNone(got)
                    else:
                        self.assertIsNotNone(got)
                        self.assertAlmostEqual(got, expected, places=2)

    def test_rpm_percent_roundtrip(self) -> None:
        self.assertEqual(percent_to_rpm(0.0, 790, 1900), 790)
        self.assertEqual(percent_to_rpm(100.0, 790, 1900), 1900)
        self.assertAlmostEqual(rpm_to_percent(1345, 790, 1900), 50.0, places=1)


class TestConfigManager(unittest.TestCase):
    def test_deep_copy_does_not_mutate_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            mgr = ConfigManager(config_path=cfg_path)
            tuning = mgr.get("tuning")
            tuning["hysteresis_deadband"] = 9.5
            self.assertEqual(DEFAULT_CONFIG["tuning"]["hysteresis_deadband"], 2.0)

    def test_legacy_v1_rpm_config_migrates_to_percent(self) -> None:
        legacy = {
            "active_profile": "custom",
            "tuning": {"hysteresis_deadband": 2.5, "step_down_rate": 30, "smoothing_window_sec": 3},
            "custom_curve": [[40.0, 790], [65.0, 1345], [82.0, 1900]],
        }
        migrated_cfg, did_migrate = migrate_config_data(legacy, min_rpm=790, max_rpm=1900)
        self.assertTrue(did_migrate)
        self.assertEqual(migrated_cfg["version"], CONFIG_VERSION)
        self.assertEqual(migrated_cfg["custom_curve"][0], [40.0, 0.0])
        self.assertEqual(migrated_cfg["custom_curve"][1], [65.0, 50.0])
        self.assertEqual(migrated_cfg["custom_curve"][2], [82.0, 100.0])
        self.assertLessEqual(migrated_cfg["tuning"]["step_down_rate"], 25.0)

    def test_save_permissions_not_world_writable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            mgr = ConfigManager(config_path=cfg_path)
            self.assertTrue(mgr.save())
            mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
            self.assertEqual(mode, 0o644)


class TestHardwareManager(unittest.TestCase):
    def test_discovery_reads_and_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp)
            build_fake_sysfs(sysfs)
            hw = HardwareManager(sysfs_root=str(sysfs))

            self.assertEqual(hw.get_machine_model(), "Apple Inc. MacPro6,1")
            self.assertEqual(len(hw.fans), 2)
            self.assertEqual(hw.fans[0]["driver"], "applesmc")
            self.assertEqual(hw.fans[1]["driver"], "hwmon_pwm")
            self.assertEqual(hw.fans[1]["min_rpm"], 0)

            temps = hw.get_temperatures(source="max")
            self.assertEqual(temps["cpu_temp"], 62.0)
            self.assertEqual(len(temps["gpu_temps"]), 1)
            self.assertEqual(temps["control_temp"], 62.0)

            temps_gpu = hw.get_temperatures(source="gpu1")
            self.assertEqual(temps_gpu["control_temp"], 54.0)

            temps_avg = hw.get_temperatures(source="average")
            self.assertEqual(temps_avg["control_temp"], 58.0)

            self.assertTrue(hw.set_fan_percent("applesmc_fan1", 50.0))
            self.assertEqual((sysfs / "devices/platform/applesmc.768/fan1_manual").read_text().strip(), "1")
            self.assertEqual((sysfs / "devices/platform/applesmc.768/fan1_output").read_text().strip(), "1345")

            self.assertTrue(hw.set_fan_percent("hwmon2_pwm1", 100.0))
            self.assertEqual((sysfs / "class/hwmon/hwmon2/pwm1_enable").read_text().strip(), "1")
            self.assertEqual((sysfs / "class/hwmon/hwmon2/pwm1").read_text().strip(), "255")

            hw.restore_failsafe()
            self.assertEqual((sysfs / "devices/platform/applesmc.768/fan1_manual").read_text().strip(), "0")
            self.assertEqual((sysfs / "class/hwmon/hwmon2/pwm1_enable").read_text().strip(), "2")


class TestDaemonClientIntegration(unittest.TestCase):
    def test_daemon_single_eval_ipc_and_firmware_auto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sys"
            build_fake_sysfs(sysfs)
            sock_path = os.path.join(tmp, "daemon.sock")
            cfg_path = os.path.join(tmp, "config.json")

            hw = HardwareManager(sysfs_root=str(sysfs))
            daemon = FanDaemon(socket_path=sock_path, config_path=cfg_path, hardware=hw)

            eval_calls = 0
            orig_eval = daemon.curves.evaluate

            def tracked_eval(*args, **kwargs):
                nonlocal eval_calls
                eval_calls += 1
                return orig_eval(*args, **kwargs)

            daemon.curves.evaluate = tracked_eval  # type: ignore[method-assign]
            daemon._control_step(now=100.0)
            self.assertEqual(eval_calls, 1)

            # Building status must never invoke evaluate().
            _ = daemon._build_status(authorized=True)
            _ = daemon._build_status(authorized=True)
            self.assertEqual(eval_calls, 1)

            # Start real Unix socket loop briefly in a thread.
            thread = threading.Thread(target=daemon.run, daemon=True)
            thread.start()
            for _ in range(40):
                if os.path.exists(sock_path):
                    break
                time.sleep(0.05)

            try:
                client = FanClient(socket_path=sock_path)
                status = client.get_status()
                self.assertTrue(status["daemon_connected"])
                self.assertTrue(status["authorized"])
                self.assertEqual(status["mode"], "curve")

                # Switch to manual percent
                self.assertTrue(client.set_manual_percent("all", 75.0))
                status = client.get_status()
                self.assertEqual(status["mode"], "manual")
                self.assertEqual(status["manual_overrides"]["applesmc_fan1"], 75.0)

                # Restore firmware auto genuinely sets hardware manual=0/2 and keeps it there
                self.assertTrue(client.reset_auto())
                status = client.get_status()
                self.assertEqual(status["mode"], "firmware")
                self.assertEqual(status["curve"]["active_profile"], "firmware")
                self.assertEqual(
                    (sysfs / "devices/platform/applesmc.768/fan1_manual").read_text().strip(),
                    "0",
                )
                self.assertEqual(
                    (sysfs / "class/hwmon/hwmon2/pwm1_enable").read_text().strip(),
                    "2",
                )

                # Invalid profile rejected
                self.assertFalse(client.set_profile("nonexistent"))

                # Alerts disabled suppresses alerts even when critical temp is exceeded
                (sysfs / "class/hwmon/hwmon0/temp1_input").write_text("90000\n")
                self.assertTrue(client.set_alerts({"enabled": False}))
                with daemon._lock:
                    daemon._control_step(now=200.0)
                status = client.get_status()
                self.assertEqual(status["mode"], "emergency")
                self.assertEqual(status["active_alerts"], [])
                # Emergency clamp forces 100% even in firmware mode
                self.assertEqual(
                    (sysfs / "devices/platform/applesmc.768/fan1_output").read_text().strip(),
                    "1900",
                )

                # Re-enabling alerts surfaces critical alert + stall alert
                (sysfs / "devices/platform/applesmc.768/fan1_input").write_text("100\n")
                self.assertTrue(client.set_alerts({"enabled": True, "fan_stall_rpm": 250}))
                with daemon._lock:
                    daemon._control_step(now=201.0)
                status = client.get_status()
                alert_types = {a["type"] for a in status["active_alerts"]}
                self.assertIn("critical_temp", alert_types)
                self.assertIn("fan_stall", alert_types)

                # CLI status formatter works cleanly
                txt = format_status(status)
                self.assertIn("Apple Inc. MacPro6,1", txt)
                self.assertIn("connected", txt)
            finally:
                daemon.running = False
                thread.join(timeout=3.0)

    def test_unauthorized_peer_blocked_from_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sys"
            build_fake_sysfs(sysfs)
            hw = HardwareManager(sysfs_root=str(sysfs))
            daemon = FanDaemon(
                socket_path=os.path.join(tmp, "d.sock"),
                config_path=os.path.join(tmp, "c.json"),
                hardware=hw,
            )
            resp_read = json.loads(daemon._handle_request(json.dumps({"action": "status"}), authorized=False))
            self.assertEqual(resp_read["status"], "ok")
            self.assertFalse(resp_read["data"]["authorized"])

            resp_write = json.loads(
                daemon._handle_request(json.dumps({"action": "set_profile", "profile": "maximum"}), authorized=False)
            )
            self.assertEqual(resp_write["status"], "error")
            self.assertEqual(resp_write["code"], "unauthorized")

    def test_client_fallback_is_strictly_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sys"
            build_fake_sysfs(sysfs)
            hw = HardwareManager(sysfs_root=str(sysfs))
            missing_sock = os.path.join(tmp, "missing.sock")
            client = FanClient(socket_path=missing_sock, hardware=hw)

            status = client.get_status()
            self.assertFalse(status["daemon_connected"])
            self.assertFalse(status["can_control"])
            # Hardware must NOT have been mutated by reading status!
            self.assertEqual((sysfs / "devices/platform/applesmc.768/fan1_manual").read_text().strip(), "0")
            self.assertEqual((sysfs / "devices/platform/applesmc.768/fan1_output").read_text().strip(), "1100")

            # Mutations fail cleanly when daemon is not running
            self.assertFalse(client.set_profile("maximum"))
            self.assertEqual((sysfs / "devices/platform/applesmc.768/fan1_manual").read_text().strip(), "0")

    def test_cli_json_status_with_no_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_sock = os.path.join(tmp, "missing.sock")
            with mock.patch("builtins.print") as mock_print:
                rc = cli_main(["--socket", missing_sock, "status", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(mock_print.call_args[0][0])
            self.assertFalse(payload["daemon_connected"])


if __name__ == "__main__":
    unittest.main()
