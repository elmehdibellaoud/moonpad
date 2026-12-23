"""Pure-Python EDID 1.4 + CEA-861 (HDR10/BT.2020) + DisplayID 1.3 generator and inspector.

Generates spec-compliant 128-byte, 256-byte, or 384-byte EDID binaries with VESA
CVT-RB (Coordinated Video Timings - Reduced Blanking) timings so Linux DRM
connectors accept arbitrary tablet/iPad aspect ratios, 120Hz+ high-bandwidth
modes (>655.35 MHz via DisplayID 1.3 Type I), and 10-bit HDR10 metadata without
needing physical dummy plugs or hand-crafted hex blobs.
"""

from __future__ import annotations

import base64
import math
import struct
from dataclasses import dataclass

EDID_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"
MAX_DTD_PIXEL_CLOCK_10KHZ = 65535  # 655.35 MHz limit in EDID 1.4 DTD
MAX_DTD_DIMENSION = 4095  # 12-bit limit in EDID 1.4 DTD
MAX_DISPLAYID_PIXEL_CLOCK_10KHZ = 0xFFFFFF  # 24-bit limit (~167.7 GHz)


@dataclass(frozen=True)
class DisplayMode:
    """A single display timing mode."""

    width: int
    height: int
    refresh_hz: int = 60

    def __post_init__(self) -> None:
        if not (320 <= self.width <= 7680):
            raise ValueError(f"Width must be between 320 and 7680, got {self.width}")
        if not (240 <= self.height <= 4320):
            raise ValueError(f"Height must be between 240 and 4320, got {self.height}")
        if not (24 <= self.refresh_hz <= 240):
            raise ValueError(f"Refresh rate must be between 24 and 240 Hz, got {self.refresh_hz}")

    @property
    def label(self) -> str:
        return f"{self.width}x{self.height}@{self.refresh_hz}"


@dataclass(frozen=True)
class CvtTiming:
    """Computed CVT-RB timing parameters for EDID DTD or DisplayID Type I descriptors."""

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

    @property
    def fits_edid14_dtd(self) -> bool:
        return (
            1 <= self.pixel_clock_10khz <= MAX_DTD_PIXEL_CLOCK_10KHZ
            and self.h_active <= MAX_DTD_DIMENSION
            and self.h_blank <= MAX_DTD_DIMENSION
            and self.v_active <= MAX_DTD_DIMENSION
            and self.v_blank <= MAX_DTD_DIMENSION
        )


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


def compute_cvt_rb(mode: DisplayMode, *, allow_high_clock: bool = False) -> CvtTiming:
    """Compute VESA CVT Reduced Blanking v1 timings for a DisplayMode.

    When `allow_high_clock` is False (default), enforces the EDID 1.4 DTD limit
    of 655.35 MHz / 4095px. Set `allow_high_clock=True` to compute timings for
    DisplayID 1.3 Type I blocks (which support >655.35 MHz and 4K/5K/8K).
    """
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

    if not allow_high_clock and (
        v_blank > MAX_DTD_DIMENSION
        or h_blank > MAX_DTD_DIMENSION
        or h_active > MAX_DTD_DIMENSION
        or v_active > MAX_DTD_DIMENSION
    ):
        raise ValueError(f"Mode {mode.label} exceeds EDID 1.4 12-bit dimension/blanking limits")

    h_total = h_active + h_blank
    v_total = v_active + v_blank

    # Exact pixel clock rounded to 10 kHz units
    pixel_clock_10khz = round((h_total * v_total * refresh) / 10_000.0)
    if not allow_high_clock and not (1 <= pixel_clock_10khz <= MAX_DTD_PIXEL_CLOCK_10KHZ):
        mhz = pixel_clock_10khz / 100.0
        raise ValueError(
            f"Mode {mode.label} requires {mhz:.1f} MHz pixel clock, "
            f"exceeding the EDID 1.4 DTD limit of 655.35 MHz. "
            f"Try a lower refresh rate or scaled resolution."
        )
    if not (1 <= pixel_clock_10khz <= MAX_DISPLAYID_PIXEL_CLOCK_10KHZ):
        raise ValueError(f"Mode {mode.label} exceeds DisplayID 24-bit pixel clock limits")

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


def _encode_displayid_type1_timing(timing: CvtTiming, *, preferred: bool = False) -> bytes:
    """Encode a CvtTiming into a 20-byte DisplayID 1.3 Type I Detailed Timing Descriptor."""
    b = bytearray(20)
    # 24-bit pixel clock in 10 kHz units, minus 1 (DisplayID 1.3 spec)
    pclk_raw = max(0, timing.pixel_clock_10khz - 1)
    b[0] = pclk_raw & 0xFF
    b[1] = (pclk_raw >> 8) & 0xFF
    b[2] = (pclk_raw >> 16) & 0xFF

    # Flags: bit 7 = preferred timing, bits 0..2 = aspect ratio (0 = undefined)
    b[3] = 0x80 if preferred else 0x00

    # All horizontal/vertical parameters are stored as (value - 1) in 16-bit LE
    struct.pack_into("<H", b, 4, timing.h_active - 1)
    struct.pack_into("<H", b, 6, timing.h_blank - 1)
    # H front porch (bits 0..14) + bit 15 = H sync polarity (+Hsync = 1)
    struct.pack_into("<H", b, 8, ((timing.h_front_porch - 1) & 0x7FFF) | 0x8000)
    struct.pack_into("<H", b, 10, timing.h_sync_width - 1)

    struct.pack_into("<H", b, 12, timing.v_active - 1)
    struct.pack_into("<H", b, 14, timing.v_blank - 1)
    # V front porch (bits 0..14) + bit 15 = V sync polarity (-Vsync = 0)
    struct.pack_into("<H", b, 16, (timing.v_front_porch - 1) & 0x7FFF)
    struct.pack_into("<H", b, 18, timing.v_sync_width - 1)
    return bytes(b)


def _build_displayid_extension(timings: list[CvtTiming], *, mark_first_preferred: bool = True) -> bytes:
    """Build a 128-byte EDID DisplayID 1.3 extension block (tag 0x70) with Type I timings.

    Fits up to 5 x 20-byte Type I timing descriptors in a single 128-byte block.
    """
    selected = timings[:5]
    descriptors = b"".join(
        _encode_displayid_type1_timing(t, preferred=(mark_first_preferred and i == 0))
        for i, t in enumerate(selected)
    )
    # Type I Timing Data Block: tag=0x03, rev=0x00, len=len(descriptors)
    data_block = bytes([0x03, 0x00, len(descriptors)]) + descriptors
    payload_len = len(data_block)

    block = bytearray(128)
    block[0] = 0x70  # EDID DisplayID Extension Tag
    # DisplayID Section Header (starts at byte 1):
    block[1] = 0x12  # DisplayID v1.2 / v1.3 structure version
    block[2] = payload_len  # Section byte count (excluding 5-byte header + checksum)
    block[3] = 0x03  # Product type: Standalone display device
    block[4] = 0x00  # Extension count within DisplayID
    block[5 : 5 + payload_len] = data_block

    # DisplayID section checksum covers bytes 1..(5 + payload_len - 1)
    did_csum_idx = 5 + payload_len
    block[did_csum_idx] = (-sum(block[1:did_csum_idx])) & 0xFF
    return _with_checksum(block)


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


def _build_cea_extension(extra_dtds: list[bytes], *, hdr: bool = False) -> bytes:
    """Build a 128-byte CEA-861 Rev 3 extension block with HDMI VSDB, optional HDR10/BT.2020, and extra DTDs."""
    block = bytearray(128)
    block[0] = 0x02  # CEA-861 tag
    block[1] = 0x03  # Revision 3

    data_blocks = bytearray()
    # Minimal HDMI 1.4 Vendor-Specific Data Block (IEEE 00-0C-03, phys addr 1.0.0.0)
    # Tag 3 (Vendor Specific), length 5 -> 6 bytes
    data_blocks.extend(bytes([0x65, 0x03, 0x0C, 0x00, 0x10, 0x00]))

    if hdr:
        # Colorimetry Data Block: Extended tag (7), length 3, ext tag 0x05
        # Flags: BT.2020_cYCC | BT.2020_YCC | BT.2020_RGB (0xE0), metadata 0x00
        data_blocks.extend(bytes([0xE3, 0x05, 0xE0, 0x00]))
        # HDR Static Metadata Data Block: Extended tag (7), length 6, ext tag 0x06
        # EOTF: SDR (bit 0) + SMPTE ST 2084 PQ (bit 2) + HLG (bit 3) = 0x0D
        # Static Metadata Type 1 supported = 0x01
        # Max luminance ~1000 nits (0x92), Max frame-avg ~600 nits (0x7B), Min ~0.005 nits (0x10)
        data_blocks.extend(bytes([0xE6, 0x06, 0x0D, 0x01, 0x92, 0x7B, 0x10]))

    dtd_start = 4 + len(data_blocks)
    block[2] = dtd_start
    block[3] = min(len(extra_dtds), 0x0F)
    block[4:dtd_start] = data_blocks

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
    hdr: bool = False,
) -> bytes:
    """Generate a valid 128-byte, 256-byte, or 384-byte EDID binary.

    - Up to 2 standard modes fit in the 128-byte base EDID block.
    - Additional standard modes or HDR10/BT.2020 metadata add a 128-byte CEA-861 block.
    - High-bandwidth modes (>655.35 MHz pixel clock or >4095px, e.g. 2752x2064@120Hz
      or 3840x2160@120Hz) automatically add a 128-byte DisplayID 1.3 Type I block.
    """
    if not modes:
        raise ValueError("At least one DisplayMode is required")
    if len(modes) > 7:
        raise ValueError("At most 7 modes are supported per EDID")

    timings = [compute_cvt_rb(m, allow_high_clock=True) for m in modes]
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

    std_timings = [t for t in timings if t.fits_edid14_dtd]
    high_timings = [t for t in timings if not t.fits_edid14_dtd]

    # Ensure base EDID DTD 1 always has a valid timing even if every requested mode is >655.35 MHz
    fallback_base_timing: CvtTiming | None = None
    if not std_timings:
        fb_w = min(preferred.width, 2560)
        fb_h = min(preferred.height, round(fb_w * preferred.height / preferred.width))
        fb_w = max(640, fb_w - (fb_w % 2))
        fb_h = max(480, fb_h - (fb_h % 2))
        fallback_base_timing = compute_cvt_rb(DisplayMode(fb_w, fb_h, 60))
        std_timings = [fallback_base_timing]

    dtds = [_encode_dtd(t, width_mm, height_mm) for t in std_timings]
    base_dtds = dtds[:2]
    extra_dtds = dtds[2:]

    extensions: list[bytes] = []
    if extra_dtds or hdr:
        extensions.append(_build_cea_extension(extra_dtds, hdr=hdr))
    if high_timings:
        extensions.append(
            _build_displayid_extension(
                high_timings,
                mark_first_preferred=(not timings[0].fits_edid14_dtd),
            )
        )

    base = bytearray(128)
    base[0:8] = EDID_HEADER
    base[8:10] = _encode_manufacturer_id(manufacturer)
    struct.pack_into("<H", base, 10, product_code & 0xFFFF)
    struct.pack_into("<I", base, 12, 0x00000001)  # Serial number
    base[16] = 1  # Week 1
    base[17] = 36  # Year 2026 (1990 + 36)
    base[18] = 1  # EDID version 1
    base[19] = 4  # EDID revision 4

    # Basic display parameters: Digital, 10-bit (HDR) or 8-bit color, DisplayPort/HDMI interface
    base[20] = 0xB5 if hdr else 0xA5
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

    base[126] = len(extensions)
    edid_bytes = _with_checksum(base)
    for ext in extensions:
        edid_bytes += ext

    return edid_bytes


def edid_to_base64(edid: bytes) -> str:
    return base64.b64encode(edid).decode("ascii")


@dataclass(frozen=True)
class ParsedMode:
    width: int
    height: int
    refresh_hz: float
    pixel_clock_mhz: float
    source: str  # "base" | "cea" | "displayid"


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
    hdr_capable: bool = False
    color_depth_bits: int = 8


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


def _parse_displayid_block(blk: bytes) -> tuple[bool, list[ParsedMode], list[ParsedMode]]:
    """Parse DisplayID 1.3 extension block (tag 0x70) and verify its internal checksum.

    Returns `(checksum_ok, preferred_modes, other_modes)`.
    """
    payload_len = blk[2]
    csum_idx = 5 + payload_len
    if csum_idx >= 127:
        return False, [], []
    did_checksum_ok = (sum(blk[1 : csum_idx + 1]) % 256) == 0

    preferred: list[ParsedMode] = []
    other: list[ParsedMode] = []
    pos = 5
    while pos + 3 <= csum_idx:
        db_tag = blk[pos]
        db_len = blk[pos + 2]
        db_start = pos + 3
        db_end = db_start + db_len
        if db_end > csum_idx:
            break
        if db_tag == 0x03:  # Type I Detailed Timing Data Block
            tpos = db_start
            while tpos + 20 <= db_end:
                d = blk[tpos : tpos + 20]
                pclk_10khz = (d[0] | (d[1] << 8) | (d[2] << 16)) + 1
                is_pref = bool(d[3] & 0x80)
                h_active = struct.unpack_from("<H", d, 4)[0] + 1
                h_blank = struct.unpack_from("<H", d, 6)[0] + 1
                v_active = struct.unpack_from("<H", d, 12)[0] + 1
                v_blank = struct.unpack_from("<H", d, 14)[0] + 1
                h_total = h_active + h_blank
                v_total = v_active + v_blank
                if h_total > 0 and v_total > 0:
                    refresh = (pclk_10khz * 10_000.0) / (h_total * v_total)
                    pm = ParsedMode(
                        width=h_active,
                        height=v_active,
                        refresh_hz=round(refresh, 2),
                        pixel_clock_mhz=pclk_10khz / 100.0,
                        source="displayid",
                    )
                    (preferred if is_pref else other).append(pm)
                tpos += 20
        pos = db_end

    return did_checksum_ok, preferred, other


def _cea_has_hdr_metadata(blk: bytes) -> bool:
    """Detect CEA-861 Extended Tag 0x06 (HDR Static Metadata Data Block)."""
    dtd_offset = blk[2]
    if dtd_offset <= 4 or dtd_offset > 127:
        return False
    pos = 4
    while pos < dtd_offset:
        header = blk[pos]
        tag = (header >> 5) & 0x07
        length = header & 0x1F
        if pos + 1 + length > dtd_offset:
            break
        if tag == 7 and length >= 2 and blk[pos + 1] == 0x06:
            return True
        pos += 1 + length
    return False


def _decode_color_depth(byte20: int) -> int:
    if not (byte20 & 0x80):
        return 8
    bits_code = (byte20 >> 4) & 0x07
    return {1: 6, 2: 8, 3: 10, 4: 12, 5: 14, 6: 16}.get(bits_code, 8)


def parse_edid(data: bytes) -> ParsedEdid:
    """Parse and validate a raw 128-byte, 256-byte, or 384+ byte EDID binary."""
    if len(data) < 128 or len(data) % 128 != 0:
        raise ValueError(f"EDID size must be a positive multiple of 128 bytes, got {len(data)}")

    valid_header = data[0:8] == EDID_HEADER
    num_blocks = len(data) // 128
    checksums_ok = all(sum(data[i * 128 : (i + 1) * 128]) % 256 == 0 for i in range(num_blocks))
    manufacturer = _decode_manufacturer_id(data[8:10])
    edid_version = f"{data[18]}.{data[19]}"
    color_depth = _decode_color_depth(data[20])
    width_cm = data[21]
    height_cm = data[22]
    ext_count = data[126]

    monitor_name = ""
    modes: list[ParsedMode] = []
    hdr_capable = False

    for idx in range(4):
        desc = data[54 + idx * 18 : 72 + idx * 18]
        if desc[0:2] != b"\x00\x00":
            parsed = _parse_dtd(desc, "base")
            if parsed:
                modes.append(parsed)
        elif desc[3] == 0xFC:
            monitor_name = desc[5:18].decode("ascii", errors="replace").split("\n", 1)[0].strip()

    # Parse CEA-861 and DisplayID extension blocks if present
    for blk_idx in range(1, num_blocks):
        blk = data[blk_idx * 128 : (blk_idx + 1) * 128]
        if blk[0] == 0x02:  # CEA-861
            if _cea_has_hdr_metadata(blk):
                hdr_capable = True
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
        elif blk[0] == 0x70:  # DisplayID 1.3
            did_ok, did_pref, did_other = _parse_displayid_block(blk)
            checksums_ok = checksums_ok and did_ok
            if did_pref:
                modes = did_pref + modes
            modes.extend(did_other)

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
        hdr_capable=hdr_capable,
        color_depth_bits=color_depth,
    )
