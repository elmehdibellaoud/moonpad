"""Sunshine configuration, apps.json Sidecar hooks, and systemd helpers."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from moonpad.config import xdg_config_home
from moonpad.hardware import DrmConnector, GpuEncoderInfo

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
    scale: float | str,
    *,
    rotate: str = "normal",
    hdr: bool = False,
    audio: str = "auto",
) -> list[dict[str, Any]]:
    """Construct Sunshine apps.json entries with Sidecar-style prep-cmd hooks."""
    if isinstance(scale, str) and scale.strip().lower() == "auto":
        scale_arg = " --scale auto"
    else:
        fscale = float(scale)
        scale_arg = f" --scale {fscale:g}" if abs(fscale - 1.0) > 1e-3 else ""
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
    scale: float | str = 1.0,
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


@dataclass(frozen=True)
class TuneProfile:
    id: str
    title: str
    description: str
    moonlight_bitrate_hint: str
    common_keys: dict[str, str]
    nvenc_keys: dict[str, str]
    vaapi_keys: dict[str, str]


SUNSHINE_TUNE_PROFILES: dict[str, TuneProfile] = {
    "reading": TuneProfile(
        id="reading",
        title="Crisp Text / Coding & Docs",
        description="High-clarity HEVC/AV1 with low QP and 4:4:4 chroma support for razor-sharp fonts.",
        moonlight_bitrate_hint="40–80 Mbps (Wi-Fi 6 / 5GHz), HEVC or AV1",
        common_keys={
            "hevc_mode": "2",
            "av1_mode": "2",
            "qp": "20",
            "min_threads": "2",
            "fec_percentage": "20",
            "lan_encryption_mode": "0",
        },
        nvenc_keys={"nvenc_preset": "4", "nvenc_twopass": "quarter_res"},
        vaapi_keys={"vaapi_strict_rc_buffer": "disabled"},
    ),
    "promotion": TuneProfile(
        id="promotion",
        title="120Hz Low-Latency ProMotion",
        description="Fastest frame pacing for 120Hz scrolling, stylus drawing, and video playback.",
        moonlight_bitrate_hint="60–100 Mbps, 120 FPS, low-latency frame pacing",
        common_keys={
            "hevc_mode": "2",
            "av1_mode": "2",
            "qp": "26",
            "min_threads": "2",
            "fec_percentage": "10",
            "lan_encryption_mode": "0",
        },
        nvenc_keys={"nvenc_preset": "1", "nvenc_twopass": "disabled"},
        vaapi_keys={"vaapi_strict_rc_buffer": "disabled"},
    ),
    "battery": TuneProfile(
        id="battery",
        title="60Hz Battery Saver",
        description="Lower encoder overhead and bandwidth for mobile/tethered laptop & tablet battery life.",
        moonlight_bitrate_hint="15–30 Mbps, 60 FPS",
        common_keys={
            "hevc_mode": "2",
            "qp": "28",
            "min_threads": "1",
            "fec_percentage": "20",
        },
        nvenc_keys={"nvenc_preset": "2", "nvenc_twopass": "disabled"},
        vaapi_keys={"vaapi_strict_rc_buffer": "enabled"},
    ),
    "usb": TuneProfile(
        id="usb",
        title="Wired USB-C Ultra Quality",
        description="Ultra-low QP and minimal FEC tuned for zero-jitter wired USB-C / Ethernet links.",
        moonlight_bitrate_hint="100–150 Mbps over USB tethering / USB-C Ethernet",
        common_keys={
            "hevc_mode": "2",
            "av1_mode": "2",
            "qp": "16",
            "min_threads": "2",
            "fec_percentage": "5",
            "lan_encryption_mode": "0",
        },
        nvenc_keys={"nvenc_preset": "4", "nvenc_twopass": "quarter_res"},
        vaapi_keys={"vaapi_strict_rc_buffer": "disabled"},
    ),
}


def list_tune_profiles() -> list[TuneProfile]:
    return list(SUNSHINE_TUNE_PROFILES.values())


def resolve_tune_profile(name: str) -> TuneProfile:
    key = name.strip().lower()
    if key in SUNSHINE_TUNE_PROFILES:
        return SUNSHINE_TUNE_PROFILES[key]
    available = ", ".join(SUNSHINE_TUNE_PROFILES.keys())
    raise ValueError(f"Unknown Sunshine tune profile {name!r}. Choose one of [{available}].")


def apply_tune_profile(
    conf_path: Path,
    profile_name: str,
    gpu: GpuEncoderInfo,
    *,
    dry_run: bool = False,
) -> tuple[TuneProfile, list[str]]:
    """Apply a curated Sunshine quality/latency tuning profile to sunshine.conf."""
    profile = resolve_tune_profile(profile_name)
    updates = dict(profile.common_keys)
    if gpu.encoder == "nvenc":
        updates.update(profile.nvenc_keys)
    elif gpu.encoder == "vaapi":
        updates.update(profile.vaapi_keys)
    actions = set_sunshine_keys(conf_path, updates, dry_run=dry_run)
    return profile, actions


@dataclass(frozen=True)
class OutputNameProbe:
    connector_name: str
    configured_value: str
    recommended_value: str
    kms_index: int | None
    source: str  # config | sunshine-log | drm-order | forced-mode
    notes: str


def parse_sunshine_display_log(log_text: str) -> dict[str, str]:
    """Parse Sunshine KMS log lines mapping connector names (e.g. HDMI-A-1) to reported index/ID."""
    mapping: dict[str, str] = {}
    for line in log_text.splitlines():
        # Pattern 1: "Monitor 1 is HDMI-A-1" / "Display 0 is eDP-1"
        m1 = re.search(r"(?:Monitor|Display)\s+(\d+)\s+(?:is|:)\s+([A-Za-z0-9-]+)", line, re.IGNORECASE)
        if m1:
            mapping[m1.group(2)] = m1.group(1)
            continue
        # Pattern 2: "KMS display [1]: HDMI-A-1" / "Found display [1]: DP-1"
        m2 = re.search(r"(?:KMS\s+display|Found\s+display)\s*\[(\d+)\]\s*:?\s*([A-Za-z0-9-]+)", line, re.IGNORECASE)
        if m2:
            mapping[m2.group(2)] = m2.group(1)
            continue
        # Pattern 3: "Found display [HDMI-A-1]" (name-based Sunshine build)
        m3 = re.search(r"Found\s+display\s*\[([A-Za-z]+-[A-Za-z0-9-]+)\]", line, re.IGNORECASE)
        if m3:
            mapping[m3.group(1)] = m3.group(1)
    return mapping


def read_recent_sunshine_logs(
    service: str = "",
    *,
    log_path: Path | None = None,
) -> str:
    """Read recent Sunshine logs from sunshine.log or user journalctl (best-effort, fast timeout)."""
    candidate = log_path or (xdg_config_home() / "sunshine" / "sunshine.log")
    if candidate.exists():
        try:
            text = candidate.read_text(encoding="utf-8", errors="ignore")
            return "\n".join(text.splitlines()[-150:])
        except OSError:
            pass

    if service and shutil.which("journalctl"):
        try:
            proc = subprocess.run(
                ["journalctl", "--user", "-u", service, "-n", "120", "--no-pager"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def probe_sunshine_output_name(
    connector_name: str,
    *,
    conf_path: Path | None = None,
    connectors: list[DrmConnector] | None = None,
    output_mode: str = "auto",
    log_text: str | None = None,
    service: str = "",
) -> OutputNameProbe:
    """Inspect Sunshine output_name format (connector name vs numeric KMS index)."""
    conf = read_sunshine_conf(conf_path) if conf_path else {}
    configured = conf.get("output_name", "")
    mode = (output_mode or "auto").strip().lower()

    connected = [c for c in (connectors or []) if c.status == "connected"]
    kms_index: int | None = None
    for idx, c in enumerate(connected):
        if c.name == connector_name:
            kms_index = idx
            break
    if kms_index is None and connectors:
        # When virtual connector is currently disconnected, it will typically appear right after connected outputs
        if any(c.name == connector_name for c in connectors):
            kms_index = len(connected)

    logs = log_text if log_text is not None else read_recent_sunshine_logs(service)
    log_map = parse_sunshine_display_log(logs) if logs else {}
    logged_id = log_map.get(connector_name)
    if logged_id and logged_id.isdigit():
        kms_index = int(logged_id)

    if mode == "name":
        return OutputNameProbe(
            connector_name=connector_name,
            configured_value=configured or "(unset)",
            recommended_value=connector_name,
            kms_index=kms_index,
            source="forced-mode",
            notes=f"sunshine_output_mode=name -> using connector name `{connector_name}`.",
        )

    if mode == "index":
        idx_str = str(kms_index if kms_index is not None else 1)
        return OutputNameProbe(
            connector_name=connector_name,
            configured_value=configured or "(unset)",
            recommended_value=idx_str,
            kms_index=kms_index,
            source="forced-mode",
            notes=f"sunshine_output_mode=index -> using KMS display index `{idx_str}` for {connector_name}.",
        )

    if configured.isdigit() and kms_index is not None:
        return OutputNameProbe(
            connector_name=connector_name,
            configured_value=configured,
            recommended_value=str(kms_index),
            kms_index=kms_index,
            source="config",
            notes=(
                f"sunshine.conf uses numeric output_name={configured}. "
                f"Connector {connector_name} maps to KMS display index {kms_index}."
            ),
        )

    if logged_id:
        return OutputNameProbe(
            connector_name=connector_name,
            configured_value=configured or "(unset)",
            recommended_value=logged_id,
            kms_index=kms_index,
            source="sunshine-log",
            notes=f"Detected `{connector_name}` -> `{logged_id}` from recent Sunshine KMS logs.",
        )

    idx_note = f" (KMS index {kms_index})" if kms_index is not None else ""
    return OutputNameProbe(
        connector_name=connector_name,
        configured_value=configured or "(unset)",
        recommended_value=connector_name,
        kms_index=kms_index,
        source="drm-order",
        notes=(
            f"Recommended output_name = {connector_name}{idx_note}. "
            "If your Sunshine build requires numeric indices under KMS, run "
            "`moonpad setup --sunshine-output-mode index` or set "
            f"`output_name = {kms_index if kms_index is not None else 1}`."
        ),
    )


def resolve_sunshine_output_value(
    connector_name: str,
    *,
    conf_path: Path | None = None,
    connectors: list[DrmConnector] | None = None,
    output_mode: str = "auto",
    service: str = "",
) -> str:
    """Return the value to write into sunshine.conf `output_name` for `connector_name`."""
    probe = probe_sunshine_output_name(
        connector_name,
        conf_path=conf_path,
        connectors=connectors,
        output_mode=output_mode,
        service=service,
    )
    return probe.recommended_value
