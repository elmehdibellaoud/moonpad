"""Tests for pure-Python EDID 1.4 + CEA-861 generator and parser."""

import base64
import unittest

from moonpad.edid import DisplayMode, compute_cvt_rb, generate_edid, parse_edid
from moonpad.presets import list_presets


class TestEdidGenerator(unittest.TestCase):
    def test_single_mode_128_bytes_roundtrip(self) -> None:
        raw = generate_edid([DisplayMode(2048, 1536, 60)], name="iPad Test")
        self.assertEqual(len(raw), 128)
        parsed = parse_edid(raw)
        self.assertTrue(parsed.valid_header)
        self.assertTrue(parsed.checksums_ok)
        self.assertEqual(parsed.manufacturer, "MPD")
        self.assertEqual(parsed.edid_version, "1.4")
        self.assertEqual(parsed.monitor_name, "iPad Test")
        self.assertEqual(parsed.extension_count, 0)
        self.assertEqual(len(parsed.modes), 1)
        m = parsed.modes[0]
        self.assertEqual((m.width, m.height), (2048, 1536))
        self.assertAlmostEqual(m.refresh_hz, 60.0, delta=0.15)
        self.assertEqual(m.source, "base")

    def test_multi_mode_256_bytes_with_cea_extension(self) -> None:
        modes = [
            DisplayMode(2048, 1536, 60),
            DisplayMode(2752, 2064, 60),
            DisplayMode(1376, 1032, 120),
            DisplayMode(1376, 1032, 60),
        ]
        raw = generate_edid(modes, name="iPad Pro 13")
        self.assertEqual(len(raw), 256)
        parsed = parse_edid(raw)
        self.assertTrue(parsed.valid_header)
        self.assertTrue(parsed.checksums_ok)
        self.assertEqual(parsed.extension_count, 1)
        self.assertEqual(len(parsed.modes), 4)
        for expected, got in zip(modes, parsed.modes):
            self.assertEqual((got.width, got.height), (expected.width, expected.height))
            self.assertAlmostEqual(got.refresh_hz, expected.refresh_hz, delta=0.2)

    def test_all_builtin_presets_produce_valid_edids(self) -> None:
        for preset in list_presets():
            with self.subTest(preset=preset.id):
                raw = preset.build_edid()
                self.assertIn(len(raw), (128, 256, 384))
                parsed = parse_edid(raw)
                self.assertTrue(parsed.valid_header)
                self.assertTrue(parsed.checksums_ok)
                self.assertEqual(len(parsed.modes), len(preset.modes))
                self.assertEqual(parsed.modes[0].width, preset.primary_mode.width)
                self.assertEqual(parsed.modes[0].height, preset.primary_mode.height)
                self.assertAlmostEqual(
                    parsed.modes[0].refresh_hz, preset.primary_mode.refresh_hz, delta=0.25
                )

    def test_displayid_high_clock_modes_roundtrip(self) -> None:
        raw = generate_edid(
            [DisplayMode(3840, 2160, 120), DisplayMode(3840, 2160, 60)],
            name="MoonPad 4K120",
        )
        self.assertEqual(len(raw), 256)
        parsed = parse_edid(raw)
        self.assertTrue(parsed.valid_header)
        self.assertTrue(parsed.checksums_ok)
        self.assertEqual(parsed.modes[0].source, "displayid")
        self.assertEqual((parsed.modes[0].width, parsed.modes[0].height), (3840, 2160))
        self.assertAlmostEqual(parsed.modes[0].refresh_hz, 120.0, delta=0.2)
        self.assertGreater(parsed.modes[0].pixel_clock_mhz, 655.35)

    def test_hdr10_10bit_edid_roundtrip(self) -> None:
        raw_hdr = generate_edid([DisplayMode(2752, 2064, 120)], name="OLED Pro", hdr=True)
        self.assertEqual(len(raw_hdr), 384)
        parsed_hdr = parse_edid(raw_hdr)
        self.assertTrue(parsed_hdr.valid_header)
        self.assertTrue(parsed_hdr.checksums_ok)
        self.assertTrue(parsed_hdr.hdr_capable)
        self.assertEqual(parsed_hdr.color_depth_bits, 10)
        self.assertEqual(parsed_hdr.modes[0].source, "displayid")
        self.assertEqual((parsed_hdr.modes[0].width, parsed_hdr.modes[0].height), (2752, 2064))

        raw_sdr = generate_edid([DisplayMode(2048, 1536, 60)], name="SDR", hdr=False)
        parsed_sdr = parse_edid(raw_sdr)
        self.assertFalse(parsed_sdr.hdr_capable)
        self.assertEqual(parsed_sdr.color_depth_bits, 8)

    def test_pixel_clock_limit_enforced(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            compute_cvt_rb(DisplayMode(3840, 2160, 120))
        self.assertIn("655.35 MHz", str(ctx.exception))

    def test_parse_reference_ipad_pro_edid(self) -> None:
        # Reference working EDID from ipad-display.sh
        ref_b64 = (
            "AP///////wAx2BMEAQAAAAEkAQSiGhR4Bu6Ro1RMmSYPUFQAAAABAQEBAQEBAQEBAQEBAQEB"
            "xFEAoIAALGAwIDQACMYQAAAaH29goJAINHAwIDQACMYQAAAaAAAA/QAyeB6WIgAKICAgICAg"
            "AAAA/ABpUGFkIFBybyAxMwogAeUCAwwAZwMMABAAAEQ7JmCgUAgeQDAgNAAIxhAAABqyTmCg"
            "UAg9QDAgNAAIxhAAABoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQQ=="
        )
        raw = base64.b64decode(ref_b64)
        parsed = parse_edid(raw)
        self.assertTrue(parsed.valid_header)
        self.assertTrue(parsed.checksums_ok)
        self.assertEqual(parsed.monitor_name, "iPad Pro 13")
        self.assertGreaterEqual(len(parsed.modes), 3)
        self.assertEqual((parsed.modes[0].width, parsed.modes[0].height), (2048, 1536))


if __name__ == "__main__":
    unittest.main()
