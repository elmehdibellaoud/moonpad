"""Plug-and-play USB watch daemon & Sunshine crash recovery (`moonpad watch`)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from moonpad.config import MoonpadConfig, RuntimeState, xdg_config_home
from moonpad.sunshine import detect_sunshine_service, sunshine_service_active
from moonpad.usb import (
    UsbStatus,
    inspect_usb_status,
    start_android_adb_reverse,
    stop_android_adb_reverse,
)

WATCH_SERVICE_NAME = "moonpad-watch.service"


def watch_unit_path() -> Path:
    return xdg_config_home() / "systemd" / "user" / WATCH_SERVICE_NAME


@dataclass
class WatchCallbacks:
    on_attach: Callable[[str], None]  # receives device kind ('ios' | 'android' | 'usb-ethernet')
    on_detach: Callable[[], None]
    on_recover: Callable[[str], None]  # receives reason string
    log: Callable[[str], None] = print


@dataclass
class WatchController:
    """Testable single-tick state machine for USB plug/unplug and Sunshine crash recovery."""

    attached_by_watch: bool = False
    attached_kind: str = ""
    adb_forwarded: bool = False
    last_sunshine_active: bool = True
    events: list[str] = field(default_factory=list)

    def _detect_connected_tablet(self, usb: UsbStatus) -> tuple[bool, str, bool]:
        """Return `(connected, kind, is_adb_only)`."""
        for iface in usb.interfaces:
            if iface.ipv4:
                return True, iface.kind, False
        if usb.adb_devices:
            return True, "android", True
        if usb.ios_devices:
            return True, "ios", False
        return False, "", False

    def step(
        self,
        *,
        usb: UsbStatus,
        state: RuntimeState,
        sunshine_active: bool,
        callbacks: WatchCallbacks,
        dry_run: bool = False,
    ) -> list[str]:
        """Evaluate one watch tick and invoke callbacks on transitions. Returns event names."""
        tick_events: list[str] = []

        # 1. Crash recovery: MoonPad is active, Sunshine dropped from active -> inactive
        if state.active and self.last_sunshine_active and not sunshine_active:
            reason = "Sunshine service stopped while MoonPad session was active"
            callbacks.log(f"[watch] {reason} — auto-recovering primary display.")
            callbacks.on_recover(reason)
            self.attached_by_watch = False
            self.attached_kind = ""
            if self.adb_forwarded:
                stop_android_adb_reverse(dry_run=dry_run)
                self.adb_forwarded = False
            tick_events.append("recover")
            self.last_sunshine_active = sunshine_active
            self.events.extend(tick_events)
            return tick_events

        self.last_sunshine_active = sunshine_active

        connected, kind, is_adb = self._detect_connected_tablet(usb)

        # 2. USB tablet plugged in -> attach display
        if connected and not self.attached_by_watch and not state.active:
            callbacks.log(f"[watch] Detected USB-C tablet ({kind}) — attaching virtual display.")
            if is_adb or (kind == "android" and usb.adb_devices):
                start_android_adb_reverse(dry_run=dry_run)
                self.adb_forwarded = True
            callbacks.on_attach(kind)
            self.attached_by_watch = True
            self.attached_kind = kind
            tick_events.append(f"attach:{kind}")

        # 3. USB tablet unplugged -> detach display if we attached it
        elif not connected and self.attached_by_watch:
            callbacks.log(f"[watch] USB-C tablet ({self.attached_kind}) disconnected — detaching.")
            if self.adb_forwarded:
                stop_android_adb_reverse(dry_run=dry_run)
                self.adb_forwarded = False
            callbacks.on_detach()
            self.attached_by_watch = False
            self.attached_kind = ""
            tick_events.append("detach")

        self.events.extend(tick_events)
        return tick_events


def run_watch_loop(
    cfg: MoonpadConfig,
    callbacks: WatchCallbacks,
    *,
    interval: float = 2.0,
    once: bool = False,
    dry_run: bool = False,
) -> int:
    """Continuously poll USB connections and Sunshine health until interrupted."""
    ctrl = WatchController()
    svc = detect_sunshine_service(cfg.sunshine_service)
    ctrl.last_sunshine_active = sunshine_service_active(svc)
    callbacks.log(f"[watch] Monitoring USB-C devices and Sunshine ({svc}) every {interval:g}s...")

    try:
        while True:
            usb = inspect_usb_status()
            state = RuntimeState.load()
            sun_ok = sunshine_service_active(svc)
            ctrl.step(
                usb=usb,
                state=state,
                sunshine_active=sun_ok,
                callbacks=callbacks,
                dry_run=dry_run,
            )
            if once:
                return 0
            time.sleep(max(0.5, interval))
    except KeyboardInterrupt:
        callbacks.log("[watch] Stopped.")
        return 0


def _watch_unit_source(moonpad_bin: str) -> str:
    return (
        "[Unit]\n"
        "Description=MoonPad Plug-and-Play USB Watch & Crash Recovery\n"
        "After=graphical-session.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={moonpad_bin} watch run\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_watch_service(moonpad_bin: str = "moonpad", *, dry_run: bool = False) -> list[str]:
    unit = watch_unit_path()
    cmds = [
        f"write {unit}",
        "systemctl --user daemon-reload",
        f"systemctl --user enable --now {WATCH_SERVICE_NAME}",
    ]
    if dry_run:
        return cmds

    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(_watch_unit_source(moonpad_bin), encoding="utf-8")
    if shutil.which("systemctl"):
        for scmd in (
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", WATCH_SERVICE_NAME],
        ):
            subprocess.run(scmd, capture_output=True, text=True, check=False)
    return cmds


def remove_watch_service(*, dry_run: bool = False) -> list[str]:
    unit = watch_unit_path()
    cmds = [
        f"systemctl --user disable --now {WATCH_SERVICE_NAME}",
        f"rm -f {unit}",
        "systemctl --user daemon-reload",
    ]
    if dry_run:
        return cmds

    if shutil.which("systemctl"):
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", WATCH_SERVICE_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
    if unit.exists():
        unit.unlink()
    if shutil.which("systemctl"):
        subprocess.run(
            ["systemctl", "--user", "daemon-reload"], capture_output=True, text=True, check=False
        )
    return cmds


def watch_service_installed() -> bool:
    return watch_unit_path().exists()
