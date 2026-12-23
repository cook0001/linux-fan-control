# Hardware & Thermal Control Risk Disclaimer

Linux Fan Control (`linux-fan-controld`) operates with root privileges via `systemd` and writes directly to hardware PWM and AppleSMC fan interfaces (`/sys/devices/platform/applesmc.*` and Linux `hwmon` sysfs nodes).

## 1. Hardware & Thermal Risk

Overriding firmware, BIOS, or OEM fan curves carries inherent risk of component overheating, thermal throttling, unexpected power-offs, reduced battery/component lifespan, or permanent hardware damage — especially if sensor mappings change across kernel updates or custom curves set overly aggressive low-RPM thresholds.

## 2. User Responsibility & Assumption of Risk

- Verify detected sensor channels and fan tachometer feedback before deploying custom curves.
- Built-in emergency thermal clamps and stall detection are best-effort safeguards, not certified hardware safety interlocks.
- You assume full responsibility and all risk for hardware damage, data loss, or system instability resulting from running Linux Fan Control.

## 3. Non-Affiliation & Trademarks

Linux is the registered trademark of Linus Torvalds. Apple and Mac are trademarks of Apple Inc. Linux Fan Control is an independent project and is not affiliated with or endorsed by any hardware vendor.

## 4. No Warranty

Linux Fan Control is provided "as is" under [LICENSE](LICENSE) (CPAL-1.0) or an executed Commercial License, without warranty of any kind.
