"""Virtual display creation & teardown backends.

Supports:
1. Hyprland headless outputs (rootless via `hyprctl output create headless`)
2. Sway headless outputs (rootless via `swaymsg create_output`)
3. GNOME native virtual monitors (rootless via `org.gnome.Mutter.ScreenCast` RecordVirtual)
4. KDE Plasma 6 native virtual outputs (rootless via KWin D-Bus)
5. Linux VKMS virtual KMS driver (ConfigFS dynamic connectors or default Virtual-1,
   now supported passwordlessly through `moonpad-drm-helper` v2)
6. Linux DRM kernel EDID override + connector force-on (GNOME, KDE, Niri, COSMIC,
   wlroots, and X11 using an unused HDMI/DP port or VKMS connector)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from moonpad.edid import edid_to_base64
from moonpad.hardware import (
    DrmConnector,
    check_native_wayland_virtual_support,
    check_vkms_status,
    detect_desktop_environment,
    discover_drm_connectors,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.presets import DevicePreset

HELPER_BIN_PATH = Path("/usr/local/sbin/moonpad-drm-helper")
SUDOERS_PATH = Path("/etc/sudoers.d/moonpad-drm-helper")
HELPER_VERSION = 2
VKMS_CONFIGFS_ROOT = Path("/sys/kernel/config/vkms")
VKMS_DEVICE_NAME = "moonpad"
_USERNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\$?$")
_HELPER_VER_RE = re.compile(r"^MOONPAD_HELPER_VERSION\s*=\s*(\d+)", re.MULTILINE)

# Small self-contained atomic-write script executed under root/helper
_ATOMIC_DRM_SCRIPT = """
import base64, os, sys
action = sys.argv[1]
status_path = sys.argv[2]
edid_path = sys.argv[3]
if action == "enable":
    raw = base64.b64decode(sys.argv[4])
    for val in (b"off\\n", b"detect\\n"):
        try:
            fd = os.open(status_path, os.O_WRONLY)
            try:
                os.write(fd, val)
            finally:
                os.close(fd)
        except OSError:
            pass
    fd = os.open(edid_path, os.O_WRONLY)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    fd = os.open(status_path, os.O_WRONLY)
    try:
        os.write(fd, b"on\\n")
    finally:
        os.close(fd)
elif action == "disable":
    for path, val in ((status_path, b"detect\\n"), (edid_path, b"reset\\n")):
        try:
            fd = os.open(path, os.O_WRONLY)
            try:
                os.write(fd, val)
            finally:
                os.close(fd)
        except OSError:
            pass
else:
    sys.exit(2)
""".strip()

# Script to create/remove a dynamic VKMS ConfigFS virtual connector (Linux 6.15+)
_VKMS_CONFIGFS_SCRIPT = """
import sys
from pathlib import Path

action = sys.argv[1]
dev_name = sys.argv[2]
root = Path("/sys/kernel/config/vkms")
dev = root / dev_name

if action == "create":
    if dev.exists():
        sys.exit(0)
    dev.mkdir(parents=True, exist_ok=True)
    plane = dev / "planes" / "plane0"
    crtc = dev / "crtcs" / "crtc0"
    enc = dev / "encoders" / "encoder0"
    conn = dev / "connectors" / "connector0"
    for p in (plane, crtc, enc, conn):
        p.mkdir(parents=True, exist_ok=True)
    (plane / "type").write_text("1\\n")  # Primary plane
    (plane / "possible_crtcs" / "crtc0").symlink_to(crtc)
    (enc / "possible_crtcs" / "crtc0").symlink_to(crtc)
    (conn / "possible_encoders" / "encoder0").symlink_to(enc)
    (conn / "status").write_text("1\\n")  # Connected
    (dev / "enabled").write_text("1\\n")
elif action == "remove":
    if not dev.exists():
        sys.exit(0)
    try:
        (dev / "enabled").write_text("0\\n")
    except OSError:
        pass
    for link in (
        dev / "connectors" / "connector0" / "possible_encoders" / "encoder0",
        dev / "encoders" / "encoder0" / "possible_crtcs" / "crtc0",
        dev / "planes" / "plane0" / "possible_crtcs" / "crtc0",
    ):
        try:
            if link.is_symlink() or link.exists():
                link.unlink()
        except OSError:
            pass
    for d in (
        dev / "connectors" / "connector0",
        dev / "encoders" / "encoder0",
        dev / "crtcs" / "crtc0",
        dev / "planes" / "plane0",
        dev,
    ):
        try:
            if d.exists():
                d.rmdir()
        except OSError:
            pass
else:
    sys.exit(2)
""".strip()


@dataclass(frozen=True)
class DrmHelperStatus:
    """Status of /usr/local/sbin/moonpad-drm-helper and its NOPASSWD sudoers permission."""

    installed: bool
    sudoers_ok: bool
    installed_version: int  # 0 if not installed, 1 for legacy, 2+ for VKMS-capable
    latest_version: int = HELPER_VERSION
    method: str = "none"  # sudo-l | file-check | root | none

    @property
    def ready(self) -> bool:
        return self.installed and self.sudoers_ok

    @property
    def outdated(self) -> bool:
        return self.installed and self.installed_version < self.latest_version

    @property
    def supports_vkms(self) -> bool:
        return self.installed and self.installed_version >= 2


@dataclass
class VirtualDisplayResult:
    backend: str
    connector_name: str  # e.g. HDMI-A-1, Virtual-1, Meta-0, or HEADLESS-2
    commands: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


class VirtualDisplayError(RuntimeError):
    """Raised when virtual display creation or removal fails."""


def _run(cmd: list[str], dry_run: bool = False) -> subprocess.CompletedProcess[str] | None:
    if dry_run:
        return None
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise VirtualDisplayError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{err}")
    return proc


def _poll_until(predicate, timeout: float = 2.0, interval: float = 0.1) -> bool:
    """Poll `predicate()` until truthy or `timeout` seconds elapse."""
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _read_helper_version(helper_path: Path = HELPER_BIN_PATH) -> int:
    if not helper_path.exists():
        return 0
    try:
        text = helper_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 1
    m = _HELPER_VER_RE.search(text)
    return int(m.group(1)) if m else 1


def check_drm_helper_status(
    helper_path: Path = HELPER_BIN_PATH,
    sudoers_path: Path = SUDOERS_PATH,
) -> DrmHelperStatus:
    """Check helper installation, version, and passwordless sudo permission.

    Uses `sudo -n -l <helper>` so checks work reliably even when `/etc/sudoers.d`
    is mode `0750 root:root` (where `Path.exists()` returns False for normal users).
    """
    installed = helper_path.exists()
    ver = _read_helper_version(helper_path) if installed else 0
    if not installed:
        return DrmHelperStatus(installed=False, sudoers_ok=False, installed_version=0, method="none")

    if os.geteuid() == 0:
        return DrmHelperStatus(installed=True, sudoers_ok=True, installed_version=ver, method="root")

    if shutil.which("sudo"):
        try:
            proc = subprocess.run(
                ["sudo", "-n", "-l", str(helper_path)],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and str(helper_path) in proc.stdout:
                return DrmHelperStatus(
                    installed=True, sudoers_ok=True, installed_version=ver, method="sudo-l"
                )
        except (OSError, subprocess.SubprocessError):
            pass

    if sudoers_path.exists():
        return DrmHelperStatus(
            installed=True, sudoers_ok=True, installed_version=ver, method="file-check"
        )
    return DrmHelperStatus(installed=True, sudoers_ok=False, installed_version=ver, method="none")


def _atomic_drm_helper_source() -> str:
    """Return a hardened standalone helper script suitable for /usr/local/sbin/moonpad-drm-helper."""
    return (
        "#!/usr/bin/env python3\n"
        '"""Privileged helper for MoonPad DRM EDID override & VKMS ConfigFS management."""\n'
        "import base64, os, re, shutil, subprocess, sys\n"
        "from pathlib import Path\n\n"
        f"MOONPAD_HELPER_VERSION = {HELPER_VERSION}\n"
        'CONN_RE = re.compile(r"^[A-Za-z0-9-]+$")\n'
        'VKMS_DEV_RE = re.compile(r"^[a-z0-9_-]{1,32}$")\n'
        'INTERNAL_PREFIXES = ("eDP-", "LVDS-", "DSI-")\n\n'
        "def find_connector(name: str):\n"
        "    if not CONN_RE.match(name):\n"
        '        raise SystemExit(f"Invalid connector name: {name}")\n'
        "    if name.startswith(INTERNAL_PREFIXES):\n"
        '        raise SystemExit(f"Refusing to override internal panel connector: {name}")\n'
        '    for entry in sorted(os.listdir("/sys/class/drm")):\n'
        '        m = re.match(r"^card(\\d+)-(.+)$", entry)\n'
        "        if m and m.group(2) == name:\n"
        "            card_num = m.group(1)\n"
        '            return f"/sys/class/drm/{entry}/status", f"/sys/kernel/debug/dri/{card_num}/{name}/edid_override"\n'
        '    raise SystemExit(f"DRM connector not found: {name}")\n\n'
        "def write_atomic(path: str, data: bytes, ignore_err: bool = False):\n"
        "    try:\n"
        "        fd = os.open(path, os.O_WRONLY)\n"
        "        try:\n"
        "            os.write(fd, data)\n"
        "        finally:\n"
        "            os.close(fd)\n"
        "    except OSError:\n"
        "        if not ignore_err:\n"
        "            raise\n\n"
        "def validate_edid(raw: bytes) -> bool:\n"
        "    if len(raw) not in (128, 256, 384):\n"
        "        return False\n"
        "    if raw[:8] != b'\\x00\\xff\\xff\\xff\\xff\\xff\\xff\\x00':\n"
        "        return False\n"
        "    return all(sum(raw[i:i+128]) % 256 == 0 for i in range(0, len(raw), 128))\n\n"
        "def validate_vkms_name(name: str) -> str:\n"
        "    if not VKMS_DEV_RE.match(name):\n"
        '        raise SystemExit(f"Invalid VKMS device name: {name}")\n'
        "    return name\n\n"
        "def vkms_load():\n"
        '    modprobe = shutil.which("modprobe") or "/sbin/modprobe"\n'
        '    res = subprocess.run([modprobe, "vkms"], capture_output=True, text=True)\n'
        "    if res.returncode != 0:\n"
        '        raise SystemExit(f"modprobe vkms failed: {(res.stderr or res.stdout).strip()}")\n\n'
        "def vkms_configfs(action: str, name: str):\n"
        "    dev_name = validate_vkms_name(name)\n"
        '    dev = Path("/sys/kernel/config/vkms") / dev_name\n'
        '    if action == "create":\n'
        "        if dev.exists():\n"
        "            return\n"
        "        dev.mkdir(parents=True, exist_ok=True)\n"
        '        plane = dev / "planes" / "plane0"\n'
        '        crtc = dev / "crtcs" / "crtc0"\n'
        '        enc = dev / "encoders" / "encoder0"\n'
        '        conn = dev / "connectors" / "connector0"\n'
        "        for p in (plane, crtc, enc, conn):\n"
        "            p.mkdir(parents=True, exist_ok=True)\n"
        '        (plane / "type").write_text("1\\n")\n'
        '        (plane / "possible_crtcs" / "crtc0").symlink_to(crtc)\n'
        '        (enc / "possible_crtcs" / "crtc0").symlink_to(crtc)\n'
        '        (conn / "possible_encoders" / "encoder0").symlink_to(enc)\n'
        '        (conn / "status").write_text("1\\n")\n'
        '        (dev / "enabled").write_text("1\\n")\n'
        '    elif action == "remove":\n'
        "        if not dev.exists():\n"
        "            return\n"
        "        try:\n"
        '            (dev / "enabled").write_text("0\\n")\n'
        "        except OSError:\n"
        "            pass\n"
        "        for link in (\n"
        '            dev / "connectors" / "connector0" / "possible_encoders" / "encoder0",\n'
        '            dev / "encoders" / "encoder0" / "possible_crtcs" / "crtc0",\n'
        '            dev / "planes" / "plane0" / "possible_crtcs" / "crtc0",\n'
        "        ):\n"
        "            try:\n"
        "                if link.is_symlink() or link.exists():\n"
        "                    link.unlink()\n"
        "            except OSError:\n"
        "                pass\n"
        "        for d in (\n"
        '            dev / "connectors" / "connector0",\n'
        '            dev / "encoders" / "encoder0",\n'
        '            dev / "crtcs" / "crtc0",\n'
        '            dev / "planes" / "plane0",\n'
        "            dev,\n"
        "        ):\n"
        "            try:\n"
        "                if d.exists():\n"
        "                    d.rmdir()\n"
        "            except OSError:\n"
        "                pass\n\n"
        "def main():\n"
        "    if len(sys.argv) < 2:\n"
        '        raise SystemExit("Usage: moonpad-drm-helper <enable|disable|vkms-load|vkms-create|vkms-remove> ...")\n'
        "    action = sys.argv[1]\n"
        '    if action == "vkms-load":\n'
        "        vkms_load()\n"
        "        return\n"
        '    if action in ("vkms-create", "vkms-remove"):\n'
        '        dev_name = sys.argv[2] if len(sys.argv) >= 3 else "moonpad"\n'
        '        vkms_configfs("create" if action == "vkms-create" else "remove", dev_name)\n'
        "        return\n"
        "    if len(sys.argv) < 3:\n"
        '        raise SystemExit("Usage: moonpad-drm-helper <enable|disable> <connector> [edid_b64]")\n'
        "    connector = sys.argv[2]\n"
        "    status_path, edid_path = find_connector(connector)\n"
        '    if action == "enable":\n'
        "        if len(sys.argv) != 4:\n"
        '            raise SystemExit("enable requires base64 EDID")\n'
        "        raw = base64.b64decode(sys.argv[3])\n"
        "        if not validate_edid(raw):\n"
        '            raise SystemExit("Invalid EDID payload")\n'
        '        write_atomic(status_path, b"off\\n", ignore_err=True)\n'
        '        write_atomic(status_path, b"detect\\n", ignore_err=True)\n'
        "        write_atomic(edid_path, raw)\n"
        '        write_atomic(status_path, b"on\\n")\n'
        '    elif action == "disable":\n'
        '        write_atomic(status_path, b"detect\\n", ignore_err=True)\n'
        '        write_atomic(edid_path, b"reset\\n", ignore_err=True)\n'
        "    else:\n"
        '        raise SystemExit(f"Unknown action: {action}")\n\n'
        'if __name__ == "__main__":\n'
        "    main()\n"
    )


def sudoers_rule_for_user(username: str) -> str:
    """Return a tight sudoers rule allowing passwordless calls to moonpad-drm-helper only."""
    if not username or not _USERNAME_RE.match(username):
        raise ValueError(f"Invalid username for sudoers rule: {username!r}")
    return f"{username} ALL=(root) NOPASSWD: {HELPER_BIN_PATH}\n"


def install_drm_helper(username: str, dry_run: bool = False) -> list[str]:
    """Install /usr/local/sbin/moonpad-drm-helper (v2, DRM + VKMS) and its validated NOPASSWD sudoers rule."""
    cmds: list[str] = []
    helper_src = _atomic_drm_helper_source()
    sudoers_src = sudoers_rule_for_user(username)

    if dry_run:
        cmds.append(f"sudo install -m 0755 <helper v{HELPER_VERSION}> {HELPER_BIN_PATH}")
        cmds.append(f"sudo visudo -cf <tmp> && sudo install -m 0440 <sudoers> {SUDOERS_PATH}")
        return cmds

    install_py = (
        "import os, shutil, subprocess, sys, tempfile; "
        "target, mode_str, validate = sys.argv[1], sys.argv[2], sys.argv[3] == 'visudo'; "
        "mode = int(mode_str, 8); "
        "data = sys.stdin.read(); "
        "parent = os.path.dirname(target); "
        "os.makedirs(parent, exist_ok=True); "
        "fd, tmp = tempfile.mkstemp(prefix='.moonpad-', dir=parent); "
        "try:\n"
        "    with os.fdopen(fd, 'w', encoding='utf-8') as fh:\n"
        "        fh.write(data)\n"
        "    os.chmod(tmp, mode)\n"
        "    if validate:\n"
        "        visudo = shutil.which('visudo')\n"
        "        if visudo:\n"
        "            res = subprocess.run([visudo, '-cf', tmp], capture_output=True, text=True)\n"
        "            if res.returncode != 0:\n"
        "                sys.stderr.write(res.stderr or res.stdout)\n"
        "                sys.exit(res.returncode)\n"
        "    os.replace(tmp, target)\n"
        "except BaseException:\n"
        "    if os.path.exists(tmp):\n"
        "        os.unlink(tmp)\n"
        "    raise\n"
    )
    for target, mode, validate_flag, content in (
        (str(HELPER_BIN_PATH), "0755", "none", helper_src),
        (str(SUDOERS_PATH), "0440", "visudo", sudoers_src),
    ):
        cmd = ["sudo", "python3", "-c", install_py, target, mode, validate_flag]
        cmds.append(shlex.join(cmd))
        proc = subprocess.run(cmd, input=content, text=True, capture_output=True, check=False)
        if proc.returncode != 0:
            raise VirtualDisplayError(f"Failed installing {target}: {proc.stderr.strip()}")
    return cmds


class VirtualDisplayBackend:
    name: str = "base"

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
        hdr: bool | None = None,
        exclude_connectors: set[str] | None = None,
        slot_name: str = "default",
    ) -> VirtualDisplayResult:
        raise NotImplementedError

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> list[str]:
        raise NotImplementedError


class DrmEdidBackend(VirtualDisplayBackend):
    """Kernel DRM EDID override + connector status force-on."""

    name = "drm-edid"

    def _resolve_connector(
        self,
        connector: str,
        primary_connector: str | None,
        exclude_connectors: set[str] | None = None,
    ) -> DrmConnector:
        connectors = discover_drm_connectors()
        if not primary_connector or primary_connector == "auto":
            prim = pick_primary_connector(connectors)
            primary_connector = prim.name if prim else None
        chosen = pick_virtual_connector(
            connectors,
            preferred=connector,
            primary_name=primary_connector,
            exclude_names=exclude_connectors,
        )
        if not chosen:
            names = ", ".join(c.name for c in connectors) or "(none)"
            raise VirtualDisplayError(
                f"No suitable unused DRM connector found (requested={connector!r}, available: {names}). "
                "If your laptop has no physical HDMI/DP ports, set `virtual_backend = vkms` "
                "or `gnome-native` / `kde-native`."
            )
        return chosen

    def _build_drm_cmd(
        self,
        action: str,
        conn: DrmConnector,
        edid_b64: str | None = None,
        non_interactive: bool = False,
    ) -> list[str]:
        if HELPER_BIN_PATH.exists():
            cmd = [] if os.geteuid() == 0 else ["sudo"]
            if non_interactive and cmd:
                cmd.append("-n")
            cmd.extend([str(HELPER_BIN_PATH), action, conn.name])
            if edid_b64 is not None:
                cmd.append(edid_b64)
            return cmd

        cmd = [] if os.geteuid() == 0 else ["sudo"]
        if non_interactive and cmd:
            cmd.append("-n")
        cmd.extend(
            [
                "python3",
                "-c",
                _ATOMIC_DRM_SCRIPT,
                action,
                str(conn.status_path),
                str(conn.edid_override_path),
            ]
        )
        if edid_b64 is not None:
            cmd.append(edid_b64)
        return cmd

    def _wait_connector_connected(self, status_path: Path, timeout: float = 2.0) -> bool:
        def _is_connected() -> bool:
            try:
                return status_path.read_text(encoding="utf-8").strip() == "connected"
            except OSError:
                return False

        return _poll_until(_is_connected, timeout=timeout, interval=0.1)

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
        hdr: bool | None = None,
        exclude_connectors: set[str] | None = None,
        slot_name: str = "default",
    ) -> VirtualDisplayResult:
        conn = self._resolve_connector(
            connector, primary_connector, exclude_connectors=exclude_connectors
        )
        edid_bytes = preset.build_edid(hdr=hdr)
        edid_b64 = edid_to_base64(edid_bytes)

        cmd = self._build_drm_cmd("enable", conn, edid_b64, non_interactive=non_interactive)
        _run(cmd, dry_run=dry_run)
        if not dry_run:
            self._wait_connector_connected(conn.status_path, timeout=2.0)
        if HELPER_BIN_PATH.exists():
            display_cmd = f"sudo {HELPER_BIN_PATH} enable {conn.name} <{len(edid_bytes)}B EDID>"
        else:
            display_cmd = (
                f"sudo <atomic-drm-write> enable {conn.status_path} "
                f"{conn.edid_override_path} <{len(edid_bytes)}B EDID>"
            )
        return VirtualDisplayResult(
            backend=self.name,
            connector_name=conn.name,
            commands=[display_cmd],
        )

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> list[str]:
        connectors = discover_drm_connectors()
        conn = next((c for c in connectors if c.name == connector_name), None)
        if not conn:
            return []
        cmd = self._build_drm_cmd("disable", conn, non_interactive=non_interactive)
        _run(cmd, dry_run=dry_run)
        if HELPER_BIN_PATH.exists():
            display_cmd = f"sudo {HELPER_BIN_PATH} disable {conn.name}"
        else:
            display_cmd = f"sudo <atomic-drm-write> disable {conn.status_path} {conn.edid_override_path}"
        return [display_cmd]


class VkmsVirtualBackend(DrmEdidBackend):
    """True Linux VKMS virtual KMS backend with ConfigFS dynamic connector & helper v2 support."""

    name = "vkms"

    def _sudo_prefix(self, non_interactive: bool = False) -> list[str]:
        if os.geteuid() == 0:
            return []
        return ["sudo", "-n"] if non_interactive else ["sudo"]

    def _helper_supports_vkms(self) -> bool:
        return HELPER_BIN_PATH.exists() and _read_helper_version(HELPER_BIN_PATH) >= 2

    def _vkms_load_cmd(self, non_interactive: bool = False) -> tuple[list[str], str]:
        prefix = self._sudo_prefix(non_interactive)
        if self._helper_supports_vkms():
            cmd = [*prefix, str(HELPER_BIN_PATH), "vkms-load"]
            return cmd, shlex.join(cmd)
        cmd = [*prefix, "modprobe", "vkms"]
        return cmd, shlex.join(cmd)

    def _vkms_configfs_cmd(
        self, action: str, dev_name: str, non_interactive: bool = False
    ) -> tuple[list[str], str]:
        prefix = self._sudo_prefix(non_interactive)
        if self._helper_supports_vkms():
            sub = "vkms-create" if action == "create" else "vkms-remove"
            cmd = [*prefix, str(HELPER_BIN_PATH), sub, dev_name]
            return cmd, shlex.join(cmd)
        cmd = [*prefix, "python3", "-c", _VKMS_CONFIGFS_SCRIPT, action, dev_name]
        return cmd, f"sudo <vkms-configfs> {action} {VKMS_CONFIGFS_ROOT / dev_name}"

    def _find_vkms_connector(
        self, preferred: str = "auto", exclude_connectors: set[str] | None = None
    ) -> DrmConnector | None:
        excluded = set(exclude_connectors or ())
        connectors = discover_drm_connectors()
        if preferred and preferred != "auto":
            for c in connectors:
                if c.name == preferred:
                    return c
        vkms_conns = [c for c in connectors if c.is_vkms and c.name not in excluded]
        return vkms_conns[0] if vkms_conns else None

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
        hdr: bool | None = None,
        exclude_connectors: set[str] | None = None,
        slot_name: str = "default",
    ) -> VirtualDisplayResult:
        commands: list[str] = []
        status = check_vkms_status()
        safe_dev = (
            VKMS_DEVICE_NAME
            if slot_name == "default"
            else (re.sub(r"[^a-z0-9_-]", "", f"moonpad-{slot_name.lower()}")[:32] or VKMS_DEVICE_NAME)
        )

        if not status.loaded:
            mod_cmd, mod_disp = self._vkms_load_cmd(non_interactive=non_interactive)
            commands.append(mod_disp)
            _run(mod_cmd, dry_run=dry_run)
            if not dry_run:
                _poll_until(lambda: check_vkms_status().loaded, timeout=2.0, interval=0.1)
                status = check_vkms_status()

        vkms_conn = None if dry_run else self._find_vkms_connector(connector, exclude_connectors)
        if vkms_conn is None and status.configfs_available:
            cfs_cmd, cfs_disp = self._vkms_configfs_cmd("create", safe_dev, non_interactive=non_interactive)
            commands.append(cfs_disp)
            _run(cfs_cmd, dry_run=dry_run)
            if not dry_run:
                _poll_until(
                    lambda: self._find_vkms_connector(connector, exclude_connectors) is not None,
                    timeout=2.5,
                    interval=0.1,
                )
                vkms_conn = self._find_vkms_connector(connector, exclude_connectors)

        edid_bytes = preset.build_edid(hdr=hdr)
        if dry_run:
            conn_name = connector if connector not in ("", "auto") else "Virtual-1"
            commands.append(f"sudo <atomic-drm-write> enable {conn_name} <{len(edid_bytes)}B EDID>")
            return VirtualDisplayResult(
                backend=self.name,
                connector_name=conn_name,
                commands=commands,
                extra={"vkms_device": safe_dev},
            )

        if vkms_conn is None:
            raise VirtualDisplayError(
                "VKMS is loaded but no VKMS DRM connector appeared under /sys/class/drm. "
                "Verify your kernel supports VKMS default connectors or VKMS ConfigFS."
            )

        edid_b64 = edid_to_base64(edid_bytes)
        drm_cmd = self._build_drm_cmd("enable", vkms_conn, edid_b64, non_interactive=non_interactive)
        _run(drm_cmd, dry_run=False)
        self._wait_connector_connected(vkms_conn.status_path, timeout=2.0)
        commands.append(f"sudo <atomic-drm-write> enable {vkms_conn.name} <{len(edid_bytes)}B EDID>")
        return VirtualDisplayResult(
            backend=self.name,
            connector_name=vkms_conn.name,
            commands=commands,
            extra={"vkms_device": safe_dev},
        )

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> list[str]:
        cmds = super().disable(
            connector_name, dry_run=dry_run, non_interactive=non_interactive, extra=extra
        )
        dev_name = str((extra or {}).get("vkms_device") or VKMS_DEVICE_NAME)
        configfs_dev = VKMS_CONFIGFS_ROOT / dev_name
        if dry_run or configfs_dev.exists():
            cfs_cmd, cfs_disp = self._vkms_configfs_cmd("remove", dev_name, non_interactive=non_interactive)
            if not dry_run:
                _run(cfs_cmd, dry_run=False)
            cmds.append(cfs_disp)
        return cmds


class HyprlandVirtualBackend(VirtualDisplayBackend):
    """Rootless Hyprland headless virtual monitor."""

    name = "hyprland"

    def _list_monitors(self) -> set[str]:
        proc = subprocess.run(
            ["hyprctl", "monitors", "all", "-j"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return set()
        try:
            monitors = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return set()
        return {str(m["name"]) for m in monitors if isinstance(m, dict) and m.get("name")}

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
        hdr: bool | None = None,
        exclude_connectors: set[str] | None = None,
        slot_name: str = "default",
    ) -> VirtualDisplayResult:
        if connector not in ("", "auto"):
            output_name = connector
        elif slot_name and slot_name != "default":
            safe_slot = re.sub(r"[^A-Za-z0-9_-]", "", slot_name).upper() or "2"
            output_name = f"MOONPAD-{safe_slot}"
        else:
            output_name = "MOONPAD-1"
        create_cmd = ["hyprctl", "output", "create", "headless", output_name]
        mode = preset.primary_mode
        mon_cmd = [
            "hyprctl",
            "keyword",
            "monitor",
            f"{output_name},{mode.width}x{mode.height}@{mode.refresh_hz},auto,1",
        ]
        _run(create_cmd, dry_run=dry_run)
        if not dry_run:
            _poll_until(lambda: output_name in self._list_monitors(), timeout=2.0, interval=0.1)
        _run(mon_cmd, dry_run=dry_run)
        return VirtualDisplayResult(
            backend=self.name,
            connector_name=output_name,
            commands=[shlex.join(create_cmd), shlex.join(mon_cmd)],
        )

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> list[str]:
        cmd = ["hyprctl", "output", "remove", connector_name]
        _run(cmd, dry_run=dry_run)
        return [shlex.join(cmd)]


class SwayVirtualBackend(VirtualDisplayBackend):
    """Rootless Sway headless virtual monitor."""

    name = "sway"

    def _list_headless_outputs(self) -> set[str]:
        proc = subprocess.run(
            ["swaymsg", "-t", "get_outputs", "--raw"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return set()
        try:
            outputs = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return set()
        return {o["name"] for o in outputs if str(o.get("name", "")).startswith("HEADLESS-")}

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
        hdr: bool | None = None,
        exclude_connectors: set[str] | None = None,
        slot_name: str = "default",
    ) -> VirtualDisplayResult:
        before = set() if dry_run else self._list_headless_outputs()
        create_cmd = ["swaymsg", "create_output"]
        _run(create_cmd, dry_run=dry_run)
        if dry_run:
            output_name = "HEADLESS-1"
        else:
            added: list[str] = []

            def _found_new() -> bool:
                nonlocal added
                after = self._list_headless_outputs()
                added = sorted(after - before)
                return bool(added)

            _poll_until(_found_new, timeout=2.0, interval=0.1)
            if added:
                output_name = added[-1]
            else:
                after = self._list_headless_outputs()
                output_name = sorted(after)[-1] if after else "HEADLESS-1"

        mode = preset.primary_mode
        mode_cmd = [
            "swaymsg",
            "output",
            output_name,
            "mode",
            f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
        ]
        _run(mode_cmd, dry_run=dry_run)
        return VirtualDisplayResult(
            backend=self.name,
            connector_name=output_name,
            commands=[shlex.join(create_cmd), shlex.join(mode_cmd)],
        )

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> list[str]:
        cmd = ["swaymsg", "output", connector_name, "unplug"]
        _run(cmd, dry_run=dry_run)
        return [shlex.join(cmd)]


# Rootless GNOME Mutter ScreenCast virtual monitor session holder with GLib.MainLoop & Stream.Start()
_GNOME_VIRTUAL_HOLDER_SCRIPT = """
import signal, sys
import gi
from gi.repository import Gio, GLib

width, height, refresh = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])
bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
sc = Gio.DBusProxy.new_sync(
    bus, Gio.DBusProxyFlags.NONE, None,
    "org.gnome.Mutter.ScreenCast",
    "/org/gnome/Mutter/ScreenCast",
    "org.gnome.Mutter.ScreenCast",
    None,
)
sess_path = sc.call_sync(
    "CreateSession", GLib.Variant("(a{sv})", ({},)), Gio.DBusCallFlags.NONE, -1, None
).unpack()[0]
sess = Gio.DBusProxy.new_sync(
    bus, Gio.DBusProxyFlags.NONE, None,
    "org.gnome.Mutter.ScreenCast", sess_path, "org.gnome.Mutter.ScreenCast.Session", None
)
props = {
    "cursor-mode": GLib.Variant("u", 1),
    "is-platform": GLib.Variant("b", False),
}
stream_path = sess.call_sync(
    "RecordVirtual", GLib.Variant("(a{sv})", (props,)), Gio.DBusCallFlags.NONE, -1, None
).unpack()[0]
stream = Gio.DBusProxy.new_sync(
    bus, Gio.DBusProxyFlags.NONE, None,
    "org.gnome.Mutter.ScreenCast", stream_path, "org.gnome.Mutter.ScreenCast.Stream", None
)

def _on_signal(_proxy, _sender, sig_name, params):
    if sig_name == "PipeWireStreamAdded":
        node_id = params.unpack()[0]
        print(f"PIPEWIRE_NODE {node_id}", flush=True)

stream.connect("g-signal", _on_signal)
sess.call_sync("Start", None, Gio.DBusCallFlags.NONE, -1, None)
try:
    stream.call_sync("Start", None, Gio.DBusCallFlags.NONE, -1, None)
except Exception:
    pass
print(f"READY {sess_path} {stream_path}", flush=True)

loop = GLib.MainLoop()

def _shutdown(_sig=None, _frame=None):
    try:
        sess.call_sync("Stop", None, Gio.DBusCallFlags.NONE, -1, None)
    except Exception:
        pass
    loop.quit()

signal.signal(signal.SIGTERM, _shutdown)
signal.signal(signal.SIGINT, _shutdown)
loop.run()
""".strip()


class GnomeNativeVirtualBackend(VirtualDisplayBackend):
    """Rootless GNOME Wayland virtual monitor via org.gnome.Mutter.ScreenCast RecordVirtual."""

    name = "gnome-native"

    def _list_gdctl_monitors(self) -> set[str]:
        if not shutil.which("gdctl"):
            return set()
        proc = subprocess.run(["gdctl", "show"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return set()
        return set(re.findall(r"Monitor\s+([^\s(]+)", proc.stdout))

    def _gi_available(self) -> bool:
        try:
            import gi  # type: ignore[import-not-found]
            from gi.repository import Gio, GLib  # type: ignore[import-not-found]  # noqa: F401
            return True
        except ImportError:
            return False

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
        hdr: bool | None = None,
        exclude_connectors: set[str] | None = None,
        slot_name: str = "default",
    ) -> VirtualDisplayResult:
        mode = preset.primary_mode
        display_cmd = (
            f"dbus org.gnome.Mutter.ScreenCast.RecordVirtual "
            f"({mode.width}x{mode.height}@{mode.refresh_hz}, rootless)"
        )
        if dry_run:
            return VirtualDisplayResult(
                backend=self.name,
                connector_name="Meta-0",
                commands=[display_cmd],
                extra={"native_virtual": True},
            )

        if not self._gi_available():
            raise VirtualDisplayError(
                "GNOME native virtual monitor requires PyGObject (`python3-gi`). "
                "Install `python3-gi` or fall back to `--virtual-backend drm-edid` / `vkms`."
            )

        info = check_native_wayland_virtual_support("gnome")
        if not info.supported:
            raise VirtualDisplayError(
                f"GNOME native virtual monitor unavailable ({info.detail}). "
                "Fall back to `drm-edid` or `vkms`."
            )

        before = self._list_gdctl_monitors()
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _GNOME_VIRTUAL_HOLDER_SCRIPT,
                str(mode.width),
                str(mode.height),
                str(mode.refresh_hz),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        added: list[str] = []

        def _detect_new() -> bool:
            nonlocal added
            if proc.poll() is not None:
                return True
            after = self._list_gdctl_monitors()
            added = sorted(after - before)
            return bool(added)

        _poll_until(_detect_new, timeout=3.5, interval=0.15)
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else "").strip()
            raise VirtualDisplayError(
                f"GNOME ScreenCast RecordVirtual failed to start: {err or 'process exited'}"
            )

        out_name = added[-1] if added else "Meta-0"
        return VirtualDisplayResult(
            backend=self.name,
            connector_name=out_name,
            commands=[display_cmd],
            extra={"native_pid": proc.pid, "native_virtual": True},
        )

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> list[str]:
        pid = (extra or {}).get("native_pid")
        cmd_desc = f"terminate gnome-native virtual monitor ({connector_name}, pid={pid})"
        if not dry_run and isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        return [cmd_desc]


class KdeNativeVirtualBackend(VirtualDisplayBackend):
    """Rootless KDE Plasma 6 virtual output via KWin D-Bus (`qdbus6`/`qdbus`/`gdbus`)."""

    name = "kde-native"

    def _list_kscreen_outputs(self) -> set[str]:
        if not shutil.which("kscreen-doctor"):
            return set()
        proc = subprocess.run(["kscreen-doctor", "-o"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return set()
        cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", proc.stdout)
        return set(re.findall(r"Output:\s+\d+\s+([^\s]+)", cleaned))

    def _build_kwin_call(self, method: str, args: list[str]) -> list[str] | None:
        qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
        if qdbus:
            return [qdbus, "org.kde.KWin", "/VirtualOutput", method, *args]
        gdbus = shutil.which("gdbus")
        if gdbus:
            return [
                gdbus,
                "call",
                "--session",
                "--dest",
                "org.kde.KWin",
                "--object-path",
                "/VirtualOutput",
                "--method",
                f"org.kde.KWin.VirtualOutput.{method}",
                *args,
            ]
        return None

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
        hdr: bool | None = None,
        exclude_connectors: set[str] | None = None,
        slot_name: str = "default",
    ) -> VirtualDisplayResult:
        mode = preset.primary_mode
        out_label = f"MoonPad-{slot_name}" if slot_name != "default" else "MoonPad"
        display_cmd = (
            f"kwin-virtual-output create {out_label} "
            f"{mode.width}x{mode.height}@{mode.refresh_hz} (rootless)"
        )
        if dry_run:
            return VirtualDisplayResult(
                backend=self.name,
                connector_name=f"Virtual-{out_label}",
                commands=[display_cmd],
                extra={"kde_virtual_label": out_label, "native_virtual": True},
            )

        info = check_native_wayland_virtual_support("kde")
        if not info.supported:
            raise VirtualDisplayError(
                f"KDE Plasma 6 native virtual output unavailable ({info.detail}). "
                "Fall back to `drm-edid` or `vkms`."
            )

        before = self._list_kscreen_outputs()
        cmd = self._build_kwin_call("create", [out_label, str(mode.width), str(mode.height)])
        if not cmd:
            raise VirtualDisplayError(
                "KDE native virtual monitor requires `qdbus6`, `qdbus`, or `gdbus`; "
                "use `--virtual-backend drm-edid` or `vkms` as fallback."
            )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise VirtualDisplayError(
                f"KWin VirtualOutput D-Bus call failed ({err or 'not supported by this KWin build'}). "
                "Use `--virtual-backend drm-edid` or `--virtual-backend vkms`."
            )

        added: list[str] = []

        def _detect_new() -> bool:
            nonlocal added
            after = self._list_kscreen_outputs()
            added = sorted(after - before)
            return bool(added)

        _poll_until(_detect_new, timeout=2.5, interval=0.15)
        out_name = added[-1] if added else f"Virtual-{out_label}"
        return VirtualDisplayResult(
            backend=self.name,
            connector_name=out_name,
            commands=[display_cmd],
            extra={"kde_virtual_label": out_label, "native_virtual": True},
        )

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> list[str]:
        label = (extra or {}).get("kde_virtual_label", connector_name)
        cmd_desc = f"kwin-virtual-output remove {label}"
        if not dry_run:
            cmd = self._build_kwin_call("remove", [str(label)])
            if cmd:
                subprocess.run(cmd, capture_output=True, text=True, check=False)
        return [cmd_desc]


def select_virtual_backend(preference: str = "auto") -> VirtualDisplayBackend:
    """Pick the virtual display backend based on user preference or detected compositor."""
    pref = (preference or "auto").lower()
    if pref == "hyprland":
        return HyprlandVirtualBackend()
    if pref == "sway":
        return SwayVirtualBackend()
    if pref == "vkms":
        return VkmsVirtualBackend()
    if pref == "drm-edid":
        return DrmEdidBackend()
    if pref == "gnome-native":
        return GnomeNativeVirtualBackend()
    if pref == "kde-native":
        return KdeNativeVirtualBackend()
    if pref == "native":
        de = detect_desktop_environment()
        if de == "gnome":
            return GnomeNativeVirtualBackend()
        if de == "kde":
            return KdeNativeVirtualBackend()
        if de == "hyprland" and shutil.which("hyprctl"):
            return HyprlandVirtualBackend()
        if de == "sway" and shutil.which("swaymsg"):
            return SwayVirtualBackend()
        return DrmEdidBackend()

    de = detect_desktop_environment()
    if de == "hyprland" and shutil.which("hyprctl"):
        return HyprlandVirtualBackend()
    if de == "sway" and shutil.which("swaymsg"):
        return SwayVirtualBackend()
    return DrmEdidBackend()
