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

"""Unit and integration tests for fancontrol core, hardware, daemon IPC, client, and CLI."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from fancontrol.cli import format_status, main as cli_main
from fancontrol.client import FanClient, candidate_sockets
from fancontrol.config import CONFIG_VERSION, DEFAULT_CONFIG, ConfigManager, migrate_config_data
from fancontrol.curves import FanCurveManager, percent_to_rpm, rpm_to_percent
from fancontrol.daemon import FanDaemon, get_peer_uid
from fancontrol.hardware import HardwareManager
from fancontrol.power import read_power_source
from fancontrol.updater import (
    UpdatePreferences,
    build_install_command,
    check_for_updates,
    download_and_verify_package,
    is_allowed_url,
    parse_latest_release,
    parse_semver,
    parse_sha256sums,
    sha256_file,
)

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


class TestLaptopPowerSleepAndEfficiency(unittest.TestCase):
    def test_explicit_socket_isolation_and_summary_selective_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sys"
            build_fake_sysfs(sysfs)
            sock_path = os.path.join(tmp, "daemon.sock")
            cfg_path = os.path.join(tmp, "config.json")
            missing_sock = os.path.join(tmp, "missing.sock")
            self.assertEqual(candidate_sockets(missing_sock), [missing_sock])

            hw = HardwareManager(sysfs_root=str(sysfs))
            daemon = FanDaemon(socket_path=sock_path, config_path=cfg_path, hardware=hw)
            daemon._control_step(now=10.0)

            summary_resp = json.loads(daemon._handle_request(json.dumps({"action": "summary"}), authorized=True))
            self.assertEqual(summary_resp["status"], "ok")
            self.assertEqual(summary_resp["summary"]["active_profile"], "balanced")
            self.assertEqual(summary_resp["summary"]["control_temp"], 62.0)

            compact_resp = json.loads(
                daemon._handle_request(
                    json.dumps(
                        {
                            "action": "status",
                            "include_sensors": False,
                            "include_history": False,
                            "include_conflicts": False,
                        }
                    ),
                    authorized=True,
                )
            )
            data = compact_resp["data"]
            self.assertEqual(data["temperatures"]["sensors"], [])
            self.assertEqual(data["history"], [])
            self.assertEqual(data["conflicts"], [])

    def test_d3cold_suspended_gpu_skipped_and_write_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sys"
            build_fake_sysfs(sysfs)
            pwr = sysfs / "class" / "hwmon" / "hwmon1" / "device" / "power"
            pwr.mkdir(parents=True)
            (pwr / "runtime_status").write_text("suspended\n")

            hw = HardwareManager(sysfs_root=str(sysfs))
            temps_suspended = hw.get_temperatures(source="max", include_all_sensors=True)
            self.assertEqual(temps_suspended["gpu_temps"], [])

            (pwr / "runtime_status").write_text("active\n")
            temps_active = hw.get_temperatures(source="max", include_all_sensors=True)
            self.assertEqual(len(temps_active["gpu_temps"]), 1)
            self.assertEqual(temps_active["gpu_temps"][0]["temp"], 54.0)

            # Write deduplication skips redundant sysfs writes until cache invalidated
            with mock.patch.object(hw, "_write_file", wraps=hw._write_file) as spy_write:
                self.assertTrue(hw.set_fan_percent("applesmc_fan1", 50.0))
                first_calls = spy_write.call_count
                self.assertGreater(first_calls, 0)
                self.assertTrue(hw.set_fan_percent("applesmc_fan1", 50.0))
                self.assertEqual(spy_write.call_count, first_calls)
                hw.invalidate_write_cache()
                self.assertTrue(hw.set_fan_percent("applesmc_fan1", 50.0))
                self.assertGreater(spy_write.call_count, first_calls)

    def test_power_source_sleep_wake_and_battery_auto_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sys"
            build_fake_sysfs(sysfs)
            self.assertEqual(read_power_source(str(sysfs)), "ac")

            ac_dir = sysfs / "class" / "power_supply" / "ADP1"
            ac_dir.mkdir(parents=True)
            (ac_dir / "type").write_text("Mains\n")
            (ac_dir / "online").write_text("1\n")
            self.assertEqual(read_power_source(str(sysfs)), "ac")

            (ac_dir / "online").write_text("0\n")
            self.assertEqual(read_power_source(str(sysfs)), "battery")

            sock_path = os.path.join(tmp, "daemon.sock")
            cfg_path = os.path.join(tmp, "config.json")
            (ac_dir / "online").write_text("1\n")
            (sysfs / "class" / "hwmon" / "hwmon0" / "temp1_input").write_text("48000\n")

            hw = HardwareManager(sysfs_root=str(sysfs))
            daemon = FanDaemon(socket_path=sock_path, config_path=cfg_path, hardware=hw)
            daemon._control_step(now=10.0)
            daemon._control_step(now=11.0)
            self.assertEqual(daemon.compute_control_interval(now=11.0), 1.5)

            resp = json.loads(
                daemon._handle_request(
                    json.dumps(
                        {
                            "action": "set_power",
                            "power": {"battery_auto_profile_enabled": True, "battery_profile": "quiet"},
                        }
                    ),
                    authorized=True,
                )
            )
            self.assertEqual(resp["status"], "ok")

            # Unplug AC -> switches to quiet
            (ac_dir / "online").write_text("0\n")
            with daemon._lock:
                daemon._refresh_power_source_locked(now=25.0)
            self.assertEqual(daemon.power_source, "battery")
            self.assertEqual(daemon.curves.active_profile, "quiet")
            self.assertEqual(daemon.compute_control_interval(now=25.0), 2.5)

            # Plug AC back in -> restores balanced
            (ac_dir / "online").write_text("1\n")
            with daemon._lock:
                daemon._refresh_power_source_locked(now=40.0)
            self.assertEqual(daemon.power_source, "ac")
            self.assertEqual(daemon.curves.active_profile, "balanced")

            # Sleep restores firmware auto and pauses control ticks
            daemon.on_will_sleep()
            self.assertEqual(daemon.sleep_state, "sleeping")
            self.assertEqual(
                (sysfs / "devices/platform/applesmc.768/fan1_manual").read_text().strip(),
                "0",
            )
            self.assertEqual(daemon.compute_control_interval(now=45.0), 30.0)

            with mock.patch.object(daemon.curves, "evaluate") as spy_eval:
                daemon._control_step(now=46.0)
                spy_eval.assert_not_called()

            # Wake clears stale curve history and resumes active curve
            daemon.curves.temp_history.append((1.0, 99.0))
            daemon.on_did_wake()
            self.assertEqual(daemon.sleep_state, "awake")
            self.assertEqual(len(daemon.curves.temp_history), 0)
            daemon._control_step(now=50.0)
            self.assertEqual(
                (sysfs / "devices/platform/applesmc.768/fan1_manual").read_text().strip(),
                "1",
            )


class TestUpdater(unittest.TestCase):
    def test_semver_url_allowlist_and_release_parsing(self) -> None:
        self.assertEqual(parse_semver("v2.1.0"), (2, 1, 0))
        self.assertIsNone(parse_semver("v2.1.0-beta1"))
        self.assertTrue(parse_semver("v2.1.0") > parse_semver("2.0.0"))  # type: ignore[operator]

        self.assertTrue(is_allowed_url("https://api.github.com/repos/cook0001/linux-fan-control/releases/latest"))
        self.assertTrue(is_allowed_url("https://objects.githubusercontent.com/pkg.deb"))
        self.assertFalse(is_allowed_url("http://github.com/cook0001/linux-fan-control"))
        self.assertFalse(is_allowed_url("https://evil.example.org/pkg.deb"))

        payload = {
            "tag_name": "v2.1.0",
            "draft": False,
            "prerelease": False,
            "html_url": "https://github.com/cook0001/linux-fan-control/releases/tag/v2.1.0",
            "body": "Power and standby improvements.",
            "assets": [
                {
                    "name": "linux-fan-control_2.1.0_all.deb",
                    "browser_download_url": "https://github.com/cook0001/linux-fan-control/releases/download/v2.1.0/linux-fan-control_2.1.0_all.deb",
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/cook0001/linux-fan-control/releases/download/v2.1.0/SHA256SUMS.txt",
                },
            ],
        }
        res = parse_latest_release(payload, current_version="2.0.0", install_method="deb")
        self.assertEqual(res["status"], "update_available")
        self.assertEqual(res["latest_version"], "2.1.0")
        self.assertEqual(res["asset_name"], "linux-fan-control_2.1.0_all.deb")
        self.assertIsNotNone(res["checksums_url"])

        pre = dict(payload, prerelease=True)
        self.assertEqual(parse_latest_release(pre, current_version="2.0.0", install_method="deb")["status"], "up_to_date")

        snap_res = check_for_updates(current_version="2.0.0", install_method="snap")
        self.assertEqual(snap_res["status"], "managed_by_snap")

    def test_download_sha256_verification_and_preferences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pref_path = os.path.join(tmp, "updater.json")
            prefs = UpdatePreferences(path=pref_path)
            self.assertFalse(prefs.auto_check_enabled)
            self.assertFalse(prefs.should_run_auto_check(now=1000.0))
            prefs.auto_check_enabled = True
            prefs.last_checked_at = 1000.0
            prefs.skipped_version = "2.1.0"
            self.assertTrue(prefs.save())

            reloaded = UpdatePreferences(path=pref_path)
            self.assertTrue(reloaded.auto_check_enabled)
            self.assertEqual(reloaded.skipped_version, "2.1.0")
            self.assertFalse(reloaded.should_run_auto_check(now=4000.0))
            self.assertTrue(reloaded.should_run_auto_check(now=90000.0))

            pkg_bytes = b"fake-deb-contents-for-sha256"
            digest = hashlib.sha256(pkg_bytes).hexdigest()
            sums_bytes = f"{digest}  linux-fan-control_2.1.0_all.deb\n".encode("utf-8")
            self.assertEqual(parse_sha256sums(sums_bytes.decode("utf-8"))["linux-fan-control_2.1.0_all.deb"], digest)

            release = {
                "asset_name": "linux-fan-control_2.1.0_all.deb",
                "asset_url": "https://github.com/cook0001/linux-fan-control/releases/download/v2.1.0/linux-fan-control_2.1.0_all.deb",
                "checksums_url": "https://github.com/cook0001/linux-fan-control/releases/download/v2.1.0/SHA256SUMS.txt",
            }

            class _FakeResp:
                def __init__(self, data: bytes) -> None:
                    self._data = data
                    self._offset = 0
                    self.status = 200

                def read(self, n: int = -1) -> bytes:
                    if n is None or n < 0:
                        chunk = self._data[self._offset :]
                        self._offset = len(self._data)
                        return chunk
                    chunk = self._data[self._offset : self._offset + n]
                    self._offset += len(chunk)
                    return chunk

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

            def _fake_urlopen_good(req, timeout=15.0):
                if req.full_url.endswith("SHA256SUMS.txt"):
                    return _FakeResp(sums_bytes)
                return _FakeResp(pkg_bytes)

            dest_dir = os.path.join(tmp, "dl")
            with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen_good):
                out_path = download_and_verify_package(release, dest_dir=dest_dir)
            self.assertTrue(os.path.isfile(out_path))
            self.assertEqual(sha256_file(out_path), digest)
            cmd = build_install_command(out_path, "deb")
            self.assertIsNotNone(cmd)
            self.assertEqual(cmd[0], "pkexec")

            # Mismatch must fail-closed and remove staging file
            bad_sums = ("0" * 64 + "  linux-fan-control_2.1.0_all.deb\n").encode("utf-8")

            def _fake_urlopen_bad(req, timeout=15.0):
                if req.full_url.endswith("SHA256SUMS.txt"):
                    return _FakeResp(bad_sums)
                return _FakeResp(pkg_bytes)

            with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen_bad):
                with self.assertRaises(ValueError):
                    download_and_verify_package(release, dest_dir=dest_dir)
            self.assertEqual(os.listdir(dest_dir), [])

    def test_cli_check_update_json(self) -> None:
        fake_res = {"status": "up_to_date", "current_version": "2.0.0"}
        with mock.patch("fancontrol.cli.check_for_updates", return_value=fake_res), mock.patch("builtins.print") as mp:
            rc = cli_main(["check-update", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(mp.call_args[0][0])
        self.assertEqual(parsed["status"], "up_to_date")


class TestGuiConstructors(unittest.TestCase):
    def test_gtk4_widget_constructor_properties_valid(self) -> None:
        gui_files = [
            Path(__file__).resolve().parent.parent / "fancontrol" / "gui.py",
            Path(__file__).resolve().parent.parent / "fancontrol" / "charts.py",
        ]
        calls = []
        for path in gui_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in ("Gtk", "Adw")
                ):
                    kw_names = [kw.arg for kw in node.keywords if kw.arg is not None]
                    self.assertNotIn(
                        "size_request",
                        kw_names,
                        f"{path.name}:{node.lineno} passes invalid size_request kwarg; use set_size_request()",
                    )
                    calls.append((path.name, node.lineno, node.func.value.id, node.func.attr, kw_names))

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                import gi

                gi.require_version("Gtk", "4.0")
                gi.require_version("Adw", "1")
                from gi.repository import Adw, GObject, Gtk
        except (ImportError, ValueError):
            return

        modules = {"Gtk": Gtk, "Adw": Adw}
        for filename, lineno, mod_name, cls_name, kw_names in calls:
            cls = getattr(modules[mod_name], cls_name, None)
            if not isinstance(cls, type) or not issubclass(cls, GObject.GObject):
                continue
            valid_props = {ps.name.replace("-", "_") for ps in GObject.list_properties(cls)}
            for kw in kw_names:
                self.assertIn(
                    kw.replace("-", "_"),
                    valid_props,
                    f"{filename}:{lineno} passes unknown GObject property {kw!r} to {mod_name}.{cls_name}",
                )


if __name__ == "__main__":
    unittest.main()
