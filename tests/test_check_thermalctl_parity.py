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

"""Tests for .github/scripts/check_thermalctl_parity.py."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / ".github" / "scripts" / "check_thermalctl_parity.py"

_spec = importlib.util.spec_from_file_location("check_thermalctl_parity", SCRIPT)
assert _spec and _spec.loader
parity = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(parity)


def _write_matching_trees(linux_root: Path, macos_root: Path) -> None:
    (linux_root / "tests" / "fixtures").mkdir(parents=True)
    (linux_root / "fancontrol").mkdir(parents=True)
    (macos_root / "Tests" / "Fixtures").mkdir(parents=True)
    (macos_root / "Sources" / "ThermalCtlCore").mkdir(parents=True)

    vec = json.dumps({"cases": [{"name": "c1", "steps": [{"t": 0, "temp": 50, "expected_pct": 10.0}]}]})
    (linux_root / "tests" / "fixtures" / "curve_vectors.json").write_text(vec, encoding="utf-8")
    (macos_root / "Tests" / "Fixtures" / "curve_vectors.json").write_text(vec, encoding="utf-8")

    (linux_root / "fancontrol" / "daemon.py").write_text(
        'READ_ONLY_ACTIONS = frozenset({"status", "summary"})\n'
        'if action == "status": pass\n'
        'elif action == "summary": pass\n'
        'elif action == "set_profile": pass\n',
        encoding="utf-8",
    )
    (macos_root / "Sources" / "ThermalCtlCore" / "DaemonController.swift").write_text(
        'private static let readOnlyActions: Set<String> = ["status", "summary"]\n'
        'switch action {\n'
        'case "status": break\n'
        'case "summary": break\n'
        'case "set_profile": break\n}\n',
        encoding="utf-8",
    )
    (linux_root / "fancontrol" / "curves.py").write_text(
        'VALID_PROFILES = ("firmware", "balanced", "custom")\n',
        encoding="utf-8",
    )
    (macos_root / "Sources" / "ThermalCtlCore" / "CurveEngine.swift").write_text(
        'public enum FanProfile {\n'
        '    public static let validNames: [String] = ["firmware", "balanced", "custom"]\n}\n',
        encoding="utf-8",
    )
    (linux_root / "fancontrol" / "config.py").write_text(
        'CONFIG_VERSION = 2\n'
        'DEFAULT_CONFIG: dict = {\n'
        '    "version": CONFIG_VERSION,\n'
        '    "active_profile": "balanced",\n'
        '    "tuning": {"hysteresis_deadband": 2.0},\n'
        '    "alerts": {"enabled": True},\n'
        '    "power": {"battery_profile": "quiet"},\n'
        '}\n',
        encoding="utf-8",
    )
    (macos_root / "Sources" / "ThermalCtlCore" / "Models.swift").write_text(
        'public struct TuningConfig { enum CodingKeys: String, CodingKey { case hysteresisDeadband = "hysteresis_deadband" } }\n'
        'public struct AlertsConfig { enum CodingKeys: String, CodingKey { case enabled } }\n'
        'public struct PowerConfig { enum CodingKeys: String, CodingKey { case batteryProfile = "battery_profile" } }\n'
        'public struct ThermalConfig {\n'
        '    enum CodingKeys: String, CodingKey {\n'
        '        case version\n'
        '        case activeProfile = "active_profile"\n'
        '        case tuning\n'
        '        case alerts\n'
        '        case power\n'
        '    }\n'
        '    public static let currentVersion = 2\n'
        '}\n',
        encoding="utf-8",
    )


class ThermalCtlParityTests(unittest.TestCase):
    def test_matching_trees_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lr = Path(td) / "linux"
            mr = Path(td) / "macos"
            _write_matching_trees(lr, mr)
            self.assertEqual(parity.check_parity(lr, mr), [])

    def test_detects_vector_and_ipc_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lr = Path(td) / "linux"
            mr = Path(td) / "macos"
            _write_matching_trees(lr, mr)
            (mr / "Tests" / "Fixtures" / "curve_vectors.json").write_text('{"cases": []}', encoding="utf-8")
            (lr / "fancontrol" / "daemon.py").write_text(
                'READ_ONLY_ACTIONS = frozenset({"status"})\n'
                'if action == "status": pass\n'
                'elif action == "new_linux_only": pass\n',
                encoding="utf-8",
            )
            problems = parity.check_parity(lr, mr)
            self.assertTrue(any("curve-vectors-mismatch" in p for p in problems))
            self.assertTrue(any("ipc-readonly-mismatch" in p for p in problems))
            self.assertTrue(any("ipc-actions-mismatch" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
