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

"""Command-line interface for querying status and controlling the fan daemon."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional, Sequence

from .client import FanClient
from .curves import VALID_PROFILES
from .daemon import FanDaemon
from .updater import check_for_updates


def format_status(status: dict) -> str:
    lines = []
    daemon_state = "connected" if status.get("daemon_connected") else "disconnected (read-only)"
    mode = status.get("mode", "unknown")
    profile = status.get("curve", {}).get("active_profile", "unknown")
    lines.append(f"Host:          {status.get('machine_model', 'Unknown')} ({status.get('platform', 'unknown')})")
    lines.append(f"Daemon:        {daemon_state}")
    lines.append(f"Mode:          {mode} (profile: {profile})")
    power_src = status.get("power_source", "ac")
    sleep_st = status.get("sleep_state", "awake")
    power_info = status.get("power", {})
    auto_note = ""
    if power_info.get("battery_auto_profile_enabled"):
        bprof = power_info.get("battery_profile", "quiet")
        act = " [active]" if power_info.get("auto_profile_active") else ""
        auto_note = f" | battery auto-profile: {bprof}{act}"
    lines.append(f"Power:         {power_src} | sleep: {sleep_st}{auto_note}")

    fans = status.get("fans", [])
    if not fans:
        lines.append("Fans:          none detected")
    for f in fans:
        ctl = "manual" if f.get("manual_mode") else "firmware"
        curr = f.get("current_rpm")
        tgt = f.get("target_rpm")
        curr_s = f"{curr} RPM" if curr is not None else "N/A"
        tgt_s = f"{tgt} RPM" if tgt is not None else "N/A"
        pct = f.get("percent", 0.0)
        lines.append(
            f"Fan:           {f['label']} ({f['id']}, {f['driver']}, {ctl}) "
            f"- {curr_s} ({pct:.0f}%, target {tgt_s}, range {f['min_rpm']}-{f['max_rpm']} RPM)"
        )

    temps = status.get("temperatures", {})
    lines.append(f"Control Temp:  {temps.get('control_temp', 0.0):.1f} °C (source: {temps.get('source', 'max')})")
    lines.append(f"CPU Temp:      {temps.get('cpu_temp', 0.0):.1f} °C ({temps.get('cpu_label', 'CPU')})")
    for g in temps.get("gpu_temps", []):
        lines.append(f"GPU Temp:      {g['name']}: {g['temp']:.1f} °C")

    conflicts = status.get("conflicts", [])
    if conflicts:
        lines.append(f"Conflicts:     {', '.join(conflicts)}")

    alerts = status.get("active_alerts", [])
    for a in alerts:
        lines.append(f"Alert [{a.get('level', 'info')}]: {a.get('title')}: {a.get('message')}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="linux-fan-control", description="Fan control CLI")
    parser.add_argument("--socket", help="Override daemon Unix socket path")
    subparsers = parser.add_subparsers(dest="command")

    status_p = subparsers.add_parser("status", help="Show fan speeds, temperatures, and daemon state")
    status_p.add_argument("--json", action="store_true", dest="as_json", help="Emit raw JSON status")

    prof_p = subparsers.add_parser("set-profile", help="Switch active profile")
    prof_p.add_argument("name", choices=list(VALID_PROFILES), help="Profile name")

    rpm_p = subparsers.add_parser("set-rpm", help="Lock fan speed to a fixed RPM")
    rpm_p.add_argument("rpm", type=int, help="Target RPM")
    rpm_p.add_argument("--fan", default="all", help="Fan ID or 'all' (default: all)")

    pct_p = subparsers.add_parser("set-percent", help="Lock fan speed to a normalized percentage (0-100)")
    pct_p.add_argument("percent", type=float, help="Target percent (0-100)")
    pct_p.add_argument("--fan", default="all", help="Fan ID or 'all' (default: all)")

    subparsers.add_parser("auto", help="Hand fan control back to hardware firmware")
    chk_p = subparsers.add_parser("check-update", help="Check GitHub Releases for a newer stable version")
    chk_p.add_argument("--json", action="store_true", dest="as_json", help="Emit raw JSON update status")
    subparsers.add_parser("daemon", help="Run the fan control daemon in the foreground")
    subparsers.add_parser("gui", help="Launch the Linux GTK4 GUI")
    subparsers.add_parser("tray", help="Launch the Linux system tray indicator")

    args = parser.parse_args(argv)
    client = FanClient(socket_path=args.socket)

    if args.command in (None, "status"):
        status = client.get_status()
        if getattr(args, "as_json", False):
            print(json.dumps(status, indent=2))
        else:
            print(format_status(status))
        return 0

    if args.command == "set-profile":
        if client.set_profile(args.name):
            print(f"Profile set to {args.name}")
            return 0
        print(f"Failed to set profile: {client.last_error}", file=sys.stderr)
        return 1

    if args.command == "set-rpm":
        if client.set_manual_rpm(args.fan, args.rpm):
            print(f"Manual speed set to {args.rpm} RPM ({args.fan})")
            return 0
        print(f"Failed to set RPM: {client.last_error}", file=sys.stderr)
        return 1

    if args.command == "set-percent":
        if client.set_manual_percent(args.fan, args.percent):
            print(f"Manual speed set to {args.percent:.1f}% ({args.fan})")
            return 0
        print(f"Failed to set percent: {client.last_error}", file=sys.stderr)
        return 1

    if args.command == "auto":
        if client.reset_auto():
            print("Hardware firmware fan control restored")
            return 0
        print(f"Failed to restore firmware control: {client.last_error}", file=sys.stderr)
        return 1

    if args.command == "check-update":
        res = check_for_updates()
        if getattr(args, "as_json", False):
            print(json.dumps(res, indent=2))
            return 0 if res.get("status") != "error" else 1
        st = res.get("status")
        if st == "update_available":
            print(
                f"Update available: Linux Fan Control v{res.get('latest_version')} "
                f"(current: v{res.get('current_version')})"
            )
            print(f"Release page: {res.get('html_url')}")
            return 0
        if st == "up_to_date":
            print(f"Linux Fan Control v{res.get('current_version')} is up to date.")
            return 0
        if st == "managed_by_snap":
            print(res.get("message", "Updates are managed automatically by Snap."))
            return 0
        print(f"Update check failed: {res.get('message', 'unknown error')}", file=sys.stderr)
        return 1

    if args.command == "daemon":
        daemon = FanDaemon(socket_path=args.socket)
        daemon.run()
        return 0

    if args.command == "gui":
        from .gui import main as gui_main

        return int(gui_main([]))

    if args.command == "tray":
        from .tray import main as tray_main

        return int(tray_main() or 0)

    return 0


if __name__ == "__main__":
    sys.exit(main())
