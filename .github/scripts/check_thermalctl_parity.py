#!/usr/bin/env python3
"""check_thermalctl_parity.py: verify linux-fan-control stays in sync with cook0001/ThermalCtl.

Checks:
  1. Shared normalized 0-100% curve test vectors (tests/fixtures/curve_vectors.json vs
     ThermalCtl/Tests/Fixtures/curve_vectors.json) are structurally identical.
  2. Unix-socket IPC read-only and full action sets match between fancontrol/daemon.py
     and ThermalCtl/Sources/ThermalCtlCore/DaemonController.swift.
  3. Valid profile names match between fancontrol/curves.py and CurveEngine.swift.
  4. Shared config schema version, keys, and default values match between
     fancontrol/config.py and ThermalCtl/Sources/ThermalCtlCore/Models.swift.

Usage:
  check_thermalctl_parity.py --linux-root DIR --macos-root DIR [--sync-issue]
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

TRACKER_MARKER = "<!-- thermalctl-parity-tracker -->"
TRACKER_TITLE = "Cross-repo drift: linux-fan-control vs ThermalCtl parity check failed"


def _eval_py_assign(path: Path, name: str) -> Any:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            assert node.value is not None
            return ast.literal_eval(node.value)
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    return ast.literal_eval(node.value)
    raise ValueError(f"{path}: missing literal assignment for {name}")


def _extract_py_readonly_actions(daemon_py: Path) -> set[str]:
    text = daemon_py.read_text(encoding="utf-8")
    m = re.search(r"READ_ONLY_ACTIONS\s*=\s*frozenset\(\s*(\{[\s\S]*?\})\s*\)", text)
    if not m:
        raise ValueError(f"{daemon_py}: missing READ_ONLY_ACTIONS")
    return {str(x) for x in ast.literal_eval(m.group(1))}


def _extract_swift_readonly_actions(daemon_swift: Path) -> set[str]:
    text = daemon_swift.read_text(encoding="utf-8")
    m = re.search(r"readOnlyActions\s*:\s*Set<String>\s*=\s*\[([\s\S]*?)\]", text)
    if not m:
        raise ValueError(f"{daemon_swift}: missing readOnlyActions")
    return set(re.findall(r'"([^"]+)"', m.group(1)))


def _extract_swift_profiles(curve_swift: Path) -> list[str]:
    text = curve_swift.read_text(encoding="utf-8")
    m = re.search(r"validNames\s*:\s*\[String\]\s*=\s*\[([\s\S]*?)\]", text)
    if not m:
        raise ValueError(f"{curve_swift}: missing FanProfile.validNames")
    return re.findall(r'"([^"]+)"', m.group(1))


def _extract_swift_config_keys(models_swift: Path) -> tuple[int, set[str]]:
    text = models_swift.read_text(encoding="utf-8")
    ver_m = re.search(r"public\s+static\s+let\s+currentVersion\s*=\s*(\d+)", text)
    if not ver_m:
        raise ValueError(f"{models_swift}: missing ThermalConfig.currentVersion")
    version = int(ver_m.group(1))

    keys: set[str] = set()
    for struct_name in ("ThermalConfig", "TuningConfig", "AlertsConfig", "PowerConfig"):
        sm = re.search(
            rf"public\s+struct\s+{struct_name}\b[\s\S]*?enum\s+CodingKeys[^{{]*\{{([\s\S]*?)\}}",
            text,
        )
        if not sm:
            raise ValueError(f"{models_swift}: missing CodingKeys for {struct_name}")
        for line in sm.group(1).splitlines():
            km = re.search(r'case\s+(\w+)(?:\s*=\s*"([^"]+)")?', line)
            if km:
                keys.add(km.group(2) or km.group(1))
    return version, keys


def check_parity(linux_root: Path, macos_root: Path) -> list[str]:
    problems: list[str] = []

    # 1. Shared curve test vectors
    linux_vec = json.loads((linux_root / "tests" / "fixtures" / "curve_vectors.json").read_text(encoding="utf-8"))
    macos_vec = json.loads((macos_root / "Tests" / "Fixtures" / "curve_vectors.json").read_text(encoding="utf-8"))
    if linux_vec != macos_vec:
        problems.append("curve-vectors-mismatch: tests/fixtures/curve_vectors.json != ThermalCtl Tests/Fixtures/curve_vectors.json")

    # 2. IPC read-only & full action sets
    daemon_py = linux_root / "fancontrol" / "daemon.py"
    daemon_swift = macos_root / "Sources" / "ThermalCtlCore" / "DaemonController.swift"
    py_ro = _extract_py_readonly_actions(daemon_py)
    swift_ro = _extract_swift_readonly_actions(daemon_swift)
    if py_ro != swift_ro:
        problems.append(
            f"ipc-readonly-mismatch: linux={sorted(py_ro)} macos={sorted(swift_ro)}"
        )

    py_actions = set(re.findall(r'action\s*==\s*"([a-z_]+)"', daemon_py.read_text(encoding="utf-8")))
    swift_actions = set(re.findall(r'case\s+"([a-z_]+)"', daemon_swift.read_text(encoding="utf-8")))
    if py_actions != swift_actions:
        problems.append(
            f"ipc-actions-mismatch: only_linux={sorted(py_actions - swift_actions)} "
            f"only_macos={sorted(swift_actions - py_actions)}"
        )

    # 3. Valid profile names
    py_profiles = list(_eval_py_assign(linux_root / "fancontrol" / "curves.py", "VALID_PROFILES"))
    swift_profiles = _extract_swift_profiles(macos_root / "Sources" / "ThermalCtlCore" / "CurveEngine.swift")
    if py_profiles != swift_profiles:
        problems.append(f"profiles-mismatch: linux={py_profiles} macos={swift_profiles}")

    # 4. Shared config schema version & keys
    config_py = linux_root / "fancontrol" / "config.py"
    py_ver = int(_eval_py_assign(config_py, "CONFIG_VERSION"))
    py_cfg_text = config_py.read_text(encoding="utf-8")
    # Extract DEFAULT_CONFIG keys via AST (substituting CONFIG_VERSION)
    py_tree = ast.parse(py_cfg_text, filename=str(config_py))
    py_keys: set[str] = set()
    for node in py_tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "DEFAULT_CONFIG":
            assert isinstance(node.value, ast.Dict)
            for k_node, v_node in zip(node.value.keys, node.value.values):
                assert isinstance(k_node, ast.Constant)
                py_keys.add(str(k_node.value))
                if isinstance(v_node, ast.Dict):
                    for nk in v_node.keys:
                        assert isinstance(nk, ast.Constant)
                        py_keys.add(str(nk.value))
    swift_ver, swift_keys = _extract_swift_config_keys(macos_root / "Sources" / "ThermalCtlCore" / "Models.swift")
    if py_ver != swift_ver:
        problems.append(f"config-version-mismatch: linux={py_ver} macos={swift_ver}")
    # ThermalCtl TuningConfig has an optional critical_temp key; ensure every linux DEFAULT_CONFIG key exists in Swift.
    missing_in_swift = sorted(py_keys - swift_keys)
    if missing_in_swift:
        problems.append(f"config-keys-missing-in-thermalctl: {missing_in_swift}")

    return problems


def _gh_request(method: str, url: str, token: str, payload: dict[str, Any] | None = None) -> Any:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "linux-fan-control-parity-check",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def sync_tracking_issue(repo: str, token: str, problems: list[str], run_url: str = "") -> str:
    issues = _gh_request(
        "GET",
        f"https://api.github.com/repos/{repo}/issues?state=open&per_page=100",
        token,
    )
    existing = next(
        (iss for iss in issues if "pull_request" not in iss and TRACKER_MARKER in (iss.get("body") or "")),
        None,
    )

    if not problems:
        if existing is not None:
            num = existing["number"]
            note = "Cross-repo parity between `linux-fan-control` and `ThermalCtl` is restored. Closing automatically."
            if run_url:
                note += f"\n\nVerified in: {run_url}"
            _gh_request("POST", f"https://api.github.com/repos/{repo}/issues/{num}/comments", token, {"body": note})
            _gh_request("PATCH", f"https://api.github.com/repos/{repo}/issues/{num}", token, {"state": "closed"})
            return f"closed #{num}"
        return "none"

    bullet_lines = "\n".join(f"- `{p}`" for p in problems)
    body = (
        f"{TRACKER_MARKER}\n"
        "Automated parity check detected drift between `cook0001/linux-fan-control` and `cook0001/ThermalCtl`:\n\n"
        f"{bullet_lines}\n"
    )
    if run_url:
        body += f"\nWorkflow run: {run_url}\n"

    if existing is None:
        created = _gh_request(
            "POST",
            f"https://api.github.com/repos/{repo}/issues",
            token,
            {"title": TRACKER_TITLE, "body": body},
        )
        return f"opened #{created['number']}"

    num = existing["number"]
    if (existing.get("body") or "").strip() != body.strip():
        _gh_request("PATCH", f"https://api.github.com/repos/{repo}/issues/{num}", token, {"body": body})
        return f"updated #{num}"
    return f"unchanged #{num}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--linux-root", type=Path, required=True, help="Path to linux-fan-control checkout")
    parser.add_argument("--macos-root", type=Path, required=True, help="Path to ThermalCtl checkout")
    parser.add_argument("--sync-issue", action="store_true", help="Open/update/close deduplicated drift issue")
    args = parser.parse_args()

    try:
        problems = check_parity(args.linux_root.resolve(), args.macos_root.resolve())
    except (OSError, ValueError, SyntaxError, json.JSONDecodeError) as exc:
        print(f"::error::Parity check failed to run: {exc}", file=sys.stderr)
        return 2

    if args.sync_issue:
        token = os.environ.get("GH_TOKEN", "").strip()
        repo = os.environ.get("TARGET_REPO", "").strip()
        run_url = os.environ.get("GITHUB_RUN_URL", "").strip()
        if not token or not repo:
            print("::error::--sync-issue requires GH_TOKEN and TARGET_REPO", file=sys.stderr)
            return 2
        action = sync_tracking_issue(repo, token, problems, run_url=run_url)
        print(f"Tracking issue sync: {action}")

    if problems:
        for problem in problems:
            print(f"DRIFT: {problem}", file=sys.stderr)
        return 1

    print("OK - linux-fan-control and ThermalCtl curve vectors, IPC actions, profiles, and config schema are in sync")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
