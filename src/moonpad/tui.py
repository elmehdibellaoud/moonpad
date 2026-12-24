"""Interactive curses TUI dashboard (`moonpad ui`) using only Python stdlib."""

from __future__ import annotations

import curses
import sys
from dataclasses import dataclass, field
from typing import Callable

from moonpad import __version__
from moonpad.audio_input import VALID_AUDIO_MODES
from moonpad.config import MoonpadConfig, RuntimeState
from moonpad.doctor import run_doctor
from moonpad.hardware import detect_desktop_environment
from moonpad.layout import VALID_POSITIONS, VALID_ROTATIONS, select_layout_backend
from moonpad.presets import PRESETS, resolve_preset
from moonpad.profiles import custom_presets_from_config, list_profiles
from moonpad.sunshine import detect_sunshine_service, sunshine_service_active, tailscale_ipv4
from moonpad.usb import discover_usb_interfaces
from moonpad.virtual_display import select_virtual_backend

SCALES: tuple[float | str, ...] = ("auto", 1.0, 1.25, 1.5, 1.75, 2.0)


@dataclass
class TuiActions:
    """Callback hooks connecting TuiController to CLI display operations."""

    enable_extend: Callable[["TuiController"], str]
    enable_only: Callable[["TuiController"], str]
    enable_mirror: Callable[["TuiController"], str]
    disable: Callable[["TuiController"], str]
    save_config: Callable[["TuiController"], str]


@dataclass
class TuiController:
    """Testable state & key-handling controller for the MoonPad TUI."""

    preset: str = "ipad-pro-13"
    position: str = "right"
    rotate: str = "normal"
    scale: float | str = 1.0
    hdr: bool = False
    audio: str = "auto"
    status_message: str = "Ready. Press 1 (Extended), 2 (Only), 3 (Mirror), 0 (Off), or q (Quit)."
    show_doctor: bool = False
    preset_ids: list[str] = field(default_factory=lambda: ["auto", *PRESETS.keys()])

    @classmethod
    def from_config(cls, cfg: MoonpadConfig) -> "TuiController":
        custom = custom_presets_from_config(cfg)
        ids = ["auto", *PRESETS.keys(), *custom.keys()]
        if cfg.preset not in ids:
            ids.append(cfg.preset)
        return cls(
            preset=cfg.preset,
            position=cfg.position if cfg.position in VALID_POSITIONS else "right",
            rotate=cfg.rotate if cfg.rotate in VALID_ROTATIONS else "normal",
            scale=cfg.scale,
            hdr=cfg.hdr,
            audio=cfg.audio if cfg.audio in VALID_AUDIO_MODES else "auto",
            preset_ids=ids,
        )

    def apply_workflow_profile(self, cfg: MoonpadConfig, index_step: int = 1) -> str:
        profs = list_profiles(cfg)
        if not profs:
            return ""
        cur_idx = getattr(self, "_profile_idx", -1)
        nxt = (cur_idx + index_step) % len(profs)
        self._profile_idx = nxt
        p = profs[nxt]
        self.preset = p.preset
        if p.preset not in self.preset_ids:
            self.preset_ids.append(p.preset)
        self.position = p.position
        self.rotate = p.rotate
        self.scale = p.scale
        self.hdr = p.hdr
        self.audio = p.audio
        self.status_message = f"Loaded workflow profile '{p.id}': {p.description}"
        return p.id

    def cycle_preset(self, step: int = 1) -> str:
        idx = self.preset_ids.index(self.preset) if self.preset in self.preset_ids else 0
        self.preset = self.preset_ids[(idx + step) % len(self.preset_ids)]
        self.status_message = f"Selected preset: {self.preset}"
        return self.preset

    def cycle_position(self) -> str:
        idx = VALID_POSITIONS.index(self.position) if self.position in VALID_POSITIONS else 0
        self.position = VALID_POSITIONS[(idx + 1) % len(VALID_POSITIONS)]
        self.status_message = f"Selected position: {self.position}"
        return self.position

    def cycle_rotation(self) -> str:
        idx = VALID_ROTATIONS.index(self.rotate) if self.rotate in VALID_ROTATIONS else 0
        self.rotate = VALID_ROTATIONS[(idx + 1) % len(VALID_ROTATIONS)]
        self.status_message = f"Selected rotation: {self.rotate}"
        return self.rotate

    def adjust_scale(self, delta: int) -> float | str:
        if isinstance(self.scale, str) and self.scale.lower() == "auto":
            idx = 0
        else:
            fval = float(self.scale)
            idx = min(
                range(1, len(SCALES)),
                key=lambda i: abs(float(SCALES[i]) - fval),
            )
        new_idx = max(0, min(len(SCALES) - 1, idx + delta))
        self.scale = SCALES[new_idx]
        label = "auto (Auto-DPI)" if self.scale == "auto" else f"{float(self.scale):g}x"
        self.status_message = f"Selected scale: {label}"
        return self.scale

    def toggle_hdr(self) -> bool:
        self.hdr = not self.hdr
        self.status_message = f"HDR10 metadata: {'ON' if self.hdr else 'OFF'}"
        return self.hdr

    def cycle_audio(self) -> str:
        idx = VALID_AUDIO_MODES.index(self.audio) if self.audio in VALID_AUDIO_MODES else 0
        self.audio = VALID_AUDIO_MODES[(idx + 1) % len(VALID_AUDIO_MODES)]
        self.status_message = f"Audio routing: {self.audio}"
        return self.audio

    def handle_key(self, ch: str, actions: TuiActions) -> bool:
        """Process a single keystroke. Returns False if the user requested to quit."""
        if ch in ("q", "Q", "\x1b"):
            if self.show_doctor and ch == "\x1b":
                self.show_doctor = False
                return True
            return False

        if ch in ("d", "D"):
            self.show_doctor = not self.show_doctor
            return True

        if self.show_doctor:
            self.show_doctor = False
            return True

        try:
            if ch == "1":
                self.status_message = actions.enable_extend(self)
            elif ch == "2":
                self.status_message = actions.enable_only(self)
            elif ch == "3":
                self.status_message = actions.enable_mirror(self)
            elif ch == "0":
                self.status_message = actions.disable(self)
            elif ch == "p":
                self.cycle_preset(1)
            elif ch == "P":
                self.cycle_preset(-1)
            elif ch in ("o", "O"):
                self.cycle_position()
            elif ch in ("r", "R"):
                self.cycle_rotation()
            elif ch in ("+", "="):
                self.adjust_scale(1)
            elif ch in ("-", "_"):
                self.adjust_scale(-1)
            elif ch in ("h", "H"):
                self.toggle_hdr()
            elif ch in ("a", "A"):
                self.cycle_audio()
            elif ch in ("w", "W"):
                self.apply_workflow_profile(MoonpadConfig.load())
            elif ch in ("s", "S"):
                self.status_message = actions.save_config(self)
        except Exception as exc:  # noqa: BLE001
            self.status_message = f"ERROR: {exc}"
        return True


def _safe_addstr(win, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    clipped = text[: max(0, w - x - 1)]
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def _draw_dashboard(stdscr, ctrl: TuiController, cfg: MoonpadConfig) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()

    bold = curses.A_BOLD
    green = curses.color_pair(1) if curses.has_colors() else 0
    yellow = curses.color_pair(2) if curses.has_colors() else 0
    red = curses.color_pair(3) if curses.has_colors() else 0
    cyan = curses.color_pair(4) if curses.has_colors() else 0

    title = f" MoonPad v{__version__} — Interactive Sidecar Dashboard "
    _safe_addstr(stdscr, 0, 0, title.ljust(w - 1), curses.A_REVERSE | bold)

    if ctrl.show_doctor:
        _safe_addstr(stdscr, 2, 2, "System Doctor Diagnostics (press any key to return)", bold | cyan)
        checks = run_doctor(cfg)
        row = 4
        for c in checks:
            if row >= h - 2:
                break
            col = green if c.status == "PASS" else (yellow if c.status == "WARN" else (red if c.status == "FAIL" else cyan))
            _safe_addstr(stdscr, row, 2, f"[{c.status:4s}]", col | bold)
            _safe_addstr(stdscr, row, 10, f"{c.name:<22} {c.summary}")
            row += 1
        stdscr.refresh()
        return

    state = RuntimeState.load()
    de = detect_desktop_environment()
    vbackend = select_virtual_backend(cfg.virtual_backend)
    lbackend = select_layout_backend(cfg.layout_backend)
    svc = detect_sunshine_service(cfg.sunshine_service)
    svc_on = sunshine_service_active(svc)
    ts_ip = tailscale_ipv4()
    usb_ifaces = [i for i in discover_usb_interfaces() if i.ipv4]

    row = 2
    if state.active:
        session_str = f"ACTIVE ({state.mode} | {state.virtual_connector} | {state.preset})"
        _safe_addstr(stdscr, row, 2, "Session:   ", bold)
        _safe_addstr(stdscr, row, 13, session_str, green | bold)
    else:
        _safe_addstr(stdscr, row, 2, "Session:   ", bold)
        _safe_addstr(stdscr, row, 13, "inactive", yellow)

    row += 1
    _safe_addstr(stdscr, row, 2, f"Backends:  DE={de} | virtual={vbackend.name} | layout={lbackend.name}")
    row += 1
    _safe_addstr(stdscr, row, 2, "Sunshine:  ", bold)
    _safe_addstr(stdscr, row, 13, f"{svc} ({'active' if svc_on else 'inactive'})", green if svc_on else yellow)
    row += 1
    net_parts: list[str] = []
    if usb_ifaces:
        net_parts.append(f"USB={usb_ifaces[0].ipv4} ({usb_ifaces[0].name})")
    if ts_ip:
        net_parts.append(f"Tailscale={ts_ip}")
    if net_parts:
        _safe_addstr(stdscr, row, 2, f"Network:   {' | '.join(net_parts)}", cyan)
        row += 1

    row += 1
    _safe_addstr(stdscr, row, 2, "Display Configuration", bold | cyan)
    row += 1
    try:
        preset_desc = (
            "Auto-match Moonlight client (SUNSHINE_CLIENT_*)"
            if ctrl.preset == "auto"
            else f"{resolve_preset(ctrl.preset).display_name} ({resolve_preset(ctrl.preset).primary_mode.label})"
        )
    except ValueError:
        preset_desc = ctrl.preset
    _safe_addstr(stdscr, row, 4, f"[p/P] Preset:    {ctrl.preset} — {preset_desc}")
    row += 1
    _safe_addstr(stdscr, row, 4, f"[o]   Position:  {ctrl.position}")
    row += 1
    _safe_addstr(stdscr, row, 4, f"[r]   Rotation:  {ctrl.rotate}")
    row += 1
    scale_label = "auto (Auto-DPI)" if ctrl.scale == "auto" else f"{float(ctrl.scale):g}x"
    _safe_addstr(stdscr, row, 4, f"[+/-] Scale:     {scale_label}")
    row += 1
    _safe_addstr(stdscr, row, 4, f"[h]   HDR10:     {'ON (10-bit BT.2020)' if ctrl.hdr else 'OFF (8-bit sRGB)'}")
    row += 1
    _safe_addstr(stdscr, row, 4, f"[a]   Audio:     {ctrl.audio}")

    row += 2
    _safe_addstr(stdscr, row, 2, "Actions", bold | cyan)
    row += 1
    _safe_addstr(stdscr, row, 4, "[1] Extended   [2] Tablet Only   [3] Mirror   [0] Off")
    row += 1
    _safe_addstr(stdscr, row, 4, "[w] Cycle Workflow Profile   [s] Save Defaults   [d] Doctor   [q] Quit")

    msg_row = max(row + 2, h - 2)
    msg_attr = red if ctrl.status_message.startswith("ERROR:") else green
    _safe_addstr(stdscr, msg_row, 2, ctrl.status_message, msg_attr)
    stdscr.refresh()


def run_tui(cfg: MoonpadConfig, actions: TuiActions) -> int:
    """Launch the interactive curses dashboard."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("ERROR: `moonpad ui` requires an interactive terminal (TTY).", file=sys.stderr)
        return 1

    ctrl = TuiController.from_config(cfg)

    def _loop(stdscr) -> None:
        curses.curs_set(0)
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_GREEN, -1)
            curses.init_pair(2, curses.COLOR_YELLOW, -1)
            curses.init_pair(3, curses.COLOR_RED, -1)
            curses.init_pair(4, curses.COLOR_CYAN, -1)

        while True:
            _draw_dashboard(stdscr, ctrl, cfg)
            try:
                key = stdscr.get_wch()
            except KeyboardInterrupt:
                break
            except curses.error:
                continue
            ch = key if isinstance(key, str) else ""
            if not ch:
                continue
            if not ctrl.handle_key(ch, actions):
                break

    curses.wrapper(_loop)
    return 0
