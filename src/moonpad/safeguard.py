"""Lockout protection, suspend/resume recovery, and stale-session checks for MoonPad."""

from __future__ import annotations

import select
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from moonpad.config import RuntimeState, xdg_config_home
from moonpad.hardware import DrmConnector

SAFEGUARD_SERVICE_NAME = "moonpad-safeguard.service"


def safeguard_unit_path() -> Path:
    return xdg_config_home() / "systemd" / "user" / SAFEGUARD_SERVICE_NAME


def safeguard_watcher_script_path() -> Path:
    return xdg_config_home() / "moonpad" / "sleep-watcher.py"


@dataclass(frozen=True)
class StaleSessionInfo:
    stale: bool
    reason: str = ""


def check_stale_session(
    state: RuntimeState,
    connectors: list[DrmConnector],
) -> StaleSessionInfo:
    """Detect whether RuntimeState claims an active DRM session whose connector is disconnected."""
    if not state.active:
        return StaleSessionInfo(stale=False)
    if state.virtual_backend in ("drm-edid", "vkms") and state.virtual_connector:
        conn = next((c for c in connectors if c.name == state.virtual_connector), None)
        if conn is None:
            return StaleSessionInfo(
                stale=True,
                reason=f"Virtual connector '{state.virtual_connector}' is no longer present.",
            )
        if conn.status != "connected":
            return StaleSessionInfo(
                stale=True,
                reason=f"Virtual connector '{state.virtual_connector}' is {conn.status} (expected connected).",
            )
    return StaleSessionInfo(stale=False)


def confirm_or_rollback(
    timeout_seconds: int,
    on_rollback: Callable[[], None],
    *,
    input_stream=None,
    output_stream=None,
    prompt_text: str = "Keep tablet-only display? Type 'y' + Enter to confirm",
) -> bool:
    """Wait up to `timeout_seconds` for user confirmation; call `on_rollback()` on timeout or 'n'.

    Returns True if confirmed, False if rolled back.
    """
    if timeout_seconds <= 0:
        return True

    in_s = input_stream if input_stream is not None else sys.stdin
    out_s = output_stream if output_stream is not None else sys.stdout

    out_s.write(f"\n>>> {prompt_text} (auto-restoring primary display in {timeout_seconds}s): ")
    out_s.flush()

    deadline = time.monotonic() + timeout_seconds
    confirmed = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                ready, _, _ = select.select([in_s], [], [], min(0.5, remaining))
            except (OSError, ValueError, TypeError):
                # Non-selectable stream (e.g. StringIO in tests): read immediately
                ready = [in_s]
            if ready:
                line = in_s.readline()
                answer = line.strip().lower()
                if answer in ("y", "yes"):
                    confirmed = True
                break
    except KeyboardInterrupt:
        confirmed = False

    if not confirmed:
        out_s.write("\n>>> Not confirmed — rolling back to primary display!\n")
        out_s.flush()
        on_rollback()
        return False

    out_s.write(">>> Confirmed! Tablet-only mode active.\n")
    out_s.flush()
    return True


def _sleep_watcher_source(moonpad_bin: str) -> str:
    """Return a small user-level script watching logind PrepareForSleep to prevent black-screen lockouts."""
    return (
        "#!/usr/bin/env python3\n"
        '"""MoonPad sleep/resume safeguard: restores primary display if sleeping in tablet-only mode."""\n'
        "import json, os, shutil, subprocess, sys\n"
        "from pathlib import Path\n\n"
        f"MOONPAD_BIN = {moonpad_bin!r}\n\n"
        "def is_tablet_only_active() -> bool:\n"
        '    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))\n'
        '    st = state_home / "moonpad" / "state.json"\n'
        "    if not st.exists():\n"
        "        return False\n"
        "    try:\n"
        '        data = json.loads(st.read_text(encoding="utf-8"))\n'
        "    except Exception:\n"
        "        return False\n"
        '    return bool(data.get("active")) and data.get("mode") == "only"\n\n'
        "def recover() -> None:\n"
        "    if is_tablet_only_active():\n"
        '        subprocess.run([MOONPAD_BIN, "off", "--no-restart"], check=False)\n\n'
        "def main() -> int:\n"
        '    monitor = shutil.which("dbus-monitor")\n'
        "    if not monitor:\n"
        '        sys.stderr.write("dbus-monitor not found; cannot watch PrepareForSleep\\n")\n'
        "        return 1\n"
        "    cmd = [\n"
        "        monitor,\n"
        '        "--system",\n'
        '        "type=\'signal\',interface=\'org.freedesktop.login1.Manager\',member=\'PrepareForSleep\'",\n'
        "    ]\n"
        "    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)\n"
        "    assert proc.stdout is not None\n"
        "    for line in proc.stdout:\n"
        '        if "boolean true" in line or "boolean false" in line:\n'
        "            recover()\n"
        "    return proc.wait()\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    )


def _safeguard_unit_source(watcher_path: Path) -> str:
    return (
        "[Unit]\n"
        "Description=MoonPad Sleep/Resume Lockout Safeguard\n"
        "After=graphical-session.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={sys.executable} {watcher_path}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_sleep_recovery(moonpad_bin: str = "moonpad", *, dry_run: bool = False) -> list[str]:
    """Install & enable the rootless user systemd sleep/resume safeguard service."""
    watcher = safeguard_watcher_script_path()
    unit = safeguard_unit_path()
    cmds = [
        f"write {watcher}",
        f"write {unit}",
        "systemctl --user daemon-reload",
        f"systemctl --user enable --now {SAFEGUARD_SERVICE_NAME}",
    ]
    if dry_run:
        return cmds

    watcher.parent.mkdir(parents=True, exist_ok=True)
    watcher.write_text(_sleep_watcher_source(moonpad_bin), encoding="utf-8")
    watcher.chmod(0o755)

    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(_safeguard_unit_source(watcher), encoding="utf-8")

    if shutil.which("systemctl"):
        for scmd in (
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", SAFEGUARD_SERVICE_NAME],
        ):
            subprocess.run(scmd, capture_output=True, text=True, check=False)
    return cmds


def remove_sleep_recovery(*, dry_run: bool = False) -> list[str]:
    """Disable and remove the MoonPad sleep/resume safeguard service."""
    watcher = safeguard_watcher_script_path()
    unit = safeguard_unit_path()
    cmds = [
        f"systemctl --user disable --now {SAFEGUARD_SERVICE_NAME}",
        f"rm -f {unit} {watcher}",
        "systemctl --user daemon-reload",
    ]
    if dry_run:
        return cmds

    if shutil.which("systemctl"):
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", SAFEGUARD_SERVICE_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
    for p in (unit, watcher):
        if p.exists():
            p.unlink()
    if shutil.which("systemctl"):
        subprocess.run(
            ["systemctl", "--user", "daemon-reload"], capture_output=True, text=True, check=False
        )
    return cmds


def sleep_recovery_installed() -> bool:
    return safeguard_unit_path().exists() and safeguard_watcher_script_path().exists()
