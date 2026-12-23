"""Pluggable desktop environment display layout backends.

Supports:
- GNOME Wayland (`gdctl`)
- KDE Plasma (`kscreen-doctor`)
- Hyprland (`hyprctl`)
- Sway (`swaymsg`)
- Niri (`niri msg`)
- COSMIC (`cosmic-randr`)
- wlroots compositors (`wlr-randr`)
- X11 (`xrandr`)
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from moonpad.edid import DisplayMode
from moonpad.hardware import detect_desktop_environment

VALID_POSITIONS = ("right", "left", "above", "below")
VALID_ROTATIONS = ("normal", "90", "180", "270")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class LayoutError(RuntimeError):
    """Raised when applying a display layout fails."""


@dataclass(frozen=True)
class OutputGeometry:
    """Logical position and dimensions of a compositor output."""

    name: str
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0


@dataclass
class LayoutResult:
    backend: str
    primary_output: str
    virtual_output: str
    commands: list[str]


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from CLI output."""
    return _ANSI_RE.sub("", text)


def normalize_rotation(rotate: str | None) -> str:
    val = (rotate or "normal").strip().lower()
    if val in ("0", "none", "normal"):
        return "normal"
    if val in VALID_ROTATIONS:
        return val
    raise LayoutError(f"Invalid rotation {rotate!r}; expected one of {VALID_ROTATIONS}")


def drm_to_compositor_name(drm_name: str, available_outputs: list[str] | None = None) -> str:
    """Map kernel DRM names (e.g. HDMI-A-1) to compositor names (e.g. HDMI-1)."""
    if available_outputs and drm_name in available_outputs:
        return drm_name

    # GNOME/X11/KDE commonly map HDMI-A-1 -> HDMI-1
    simplified = re.sub(r"^HDMI-A-(\d+)$", r"HDMI-\1", drm_name)
    if available_outputs:
        if simplified in available_outputs:
            return simplified
        # Reverse mapping if caller passed HDMI-1 on a compositor using HDMI-A-1
        expanded = re.sub(r"^HDMI-(\d+)$", r"HDMI-A-\1", drm_name)
        if expanded in available_outputs:
            return expanded
    return simplified


def _relative_coords(
    primary_geom: OutputGeometry | None,
    position: str,
    mode: DisplayMode,
    scale: float = 1.0,
    rotate: str = "normal",
) -> tuple[int, int]:
    """Compute logical (x, y) placement of a virtual display relative to primary."""
    rot = normalize_rotation(rotate)
    eff_scale = scale if scale and scale > 0 else 1.0
    raw_w, raw_h = (mode.height, mode.width) if rot in ("90", "270") else (mode.width, mode.height)
    v_w = max(1, round(raw_w / eff_scale))
    v_h = max(1, round(raw_h / eff_scale))

    px = primary_geom.x if primary_geom else 0
    py = primary_geom.y if primary_geom else 0
    pw = primary_geom.width if primary_geom else 1920
    ph = primary_geom.height if primary_geom else 1080

    if position == "right":
        return (px + pw, py)
    if position == "left":
        return (px - v_w, py)
    if position == "above":
        return (px, py - v_h)
    if position == "below":
        return (px, py + ph)
    raise LayoutError(f"Invalid position {position!r}; expected one of {VALID_POSITIONS}")


def _run_layout(cmd: list[str], dry_run: bool = False) -> str:
    if dry_run:
        return ""
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise LayoutError(f"Layout command failed ({proc.returncode}): {shlex.join(cmd)}\n{err}")
    return proc.stdout


def parse_gdctl_show(text: str) -> dict[str, Any]:
    """Parse `gdctl show` output into monitor modes and logical monitor configs."""
    cleaned = strip_ansi(text)
    monitors: dict[str, dict[str, Any]] = {}
    logical_monitors: list[dict[str, Any]] = []

    section = ""
    current_mon: str | None = None
    in_modes = False
    current_logical: dict[str, Any] | None = None
    in_logical_monitors_list = False

    for raw_line in cleaned.splitlines():
        line = re.sub(r"^[\s│├└─]+", "", raw_line).strip()
        if not line:
            continue

        if line.startswith("Monitors:"):
            if section != "logical":
                section = "monitors"
                current_mon = None
                in_modes = False
                continue
            in_logical_monitors_list = True
            continue

        if line.startswith("Logical monitors:"):
            section = "logical"
            current_mon = None
            in_modes = False
            current_logical = None
            in_logical_monitors_list = False
            continue

        if section == "monitors":
            m_mon = re.match(r"^Monitor\s+([^\s(]+)", line)
            if m_mon:
                current_mon = m_mon.group(1)
                monitors[current_mon] = {"modes": [], "current_mode": None}
                in_modes = False
                continue
            if current_mon is None:
                continue
            if line.startswith("Modes:"):
                in_modes = True
                continue
            if in_modes:
                m_mode = re.match(r"^(\d+x\d+@[0-9.]+)(?:\s*\(([^)]*)\))?", line)
                if m_mode:
                    mode_id = m_mode.group(1)
                    flags = (m_mode.group(2) or "").lower()
                    monitors[current_mon]["modes"].append(mode_id)
                    if "current" in flags:
                        monitors[current_mon]["current_mode"] = mode_id
                elif ":" in line and not line.startswith(
                    ("Scale", "Dimension", "Supported", "Refresh", "Preferred")
                ):
                    in_modes = False

        elif section == "logical":
            if line.startswith("Logical monitor"):
                current_logical = {
                    "x": 0,
                    "y": 0,
                    "scale": 1.0,
                    "transform": "normal",
                    "primary": False,
                    "monitors": [],
                }
                logical_monitors.append(current_logical)
                in_logical_monitors_list = False
                continue
            if current_logical is None:
                continue
            if in_logical_monitors_list:
                m_lmon = re.match(r"^([^\s(]+)", line)
                if m_lmon and not line.startswith(("Position:", "Scale:", "Transform:", "Primary:")):
                    current_logical["monitors"].append(m_lmon.group(1))
                    continue
                in_logical_monitors_list = False

            m_pos = re.match(r"^Position:\s*\((-?\d+),\s*(-?\d+)\)", line)
            if m_pos:
                current_logical["x"] = int(m_pos.group(1))
                current_logical["y"] = int(m_pos.group(2))
                continue
            m_scale = re.match(r"^Scale:\s*([0-9.]+)", line)
            if m_scale:
                current_logical["scale"] = float(m_scale.group(1))
                continue
            m_trans = re.match(r"^Transform:\s*(\S+)", line)
            if m_trans:
                current_logical["transform"] = m_trans.group(1)
                continue
            m_prim = re.match(r"^Primary:\s*(\S+)", line)
            if m_prim:
                current_logical["primary"] = m_prim.group(1).lower() in ("yes", "true", "1")
                continue

    return {"monitors": monitors, "logical_monitors": logical_monitors}


def match_mode_id(available_modes: list[str], target: DisplayMode) -> str | None:
    """Pick the closest compositor mode ID (e.g. '2048x1536@60.004') for a DisplayMode."""
    best_id: str | None = None
    best_diff = float("inf")
    prefix = f"{target.width}x{target.height}@"
    for mode_id in available_modes:
        if not mode_id.startswith(prefix):
            continue
        try:
            hz = float(mode_id.split("@", 1)[1])
        except ValueError:
            continue
        diff = abs(hz - target.refresh_hz)
        if diff <= 1.0 and diff < best_diff:
            best_diff = diff
            best_id = mode_id
    return best_id


def parse_kscreen_outputs(text: str) -> list[dict[str, Any]]:
    """Parse `kscreen-doctor -o` text (with or without ANSI colors)."""
    cleaned = strip_ansi(text)
    outputs: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_out = re.match(r"^Output:\s+\d+\s+([^\s]+)", line)
        if m_out:
            current = {
                "name": m_out.group(1),
                "enabled": False,
                "priority": 0,
                "x": 0,
                "y": 0,
                "width": 0,
                "height": 0,
                "scale": 1.0,
                "current_mode": None,
            }
            outputs.append(current)
            continue
        if current is None:
            continue

        if line == "enabled":
            current["enabled"] = True
        elif line == "disabled":
            current["enabled"] = False
        elif line.startswith("priority "):
            try:
                current["priority"] = int(line.split()[1])
            except (IndexError, ValueError):
                pass
        elif line.startswith("Geometry:"):
            m_geo = re.search(r"(-?\d+),(-?\d+)\s+(\d+)x(\d+)", line)
            if m_geo:
                current["x"] = int(m_geo.group(1))
                current["y"] = int(m_geo.group(2))
                current["width"] = int(m_geo.group(3))
                current["height"] = int(m_geo.group(4))
        elif line.startswith("Scale:"):
            try:
                current["scale"] = float(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("Modes:"):
            m_cur = re.search(r"\d+:(\d+x\d+@[0-9.]+)\*", line)
            if m_cur:
                current["current_mode"] = m_cur.group(1)

    return outputs


def parse_sway_outputs(raw_json: str) -> list[dict[str, Any]]:
    """Parse `swaymsg -t get_outputs --raw` JSON."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []

    outputs: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        rect = item.get("rect") or {}
        cm = item.get("current_mode") or {}
        mode_str = None
        if cm.get("width") and cm.get("height"):
            refresh_mhz = cm.get("refresh", 60000)
            hz = refresh_mhz / 1000.0 if refresh_mhz > 1000 else float(refresh_mhz)
            mode_str = f"{cm['width']}x{cm['height']}@{hz:.3f}Hz"
        outputs.append(
            {
                "name": str(item["name"]),
                "active": bool(item.get("active", False)),
                "x": int(rect.get("x", 0)),
                "y": int(rect.get("y", 0)),
                "width": int(rect.get("width", 0)),
                "height": int(rect.get("height", 0)),
                "scale": float(item.get("scale", 1.0) or 1.0),
                "mode": mode_str,
            }
        )
    return outputs


def parse_niri_outputs(raw_json: str) -> list[dict[str, Any]]:
    """Parse `niri msg -j outputs` JSON map into a normalized list of outputs."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []

    outputs: list[dict[str, Any]] = []
    for name, info in data.items():
        if not isinstance(info, dict):
            continue
        logical = info.get("logical") or {}
        modes = info.get("modes") or []
        cur_idx = info.get("current_mode")
        mode_str = None
        if isinstance(cur_idx, int) and 0 <= cur_idx < len(modes):
            m = modes[cur_idx]
            if isinstance(m, dict) and m.get("width") and m.get("height"):
                refresh_mhz = m.get("refresh_rate", 60000)
                hz = refresh_mhz / 1000.0 if refresh_mhz > 1000 else float(refresh_mhz)
                mode_str = f"{m['width']}x{m['height']}@{hz:.3f}"
        outputs.append(
            {
                "name": str(name),
                "active": bool(logical),
                "x": int(logical.get("x", 0)),
                "y": int(logical.get("y", 0)),
                "width": int(logical.get("width", 0)),
                "height": int(logical.get("height", 0)),
                "scale": float(logical.get("scale", 1.0) or 1.0),
                "transform": str(logical.get("transform", "Normal")),
                "mode": mode_str,
            }
        )
    return outputs


def parse_cosmic_randr_list(text: str) -> list[dict[str, Any]]:
    """Parse `cosmic-randr list` output into output dicts."""
    cleaned = strip_ansi(text)
    outputs: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw_line in cleaned.splitlines():
        if not raw_line.strip():
            continue
        if not raw_line[0].isspace():
            parts = raw_line.split()
            name = parts[0]
            enabled = "(disabled)" not in raw_line.lower()
            current = {
                "name": name,
                "enabled": enabled,
                "x": 0,
                "y": 0,
                "width": 0,
                "height": 0,
                "scale": 1.0,
                "transform": "normal",
                "mode_w": 0,
                "mode_h": 0,
                "refresh": 60.0,
            }
            outputs.append(current)
            continue

        if current is None:
            continue
        line = raw_line.strip()
        m_pos = re.match(r"^Position:\s*(-?\d+),\s*(-?\d+)", line)
        if m_pos:
            current["x"] = int(m_pos.group(1))
            current["y"] = int(m_pos.group(2))
            continue
        m_scale = re.match(r"^Scale:\s*([0-9.]+)", line)
        if m_scale:
            current["scale"] = float(m_scale.group(1))
            continue
        m_trans = re.match(r"^Transform:\s*(\S+)", line)
        if m_trans:
            current["transform"] = m_trans.group(1).lower()
            continue
        m_cur = re.match(r"^(\d+)x(\d+)\s*@\s*([0-9.]+)\s*Hz.*\(current", line, re.IGNORECASE)
        if m_cur:
            mw, mh, hz = int(m_cur.group(1)), int(m_cur.group(2)), float(m_cur.group(3))
            current["mode_w"] = mw
            current["mode_h"] = mh
            current["refresh"] = hz
            sc = current["scale"] or 1.0
            current["width"] = round(mw / sc)
            current["height"] = round(mh / sc)

    return outputs


def parse_xrandr_query(text: str) -> list[dict[str, Any]]:
    """Parse `xrandr --query` output into connected/active outputs."""
    outputs: list[dict[str, Any]] = []
    for line in text.splitlines():
        m = re.match(
            r"^([^\s]+)\s+(connected|disconnected)\s*(primary\s+)?(?:(\d+)x(\d+)\+(-?\d+)\+(-?\d+))?",
            line,
        )
        if not m:
            continue
        name = m.group(1)
        status = m.group(2)
        is_primary = bool(m.group(3))
        active = m.group(4) is not None
        outputs.append(
            {
                "name": name,
                "connected": status == "connected",
                "active": active,
                "primary": is_primary,
                "width": int(m.group(4)) if active else 0,
                "height": int(m.group(5)) if active else 0,
                "x": int(m.group(6)) if active else 0,
                "y": int(m.group(7)) if active else 0,
            }
        )
    return outputs


class LayoutBackend:
    name: str = "base"

    def list_outputs(self) -> list[str]:
        return []

    def get_output_geometry(self, output_name: str) -> OutputGeometry | None:
        return None

    def capture_snapshot(self, exclude_output: str | None = None) -> dict[str, Any]:
        """Capture current physical monitor layout so `off` can restore faithfully."""
        return {}

    def wait_for_output(
        self,
        connector_name: str,
        timeout: float = 3.0,
        interval: float = 0.15,
    ) -> bool:
        """Poll `list_outputs()` until `connector_name` (or its mapped alias) appears."""
        deadline = time.monotonic() + timeout
        while True:
            avail = self.list_outputs()
            if avail:
                mapped = drm_to_compositor_name(connector_name, avail)
                if mapped in avail:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        raise NotImplementedError

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        raise NotImplementedError

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        raise NotImplementedError

    def apply_extend(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> LayoutResult:
        if position not in VALID_POSITIONS:
            raise LayoutError(f"Invalid position {position!r}; expected one of {VALID_POSITIONS}")
        rot = normalize_rotation(rotate)
        avail = [] if dry_run else self.list_outputs()
        p_out = drm_to_compositor_name(primary, avail)
        v_out = drm_to_compositor_name(virtual, avail)
        cmds = self._build_live_extend_commands(
            p_out,
            v_out,
            position,
            mode,
            scale=scale,
            rotate=rot,
            dry_run=dry_run,
            snapshot=snapshot,
        )
        for cmd in cmds:
            _run_layout(cmd, dry_run=dry_run)
        return LayoutResult(
            backend=self.name,
            primary_output=p_out,
            virtual_output=v_out,
            commands=[shlex.join(c) for c in cmds],
        )

    def _build_live_extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        *,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        return self.extend_commands(primary, virtual, position, mode, scale, rotate=rotate)

    def apply_only(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
    ) -> LayoutResult:
        rot = normalize_rotation(rotate)
        avail = [] if dry_run else self.list_outputs()
        p_out = drm_to_compositor_name(primary, avail)
        v_out = drm_to_compositor_name(virtual, avail)
        cmds = self._build_live_only_commands(
            p_out, v_out, mode, scale=scale, rotate=rot, dry_run=dry_run
        )
        for cmd in cmds:
            _run_layout(cmd, dry_run=dry_run)
        return LayoutResult(
            backend=self.name,
            primary_output=p_out,
            virtual_output=v_out,
            commands=[shlex.join(c) for c in cmds],
        )

    def _build_live_only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        *,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
    ) -> list[list[str]]:
        return self.only_commands(primary, virtual, mode, scale, rotate=rotate)

    def apply_restore(
        self,
        primary: str,
        virtual: str | None = None,
        dry_run: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> list[str]:
        avail = [] if dry_run else self.list_outputs()
        p_out = drm_to_compositor_name(primary, avail)
        v_out = drm_to_compositor_name(virtual, avail) if virtual else None
        cmds = self.restore_commands(p_out, v_out, snapshot=snapshot)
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

    def _query_gdctl(self) -> dict[str, Any]:
        proc = subprocess.run(["gdctl", "show"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return {"monitors": {}, "logical_monitors": []}
        return parse_gdctl_show(proc.stdout)

    def list_outputs(self) -> list[str]:
        info = self._query_gdctl()
        return list(info["monitors"].keys())

    def capture_snapshot(self, exclude_output: str | None = None) -> dict[str, Any]:
        info = self._query_gdctl()
        excluded = {exclude_output} if exclude_output else set()
        if exclude_output:
            excluded.add(drm_to_compositor_name(exclude_output, list(info["monitors"].keys())))

        saved_logical: list[dict[str, Any]] = []
        for lm in info["logical_monitors"]:
            mons = [m for m in lm["monitors"] if m not in excluded]
            if not mons:
                continue
            saved_logical.append(
                {
                    "x": lm["x"],
                    "y": lm["y"],
                    "scale": lm["scale"],
                    "transform": lm["transform"],
                    "primary": lm["primary"],
                    "monitors": [
                        {
                            "name": m,
                            "mode": info["monitors"].get(m, {}).get("current_mode"),
                        }
                        for m in mons
                    ],
                }
            )
        if not saved_logical:
            return {}
        return {"backend": self.name, "logical_monitors": saved_logical}

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
        *,
        mode_id: str | None = None,
        primary_scale: float | None = None,
        primary_transform: str | None = None,
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = ["gdctl", "set", "--logical-monitor", "--primary"]
        if primary_scale and abs(primary_scale - 1.0) > 1e-3:
            cmd.extend(["--scale", f"{primary_scale:g}"])
        if primary_transform and primary_transform != "normal":
            cmd.extend(["--transform", primary_transform])
        cmd.extend(["--monitor", primary])

        cmd.extend(["--logical-monitor", self._POS_FLAG[position], primary])
        if scale and abs(scale - 1.0) > 1e-3:
            cmd.extend(["--scale", f"{scale:g}"])
        if rot != "normal":
            cmd.extend(["--transform", rot])
        cmd.extend(["--monitor", virtual])
        if mode_id:
            cmd.extend(["--mode", mode_id])
        return [cmd]

    def _build_live_extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        *,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        if dry_run:
            return self.extend_commands(primary, virtual, position, mode, scale, rotate=rotate)

        info = self._query_gdctl()
        v_modes = info["monitors"].get(virtual, {}).get("modes", [])
        mode_id = match_mode_id(v_modes, mode)

        primary_scale: float | None = None
        primary_transform: str | None = None
        source_logicals = (
            snapshot.get("logical_monitors", [])
            if snapshot and snapshot.get("backend") == self.name
            else []
        )
        for lm in source_logicals:
            mon_names = [m["name"] if isinstance(m, dict) else m for m in lm.get("monitors", [])]
            if primary in mon_names:
                primary_scale = lm.get("scale")
                primary_transform = lm.get("transform")
                break
        if primary_scale is None:
            for lm in info["logical_monitors"]:
                if primary in lm.get("monitors", []):
                    primary_scale = lm.get("scale")
                    primary_transform = lm.get("transform")
                    break

        return self.extend_commands(
            primary,
            virtual,
            position,
            mode,
            scale,
            rotate=rotate,
            mode_id=mode_id,
            primary_scale=primary_scale,
            primary_transform=primary_transform,
        )

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
        *,
        mode_id: str | None = None,
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = ["gdctl", "set", "--logical-monitor", "--primary"]
        if scale and abs(scale - 1.0) > 1e-3:
            cmd.extend(["--scale", f"{scale:g}"])
        if rot != "normal":
            cmd.extend(["--transform", rot])
        cmd.extend(["--monitor", virtual])
        if mode_id:
            cmd.extend(["--mode", mode_id])
        return [cmd]

    def _build_live_only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        *,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
    ) -> list[list[str]]:
        if dry_run:
            return self.only_commands(primary, virtual, mode, scale, rotate=rotate)
        info = self._query_gdctl()
        v_modes = info["monitors"].get(virtual, {}).get("modes", [])
        mode_id = match_mode_id(v_modes, mode)
        return self.only_commands(primary, virtual, mode, scale, rotate=rotate, mode_id=mode_id)

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        if snapshot and snapshot.get("backend") == self.name:
            logicals = snapshot.get("logical_monitors") or []
            cmd = ["gdctl", "set"]
            added = 0
            for lm in logicals:
                mons = [
                    m
                    for m in lm.get("monitors", [])
                    if (m["name"] if isinstance(m, dict) else m) != virtual
                ]
                if not mons:
                    continue
                cmd.append("--logical-monitor")
                if lm.get("primary"):
                    cmd.append("--primary")
                cmd.extend(["--x", str(int(lm.get("x", 0))), "--y", str(int(lm.get("y", 0)))])
                lm_scale = float(lm.get("scale", 1.0))
                if abs(lm_scale - 1.0) > 1e-3:
                    cmd.extend(["--scale", f"{lm_scale:g}"])
                transform = lm.get("transform", "normal")
                if transform and transform != "normal":
                    cmd.extend(["--transform", str(transform)])
                for m in mons:
                    if isinstance(m, dict):
                        cmd.extend(["--monitor", m["name"]])
                        if m.get("mode"):
                            cmd.extend(["--mode", m["mode"]])
                    else:
                        cmd.extend(["--monitor", str(m)])
                added += 1
            if added > 0:
                return [cmd]

        return [["gdctl", "set", "--logical-monitor", "--primary", "--monitor", primary]]


class KdeLayoutBackend(LayoutBackend):
    name = "kde"

    _ROT_MAP = {
        "normal": "none",
        "90": "left",
        "180": "inverted",
        "270": "right",
    }

    def _query_outputs(self) -> list[dict[str, Any]]:
        proc = subprocess.run(
            ["kscreen-doctor", "-o"], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            return []
        return parse_kscreen_outputs(proc.stdout)

    def list_outputs(self) -> list[str]:
        return [o["name"] for o in self._query_outputs()]

    def get_output_geometry(self, output_name: str) -> OutputGeometry | None:
        for o in self._query_outputs():
            if o["name"] == output_name and o["width"] > 0 and o["height"] > 0:
                return OutputGeometry(
                    name=o["name"],
                    x=o["x"],
                    y=o["y"],
                    width=o["width"],
                    height=o["height"],
                    scale=o["scale"],
                )
        return None

    def capture_snapshot(self, exclude_output: str | None = None) -> dict[str, Any]:
        outputs = self._query_outputs()
        names = [o["name"] for o in outputs]
        excluded = {exclude_output} if exclude_output else set()
        if exclude_output:
            excluded.add(drm_to_compositor_name(exclude_output, names))

        saved = [o for o in outputs if o["enabled"] and o["name"] not in excluded]
        if not saved:
            return {}
        return {"backend": self.name, "outputs": saved}

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
        *,
        primary_geometry: OutputGeometry | None = None,
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        vx, vy = _relative_coords(primary_geometry, position, mode, scale=scale, rotate=rot)
        cmd = [
            "kscreen-doctor",
            f"output.{primary}.enable",
            f"output.{primary}.primary",
            f"output.{virtual}.enable",
            f"output.{virtual}.mode.{mode.width}x{mode.height}@{mode.refresh_hz}",
            f"output.{virtual}.position.{vx},{vy}",
        ]
        if scale and abs(scale - 1.0) > 1e-3:
            cmd.append(f"output.{virtual}.scale.{scale:g}")
        if rot != "normal":
            cmd.append(f"output.{virtual}.rotation.{self._ROT_MAP[rot]}")
        return [cmd]

    def _build_live_extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        *,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        geom = None if dry_run else self.get_output_geometry(primary)
        return self.extend_commands(
            primary, virtual, position, mode, scale, rotate=rotate, primary_geometry=geom
        )

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = [
            "kscreen-doctor",
            f"output.{virtual}.enable",
            f"output.{virtual}.primary",
            f"output.{virtual}.mode.{mode.width}x{mode.height}@{mode.refresh_hz}",
            f"output.{primary}.disable",
        ]
        if scale and abs(scale - 1.0) > 1e-3:
            cmd.append(f"output.{virtual}.scale.{scale:g}")
        if rot != "normal":
            cmd.append(f"output.{virtual}.rotation.{self._ROT_MAP[rot]}")
        return [cmd]

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        if snapshot and snapshot.get("backend") == self.name:
            saved = [o for o in snapshot.get("outputs", []) if o.get("name") != virtual]
            if saved:
                cmd = ["kscreen-doctor"]
                for o in saved:
                    name = o["name"]
                    cmd.append(f"output.{name}.enable")
                    if o.get("current_mode"):
                        cmd.append(f"output.{name}.mode.{o['current_mode']}")
                    cmd.append(f"output.{name}.position.{int(o.get('x', 0))},{int(o.get('y', 0))}")
                    sc = float(o.get("scale", 1.0))
                    cmd.append(f"output.{name}.scale.{sc:g}")
                    prio = int(o.get("priority", 0))
                    if prio == 1 or name == primary:
                        cmd.append(f"output.{name}.primary")
                if virtual:
                    cmd.append(f"output.{virtual}.disable")
                return [cmd]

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
    _ROT_MAP = {
        "normal": 0,
        "90": 1,
        "180": 2,
        "270": 3,
    }

    def _query_monitors(self, include_all: bool = False) -> list[dict[str, Any]]:
        cmd = ["hyprctl", "monitors", "all", "-j"] if include_all else ["hyprctl", "monitors", "-j"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return []
        return data if isinstance(data, list) else []

    def list_outputs(self) -> list[str]:
        return [str(m["name"]) for m in self._query_monitors(include_all=True) if m.get("name")]

    def capture_snapshot(self, exclude_output: str | None = None) -> dict[str, Any]:
        monitors = self._query_monitors(include_all=False)
        saved: list[dict[str, Any]] = []
        for m in monitors:
            name = m.get("name")
            if not name or name == exclude_output or m.get("disabled"):
                continue
            saved.append(
                {
                    "name": str(name),
                    "width": int(m.get("width", 0)),
                    "height": int(m.get("height", 0)),
                    "refresh": float(m.get("refreshRate", 60.0)),
                    "x": int(m.get("x", 0)),
                    "y": int(m.get("y", 0)),
                    "scale": float(m.get("scale", 1.0) or 1.0),
                    "transform": int(m.get("transform", 0)),
                }
            )
        if not saved:
            return {}
        return {"backend": self.name, "monitors": saved}

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        pos = self._POS_MAP[position]
        spec = f"{virtual},{mode.width}x{mode.height}@{mode.refresh_hz},{pos},{scale:g}"
        if rot != "normal":
            spec += f",transform,{self._ROT_MAP[rot]}"
        return [["hyprctl", "keyword", "monitor", spec]]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        spec = f"{virtual},{mode.width}x{mode.height}@{mode.refresh_hz},0x0,{scale:g}"
        if rot != "normal":
            spec += f",transform,{self._ROT_MAP[rot]}"
        return [
            ["hyprctl", "keyword", "monitor", spec],
            ["hyprctl", "keyword", "monitor", f"{primary},disable"],
        ]

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        cmds: list[list[str]] = []
        if snapshot and snapshot.get("backend") == self.name:
            saved = [m for m in snapshot.get("monitors", []) if m.get("name") != virtual]
            for m in saved:
                spec = (
                    f"{m['name']},{m['width']}x{m['height']}@{m['refresh']:.2f},"
                    f"{m['x']}x{m['y']},{float(m.get('scale', 1.0)):g}"
                )
                if m.get("transform"):
                    spec += f",transform,{int(m['transform'])}"
                cmds.append(["hyprctl", "keyword", "monitor", spec])

        if not cmds:
            cmds.append(["hyprctl", "keyword", "monitor", f"{primary},preferred,auto,1"])
        if virtual:
            cmds.append(["hyprctl", "keyword", "monitor", f"{virtual},disable"])
        return cmds


class SwayLayoutBackend(LayoutBackend):
    name = "sway"

    def _query_outputs(self) -> list[dict[str, Any]]:
        proc = subprocess.run(
            ["swaymsg", "-t", "get_outputs", "--raw"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return []
        return parse_sway_outputs(proc.stdout)

    def list_outputs(self) -> list[str]:
        return [o["name"] for o in self._query_outputs()]

    def get_output_geometry(self, output_name: str) -> OutputGeometry | None:
        for o in self._query_outputs():
            if o["name"] == output_name and o["width"] > 0 and o["height"] > 0:
                return OutputGeometry(
                    name=o["name"],
                    x=o["x"],
                    y=o["y"],
                    width=o["width"],
                    height=o["height"],
                    scale=o["scale"],
                )
        return None

    def capture_snapshot(self, exclude_output: str | None = None) -> dict[str, Any]:
        outputs = self._query_outputs()
        saved = [o for o in outputs if o["active"] and o["name"] != exclude_output]
        if not saved:
            return {}
        return {"backend": self.name, "outputs": saved}

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
        *,
        primary_geometry: OutputGeometry | None = None,
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        vx, vy = _relative_coords(primary_geometry, position, mode, scale=scale, rotate=rot)
        cmd = [
            "swaymsg",
            "output",
            virtual,
            "enable",
            "mode",
            f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
            "scale",
            f"{scale:g}",
        ]
        if rot != "normal":
            cmd.extend(["transform", rot])
        cmd.extend(["pos", str(vx), str(vy)])
        return [cmd]

    def _build_live_extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        *,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        geom = None if dry_run else self.get_output_geometry(primary)
        return self.extend_commands(
            primary, virtual, position, mode, scale, rotate=rotate, primary_geometry=geom
        )

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = [
            "swaymsg",
            "output",
            virtual,
            "enable",
            "mode",
            f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
            "scale",
            f"{scale:g}",
        ]
        if rot != "normal":
            cmd.extend(["transform", rot])
        cmd.extend(["pos", "0", "0"])
        return [
            cmd,
            ["swaymsg", "output", primary, "disable"],
        ]

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        cmds: list[list[str]] = []
        if snapshot and snapshot.get("backend") == self.name:
            saved = [o for o in snapshot.get("outputs", []) if o.get("name") != virtual]
            for o in saved:
                cmd = ["swaymsg", "output", o["name"], "enable"]
                if o.get("mode"):
                    cmd.extend(["mode", str(o["mode"])])
                cmd.extend(
                    [
                        "scale",
                        f"{float(o.get('scale', 1.0)):g}",
                        "pos",
                        str(int(o.get("x", 0))),
                        str(int(o.get("y", 0))),
                    ]
                )
                cmds.append(cmd)

        if not cmds:
            cmds.append(["swaymsg", "output", primary, "enable"])
        if virtual:
            cmds.append(["swaymsg", "output", virtual, "disable"])
        return cmds


class NiriLayoutBackend(LayoutBackend):
    name = "niri"

    _ROT_MAP = {
        "normal": "normal",
        "90": "90",
        "180": "180",
        "270": "270",
    }

    def _query_outputs(self) -> list[dict[str, Any]]:
        proc = subprocess.run(
            ["niri", "msg", "-j", "outputs"], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            return []
        return parse_niri_outputs(proc.stdout)

    def list_outputs(self) -> list[str]:
        return [o["name"] for o in self._query_outputs()]

    def get_output_geometry(self, output_name: str) -> OutputGeometry | None:
        for o in self._query_outputs():
            if o["name"] == output_name and o["width"] > 0 and o["height"] > 0:
                return OutputGeometry(
                    name=o["name"],
                    x=o["x"],
                    y=o["y"],
                    width=o["width"],
                    height=o["height"],
                    scale=o["scale"],
                )
        return None

    def capture_snapshot(self, exclude_output: str | None = None) -> dict[str, Any]:
        outputs = self._query_outputs()
        saved = [o for o in outputs if o["active"] and o["name"] != exclude_output]
        if not saved:
            return {}
        return {"backend": self.name, "outputs": saved}

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
        *,
        primary_geometry: OutputGeometry | None = None,
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        vx, vy = _relative_coords(primary_geometry, position, mode, scale=scale, rotate=rot)
        cmds: list[list[str]] = [
            ["niri", "msg", "output", virtual, "on"],
            ["niri", "msg", "output", virtual, "mode", f"{mode.width}x{mode.height}@{mode.refresh_hz}"],
            ["niri", "msg", "output", virtual, "scale", f"{scale:g}"],
            ["niri", "msg", "output", virtual, "position", "set", str(vx), str(vy)],
        ]
        if rot != "normal":
            cmds.append(["niri", "msg", "output", virtual, "transform", self._ROT_MAP[rot]])
        return cmds

    def _build_live_extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        *,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        geom = None if dry_run else self.get_output_geometry(primary)
        return self.extend_commands(
            primary, virtual, position, mode, scale, rotate=rotate, primary_geometry=geom
        )

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmds: list[list[str]] = [
            ["niri", "msg", "output", virtual, "on"],
            ["niri", "msg", "output", virtual, "mode", f"{mode.width}x{mode.height}@{mode.refresh_hz}"],
            ["niri", "msg", "output", virtual, "scale", f"{scale:g}"],
            ["niri", "msg", "output", virtual, "position", "set", "0", "0"],
        ]
        if rot != "normal":
            cmds.append(["niri", "msg", "output", virtual, "transform", self._ROT_MAP[rot]])
        cmds.append(["niri", "msg", "output", primary, "off"])
        return cmds

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        cmds: list[list[str]] = []
        if snapshot and snapshot.get("backend") == self.name:
            saved = [o for o in snapshot.get("outputs", []) if o.get("name") != virtual]
            for o in saved:
                name = o["name"]
                cmds.append(["niri", "msg", "output", name, "on"])
                if o.get("mode"):
                    cmds.append(["niri", "msg", "output", name, "mode", str(o["mode"])])
                cmds.append(["niri", "msg", "output", name, "scale", f"{float(o.get('scale', 1.0)):g}"])
                cmds.append(
                    [
                        "niri",
                        "msg",
                        "output",
                        name,
                        "position",
                        "set",
                        str(int(o.get("x", 0))),
                        str(int(o.get("y", 0))),
                    ]
                )
        if not cmds:
            cmds.append(["niri", "msg", "output", primary, "on"])
        if virtual:
            cmds.append(["niri", "msg", "output", virtual, "off"])
        return cmds


class CosmicLayoutBackend(LayoutBackend):
    name = "cosmic"

    _ROT_MAP = {
        "normal": "normal",
        "90": "rotate90",
        "180": "rotate180",
        "270": "rotate270",
    }

    def _query_outputs(self) -> list[dict[str, Any]]:
        proc = subprocess.run(["cosmic-randr", "list"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        return parse_cosmic_randr_list(proc.stdout)

    def list_outputs(self) -> list[str]:
        return [o["name"] for o in self._query_outputs()]

    def get_output_geometry(self, output_name: str) -> OutputGeometry | None:
        for o in self._query_outputs():
            if o["name"] == output_name and o["width"] > 0 and o["height"] > 0:
                return OutputGeometry(
                    name=o["name"],
                    x=o["x"],
                    y=o["y"],
                    width=o["width"],
                    height=o["height"],
                    scale=o["scale"],
                )
        return None

    def capture_snapshot(self, exclude_output: str | None = None) -> dict[str, Any]:
        outputs = self._query_outputs()
        saved = [o for o in outputs if o["enabled"] and o["name"] != exclude_output]
        if not saved:
            return {}
        return {"backend": self.name, "outputs": saved}

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
        *,
        primary_geometry: OutputGeometry | None = None,
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        vx, vy = _relative_coords(primary_geometry, position, mode, scale=scale, rotate=rot)
        cmd = [
            "cosmic-randr",
            "mode",
            virtual,
            str(mode.width),
            str(mode.height),
            "--refresh",
            str(mode.refresh_hz),
            "--scale",
            f"{scale:g}",
            "--pos-x",
            str(vx),
            "--pos-y",
            str(vy),
        ]
        if rot != "normal":
            cmd.extend(["--transform", self._ROT_MAP[rot]])
        return [["cosmic-randr", "enable", virtual], cmd]

    def _build_live_extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        *,
        scale: float = 1.0,
        rotate: str = "normal",
        dry_run: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        geom = None if dry_run else self.get_output_geometry(primary)
        return self.extend_commands(
            primary, virtual, position, mode, scale, rotate=rotate, primary_geometry=geom
        )

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = [
            "cosmic-randr",
            "mode",
            virtual,
            str(mode.width),
            str(mode.height),
            "--refresh",
            str(mode.refresh_hz),
            "--scale",
            f"{scale:g}",
            "--pos-x",
            "0",
            "--pos-y",
            "0",
        ]
        if rot != "normal":
            cmd.extend(["--transform", self._ROT_MAP[rot]])
        return [
            ["cosmic-randr", "enable", virtual],
            cmd,
            ["cosmic-randr", "disable", primary],
        ]

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        cmds: list[list[str]] = []
        if snapshot and snapshot.get("backend") == self.name:
            saved = [o for o in snapshot.get("outputs", []) if o.get("name") != virtual]
            for o in saved:
                name = o["name"]
                cmds.append(["cosmic-randr", "enable", name])
                if o.get("mode_w") and o.get("mode_h"):
                    cmds.append(
                        [
                            "cosmic-randr",
                            "mode",
                            name,
                            str(o["mode_w"]),
                            str(o["mode_h"]),
                            "--refresh",
                            f"{float(o.get('refresh', 60.0)):g}",
                            "--scale",
                            f"{float(o.get('scale', 1.0)):g}",
                            "--pos-x",
                            str(int(o.get("x", 0))),
                            "--pos-y",
                            str(int(o.get("y", 0))),
                        ]
                    )
        if not cmds:
            cmds.append(["cosmic-randr", "enable", primary])
        if virtual:
            cmds.append(["cosmic-randr", "disable", virtual])
        return cmds


class WlrRandrLayoutBackend(LayoutBackend):
    name = "wlr-randr"

    _POS_FLAG = {
        "right": "--right-of",
        "left": "--left-of",
        "above": "--above",
        "below": "--below",
    }

    def list_outputs(self) -> list[str]:
        proc = subprocess.run(["wlr-randr"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        outputs: list[str] = []
        for line in proc.stdout.splitlines():
            if line and not line[0].isspace():
                outputs.append(line.split()[0])
        return outputs

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = [
            "wlr-randr",
            "--output",
            virtual,
            "--on",
            "--mode",
            f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
            "--scale",
            f"{scale:g}",
        ]
        if rot != "normal":
            cmd.extend(["--transform", rot])
        cmd.extend([self._POS_FLAG[position], primary])
        return [cmd]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = [
            "wlr-randr",
            "--output",
            virtual,
            "--on",
            "--mode",
            f"{mode.width}x{mode.height}@{mode.refresh_hz}Hz",
            "--scale",
            f"{scale:g}",
        ]
        if rot != "normal":
            cmd.extend(["--transform", rot])
        cmd.extend(["--output", primary, "--off"])
        return [cmd]

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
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
    _ROT_MAP = {
        "normal": "normal",
        "90": "left",
        "180": "inverted",
        "270": "right",
    }

    def _query_xrandr(self) -> list[dict[str, Any]]:
        proc = subprocess.run(["xrandr", "--query"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        return parse_xrandr_query(proc.stdout)

    def list_outputs(self) -> list[str]:
        return [o["name"] for o in self._query_xrandr()]

    def capture_snapshot(self, exclude_output: str | None = None) -> dict[str, Any]:
        outputs = self._query_xrandr()
        names = [o["name"] for o in outputs]
        excluded = {exclude_output} if exclude_output else set()
        if exclude_output:
            excluded.add(drm_to_compositor_name(exclude_output, names))

        saved = [
            o
            for o in outputs
            if o["connected"] and o["active"] and o["name"] not in excluded
        ]
        if not saved:
            return {}
        return {"backend": self.name, "outputs": saved}

    def extend_commands(
        self,
        primary: str,
        virtual: str,
        position: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = [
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
        ]
        if rot != "normal":
            cmd.extend(["--rotate", self._ROT_MAP[rot]])
        cmd.extend([self._POS_FLAG[position], primary])
        return [cmd]

    def only_commands(
        self,
        primary: str,
        virtual: str,
        mode: DisplayMode,
        scale: float = 1.0,
        rotate: str = "normal",
    ) -> list[list[str]]:
        rot = normalize_rotation(rotate)
        cmd = [
            "xrandr",
            "--output",
            virtual,
            "--mode",
            f"{mode.width}x{mode.height}",
            "--rate",
            str(mode.refresh_hz),
        ]
        if rot != "normal":
            cmd.extend(["--rotate", self._ROT_MAP[rot]])
        cmd.extend(["--primary", "--output", primary, "--off"])
        return [cmd]

    def restore_commands(
        self,
        primary: str,
        virtual: str | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        if snapshot and snapshot.get("backend") == self.name:
            saved = [o for o in snapshot.get("outputs", []) if o.get("name") != virtual]
            if saved:
                cmd = ["xrandr"]
                for o in saved:
                    cmd.extend(
                        [
                            "--output",
                            o["name"],
                            "--mode",
                            f"{o['width']}x{o['height']}",
                            "--pos",
                            f"{int(o.get('x', 0))}x{int(o.get('y', 0))}",
                        ]
                    )
                    if o.get("primary") or o["name"] == primary:
                        cmd.append("--primary")
                if virtual:
                    cmd.extend(["--output", virtual, "--off"])
                return [cmd]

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
        "niri": NiriLayoutBackend,
        "cosmic": CosmicLayoutBackend,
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
    if de == "niri" and shutil.which("niri"):
        return NiriLayoutBackend()
    if de == "cosmic" and shutil.which("cosmic-randr"):
        return CosmicLayoutBackend()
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
    if shutil.which("niri"):
        return NiriLayoutBackend()
    if shutil.which("cosmic-randr"):
        return CosmicLayoutBackend()
    if shutil.which("wlr-randr"):
        return WlrRandrLayoutBackend()
    if shutil.which("xrandr"):
        return X11LayoutBackend()
    return GnomeLayoutBackend()
