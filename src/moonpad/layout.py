"""Pluggable desktop environment display layout backends.

Supports:
- GNOME Wayland (`gdctl`)
- KDE Plasma (`kscreen-doctor`)
- Hyprland (`hyprctl`)
- Sway (`swaymsg`)
- wlroots compositors (`wlr-randr`)
- X11 (`xrandr`)
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass

from moonpad.edid import DisplayMode
from moonpad.hardware import detect_desktop_environment

VALID_POSITIONS = ("right", "left", "above", "below")


class LayoutError(RuntimeError):
    """Raised when applying a display layout fails."""


@dataclass
class LayoutResult:
    backend: str
    primary_output: str
    virtual_output: str
    commands: list[str]


def drm_to_compositor_name(drm_name: str, available_outputs: list[str] | None = None) -> str:
    """Map kernel DRM names (e.g. HDMI-A-1) to compositor names (e.g. HDMI-1)."""
    if available_outputs and drm_name in available_outputs:
        return drm_name
    # GNOME/X11/KDE commonly map HDMI-A-1 -> HDMI-1
    simplified = re.sub(r"^HDMI-A-(\d+)$", r"HDMI-\1", drm_name)
    if available_outputs:
        if simplified in available_outputs:
            return simplified
        for out in available_outputs:
            if out.startswith("HDMI") and drm_name.startswith("HDMI"):
                return out
    return simplified


def _run_layout(cmd: list[str], dry_run: bool = False) -> str:
    if dry_run:
        return ""
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise LayoutError(f"Layout command failed ({proc.returncode}): {shlex.join(cmd)}\n{err}")
    return proc.stdout


class LayoutBackend:
    name: str = "base"

    def list_outputs(self) -> list[str]:
        return []

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        raise NotImplementedError

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        raise NotImplementedError

    def restore_commands(self, primary: str, virtual: str | None = None) -> list[list[str]]:
        raise NotImplementedError

    def apply_extend(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        dry_run: bool = False,
    ) -> LayoutResult:
        if position not in VALID_POSITIONS:
            raise LayoutError(f"Invalid position {position!r}; expected one of {VALID_POSITIONS}")
        avail = [] if dry_run else self.list_outputs()
        p_out = drm_to_compositor_name(primary, avail)
        v_out = drm_to_compositor_name(virtual, avail)
        cmds = self.extend_commands(p_out, v_out, position, mode, scale)
        for cmd in cmds:
            _run_layout(cmd, dry_run=dry_run)
        return LayoutResult(
            backend=self.name,
            primary_output=p_out,
            virtual_output=v_out,
            commands=[shlex.join(c) for c in cmds],
        )

    def apply_only(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        dry_run: bool = False,
    ) -> LayoutResult:
        avail = [] if dry_run else self.list_outputs()
        p_out = drm_to_compositor_name(primary, avail)
        v_out = drm_to_compositor_name(virtual, avail)
        cmds = self.only_commands(p_out, v_out, mode, scale)
        for cmd in cmds:
            _run_layout(cmd, dry_run=dry_run)
        return LayoutResult(
            backend=self.name,
            primary_output=p_out,
            virtual_output=v_out,
            commands=[shlex.join(c) for c in cmds],
        )

    def apply_restore(
        self,
        primary: str,
        virtual: str | None = None,
        dry_run: bool = False,
    ) -> list[str]:
        avail = [] if dry_run else self.list_outputs()
        p_out = drm_to_compositor_name(primary, avail)
        v_out = drm_to_compositor_name(virtual, avail) if virtual else None
        cmds = self.restore_commands(p_out, v_out)
        for cmd in cmds:
            _run_layout(cmd, dry_run=dry_run)
        return [shlex.join(c) for c in cmds]


class GnomeLayoutBackend(LayoutBackend):
    name = "gnome"

    _POS_FLAG = {
        "right": "--right-of",
        "left": "--left-of",
        "above": "--above",
        "below": "--below",
    }

    def list_outputs(self) -> list[str]:
        proc = subprocess.run(["gdctl", "show"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        return re.findall(r"Monitor\s+([^\s(]+)", proc.stdout)

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        cmd = [
            "gdctl",
            "set",
            "--logical-monitor",
            "--primary",
            "--monitor",
            primary,
            "--logical-monitor",
            self._POS_FLAG[position],
            primary,
        ]
        if scale and abs(scale - 1.0) > 1e-3:
            cmd.extend(["--scale", f"{scale:g}"])
        cmd.extend(["--monitor", virtual])
        return [cmd]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        cmd = ["gdctl", "set", "--logical-monitor", "--primary"]
        if scale and abs(scale - 1.0) > 1e-3:
            cmd.extend(["--scale", f"{scale:g}"])
        cmd.extend(["--monitor", virtual])
        return [cmd]

    def restore_commands(self, primary: str, virtual: str | None = None) -> list[list[str]]:
        return [["gdctl", "set", "--logical-monitor", "--primary", "--monitor", primary]]


class KdeLayoutBackend(LayoutBackend):
    name = "kde"

    def list_outputs(self) -> list[str]:
        proc = subprocess.run(
            ["kscreen-doctor", "-o"], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            return []
        return re.findall(r"Output:\s+\d+\s+([^\s]+)", proc.stdout)

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        # Use standard 1920x1080 anchor offsets when primary geometry isn't queried
        pos_map = {
            "right": "1920,0",
            "left": f"-{mode.width},0",
            "above": f"0,-{mode.height}",
            "below": "0,1080",
        }
        cmd = [
            "kscreen-doctor",
            f"output.{primary}.enable",
            f"output.{primary}.primary",
            f"output.{virtual}.enable",
            f"output.{virtual}.mode.{mode.width}x{mode.height}@{mode.refresh_hz}",
            f"output.{virtual}.position.{pos_map[position]}",
        ]
        if scale and abs(scale - 1.0) > 1e-3:
            cmd.append(f"output.{virtual}.scale.{scale:g}")
        return [cmd]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        cmd = [
            "kscreen-doctor",
            f"output.{virtual}.enable",
            f"output.{virtual}.primary",
            f"output.{virtual}.mode.{mode.width}x{mode.height}@{mode.refresh_hz}",
            f"output.{primary}.disable",
        ]
        if scale and abs(scale - 1.0) > 1e-3:
            cmd.append(f"output.{virtual}.scale.{scale:g}")
        return [cmd]

    def restore_commands(self, primary: str, virtual: str | None = None) -> list[list[str]]:
        cmd = ["kscreen-doctor", f"output.{primary}.enable", f"output.{primary}.primary"]
        if virtual:
            cmd.append(f"output.{virtual}.disable")
        return [cmd]


class HyprlandLayoutBackend(LayoutBackend):
    name = "hyprland"

    _POS_MAP = {
        "right": "auto-right",
        "left": "auto-left",
        "above": "auto-up",
        "below": "auto-down",
    }

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        pos = self._POS_MAP[position]
        return [
            [
                "hyprctl",
                "keyword",
                "monitor",
                f"{virtual},{mode.width}x{mode.height}@{mode.refresh_hz},{pos},{scale:g}",
            ]
        ]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        return [
            [
                "hyprctl",
                "keyword",
                "monitor",
                f"{virtual},{mode.width}x{mode.height}@{mode.refresh_hz},0x0,{scale:g}",
            ],
            ["hyprctl", "keyword", "monitor", f"{primary},disable"],
        ]

    def restore_commands(self, primary: str, virtual: str | None = None) -> list[list[str]]:
        cmds = [["hyprctl", "keyword", "monitor", f"{primary},preferred,auto,1"]]
        if virtual:
            cmds.append(["hyprctl", "keyword", "monitor", f"{virtual},disable"])
        return cmds


class SwayLayoutBackend(LayoutBackend):
    name = "sway"

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        pos_map = {
            "right": "1920 0",
            "left": f"-{mode.width} 0",
            "above": f"0 -{mode.height}",
            "below": "0 1080",
        }
        return [
            [
                "swaymsg",
                "output",
                virtual,
                "enable",
                "mode",
                f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
                "scale",
                f"{scale:g}",
                "pos",
                *pos_map[position].split(),
            ]
        ]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        return [
            [
                "swaymsg",
                "output",
                virtual,
                "enable",
                "mode",
                f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
                "scale",
                f"{scale:g}",
                "pos",
                "0",
                "0",
            ],
            ["swaymsg", "output", primary, "disable"],
        ]

    def restore_commands(self, primary: str, virtual: str | None = None) -> list[list[str]]:
        cmds = [["swaymsg", "output", primary, "enable"]]
        if virtual:
            cmds.append(["swaymsg", "output", virtual, "disable"])
        return cmds


class WlrRandrLayoutBackend(LayoutBackend):
    name = "wlr-randr"

    _POS_FLAG = {
        "right": "--right-of",
        "left": "--left-of",
        "above": "--above",
        "below": "--below",
    }

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        return [
            [
                "wlr-randr",
                "--output",
                virtual,
                "--on",
                "--mode",
                f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
                "--scale",
                f"{scale:g}",
                self._POS_FLAG[position],
                primary,
            ]
        ]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        return [
            [
                "wlr-randr",
                "--output",
                virtual,
                "--on",
                "--mode",
                f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
                "--scale",
                f"{scale:g}",
                "--output",
                primary,
                "--off",
            ]
        ]

    def restore_commands(self, primary: str, virtual: str | None = None) -> list[list[str]]:
        cmd = ["wlr-randr", "--output", primary, "--on"]
        if virtual:
            cmd.extend(["--output", virtual, "--off"])
        return [cmd]


class X11LayoutBackend(LayoutBackend):
    name = "x11"

    _POS_FLAG = {
        "right": "--right-of",
        "left": "--left-of",
        "above": "--above",
        "below": "--below",
    }

    def list_outputs(self) -> list[str]:
        proc = subprocess.run(["xrandr", "--query"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        return re.findall(r"^([^\s]+)\s+(?:connected|disconnected)", proc.stdout, flags=re.M)

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        return [
            [
                "xrandr",
                "--output",
                primary,
                "--auto",
                "--primary",
                "--output",
                virtual,
                "--mode",
                f"{mode.width}x{mode.height}",
                "--rate",
                str(mode.refresh_hz),
                self._POS_FLAG[position],
                primary,
            ]
        ]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
    ) -> list[list[str]]:
        return [
            [
                "xrandr",
                "--output",
                virtual,
                "--mode",
                f"{mode.width}x{mode.height}",
                "--rate",
                str(mode.refresh_hz),
                "--primary",
                "--output",
                primary,
                "--off",
            ]
        ]

    def restore_commands(self, primary: str, virtual: str | None = None) -> list[list[str]]:
        cmd = ["xrandr", "--output", primary, "--auto", "--primary"]
        if virtual:
            cmd.extend(["--output", virtual, "--off"])
        return [cmd]


def select_layout_backend(preference: str = "auto") -> LayoutBackend:
    """Pick the desktop layout backend based on user preference or detected DE."""
    pref = (preference or "auto").lower()
    mapping: dict[str, type[LayoutBackend]] = {
        "gnome": GnomeLayoutBackend,
        "kde": KdeLayoutBackend,
        "hyprland": HyprlandLayoutBackend,
        "sway": SwayLayoutBackend,
        "wlr-randr": WlrRandrLayoutBackend,
        "wlroots": WlrRandrLayoutBackend,
        "x11": X11LayoutBackend,
    }
    if pref in mapping:
        return mapping[pref]()

    de = detect_desktop_environment()
    if de == "hyprland" and shutil.which("hyprctl"):
        return HyprlandLayoutBackend()
    if de == "sway" and shutil.which("swaymsg"):
        return SwayLayoutBackend()
    if de == "gnome" and shutil.which("gdctl"):
        return GnomeLayoutBackend()
    if de == "kde" and shutil.which("kscreen-doctor"):
        return KdeLayoutBackend()
    if de == "wlroots" and shutil.which("wlr-randr"):
        return WlrRandrLayoutBackend()
    if shutil.which("gdctl"):
        return GnomeLayoutBackend()
    if shutil.which("kscreen-doctor"):
        return KdeLayoutBackend()
    if shutil.which("wlr-randr"):
        return WlrRandrLayoutBackend()
    if shutil.which("xrandr"):
        return X11LayoutBackend()
    return GnomeLayoutBackend()
