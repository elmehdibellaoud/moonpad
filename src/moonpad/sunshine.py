"""Sunshine configuration, apps.json Sidecar hooks, and systemd helpers."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from moonpad.config import xdg_config_home
from moonpad.hardware import GpuEncoderInfo

DEFAULT_SUNSHINE_SERVICES = (
    "app-dev.lizardbyte.app.Sunshine.service",
    "sunshine.service",
)

GNOME_SHELL_UNITS = (
    "org.gnome.Shell@wayland.service",
    "org.gnome.Shell@ubuntu.service",
    "org.gnome.Shell@x11.service",
)


def read_sunshine_conf(path: Path) -> dict[str, str]:
    """Parse key = value pairs from sunshine.conf."""
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        result[key.strip()] = val.strip()
    return result


def set_sunshine_keys(path: Path, updates: dict[str, str], dry_run: bool = False) -> list[str]:
    """Update or append key = value entries in sunshine.conf preserving other lines."""
    if not updates:
        return []
    actions = [f"sunshine.conf: {k} = {v}" for k, v in updates.items()]
    if dry_run:
        return actions

    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    remaining = dict(updates)
    new_lines: list[str] = []

    for line in lines:
        matched_key = None
        for key in list(remaining.keys()):
            if re.match(rf"^\s*{re.escape(key)}\s*=", line):
                matched_key = key
                break
        if matched_key is not None:
            new_lines.append(f"{matched_key} = {remaining.pop(matched_key)}")
        else:
            new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key} = {val}")

    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return actions


def detect_sunshine_service(preferred: str = "") -> str:
    """Detect the active/installed Sunshine systemd user unit name."""
    candidates = [preferred] if preferred else []
    for svc in DEFAULT_SUNSHINE_SERVICES:
        if svc not in candidates:
            candidates.append(svc)

    if not shutil.which("systemctl"):
        return candidates[0]

    for svc in candidates:
        proc = subprocess.run(
            ["systemctl", "--user", "list-unit-files", svc],
            capture_output=True,
            text=True,
            check=False,
        )
        if svc in proc.stdout:
            return svc
    return candidates[0]


def sunshine_service_active(service: str) -> bool:
    if not shutil.which("systemctl"):
        return False
    proc = subprocess.run(
        ["systemctl", "--user", "is-active", "--quiet", service],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def restart_sunshine(service: str, enable: bool = False, dry_run: bool = False) -> list[str]:
    """Enable/start or restart Sunshine user service."""
    cmds: list[list[str]] = []
    if enable:
        cmds.append(["systemctl", "--user", "daemon-reload"])
        cmds.append(["systemctl", "--user", "enable", "--now", service])
    cmds.append(["systemctl", "--user", "restart", service])

    rendered = [shlex.join(c) for c in cmds]
    if dry_run:
        return rendered

    for cmd in cmds:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            print(
                f"WARNING: Command failed ({proc.returncode}): {shlex.join(cmd)}"
                + (f" — {err}" if err else ""),
                file=sys.stderr,
            )
    return rendered


def configure_vaapi_dropin(
    service: str,
    gpu: GpuEncoderInfo,
    dry_run: bool = False,
) -> Path | None:
    """Write a systemd drop-in setting LIBVA_DRIVER_NAME when needed (e.g. Intel i965/iHD)."""
    if gpu.encoder != "vaapi" or not gpu.libva_driver:
        return None
    dropin = xdg_config_home() / "systemd" / "user" / f"{service}.d" / "vaapi.conf"
    if not dry_run:
        dropin.parent.mkdir(parents=True, exist_ok=True)
        dropin.write_text(
            f"[Service]\nEnvironment=LIBVA_DRIVER_NAME={gpu.libva_driver}\n",
            encoding="utf-8",
        )
    return dropin


def detect_gnome_shell_units() -> list[str]:
    """Detect installed GNOME Shell systemd user units across distros."""
    if not shutil.which("systemctl"):
        return ["org.gnome.Shell@wayland.service"]
    found: list[str] = []
    for unit in GNOME_SHELL_UNITS:
        proc = subprocess.run(
            ["systemctl", "--user", "list-unit-files", unit],
            capture_output=True,
            text=True,
            check=False,
        )
        if unit in proc.stdout:
            found.append(unit)
    return found or ["org.gnome.Shell@wayland.service"]


def configure_gnome_cursor_fix(
    dry_run: bool = False,
    shell_units: list[str] | None = None,
) -> list[Path]:
    """Write MUTTER_DEBUG_DISABLE_HW_CURSORS=1 so KMS capture shows the cursor on GNOME."""
    env_file = xdg_config_home() / "environment.d" / "90-mutter-cursor.conf"
    units = shell_units if shell_units is not None else detect_gnome_shell_units()
    dropins = [
        xdg_config_home() / "systemd" / "user" / f"{unit}.d" / "software-cursor.conf"
        for unit in units
    ]
    if not dry_run:
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text("MUTTER_DEBUG_DISABLE_HW_CURSORS=1\n", encoding="utf-8")
        for dropin in dropins:
            dropin.parent.mkdir(parents=True, exist_ok=True)
            dropin.write_text(
                "[Service]\nEnvironment=MUTTER_DEBUG_DISABLE_HW_CURSORS=1\n",
                encoding="utf-8",
            )
    return [env_file, *dropins]


def check_sunshine_kms_caps() -> tuple[str | None, bool]:
    """Return (resolved_binary_path, has_cap_sys_admin)."""
    bin_path = shutil.which("sunshine")
    if not bin_path:
        return None, False
    resolved = str(Path(bin_path).resolve())
    if not shutil.which("getcap"):
        return resolved, False
    proc = subprocess.run(["getcap", resolved], capture_output=True, text=True, check=False)
    has_cap = "cap_sys_admin" in proc.stdout
    return resolved, has_cap


def build_moonpad_app_entries(
    moonpad_bin: str,
    preset: str,
    position: str,
    scale: float,
    *,
    rotate: str = "normal",
    hdr: bool = False,
    audio: str = "auto",
) -> list[dict[str, Any]]:
    """Construct Sunshine apps.json entries with Sidecar-style prep-cmd hooks."""
    scale_arg = f" --scale {scale:g}" if abs(scale - 1.0) > 1e-3 else ""
    rot_arg = f" --rotate {shlex.quote(rotate)}" if rotate and rotate != "normal" else ""
    hdr_arg = " --hdr" if hdr else ""
    audio_arg = f" --audio {shlex.quote(audio)}" if audio and audio != "auto" else ""
    common = f"{scale_arg}{rot_arg}{hdr_arg}{audio_arg}"
    return [
        {
            "name": "MoonPad Extended",
            "image-path": "desktop.png",
            "prep-cmd": [
                {
                    "do": (
                        f"{moonpad_bin} hook start --mode extend "
                        f"--preset {shlex.quote(preset)} --position {shlex.quote(position)}{common}"
                    ),
                    "undo": f"{moonpad_bin} hook stop",
                }
            ],
        },
        {
            "name": "MoonPad Tablet Only",
            "image-path": "desktop.png",
            "prep-cmd": [
                {
                    "do": (
                        f"{moonpad_bin} hook start --mode only "
                        f"--preset {shlex.quote(preset)}{common}"
                    ),
                    "undo": f"{moonpad_bin} hook stop",
                }
            ],
        },
    ]


def upsert_moonpad_apps(
    apps_path: Path,
    *,
    moonpad_bin: str = "moonpad",
    preset: str = "ipad-pro-13",
    position: str = "right",
    scale: float = 1.0,
    rotate: str = "normal",
    hdr: bool = False,
    audio: str = "auto",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Insert or update MoonPad Sidecar app entries in Sunshine's apps.json."""
    if apps_path.exists():
        try:
            data = json.loads(apps_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
    else:
        data = {}

    if not isinstance(data, dict):
        data = {}

    env_map = data.setdefault("env", {})
    if isinstance(env_map, dict) and "PATH" not in env_map:
        env_map["PATH"] = "$(PATH):$(HOME)/.local/bin"

    apps = data.get("apps")
    if not isinstance(apps, list):
        apps = []
        data["apps"] = apps

    new_entries = build_moonpad_app_entries(
        moonpad_bin,
        preset,
        position,
        scale,
        rotate=rotate,
        hdr=hdr,
        audio=audio,
    )
    new_names = {entry["name"] for entry in new_entries}

    # Preserve non-MoonPad apps in order, then append updated MoonPad entries
    kept = [a for a in apps if not (isinstance(a, dict) and a.get("name") in new_names)]
    kept.extend(new_entries)
    data["apps"] = kept

    if not dry_run:
        apps_path.parent.mkdir(parents=True, exist_ok=True)
        apps_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def remove_moonpad_apps(apps_path: Path, dry_run: bool = False) -> bool:
    """Remove MoonPad entries from Sunshine's apps.json. Returns True if modified."""
    if not apps_path.exists():
        return False
    try:
        data = json.loads(apps_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    apps = data.get("apps")
    if not isinstance(apps, list):
        return False
    moonpad_names = {"MoonPad Extended", "MoonPad Tablet Only"}
    filtered = [a for a in apps if not (isinstance(a, dict) and a.get("name") in moonpad_names)]
    if len(filtered) == len(apps):
        return False
    data["apps"] = filtered
    if not dry_run:
        apps_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


def has_moonpad_apps(apps_path: Path) -> bool:
    if not apps_path.exists():
        return False
    try:
        data = json.loads(apps_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    apps = data.get("apps", [])
    return any(isinstance(a, dict) and a.get("name") == "MoonPad Extended" for a in apps)


def tailscale_ipv4() -> str | None:
    if not shutil.which("tailscale"):
        return None
    proc = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return None
    first = proc.stdout.strip().splitlines()
    return first[0] if first else None
