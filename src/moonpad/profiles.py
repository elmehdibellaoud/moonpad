"""Named workflow profiles and custom user tablet presets (`moonpad profile`)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

from moonpad.audio_input import VALID_AUDIO_MODES
from moonpad.config import MoonpadConfig
from moonpad.edid import DisplayMode
from moonpad.layout import VALID_POSITIONS, VALID_ROTATIONS
from moonpad.presets import DevicePreset, parse_scale_arg
from moonpad.sunshine import SUNSHINE_TUNE_PROFILES

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class WorkflowProfile:
    """A single-command MoonPad workspace bundling display, audio, and Sunshine settings."""

    id: str
    description: str
    mode: str = "extend"  # extend | only
    preset: str = "ipad-pro-13"
    position: str = "right"
    rotate: str = "normal"
    scale: float | str = "auto"
    hdr: bool = False
    audio: str = "auto"
    tune_profile: str = ""
    builtin: bool = False


BUILTIN_PROFILES: dict[str, WorkflowProfile] = {
    "coding": WorkflowProfile(
        id="coding",
        description="Vertical portrait monitor for IDE/docs with crisp text tuning & laptop audio",
        mode="extend",
        preset="ipad-pro-13",
        position="right",
        rotate="90",
        scale="auto",
        hdr=False,
        audio="laptop",
        tune_profile="reading",
        builtin=True,
    ),
    "drawing": WorkflowProfile(
        id="drawing",
        description="120Hz OLED HDR canvas tuned for ProMotion & Apple Pencil",
        mode="extend",
        preset="ipad-pro-13-native-120",
        position="right",
        rotate="normal",
        scale="auto",
        hdr=True,
        audio="tablet",
        tune_profile="promotion",
        builtin=True,
    ),
    "reading": WorkflowProfile(
        id="reading",
        description="Portrait reading & research display with sharp fonts and laptop audio",
        mode="extend",
        preset="ipad-pro-13",
        position="right",
        rotate="90",
        scale="auto",
        hdr=False,
        audio="laptop",
        tune_profile="reading",
        builtin=True,
    ),
    "movie": WorkflowProfile(
        id="movie",
        description="Tablet-only OLED HDR theater mode with audio routed to tablet",
        mode="only",
        preset="ipad-pro-13-native-120",
        position="right",
        rotate="normal",
        scale="auto",
        hdr=True,
        audio="tablet",
        tune_profile="promotion",
        builtin=True,
    ),
    "travel": WorkflowProfile(
        id="travel",
        description="Battery-friendly auto-matching extended display for mobile sessions",
        mode="extend",
        preset="auto",
        position="right",
        rotate="normal",
        scale="auto",
        hdr=False,
        audio="laptop",
        tune_profile="battery",
        builtin=True,
    ),
}


def validate_slug(name: str, kind: str = "profile") -> str:
    slug = name.strip().lower()
    if not _NAME_RE.match(slug):
        raise ValueError(
            f"Invalid {kind} name {name!r}. Use lowercase letters, digits, '-' or '_' (max 32 chars)."
        )
    return slug


def _profile_from_dict(pid: str, raw: dict[str, Any]) -> WorkflowProfile:
    scale_val = parse_scale_arg(raw.get("scale", "auto"))
    return WorkflowProfile(
        id=pid,
        description=str(raw.get("description", f"Custom profile '{pid}'")),
        mode=str(raw.get("mode", "extend")),
        preset=str(raw.get("preset", "ipad-pro-13")),
        position=str(raw.get("position", "right")),
        rotate=str(raw.get("rotate", "normal")),
        scale=scale_val if scale_val is not None else "auto",
        hdr=bool(raw.get("hdr", False)),
        audio=str(raw.get("audio", "auto")),
        tune_profile=str(raw.get("tune_profile", "")),
        builtin=False,
    )


def list_profiles(cfg: MoonpadConfig | None = None) -> list[WorkflowProfile]:
    """Return built-in workflow profiles merged with user-defined overrides/additions."""
    merged: dict[str, WorkflowProfile] = dict(BUILTIN_PROFILES)
    if cfg and cfg.profiles:
        for pid, raw in cfg.profiles.items():
            if isinstance(raw, dict):
                merged[pid.lower()] = _profile_from_dict(pid.lower(), raw)
    return list(merged.values())


def resolve_profile(name: str, cfg: MoonpadConfig | None = None) -> WorkflowProfile:
    key = name.strip().lower()
    if cfg and key in cfg.profiles and isinstance(cfg.profiles[key], dict):
        return _profile_from_dict(key, cfg.profiles[key])
    if key in BUILTIN_PROFILES:
        return BUILTIN_PROFILES[key]
    available = ", ".join(p.id for p in list_profiles(cfg))
    raise ValueError(f"Unknown workflow profile {name!r}. Available: [{available}].")


def save_profile(
    cfg: MoonpadConfig,
    name: str,
    *,
    mode: str = "extend",
    preset: str = "ipad-pro-13",
    position: str = "right",
    rotate: str = "normal",
    scale: float | str = "auto",
    hdr: bool = False,
    audio: str = "auto",
    tune_profile: str = "",
    description: str = "",
    dry_run: bool = False,
) -> WorkflowProfile:
    """Validate and save a named workflow profile into MoonpadConfig."""
    slug = validate_slug(name, "profile")
    if mode not in ("extend", "only"):
        raise ValueError(f"Invalid mode {mode!r}; expected 'extend' or 'only'")
    if position not in VALID_POSITIONS:
        raise ValueError(f"Invalid position {position!r}; expected one of {VALID_POSITIONS}")
    if rotate not in VALID_ROTATIONS:
        raise ValueError(f"Invalid rotation {rotate!r}; expected one of {VALID_ROTATIONS}")
    if audio not in VALID_AUDIO_MODES:
        raise ValueError(f"Invalid audio mode {audio!r}; expected one of {VALID_AUDIO_MODES}")
    if tune_profile and tune_profile not in SUNSHINE_TUNE_PROFILES:
        raise ValueError(
            f"Unknown tune profile {tune_profile!r}; expected one of {tuple(SUNSHINE_TUNE_PROFILES.keys())}"
        )
    parsed_scale = parse_scale_arg(scale)
    final_scale = parsed_scale if parsed_scale is not None else "auto"

    prof = WorkflowProfile(
        id=slug,
        description=description or f"User profile ({mode}, {preset}, {position}, rot={rotate})",
        mode=mode,
        preset=preset,
        position=position,
        rotate=rotate,
        scale=final_scale,
        hdr=bool(hdr),
        audio=audio,
        tune_profile=tune_profile,
        builtin=False,
    )
    if not dry_run:
        data = asdict(prof)
        data.pop("id", None)
        data.pop("builtin", None)
        cfg.profiles[slug] = data
        cfg.save()
    return prof


def delete_profile(cfg: MoonpadConfig, name: str, *, dry_run: bool = False) -> bool:
    """Delete a user-defined workflow profile from config.json. Returns True if removed."""
    slug = name.strip().lower()
    if slug not in cfg.profiles:
        return False
    if not dry_run:
        del cfg.profiles[slug]
        cfg.save()
    return True


def custom_presets_from_config(cfg: MoonpadConfig | None) -> dict[str, DevicePreset]:
    """Convert config.json `custom_presets` entries into DevicePreset objects."""
    if not cfg or not cfg.custom_presets:
        return {}
    result: dict[str, DevicePreset] = {}
    for pid, raw in cfg.custom_presets.items():
        if not isinstance(raw, dict):
            continue
        try:
            w = int(raw["width"])
            h = int(raw["height"])
            hz = int(raw.get("refresh_hz", 60))
            diag = float(raw.get("diagonal_inches", 12.0))
            hdr = bool(raw.get("hdr_default", False))
            primary = DisplayMode(w, h, hz)
            modes = (primary, DisplayMode(w, h, 60)) if hz != 60 else (primary,)
            dname = str(raw.get("display_name") or f"Custom {pid} ({w}x{h}@{hz}Hz)")
            slug = pid.strip().lower()
            result[slug] = DevicePreset(
                id=slug,
                display_name=dname,
                edid_name=f"MoonPad {slug[:5]}",
                diagonal_inches=diag,
                aspect_label=f"{w / h:.2f}:1",
                modes=modes,
                description=f"User preset ({w}x{h}@{hz}Hz, {diag:g}\")",
                hdr_default=hdr,
            )
        except (KeyError, TypeError, ValueError):
            continue
    return result


def save_custom_preset(
    cfg: MoonpadConfig,
    preset_id: str,
    width: int,
    height: int,
    refresh_hz: int = 60,
    *,
    diagonal_inches: float = 12.0,
    hdr_default: bool = False,
    display_name: str = "",
    dry_run: bool = False,
) -> DevicePreset:
    """Validate and save a named custom tablet preset into config.json."""
    slug = validate_slug(preset_id, "preset")
    if slug == "auto":
        raise ValueError("'auto' is reserved for dynamic Sunshine client matching.")
    if not (4.0 <= diagonal_inches <= 45.0):
        raise ValueError(f"Diagonal size must be between 4 and 45 inches, got {diagonal_inches}")
    # Validates width/height/refresh_hz bounds
    primary = DisplayMode(width, height, refresh_hz)
    modes = (primary, DisplayMode(width, height, 60)) if refresh_hz != 60 else (primary,)
    dname = display_name or f"Custom {slug} ({width}x{height}@{refresh_hz}Hz)"
    if not dry_run:
        cfg.custom_presets[slug] = {
            "width": width,
            "height": height,
            "refresh_hz": refresh_hz,
            "diagonal_inches": diagonal_inches,
            "hdr_default": bool(hdr_default),
            "display_name": dname,
        }
        cfg.save()
    return DevicePreset(
        id=slug,
        display_name=dname,
        edid_name=f"MoonPad {slug[:5]}",
        diagonal_inches=diagonal_inches,
        aspect_label=f"{width / height:.2f}:1",
        modes=modes,
        description=f"User preset ({width}x{height}@{refresh_hz}Hz, {diagonal_inches:g}\")",
        hdr_default=bool(hdr_default),
    )


def delete_custom_preset(cfg: MoonpadConfig, preset_id: str, *, dry_run: bool = False) -> bool:
    slug = preset_id.strip().lower()
    if slug not in cfg.custom_presets:
        return False
    if not dry_run:
        del cfg.custom_presets[slug]
        cfg.save()
    return True
