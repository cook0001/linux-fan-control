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

"""Non-forced, opt-in GitHub Releases updater for Linux Fan Control."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__

REPO_SLUG = "cook0001/linux-fan-control"
PROXY_LATEST_RELEASE_URL = "https://updates.patchcraft.dev/linux-fan-control/releases/latest"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
DEFAULT_RELEASES_PAGE = f"https://github.com/{REPO_SLUG}/releases"
ALLOWED_HOSTS = frozenset({"github.com", "api.github.com"})
ALLOWED_METADATA_HOSTS = ALLOWED_HOSTS | frozenset({"updates.patchcraft.dev"})


def parse_semver(raw: str) -> Optional[Tuple[int, int, int]]:
    """Parse stable 'vX.Y.Z' or 'X.Y.Z' into (major, minor, patch); reject pre-releases."""
    s = raw.strip()
    if s.startswith(("v", "V")):
        s = s[1:]
    if not s or "-" in s or "+" in s:
        return None
    parts = s.split(".")
    if len(parts) not in (2, 3):
        return None
    try:
        major = int(parts[0])
        minor = int(parts[1])
        patch = int(parts[2]) if len(parts) == 3 else 0
    except ValueError:
        return None
    if major < 0 or minor < 0 or patch < 0:
        return None
    return (major, minor, patch)


def is_allowed_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return host in ALLOWED_HOSTS or host.endswith(".githubusercontent.com")


def is_allowed_metadata_url(url: str) -> bool:
    if is_allowed_url(url):
        return True
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    return parsed.scheme.lower() == "https" and (parsed.hostname or "").lower() in ALLOWED_METADATA_HOSTS


def parse_sha256sums(text: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest = parts[0].lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            continue
        name = parts[1].strip()
        if name.startswith("*"):
            name = name[1:]
        base = os.path.basename(name)
        if base:
            result[base] = digest
    return result


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def detect_install_method() -> str:
    if os.environ.get("SNAP"):
        return "snap"
    if shutil.which("dpkg-query"):
        try:
            res = subprocess.run(
                ["dpkg-query", "-W", "-f=${Status}", "linux-fan-control"],
                capture_output=True,
                text=True,
                check=False,
                timeout=2.0,
            )
            if res.returncode == 0 and "install ok installed" in res.stdout:
                return "deb"
        except (OSError, subprocess.SubprocessError):
            pass
    if shutil.which("rpm"):
        try:
            res = subprocess.run(
                ["rpm", "-q", "linux-fan-control"],
                capture_output=True,
                text=True,
                check=False,
                timeout=2.0,
            )
            if res.returncode == 0:
                return "rpm"
        except (OSError, subprocess.SubprocessError):
            pass
    return "source"


class UpdatePreferences:
    """User-owned opt-in preferences for non-forced update checks."""

    def __init__(self, path: Optional[str] = None) -> None:
        if path is None:
            xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
            path = os.path.join(xdg, "linux-fan-control", "updater.json")
        self.path = path
        self.auto_check_enabled: bool = False
        self.skipped_version: Optional[str] = None
        self.last_checked_at: float = 0.0
        self.load()

    def load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.auto_check_enabled = bool(data.get("auto_check_enabled", False))
                skipped = data.get("skipped_version")
                self.skipped_version = str(skipped) if isinstance(skipped, str) and skipped else None
                self.last_checked_at = float(data.get("last_checked_at", 0.0) or 0.0)
        except Exception:
            pass

    def save(self) -> bool:
        try:
            Path(os.path.dirname(self.path) or ".").mkdir(parents=True, exist_ok=True)
            payload = {
                "auto_check_enabled": bool(self.auto_check_enabled),
                "skipped_version": self.skipped_version,
                "last_checked_at": float(self.last_checked_at),
            }
            tmp = f"{self.path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def should_run_auto_check(self, now: Optional[float] = None, interval_sec: float = 86400.0) -> bool:
        if not self.auto_check_enabled:
            return False
        ts = time.time() if now is None else float(now)
        if self.last_checked_at <= 0.0:
            return True
        return (ts - self.last_checked_at) >= interval_sec


def parse_latest_release(
    payload: Dict[str, Any],
    current_version: str = __version__,
    install_method: str = "source",
) -> Dict[str, Any]:
    curr_sv = parse_semver(current_version)
    if curr_sv is None:
        return {"status": "error", "message": f"Invalid current version: {current_version}"}

    if payload.get("draft") or payload.get("prerelease"):
        return {
            "status": "up_to_date",
            "current_version": ".".join(map(str, curr_sv)),
            "install_method": install_method,
        }

    tag_name = str(payload.get("tag_name") or "")
    remote_sv = parse_semver(tag_name)
    if remote_sv is None or remote_sv <= curr_sv:
        return {
            "status": "up_to_date",
            "current_version": ".".join(map(str, curr_sv)),
            "install_method": install_method,
        }

    html_url = str(payload.get("html_url") or "")
    if not is_allowed_url(html_url):
        return {"status": "error", "message": "Release URL is missing or disallowed"}

    asset_name: Optional[str] = None
    asset_url: Optional[str] = None
    checksums_url: Optional[str] = None

    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        dl_url = str(asset.get("browser_download_url") or "")
        if not name or not is_allowed_url(dl_url):
            continue
        if name == "SHA256SUMS.txt":
            checksums_url = dl_url
        elif install_method == "deb" and name.endswith(".deb"):
            asset_name = name
            asset_url = dl_url
        elif install_method == "rpm" and name.endswith(".rpm"):
            asset_name = name
            asset_url = dl_url

    latest_ver = ".".join(map(str, remote_sv))
    return {
        "status": "update_available",
        "current_version": ".".join(map(str, curr_sv)),
        "latest_version": latest_ver,
        "tag_name": tag_name,
        "release_notes": str(payload.get("body") or ""),
        "html_url": html_url,
        "asset_name": asset_name,
        "asset_url": asset_url,
        "checksums_url": checksums_url,
        "install_method": install_method,
        "published_at": payload.get("published_at"),
    }


def check_for_updates(
    current_version: str = __version__,
    install_method: Optional[str] = None,
    endpoint_url: str = PROXY_LATEST_RELEASE_URL,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    method = install_method or detect_install_method()
    if method == "snap":
        return {
            "status": "managed_by_snap",
            "current_version": current_version,
            "install_method": "snap",
            "message": "Updates are managed automatically by Snap.",
        }
    candidates = [endpoint_url]
    if endpoint_url == PROXY_LATEST_RELEASE_URL:
        candidates.append(LATEST_RELEASE_URL)

    last_err = "Disallowed update endpoint"
    for url in candidates:
        if not is_allowed_metadata_url(url):
            last_err = "Disallowed update endpoint"
            continue
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"linux-fan-control/{current_version}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if getattr(resp, "status", 200) >= 400:
                    last_err = f"Update API returned HTTP {resp.status}"
                    continue
                payload = json.loads(resp.read().decode("utf-8"))
            return parse_latest_release(payload, current_version=current_version, install_method=method)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
            last_err = str(e)
    return {"status": "error", "message": last_err}


def download_and_verify_package(
    release: Dict[str, Any],
    dest_dir: Optional[str] = None,
    timeout: float = 60.0,
) -> str:
    asset_name = release.get("asset_name")
    asset_url = release.get("asset_url")
    checksums_url = release.get("checksums_url")
    if not asset_name or not asset_url:
        raise ValueError("Release does not include a matching package for this OS.")
    if not checksums_url:
        raise ValueError("Release is missing SHA256SUMS.txt.")
    if not is_allowed_url(str(asset_url)) or not is_allowed_url(str(checksums_url)):
        raise ValueError("Blocked non-GitHub download URL.")

    sum_req = urllib.request.Request(
        str(checksums_url),
        headers={"User-Agent": f"linux-fan-control/{__version__}"},
    )
    with urllib.request.urlopen(sum_req, timeout=timeout) as resp:
        sum_text = resp.read().decode("utf-8")
    sums = parse_sha256sums(sum_text)
    expected = sums.get(os.path.basename(str(asset_name)))
    if not expected:
        raise ValueError(f"SHA256SUMS.txt does not contain {asset_name}.")

    target_dir = dest_dir or f"/tmp/linux-fan-control-updates-{os.getuid()}"
    Path(target_dir).mkdir(parents=True, exist_ok=True)
    os.chmod(target_dir, 0o755)

    for entry in os.listdir(target_dir):
        if entry.endswith((".deb", ".rpm", ".tmp")):
            try:
                os.unlink(os.path.join(target_dir, entry))
            except OSError:
                pass

    safe_name = os.path.basename(str(asset_name))
    tmp_path = os.path.join(target_dir, f"{safe_name}.tmp")
    final_path = os.path.join(target_dir, safe_name)

    pkg_req = urllib.request.Request(
        str(asset_url),
        headers={"User-Agent": f"linux-fan-control/{__version__}"},
    )
    try:
        with urllib.request.urlopen(pkg_req, timeout=timeout) as resp, open(tmp_path, "wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
        actual = sha256_file(tmp_path)
        if actual != expected:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise ValueError(f"SHA-256 verification failed (expected {expected[:12]}..., got {actual[:12]}...).")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, final_path)
        return final_path
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def build_install_command(pkg_path: str, install_method: str) -> Optional[List[str]]:
    if install_method == "deb":
        if shutil.which("apt-get"):
            return ["pkexec", "apt-get", "install", "-y", pkg_path]
        return ["pkexec", "dpkg", "-i", pkg_path]
    if install_method == "rpm":
        if shutil.which("dnf"):
            return ["pkexec", "dnf", "install", "-y", pkg_path]
        return ["pkexec", "rpm", "-Uvh", pkg_path]
    return None
