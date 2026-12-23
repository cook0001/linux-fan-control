# Linux Fan Control

Hardware fan controller and thermal monitor for Linux and GNOME. Supports Apple SMC (`/sys/devices/platform/applesmc.*`) and generic Linux `hwmon` PWM fan controllers.

For native macOS AppleSMC support, see the companion Swift repository, `ThermalCtl`.

## Architecture

- **Daemon (`linux-fan-controld`)**: Root-owned `systemd` service managing the 1-second hardware control loop, 60-second rolling telemetry buffer, safety alerts, and line-delimited Unix-socket IPC (`/run/linux-fan-control/daemon.sock`).
- **Desktop App (`linux-fan-gui`)**: GTK4 + Libadwaita interface with live `Gtk.DrawingArea` curve and telemetry charts, dynamic sensor discovery, tuning controls, and hardware sensor listing.
- **System Tray (`linux-fan-tray`)**: Ayatana AppIndicator top-panel readout with quick profile switching.
- **CLI (`linux-fan-control`)**: Terminal interface for querying telemetry, switching profiles, locking manual speeds, or restoring hardware firmware control.

### Security Model

Hardware writes are restricted to the root-owned background daemon. No world-writable (`0666`) sysfs udev rules or configuration files are created.

- Non-daemon clients operate strictly in read-only monitoring mode.
- The daemon authenticates mutating IPC requests via `SO_PEERCRED`, allowing `root`, members of `fancontrol`/`sudo`/`wheel`/`adm`, or UIDs listed in `/etc/linux-fan-control/authorized_uids`.
- Configuration is stored atomically at `/etc/linux-fan-control/config.json` with `0644` permissions.
- Signal traps (`SIGINT`, `SIGTERM`) restore automatic hardware firmware control on daemon shutdown.

## Features

- **Control modes**: Explicit `firmware` (SMC/BIOS automatic) mode, built-in presets (`quiet`, `balanced`, `performance`, `maximum`), editable `custom` curves, and per-fan or synchronized manual locks.
- **Normalized curves**: Curves store `(temperature °C, effort %)` pairs mapped dynamically to each fan's hardware RPM or PWM range. Legacy v1 RPM configurations migrate automatically on load.
- **Acoustic smoothing and hysteresis**: Monotonic time-window moving-average spike filter, configurable temperature deadband with peak reset, and rate-limited step-down (`%/s`).
- **Dynamic sensor selection**: Tracks peak CPU/GPU temperature, CPU only, individual detected GPUs, or thermal average.
- **Safety protection**: Emergency temperature clamp forces all fans to 100% regardless of active mode, alongside multi-fan tachometer stall detection.

## Setup

Install the desktop launcher and CLI wrappers:

```bash
./scripts/setup-desktop.sh
```

Install and start the root `systemd` daemon (authorizes the invoking desktop user automatically):

```bash
sudo ./scripts/enable-control.sh
```

Common commands:

```bash
linux-fan-control status
linux-fan-control set-profile balanced
linux-fan-control set-percent 50
linux-fan-control auto
linux-fan-gui
linux-fan-tray
```

Snap packaging metadata is maintained in `snap/snapcraft.yaml` (`base: core26`, `confinement: classic`).

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## Support

Support ongoing work via [GitHub Sponsors](https://github.com/sponsors/cook0001) or [Ko-fi](https://ko-fi.com/patchcraft).

## License

Linux Fan Control is dual-licensed:

- **Open Source (CPAL-1.0):** Licensed under the [Common Public Attribution License Version 1.0 (CPAL-1.0)](LICENSE). Distributions and External Deployments (including network services) of Covered Code or Modifications must make corresponding Source Code available under CPAL-1.0, preserve Exhibit A notices, and display Exhibit B attribution (`Powered by Linux Fan Control (PatchCraft)`, `Copyright (c) 2026 Daniel Cook (cook0001). All Rights Reserved.`, `https://github.com/cook0001/linux-fan-control`).
- **Commercial License:** Closed-source forks, white-labeling, OEM bundling, and attribution waivers are available under a Commercial License from Daniel Cook (d/b/a PatchCraft). See [COMMERCIAL-LICENSE.md](COMMERCIAL-LICENSE.md) and [patchcraft.dev/licensing/](https://patchcraft.dev/licensing/).

See [NOTICE](NOTICE) (including 17 U.S.C. § 1202 Copyright Management Information notice), [TRADEMARKS.md](TRADEMARKS.md), and [DISCLAIMER.md](DISCLAIMER.md) for trademark boundaries and domain-specific safety/operational disclaimers.
