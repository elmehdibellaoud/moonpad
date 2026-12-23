"""Wired USB-C streaming helpers (USB tethering/Ethernet discovery, Android adb reverse, iOS iproxy)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

SUNSHINE_TCP_PORTS = (47984, 47989, 47990, 48010)
USB_NET_DRIVERS = (
    "ipheth",  # iPad / iPhone USB tethering
    "rndis_host",  # Android USB tethering (RNDIS)
    "cdc_ncm",  # Android / USB-C NCM tethering
    "cdc_ether",  # USB-C Ethernet / gadget
    "asix",  # USB Ethernet adapters
    "ax88179_178a",
    "r8152",
)


@dataclass(frozen=True)
class UsbNetInterface:
    name: str
    driver: str
    ipv4: str | None
    kind: str  # ios | android | usb-ethernet


@dataclass(frozen=True)
class UsbStatus:
    interfaces: list[UsbNetInterface]
    adb_devices: list[str]
    ios_devices: list[str]
    has_adb: bool
    has_iproxy: bool
    has_idevice_id: bool


class UsbError(RuntimeError):
    """Raised when setting up or tearing down a USB tunnel fails."""


def _net_driver_for(iface_dir: Path) -> str:
    try:
        driver_link = os.readlink(iface_dir / "device" / "driver")
        return Path(driver_link).name
    except OSError:
        return ""


def _ipv4_for_interface(iface: str) -> str | None:
    if not shutil.which("ip"):
        return None
    proc = subprocess.run(
        ["ip", "-4", "-o", "addr", "show", "dev", iface],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", proc.stdout)
    return m.group(1) if m else None


def _classify_usb_driver(driver: str) -> str:
    if driver == "ipheth":
        return "ios"
    if driver in ("rndis_host", "cdc_ncm"):
        return "android"
    return "usb-ethernet"


def discover_usb_interfaces(
    sys_net: Path = Path("/sys/class/net"),
    ip_resolver=None,
) -> list[UsbNetInterface]:
    """Find active USB tethering or USB-C Ethernet interfaces and their IPv4 addresses."""
    if not sys_net.exists():
        return []
    resolve_ip = ip_resolver or _ipv4_for_interface
    found: list[UsbNetInterface] = []
    for entry in sorted(sys_net.iterdir()):
        driver = _net_driver_for(entry)
        if driver in USB_NET_DRIVERS or entry.name.startswith("usb"):
            if not driver:
                driver = "usb-net"
            found.append(
                UsbNetInterface(
                    name=entry.name,
                    driver=driver,
                    ipv4=resolve_ip(entry.name),
                    kind=_classify_usb_driver(driver),
                )
            )
    return found


def list_adb_devices() -> list[str]:
    if not shutil.which("adb"):
        return []
    proc = subprocess.run(["adb", "devices"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return []
    devices: list[str] = []
    for line in proc.stdout.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def list_ios_devices() -> list[str]:
    if not shutil.which("idevice_id"):
        return []
    proc = subprocess.run(["idevice_id", "-l"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def inspect_usb_status() -> UsbStatus:
    return UsbStatus(
        interfaces=discover_usb_interfaces(),
        adb_devices=list_adb_devices(),
        ios_devices=list_ios_devices(),
        has_adb=bool(shutil.which("adb")),
        has_iproxy=bool(shutil.which("iproxy")),
        has_idevice_id=bool(shutil.which("idevice_id")),
    )


def start_android_adb_reverse(
    ports: tuple[int, ...] = SUNSHINE_TCP_PORTS,
    *,
    serial: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Forward Sunshine TCP ports to an Android tablet over USB via `adb reverse`."""
    if not dry_run and not shutil.which("adb"):
        raise UsbError("`adb` not found in PATH. Install `android-tools-adb` (or `adb`).")
    base = ["adb"]
    if serial:
        base.extend(["-s", serial])

    rendered: list[str] = []
    for port in ports:
        cmd = [*base, "reverse", f"tcp:{port}", f"tcp:{port}"]
        rendered.append(shlex.join(cmd))
        if not dry_run:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout).strip()
                raise UsbError(f"adb reverse failed for port {port}: {err}")
    return rendered


def stop_android_adb_reverse(
    ports: tuple[int, ...] = SUNSHINE_TCP_PORTS,
    *,
    serial: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Remove Sunshine `adb reverse` port forwards."""
    if not dry_run and not shutil.which("adb"):
        return []
    base = ["adb"]
    if serial:
        base.extend(["-s", serial])

    rendered: list[str] = []
    for port in ports:
        cmd = [*base, "reverse", "--remove", f"tcp:{port}"]
        rendered.append(shlex.join(cmd))
        if not dry_run:
            subprocess.run(cmd, capture_output=True, text=True, check=False)
    return rendered


def build_iproxy_commands(
    ports: tuple[int, ...] = SUNSHINE_TCP_PORTS,
    *,
    udid: str | None = None,
) -> list[list[str]]:
    """Return `iproxy` commands for TCP inspection/tunneling on iPadOS over USB."""
    cmds: list[list[str]] = []
    for port in ports:
        cmd = ["iproxy"]
        if udid:
            cmd.extend(["-u", udid])
        cmd.append(f"{port}:{port}")
        cmds.append(cmd)
    return cmds
