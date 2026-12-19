## Summary & Root Cause

Describe the problem being solved, the underlying root cause, and what this PR changes.

## Thermal Safety & Privilege Impact

List which subsystems and invariants this change touches (for example: `SO_PEERCRED` IPC authorization, no `0666` udev/sysfs rules, `systemd` hardening in `linux-fan-controld.service` / `enable-control.sh`, emergency 100% temperature clamp, `SIGINT`/`SIGTERM` firmware handover, atomic `0644` config writes, or `ThermalCtl` protocol parity) and explain how those invariants remain intact.

## Verification

Check every command you ran locally and summarize the real output:

- [ ] `python3 -m py_compile fancontrol/*.py tests/*.py`
- [ ] `bash -n scripts/*.sh && sh -n bin/*`
- [ ] `python3 -W error -m unittest discover -s tests -v`
- [ ] `python3 .github/scripts/check_agent_policy.py --root .`

**Not verified locally:** (Explicitly state what could not be verified, such as live Linux `applesmc`/`hwmon` hardware writes, GTK4 GUI rendering, or `systemd`/Snap runtime tests.)

## AI Assistance Disclosure

State honestly whether an AI coding agent was used to draft, analyze, or modify any part of this PR. If yes, note which parts it assisted with and confirm that you reviewed and understand every changed line.

## Pre-Merge Checklist

- [ ] No world-writable (`0666`/`0777`) udev, sysfs, socket, or config permissions were introduced.
- [ ] `SO_PEERCRED` auth, `systemd` hardening, emergency clamp, and firmware handover remain intact.
- [ ] `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, and `.github/CODEOWNERS` are intact.
- [ ] Unit tests under `tests/` were added or updated for behavioral changes.
