"""Built-in tablet & iPad display presets, custom resolution parser, and Sunshine client auto-matching."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass

from moonpad.edid import DisplayMode, generate_edid

SCALE_STEPS = (1.0, 1.25, 1.5, 1.75, 2.0)
DEFAULT_PRIMARY_LOGICAL_DPI = 110.0


@dataclass(frozen=True)
class DevicePreset:
    """A named display profile with one or more EDID timing modes."""

    id: str
    display_name: str
    edid_name: str
    diagonal_inches: float
    aspect_label: str
    modes: tuple[DisplayMode, ...]
    description: str
    hdr_default: bool = False

    @property
    def primary_mode(self) -> DisplayMode:
        return self.modes[0]

    @property
    def physical_ppi(self) -> float:
        diag = self.diagonal_inches if self.diagonal_inches > 0 else 12.0
        px_diag = math.hypot(self.primary_mode.width, self.primary_mode.height)
        return px_diag / diag

    def build_edid(self, *, hdr: bool | None = None) -> bytes:
        use_hdr = self.hdr_default if hdr is None else hdr
        return generate_edid(
            list(self.modes),
            name=self.edid_name,
            diagonal_inches=self.diagonal_inches,
            hdr=use_hdr,
        )


PRESETS: dict[str, DevicePreset] = {
    "ipad-pro-13": DevicePreset(
        id="ipad-pro-13",
        display_name='iPad Pro 13" (M4 / 12.9")',
        edid_name="iPad Pro 13",
        diagonal_inches=13.0,
        aspect_label="4:3",
        modes=(
            DisplayMode(2048, 1536, 60),
            DisplayMode(2752, 2064, 60),
            DisplayMode(1376, 1032, 120),
            DisplayMode(1376, 1032, 60),
        ),
        description="4:3 HiDPI-friendly 2048x1536@60 preferred + native 2752x2064@60 & 1376x1032@120",
    ),
    "ipad-pro-13-120": DevicePreset(
        id="ipad-pro-13-120",
        display_name='iPad Pro 13" ProMotion 120Hz',
        edid_name="iPad Pro 13",
        diagonal_inches=13.0,
        aspect_label="4:3",
        modes=(
            DisplayMode(2048, 1536, 120),
            DisplayMode(1376, 1032, 120),
            DisplayMode(2048, 1536, 60),
        ),
        description="120Hz preferred (2048x1536@120) for ProMotion iPads",
    ),
    "ipad-pro-13-native-120": DevicePreset(
        id="ipad-pro-13-native-120",
        display_name='iPad Pro 13" Native 120Hz OLED (DisplayID)',
        edid_name="iPad Pro 13",
        diagonal_inches=13.0,
        aspect_label="4:3",
        modes=(
            DisplayMode(2752, 2064, 120),
            DisplayMode(2048, 1536, 120),
            DisplayMode(2752, 2064, 60),
        ),
        description="Native 2752x2064@120Hz via DisplayID 1.3 + HDR10-ready for M4 iPad Pro",
        hdr_default=True,
    ),
    "ipad-pro-11": DevicePreset(
        id="ipad-pro-11",
        display_name='iPad Pro 11" (M4 / M2)',
        edid_name="iPad Pro 11",
        diagonal_inches=11.0,
        aspect_label="~1.45:1",
        modes=(
            DisplayMode(2420, 1668, 60),
            DisplayMode(2388, 1668, 60),
            DisplayMode(1210, 834, 120),
            DisplayMode(1920, 1324, 120),
        ),
        description="Native 11-inch iPad Pro aspect ratio (M4 2420x1668 & M1/M2 2388x1668)",
    ),
    "ipad-pro-11-120": DevicePreset(
        id="ipad-pro-11-120",
        display_name='iPad Pro 11" ProMotion 120Hz',
        edid_name="iPad Pro 11",
        diagonal_inches=11.0,
        aspect_label="~1.45:1",
        modes=(
            DisplayMode(2420, 1668, 120),
            DisplayMode(1920, 1324, 120),
            DisplayMode(2420, 1668, 60),
        ),
        description="120Hz preferred (2420x1668@120) for 11-inch ProMotion iPads",
    ),
    "ipad-air-11": DevicePreset(
        id="ipad-air-11",
        display_name='iPad Air 11" / 10.9" / iPad 10th',
        edid_name="iPad Air 11",
        diagonal_inches=10.9,
        aspect_label="~1.44:1",
        modes=(
            DisplayMode(2360, 1640, 60),
            DisplayMode(1770, 1230, 60),
            DisplayMode(1180, 820, 60),
        ),
        description="Native 2360x1640@60 for iPad Air (4th/5th/M2/M3) & iPad 10th gen",
    ),
    "ipad-air-13": DevicePreset(
        id="ipad-air-13",
        display_name='iPad Air 13" (M2/M3)',
        edid_name="iPad Air 13",
        diagonal_inches=12.9,
        aspect_label="4:3",
        modes=(
            DisplayMode(2048, 1536, 60),
            DisplayMode(2732, 2048, 60),
            DisplayMode(1366, 1024, 60),
        ),
        description="4:3 2048x1536@60 preferred + native 2732x2048@60",
    ),
    "ipad-mini": DevicePreset(
        id="ipad-mini",
        display_name='iPad Mini (6th / 7th gen)',
        edid_name="iPad Mini",
        diagonal_inches=8.3,
        aspect_label="~1.52:1",
        modes=(
            DisplayMode(2266, 1488, 60),
            DisplayMode(1512, 992, 60),
            DisplayMode(1134, 744, 60),
        ),
        description="Native 2266x1488@60 for iPad Mini 6/7",
    ),
    "tablet-16x10": DevicePreset(
        id="tablet-16x10",
        display_name='Android Tablet 16:10 (Galaxy Tab / Pixel)',
        edid_name="MoonPad 16:10",
        diagonal_inches=11.0,
        aspect_label="16:10",
        modes=(
            DisplayMode(2560, 1600, 60),
            DisplayMode(2560, 1600, 120),
            DisplayMode(1920, 1200, 60),
            DisplayMode(1920, 1200, 120),
        ),
        description="Standard 16:10 high-res tablet (2560x1600 & 1920x1200, 60/120Hz)",
    ),
    "fhd-16x9": DevicePreset(
        id="fhd-16x9",
        display_name="Standard 1080p 16:9",
        edid_name="MoonPad 1080p",
        diagonal_inches=13.3,
        aspect_label="16:9",
        modes=(
            DisplayMode(1920, 1080, 60),
            DisplayMode(1920, 1080, 120),
        ),
        description="Universal 1920x1080 16:9 (60Hz & 120Hz)",
    ),
    "4k-120": DevicePreset(
        id="4k-120",
        display_name="4K UHD 120Hz HDR (DisplayID)",
        edid_name="MoonPad 4K120",
        diagonal_inches=15.6,
        aspect_label="16:9",
        modes=(
            DisplayMode(3840, 2160, 120),
            DisplayMode(3840, 2160, 60),
            DisplayMode(2560, 1440, 120),
        ),
        description="4K 3840x2160@120Hz via DisplayID 1.3 + HDR10 metadata",
        hdr_default=True,
    ),
}

_CUSTOM_SPEC_RE = re.compile(r"^(\d{3,4})x(\d{3,4})(?:@(\d{2,3}))?$", re.IGNORECASE)


def list_presets(extra_presets: dict[str, DevicePreset] | None = None) -> list[DevicePreset]:
    if not extra_presets:
        return list(PRESETS.values())
    merged = dict(PRESETS)
    merged.update(extra_presets)
    return list(merged.values())


def parse_sunshine_client_env(env: dict[str, str] | None = None) -> tuple[DisplayMode | None, bool]:
    """Read SUNSHINE_CLIENT_WIDTH / HEIGHT / FPS / HDR exported by Sunshine prep-cmd hooks."""
    e = env if env is not None else dict(os.environ)
    w_str = e.get("SUNSHINE_CLIENT_WIDTH", "").strip()
    h_str = e.get("SUNSHINE_CLIENT_HEIGHT", "").strip()
    fps_str = e.get("SUNSHINE_CLIENT_FPS", "").strip()
    hdr_str = e.get("SUNSHINE_CLIENT_HDR", "").strip().lower()
    hdr = hdr_str in ("1", "true", "yes", "on")

    if not w_str or not h_str:
        return None, hdr

    try:
        w = int(float(w_str))
        h = int(float(h_str))
        fps = int(round(float(fps_str))) if fps_str else 60
        fps = max(24, min(240, fps))
        mode = DisplayMode(w, h, fps)
    except ValueError:
        return None, hdr

    return mode, hdr


def resolve_client_preset(
    env: dict[str, str] | None = None,
    *,
    fallback: str = "ipad-pro-13",
) -> tuple[DevicePreset, bool]:
    """Build a dynamic DevicePreset matching Moonlight's requested resolution/FPS/HDR.

    Falls back to `fallback` preset if SUNSHINE_CLIENT_* variables are not present.
    """
    mode, hdr = parse_sunshine_client_env(env)
    if mode is None:
        fb_spec = fallback if fallback and fallback.lower() != "auto" else "ipad-pro-13"
        fb = resolve_preset(fb_spec)
        return fb, (hdr or fb.hdr_default)

    modes: list[DisplayMode] = [mode]
    if mode.refresh_hz != 60:
        modes.append(DisplayMode(mode.width, mode.height, 60))

    preset = DevicePreset(
        id=f"client-{mode.width}x{mode.height}@{mode.refresh_hz}",
        display_name=f"Moonlight Client {mode.width}x{mode.height}@{mode.refresh_hz}Hz",
        edid_name=f"MoonPad {mode.width}",
        diagonal_inches=12.0,
        aspect_label=f"{mode.width / mode.height:.2f}:1",
        modes=tuple(modes),
        description=f"Auto-matched from Sunshine client ({mode.label}{', HDR' if hdr else ''})",
        hdr_default=hdr,
    )
    return preset, hdr


def resolve_preset(
    spec: str,
    *,
    env: dict[str, str] | None = None,
    fallback: str = "ipad-pro-13",
    extra_presets: dict[str, DevicePreset] | None = None,
) -> DevicePreset:
    """Resolve 'auto' (Sunshine client env), a user/built-in preset, or a custom 'WxH@Hz' string."""
    key = spec.strip().lower()
    if key == "auto":
        preset, _hdr = resolve_client_preset(env=env, fallback=fallback)
        return preset

    if extra_presets and key in extra_presets:
        return extra_presets[key]

    if key in PRESETS:
        return PRESETS[key]

    m = _CUSTOM_SPEC_RE.match(key)
    if m:
        w = int(m.group(1))
        h = int(m.group(2))
        hz = int(m.group(3)) if m.group(3) else 60
        primary = DisplayMode(w, h, hz)
        modes: list[DisplayMode] = [primary]
        if hz != 60:
            modes.append(DisplayMode(w, h, 60))
        return DevicePreset(
            id=f"{w}x{h}@{hz}",
            display_name=f"Custom {w}x{h}@{hz}Hz",
            edid_name=f"MoonPad {w}",
            diagonal_inches=12.0,
            aspect_label=f"{w/h:.2f}:1",
            modes=tuple(modes),
            description=f"Custom generated mode ({w}x{h}@{hz}Hz)",
        )

    available = ", ".join(PRESETS.keys())
    raise ValueError(
        f"Unknown preset {spec!r}. Choose 'auto', one of [{available}], "
        "or pass WxH@Hz (e.g. 2048x1536@60)."
    )


def compute_auto_scale(
    preset: DevicePreset,
    *,
    primary_logical_dpi: float = DEFAULT_PRIMARY_LOGICAL_DPI,
    steps: tuple[float, ...] = SCALE_STEPS,
) -> float:
    """Compute optimal fractional scale to match the primary laptop display's logical DPI.

    Uses the preset's physical PPI (`sqrt(w^2 + h^2) / diagonal_inches`) divided by
    the primary panel's logical DPI, snapped to compositor-friendly steps.
    """
    base_dpi = primary_logical_dpi if primary_logical_dpi > 20 else DEFAULT_PRIMARY_LOGICAL_DPI
    raw_scale = preset.physical_ppi / base_dpi
    # Snap to nearest supported compositor scale step
    return min(steps, key=lambda s: abs(s - raw_scale))


def parse_scale_arg(value: str | float | None) -> float | str | None:
    """Parse a CLI scale argument: 'auto' or a positive float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if not (0.5 <= fval <= 4.0):
            raise ValueError(f"Scale must be between 0.5 and 4.0, got {fval}")
        return fval
    text = str(value).strip().lower()
    if text == "auto":
        return "auto"
    try:
        fval = float(text)
    except ValueError as exc:
        raise ValueError(f"Invalid scale {value!r}; expected 'auto' or a number like 1.5") from exc
    if not (0.5 <= fval <= 4.0):
        raise ValueError(f"Scale must be between 0.5 and 4.0, got {fval}")
    return fval
