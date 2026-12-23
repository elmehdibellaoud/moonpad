"""Persistent user configuration and runtime state for MoonPad."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def xdg_state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))


def config_path() -> Path:
    return xdg_config_home() / "moonpad" / "config.json"


def state_path() -> Path:
    return xdg_state_home() / "moonpad" / "state.json"


@dataclass
class MoonpadConfig:
    """User preferences saved across invocations."""

    preset: str = "ipad-pro-13"
    position: str = "right"  # left | right | above | below
    rotate: str = "normal"  # normal | 90 | 180 | 270
    scale: float = 1.0
    hdr: bool = False
    audio: str = "auto"  # auto | laptop | tablet
    confirm_timeout: int = 15  # seconds for `moonpad only` rollback safety (0 disables)
    virtual_backend: str = "auto"  # auto | drm-edid | hyprland | sway | vkms
    layout_backend: str = "auto"  # auto | gnome | kde | hyprland | sway | niri | cosmic | wlr-randr | x11
    connector: str = "auto"  # e.g., HDMI-A-1 or auto
    primary_display: str = "auto"  # e.g., eDP-1 or auto
    sunshine_conf: str = ""  # empty => ~/.config/sunshine/sunshine.conf
    sunshine_apps: str = ""  # empty => ~/.config/sunshine/apps.json
    sunshine_service: str = "app-dev.lizardbyte.app.Sunshine.service"

    def resolved_sunshine_conf(self) -> Path:
        if self.sunshine_conf:
            return Path(self.sunshine_conf).expanduser()
        return xdg_config_home() / "sunshine" / "sunshine.conf"

    def resolved_sunshine_apps(self) -> Path:
        if self.sunshine_apps:
            return Path(self.sunshine_apps).expanduser()
        return xdg_config_home() / "sunshine" / "apps.json"

    @classmethod
    def load(cls, path: Path | None = None) -> "MoonpadConfig":
        target = path or config_path()
        if not target.exists():
            return cls()
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid}
        return cls(**filtered)

    def save(self, path: Path | None = None) -> Path:
        target = path or config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        return target


@dataclass
class RuntimeState:
    """Tracks the currently active virtual display session so `off` restores cleanly."""

    active: bool = False
    mode: str = ""  # extend | only | mirror
    preset: str = ""
    virtual_backend: str = ""
    layout_backend: str = ""
    virtual_connector: str = ""  # DRM connector name e.g. HDMI-A-1 or HEADLESS-2
    logical_virtual_output: str = ""  # DE output name e.g. HDMI-1 or HEADLESS-2
    primary_output: str = ""
    previous_sunshine_output: str = ""
    previous_audio_sink: str = ""
    layout_snapshot: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | None = None) -> "RuntimeState":
        target = path or state_path()
        if not target.exists():
            return cls()
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid}
        return cls(**filtered)

    def save(self, path: Path | None = None) -> Path:
        target = path or state_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        return target

    def clear(self, path: Path | None = None) -> None:
        target = path or state_path()
        if target.exists():
            target.unlink()
