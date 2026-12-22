"""Virtual display creation & teardown backends.

Supports:
1. Hyprland headless outputs (rootless via `hyprctl output create headless`)
2. Sway headless outputs (rootless via `swaymsg create_output`)
3. Linux DRM kernel EDID override + connector force-on (works on GNOME, KDE,
   X11, and any compositor using an unused HDMI/DP port or VKMS connector)
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from moonpad.edid import edid_to_base64
from moonpad.hardware import (
    DrmConnector,
    detect_desktop_environment,
    discover_drm_connectors,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.presets import DevicePreset

HELPER_BIN_PATH = Path("/usr/local/sbin/moonpad-drm-helper")
SUDOERS_PATH = Path("/etc/sudoers.d/moonpad-drm-helper")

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


@dataclass
class VirtualDisplayResult:
    backend: str
    connector_name: str  # e.g. HDMI-A-1 or HEADLESS-2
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


def _atomic_drm_helper_source() -> str:
    """Return a hardened standalone helper script suitable for /usr/local/sbin/moonpad-drm-helper."""
    return (
        "#!/usr/bin/env python3\n"
        '"""Privileged helper for MoonPad DRM EDID override & connector toggle."""\n'
        "import base64, os, re, sys\n\n"
        'CONN_RE = re.compile(r"^[A-Za-z0-9-]+$")\n\n'
        "def find_connector(name: str):\n"
        "    if not CONN_RE.match(name):\n"
        '        raise SystemExit(f"Invalid connector name: {name}")\n'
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
        "def main():\n"
        "    if len(sys.argv) < 3:\n"
        '        raise SystemExit("Usage: moonpad-drm-helper <enable|disable> <connector> [edid_b64]")\n'
        "    action, connector = sys.argv[1], sys.argv[2]\n"
        "    status_path, edid_path = find_connector(connector)\n"
        '    if action == "enable":\n'
        "        if len(sys.argv) != 4:\n"
        '            raise SystemExit("enable requires base64 EDID")\n'
        "        raw = base64.b64decode(sys.argv[3])\n"
        "        if len(raw) not in (128, 256) or raw[:8] != b'\\x00\\xff\\xff\\xff\\xff\\xff\\xff\\x00':\n"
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
    return f"{username} ALL=(root) NOPASSWD: {HELPER_BIN_PATH}\n"


def install_drm_helper(username: str, dry_run: bool = False) -> list[str]:
    """Install /usr/local/sbin/moonpad-drm-helper and its NOPASSWD sudoers rule."""
    cmds: list[str] = []
    helper_src = _atomic_drm_helper_source()
    sudoers_src = sudoers_rule_for_user(username)

    if dry_run:
        cmds.append(f"sudo install -m 0755 <helper> {HELPER_BIN_PATH}")
        cmds.append(f"sudo install -m 0440 <sudoers> {SUDOERS_PATH}")
        return cmds

    install_py = (
        "import os, sys; "
        "p, mode = sys.argv[1], int(sys.argv[2], 8); "
        "data = sys.stdin.read(); "
        "open(p, 'w', encoding='utf-8').write(data); "
        "os.chmod(p, mode)"
    )
    for target, mode, content in (
        (str(HELPER_BIN_PATH), "0755", helper_src),
        (str(SUDOERS_PATH), "0440", sudoers_src),
    ):
        cmd = ["sudo", "python3", "-c", install_py, target, mode]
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
    ) -> VirtualDisplayResult:
        raise NotImplementedError

    def disable(self, connector_name: str, dry_run: bool = False) -> list[str]:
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
                "If your laptop has no physical HDMI/DP ports, consider loading the `vkms` kernel module "
                "(`sudo modprobe vkms`) or using a compositor with native headless outputs."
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

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
    ) -> VirtualDisplayResult:
        conn = self._resolve_connector(connector, primary_connector)
        edid_bytes = preset.build_edid()
        edid_b64 = edid_to_base64(edid_bytes)

        cmd = self._build_drm_cmd("enable", conn, edid_b64, non_interactive=non_interactive)
        _run(cmd, dry_run=dry_run)
        if not dry_run:
            time.sleep(1.5)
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


class HyprlandVirtualBackend(VirtualDisplayBackend):
    """Rootless Hyprland headless virtual monitor."""

    name = "hyprland"

    def enable(
        self,
        preset: DevicePreset,
        connector: str = "auto",
        primary_connector: str | None = None,
        dry_run: bool = False,
        non_interactive: bool = False,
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
            time.sleep(0.5)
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
    ) -> VirtualDisplayResult:
        before = set() if dry_run else self._list_headless_outputs()
        create_cmd = ["swaymsg", "create_output"]
        _run(create_cmd, dry_run=dry_run)
        if dry_run:
            output_name = "HEADLESS-1"
        else:
            time.sleep(0.4)
            after = self._list_headless_outputs()
            added = sorted(after - before)
            output_name = added[-1] if added else (sorted(after)[-1] if after else "HEADLESS-1")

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
    if pref in ("drm-edid", "vkms"):
        return DrmEdidBackend()

    de = detect_desktop_environment()
    if de == "hyprland" and shutil.which("hyprctl"):
        return HyprlandVirtualBackend()
    if de == "sway" and shutil.which("swaymsg"):
        return SwayVirtualBackend()
    return DrmEdidBackend()
