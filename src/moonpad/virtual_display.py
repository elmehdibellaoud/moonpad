"""Virtual display creation & teardown backends.

Supports:
1. Hyprland headless outputs (rootless via `hyprctl output create headless`)
2. Sway headless outputs (rootless via `swaymsg create_output`)
3. Linux VKMS virtual KMS driver (ConfigFS dynamic connectors or default Virtual-1)
4. Linux DRM kernel EDID override + connector force-on (works on GNOME, KDE,
   Niri, COSMIC, wlroots, and X11 using an unused HDMI/DP port or VKMS connector)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from moonpad.edid import edid_to_base64
from moonpad.hardware import (
    DrmConnector,
    check_vkms_status,
    detect_desktop_environment,
    discover_drm_connectors,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.presets import DevicePreset

HELPER_BIN_PATH = Path("/usr/local/sbin/moonpad-drm-helper")
SUDOERS_PATH = Path("/etc/sudoers.d/moonpad-drm-helper")
VKMS_CONFIGFS_ROOT = Path("/sys/kernel/config/vkms")
VKMS_DEVICE_NAME = "moonpad"
_USERNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\$?$")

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
import os, shutil, sys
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


@dataclass
class VirtualDisplayResult:
    backend: str
    connector_name: str  # e.g. HDMI-A-1, Virtual-1, or HEADLESS-2
    commands: list[str] = field(default_factory=list)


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


def _atomic_drm_helper_source() -> str:
    """Return a hardened standalone helper script suitable for /usr/local/sbin/moonpad-drm-helper."""
    return (
        "#!/usr/bin/env python3\n"
        '"""Privileged helper for MoonPad DRM EDID override & connector toggle."""\n'
        "import base64, os, re, sys\n\n"
        'CONN_RE = re.compile(r"^[A-Za-z0-9-]+$")\n'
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
        "def main():\n"
        "    if len(sys.argv) < 3:\n"
        '        raise SystemExit("Usage: moonpad-drm-helper <enable|disable> <connector> [edid_b64]")\n'
        "    action, connector = sys.argv[1], sys.argv[2]\n"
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
    """Install /usr/local/sbin/moonpad-drm-helper and its validated NOPASSWD sudoers rule."""
    cmds: list[str] = []
    helper_src = _atomic_drm_helper_source()
    sudoers_src = sudoers_rule_for_user(username)

    if dry_run:
        cmds.append(f"sudo install -m 0755 <helper> {HELPER_BIN_PATH}")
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
    ) -> VirtualDisplayResult:
        raise NotImplementedError

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
    ) -> list[str]:
        raise NotImplementedError


class DrmEdidBackend(VirtualDisplayBackend):
    """Kernel DRM EDID override + connector status force-on."""

    name = "drm-edid"

    def _resolve_connector(
        self, connector: str, primary_connector: str | None
    ) -> DrmConnector:
        connectors = discover_drm_connectors()
        if not primary_connector or primary_connector == "auto":
            prim = pick_primary_connector(connectors)
            primary_connector = prim.name if prim else None
        chosen = pick_virtual_connector(
            connectors, preferred=connector, primary_name=primary_connector
        )
        if not chosen:
            names = ", ".join(c.name for c in connectors) or "(none)"
            raise VirtualDisplayError(
                f"No suitable unused DRM connector found (requested={connector!r}, available: {names}). "
                "If your laptop has no physical HDMI/DP ports, set `virtual_backend = vkms` "
                "or load VKMS (`sudo modprobe vkms`)."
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
    ) -> VirtualDisplayResult:
        conn = self._resolve_connector(connector, primary_connector)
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
    """True Linux VKMS virtual KMS backend with ConfigFS dynamic connector support."""

    name = "vkms"

    def _sudo_prefix(self, non_interactive: bool = False) -> list[str]:
        if os.geteuid() == 0:
            return []
        return ["sudo", "-n"] if non_interactive else ["sudo"]

    def _find_vkms_connector(self, preferred: str = "auto") -> DrmConnector | None:
        connectors = discover_drm_connectors()
        if preferred and preferred != "auto":
            for c in connectors:
                if c.name == preferred:
                    return c
        vkms_conns = [c for c in connectors if c.is_vkms]
        return vkms_conns[0] if vkms_conns else None

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
        hdr: bool | None = None,
    ) -> VirtualDisplayResult:
        commands: list[str] = []
        status = check_vkms_status()
        prefix = self._sudo_prefix(non_interactive)

        if not status.loaded:
            mod_cmd = [*prefix, "modprobe", "vkms"]
            commands.append(shlex.join(mod_cmd))
            _run(mod_cmd, dry_run=dry_run)
            if not dry_run:
                _poll_until(lambda: check_vkms_status().loaded, timeout=2.0, interval=0.1)
                status = check_vkms_status()

        # Use VKMS ConfigFS if supported by kernel and no VKMS connector is currently exposed
        vkms_conn = None if dry_run else self._find_vkms_connector(connector)
        if vkms_conn is None and status.configfs_available:
            cfs_cmd = [
                *prefix,
                "python3",
                "-c",
                _VKMS_CONFIGFS_SCRIPT,
                "create",
                VKMS_DEVICE_NAME,
            ]
            commands.append(f"sudo <vkms-configfs> create {VKMS_CONFIGFS_ROOT / VKMS_DEVICE_NAME}")
            _run(cfs_cmd, dry_run=dry_run)
            if not dry_run:
                _poll_until(lambda: self._find_vkms_connector(connector) is not None, timeout=2.5, interval=0.1)
                vkms_conn = self._find_vkms_connector(connector)

        edid_bytes = preset.build_edid(hdr=hdr)
        if dry_run:
            conn_name = connector if connector not in ("", "auto") else "Virtual-1"
            commands.append(f"sudo <atomic-drm-write> enable {conn_name} <{len(edid_bytes)}B EDID>")
            return VirtualDisplayResult(
                backend=self.name,
                connector_name=conn_name,
                commands=commands,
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
        )

    def disable(
        self,
        connector_name: str,
        dry_run: bool = False,
        non_interactive: bool = False,
    ) -> list[str]:
        cmds = super().disable(
            connector_name, dry_run=dry_run, non_interactive=non_interactive
        )
        configfs_dev = VKMS_CONFIGFS_ROOT / VKMS_DEVICE_NAME
        if dry_run or configfs_dev.exists():
            prefix = self._sudo_prefix(non_interactive)
            cfs_cmd = [
                *prefix,
                "python3",
                "-c",
                _VKMS_CONFIGFS_SCRIPT,
                "remove",
                VKMS_DEVICE_NAME,
            ]
            if not dry_run:
                _run(cfs_cmd, dry_run=False)
            if configfs_dev.exists() or dry_run:
                cmds.append(f"sudo <vkms-configfs> remove {configfs_dev}")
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
    ) -> VirtualDisplayResult:
        output_name = "MOONPAD-1" if connector in ("", "auto") else connector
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
    ) -> list[str]:
        cmd = ["swaymsg", "output", connector_name, "unplug"]
        _run(cmd, dry_run=dry_run)
        return [shlex.join(cmd)]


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

    de = detect_desktop_environment()
    if de == "hyprland" and shutil.which("hyprctl"):
        return HyprlandVirtualBackend()
    if de == "sway" and shutil.which("swaymsg"):
        return SwayVirtualBackend()
    return DrmEdidBackend()
