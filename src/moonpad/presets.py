"""Built-in tablet & iPad display presets and custom resolution spec parser."""

from __future__ import annotations

import re
from dataclasses import dataclass

from moonpad.edid import DisplayMode, generate_edid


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

    @property
    def primary_mode(self) -> DisplayMode:
        return self.modes[0]

    def build_edid(self) -> bytes:
        return generate_edid(
            list(self.modes),
            name=self.edid_name,
            diagonal_inches=self.diagonal_inches,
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
}

_CUSTOM_SPEC_RE = re.compile(r"^(\d{3,4})x(\d{3,4})(?:@(\d{2,3}))?$", re.IGNORECASE)


def list_presets() -> list[DevicePreset]:
    return list(PRESETS.values())


def resolve_preset(spec: str) -> DevicePreset:
    """Resolve either a named preset (e.g. 'ipad-pro-13') or custom 'WxH@Hz' string."""
    key = spec.strip().lower()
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
        f"Unknown preset {spec!r}. Choose one of [{available}] or pass WxH@Hz (e.g. 2048x1536@60)."
    )
