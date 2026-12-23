"""Pure-Python EDID 1.4 (+ optional CEA-861) generator and inspector.

Generates spec-compliant 128-byte or 256-byte EDID binaries with VESA CVT-RB
(Coordinated Video Timings - Reduced Blanking) Detailed Timing Descriptors so
Linux DRM connectors accept arbitrary tablet/iPad aspect ratios and refresh
rates without needing physical dummy plugs or hand-crafted hex blobs.
"""

from __future__ import annotations

import base64
import math
import struct
from dataclasses import dataclass

EDID_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"
MAX_DTD_PIXEL_CLOCK_10KHZ = 65535  # 655.35 MHz limit in EDID 1.4 DTD


@dataclass(frozen=True)
class DisplayMode:
    """A single display timing mode."""

    width: int
    height: int
    refresh_hz: int = 60

    def __post_init__(self) -> None:
        if not (320 <= self.width <= 4095):
            raise ValueError(f"Width must be between 320 and 4095, got {self.width}")
        if not (240 <= self.height <= 4095):
            raise ValueError(f"Height must be between 240 and 4095, got {self.height}")
        if not (24 <= self.refresh_hz <= 240):
            raise ValueError(f"Refresh rate must be between 24 and 240 Hz, got {self.refresh_hz}")

    @property
    def label(self) -> str:
        return f"{self.width}x{self.height}@{self.refresh_hz}"


@dataclass(frozen=True)
class CvtTiming:
    """Computed CVT-RB timing parameters for an EDID Detailed Timing Descriptor."""

    pixel_clock_10khz: int
    h_active: int
    h_blank: int
    h_front_porch: int
    h_sync_width: int
    v_active: int
    v_blank: int
    v_front_porch: int
    v_sync_width: int

    @property
    def pixel_clock_mhz(self) -> float:
        return self.pixel_clock_10khz / 100.0

    @property
    def h_total(self) -> int:
        return self.h_active + self.h_blank

    @property
    def v_total(self) -> int:
        return self.v_active + self.v_blank

    @property
    def actual_refresh_hz(self) -> float:
        return (self.pixel_clock_10khz * 10_000.0) / (self.h_total * self.v_total)


def _cvt_v_sync_width(width: int, height: int) -> int:
    """VESA CVT v1.2 vertical sync pulse width by aspect ratio."""
    ratio = width / height
    if abs(ratio - 4 / 3) < 0.03:
        return 4
    if abs(ratio - 16 / 9) < 0.03:
        return 5
    if abs(ratio - 16 / 10) < 0.03:
        return 6
    if abs(ratio - 5 / 4) < 0.03 or abs(ratio - 15 / 9) < 0.03:
        return 7
    return 10


def compute_cvt_rb(mode: DisplayMode) -> CvtTiming:
    """Compute VESA CVT Reduced Blanking v1 timings for a DisplayMode."""
    h_active = mode.width
    v_active = mode.height
    refresh = mode.refresh_hz

    h_blank = 160
    h_front_porch = 48
    h_sync_width = 32

    min_vblank_us = 460.0
    v_front_porch = 3
    min_v_back_porch = 6
    v_sync_width = _cvt_v_sync_width(h_active, v_active)

    h_period_est = ((1_000_000.0 / refresh) - min_vblank_us) / v_active
    vbi_lines = math.floor(min_vblank_us / h_period_est) + 1
    rb_min_vbi = v_front_porch + v_sync_width + min_v_back_porch
    v_blank = max(vbi_lines, rb_min_vbi)

    if v_blank > 4095 or h_blank > 4095:
        raise ValueError(f"Mode {mode.label} exceeds EDID 12-bit blanking limits")

    h_total = h_active + h_blank
    v_total = v_active + v_blank

    # Exact pixel clock rounded to EDID 10 kHz units
    pixel_clock_10khz = round((h_total * v_total * refresh) / 10_000.0)
    if not (1 <= pixel_clock_10khz <= MAX_DTD_PIXEL_CLOCK_10KHZ):
        mhz = pixel_clock_10khz / 100.0
        raise ValueError(
            f"Mode {mode.label} requires {mhz:.1f} MHz pixel clock, "
            f"exceeding the EDID 1.4 DTD limit of 655.35 MHz. "
            f"Try a lower refresh rate or scaled resolution."
        )

    return CvtTiming(
        pixel_clock_10khz=pixel_clock_10khz,
        h_active=h_active,
        h_blank=h_blank,
        h_front_porch=h_front_porch,
        h_sync_width=h_sync_width,
        v_active=v_active,
        v_blank=v_blank,
        v_front_porch=v_front_porch,
        v_sync_width=v_sync_width,
    )


def _encode_manufacturer_id(code: str) -> bytes:
    """Encode a 3-letter PNP manufacturer ID (e.g. 'MPD') into 2 big-endian bytes."""
    code = code.upper()
    if len(code) != 3 or not all("A" <= ch <= "Z" for ch in code):
        raise ValueError(f"Manufacturer ID must be 3 uppercase ASCII letters, got {code!r}")
    c1 = ord(code[0]) - 64
    c2 = ord(code[1]) - 64
    c3 = ord(code[2]) - 64
    packed = (c1 << 10) | (c2 << 5) | c3
    return struct.pack(">H", packed)


def _decode_manufacturer_id(raw: bytes) -> str:
    packed = struct.unpack(">H", raw)[0]
    c1 = ((packed >> 10) & 0x1F) + 64
    c2 = ((packed >> 5) & 0x1F) + 64
    c3 = (packed & 0x1F) + 64
    return chr(c1) + chr(c2) + chr(c3)


def _encode_dtd(timing: CvtTiming, width_mm: int, height_mm: int) -> bytes:
    """Encode a CvtTiming into an 18-byte EDID Detailed Timing Descriptor."""
    width_mm = max(1, min(4095, width_mm))
    height_mm = max(1, min(4095, height_mm))

    b = bytearray(18)
    struct.pack_into("<H", b, 0, timing.pixel_clock_10khz)

    b[2] = timing.h_active & 0xFF
    b[3] = timing.h_blank & 0xFF
    b[4] = ((timing.h_active >> 8) & 0x0F) << 4 | ((timing.h_blank >> 8) & 0x0F)

    b[5] = timing.v_active & 0xFF
    b[6] = timing.v_blank & 0xFF
    b[7] = ((timing.v_active >> 8) & 0x0F) << 4 | ((timing.v_blank >> 8) & 0x0F)

    b[8] = timing.h_front_porch & 0xFF
    b[9] = timing.h_sync_width & 0xFF
    b[10] = ((timing.v_front_porch & 0x0F) << 4) | (timing.v_sync_width & 0x0F)
    b[11] = (
        (((timing.h_front_porch >> 8) & 0x03) << 6)
        | (((timing.h_sync_width >> 8) & 0x03) << 4)
        | (((timing.v_front_porch >> 4) & 0x03) << 2)
        | ((timing.v_sync_width >> 4) & 0x03)
    )

    b[12] = width_mm & 0xFF
    b[13] = height_mm & 0xFF
    b[14] = (((width_mm >> 8) & 0x0F) << 4) | ((height_mm >> 8) & 0x0F)

    b[15] = 0  # H border
    b[16] = 0  # V border
    # Digital separate sync, +Hsync, -Vsync (CVT-RB standard), non-interlaced
    b[17] = 0x1E
    return bytes(b)


def _encode_range_limits(timings: list[CvtTiming]) -> bytes:
    """Encode an 18-byte Display Range Limits descriptor (tag 0xFD)."""
    max_v = min(240, max(math.ceil(t.actual_refresh_hz) for t in timings) + 2)
    min_v = min(max_v, max(24, min(math.floor(t.actual_refresh_hz) for t in timings) - 2))

    h_rates_khz = [(t.pixel_clock_10khz * 10.0) / t.h_total for t in timings]
    max_h = min(255, max(math.ceil(r) for r in h_rates_khz) + 10)
    min_h = min(max_h, max(15, min(math.floor(r) for r in h_rates_khz) - 5))

    max_pclk_10mhz = min(255, math.ceil(max(t.pixel_clock_mhz for t in timings) / 10.0) + 1)

    b = bytearray(18)
    b[0:5] = b"\x00\x00\x00\xfd\x00"
    b[5] = min_v
    b[6] = max_v
    b[7] = min_h
    b[8] = max_h
    b[9] = max_pclk_10mhz
    b[10] = 0x00  # Default GTF / CVT support flags (none required)
    b[11] = 0x0A
    b[12:18] = b"      "
    return bytes(b)


def _encode_monitor_name(name: str) -> bytes:
    """Encode an 18-byte Display Product Name descriptor (tag 0xFC)."""
    clean = "".join(ch for ch in name if 32 <= ord(ch) <= 126)[:13]
    raw = clean.encode("ascii")
    if len(raw) < 13:
        raw = raw + b"\n" + b" " * (12 - len(raw))
    return b"\x00\x00\x00\xfc\x00" + raw


def _encode_dummy_descriptor() -> bytes:
    return b"\x00\x00\x00\x10\x00" + b"\x00" * 13


def _with_checksum(block: bytearray) -> bytes:
    if len(block) != 128:
        raise ValueError(f"EDID block must be 128 bytes, got {len(block)}")
    block[127] = (-sum(block[:127])) & 0xFF
    return bytes(block)


def _build_cea_extension(extra_dtds: list[bytes]) -> bytes:
    """Build a 128-byte CEA-861 Rev 3 extension block containing HDMI VSDB + extra DTDs."""
    block = bytearray(128)
    block[0] = 0x02  # CEA-861 tag
    block[1] = 0x03  # Revision 3

    # Minimal HDMI 1.4 Vendor-Specific Data Block (IEEE 00-0C-03, phys addr 1.0.0.0)
    # Tag 3 (Vendor Specific), length 5 -> 6 bytes total at offset 4..9
    vsdb = bytes([0x65, 0x03, 0x0C, 0x00, 0x10, 0x00])
    dtd_start = 4 + len(vsdb)  # 10

    block[2] = dtd_start
    block[3] = min(len(extra_dtds), 0x0F)  # Native DTD count, basic flags
    block[4:dtd_start] = vsdb

    offset = dtd_start
    for dtd in extra_dtds:
        if offset + 18 > 127:
            break
        block[offset : offset + 18] = dtd
        offset += 18

    return _with_checksum(block)


def generate_edid(
    modes: list[DisplayMode],
    *,
    name: str = "MoonPad",
    manufacturer: str = "MPD",
    product_code: int = 0x0101,
    width_mm: int | None = None,
    height_mm: int | None = None,
    diagonal_inches: float | None = None,
) -> bytes:
    """Generate a valid 128-byte (1-2 modes) or 256-byte (3-7 modes) EDID binary.

    The first mode in `modes` becomes the preferred native timing (DTD 1).
    """
    if not modes:
        raise ValueError("At least one DisplayMode is required")
    if len(modes) > 7:
        raise ValueError("At most 7 modes are supported (2 in base EDID + 5 in CEA-861)")

    timings = [compute_cvt_rb(m) for m in modes]
    preferred = modes[0]

    # Compute sensible physical dimensions so GNOME/KDE pick good default DPI/scaling
    if width_mm is None or height_mm is None:
        diag_in = diagonal_inches or 12.9
        diag_mm = diag_in * 25.4
        aspect = preferred.width / preferred.height
        computed_h = diag_mm / math.sqrt(aspect * aspect + 1.0)
        computed_w = computed_h * aspect
        width_mm = width_mm or round(computed_w)
        height_mm = height_mm or round(computed_h)

    width_cm = max(1, min(255, round(width_mm / 10.0)))
    height_cm = max(1, min(255, round(height_mm / 10.0)))

    dtds = [_encode_dtd(t, width_mm, height_mm) for t in timings]
    base_dtds = dtds[:2]
    extra_dtds = dtds[2:]

    base = bytearray(128)
    base[0:8] = EDID_HEADER
    base[8:10] = _encode_manufacturer_id(manufacturer)
    struct.pack_into("<H", base, 10, product_code & 0xFFFF)
    struct.pack_into("<I", base, 12, 0x00000001)  # Serial number
    base[16] = 1  # Week 1
    base[17] = 36  # Year 2026 (1990 + 36)
    base[18] = 1  # EDID version 1
    base[19] = 4  # EDID revision 4

    # Basic display parameters: Digital, 8-bit color, DisplayPort/HDMI interface
    base[20] = 0xA5
    base[21] = width_cm
    base[22] = height_cm
    base[23] = 120  # Gamma 2.20 ((2.2 * 100) - 100)
    # Feature support: RGB 4:4:4, sRGB default, Preferred Timing Mode in DTD 1
    base[24] = 0x06

    # Standard sRGB chromaticity coordinates (10 bytes, offset 25..34)
    base[25:35] = bytes([0xEE, 0x91, 0xA3, 0x54, 0x4C, 0x99, 0x26, 0x0F, 0x50, 0x54])

    # Established timings (none) & Standard timings (unused: 0x01, 0x01)
    base[35:38] = b"\x00\x00\x00"
    base[38:54] = b"\x01\x01" * 8

    # 4 x 18-byte descriptor blocks (offset 54..125)
    descriptors = [
        base_dtds[0],
        base_dtds[1] if len(base_dtds) > 1 else _encode_dummy_descriptor(),
        _encode_range_limits(timings),
        _encode_monitor_name(name),
    ]
    for idx, desc in enumerate(descriptors):
        start = 54 + idx * 18
        base[start : start + 18] = desc

    base[126] = 1 if extra_dtds else 0
    edid_bytes = _with_checksum(base)

    if extra_dtds:
        edid_bytes += _build_cea_extension(extra_dtds)

    return edid_bytes


def edid_to_base64(edid: bytes) -> str:
    return base64.b64encode(edid).decode("ascii")


@dataclass(frozen=True)
class ParsedMode:
    width: int
    height: int
    refresh_hz: float
    pixel_clock_mhz: float
    source: str  # "base" or "cea"


@dataclass(frozen=True)
class ParsedEdid:
    valid_header: bool
    checksums_ok: bool
    manufacturer: str
    edid_version: str
    monitor_name: str
    width_cm: int
    height_cm: int
    extension_count: int
    modes: list[ParsedMode]


def _parse_dtd(raw: bytes, source: str) -> ParsedMode | None:
    pclk_10khz = struct.unpack_from("<H", raw, 0)[0]
    if pclk_10khz == 0:
        return None
    h_active = raw[2] | ((raw[4] & 0xF0) << 4)
    h_blank = raw[3] | ((raw[4] & 0x0F) << 8)
    v_active = raw[5] | ((raw[7] & 0xF0) << 4)
    v_blank = raw[6] | ((raw[7] & 0x0F) << 8)
    h_total = h_active + h_blank
    v_total = v_active + v_blank
    if h_total == 0 or v_total == 0:
        return None
    refresh = (pclk_10khz * 10_000.0) / (h_total * v_total)
    return ParsedMode(
        width=h_active,
        height=v_active,
        refresh_hz=round(refresh, 2),
        pixel_clock_mhz=pclk_10khz / 100.0,
        source=source,
    )


def parse_edid(data: bytes) -> ParsedEdid:
    """Parse and validate a raw 128-byte or 256+ byte EDID binary."""
    if len(data) < 128 or len(data) % 128 != 0:
        raise ValueError(f"EDID size must be a positive multiple of 128 bytes, got {len(data)}")

    valid_header = data[0:8] == EDID_HEADER
    num_blocks = len(data) // 128
    checksums_ok = all(sum(data[i * 128 : (i + 1) * 128]) % 256 == 0 for i in range(num_blocks))
    manufacturer = _decode_manufacturer_id(data[8:10])
    edid_version = f"{data[18]}.{data[19]}"
    width_cm = data[21]
    height_cm = data[22]
    ext_count = data[126]

    monitor_name = ""
    modes: list[ParsedMode] = []

    for idx in range(4):
        desc = data[54 + idx * 18 : 72 + idx * 18]
        if desc[0:2] != b"\x00\x00":
            parsed = _parse_dtd(desc, "base")
            if parsed:
                modes.append(parsed)
        elif desc[3] == 0xFC:
            monitor_name = desc[5:18].decode("ascii", errors="replace").split("\n", 1)[0].strip()

    # Parse CEA-861 extension blocks if present
    for blk_idx in range(1, num_blocks):
        blk = data[blk_idx * 128 : (blk_idx + 1) * 128]
        if blk[0] == 0x02:  # CEA-861
            dtd_offset = blk[2]
            if 4 <= dtd_offset <= 127:
                pos = dtd_offset
                while pos + 18 <= 127:
                    desc = blk[pos : pos + 18]
                    if desc[0:2] == b"\x00\x00":
                        break
                    parsed = _parse_dtd(desc, "cea")
                    if parsed:
                        modes.append(parsed)
                    pos += 18

    return ParsedEdid(
        valid_header=valid_header,
        checksums_ok=checksums_ok,
        manufacturer=manufacturer,
        edid_version=edid_version,
        monitor_name=monitor_name,
        width_cm=width_cm,
        height_cm=height_cm,
        extension_count=ext_count,
        modes=modes,
    )
