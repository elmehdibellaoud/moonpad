"""Tests for tablet presets and custom resolution parser."""

import unittest

from moonpad.presets import PRESETS, resolve_client_preset, resolve_preset


class TestPresets(unittest.TestCase):
    def test_resolve_named_preset_case_insensitive(self) -> None:
        p = resolve_preset("IPAD-PRO-13")
        self.assertEqual(p.id, "ipad-pro-13")
        self.assertEqual((p.primary_mode.width, p.primary_mode.height), (2048, 1536))

    def test_resolve_custom_spec_default_60hz(self) -> None:
        p = resolve_preset("2388x1668")
        self.assertEqual(p.id, "2388x1668@60")
        self.assertEqual(len(p.modes), 1)
        self.assertEqual(p.primary_mode.refresh_hz, 60)

    def test_resolve_custom_spec_120hz_adds_60hz_fallback(self) -> None:
        p = resolve_preset("1920x1200@120")
        self.assertEqual(p.id, "1920x1200@120")
        self.assertEqual(len(p.modes), 2)
        self.assertEqual(p.modes[0].refresh_hz, 120)
        self.assertEqual(p.modes[1].refresh_hz, 60)

    def test_unknown_preset_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_preset("nonexistent-tablet")

    def test_presets_not_empty(self) -> None:
        self.assertGreaterEqual(len(PRESETS), 9)

    def test_resolve_client_preset_from_sunshine_env(self) -> None:
        env = {
            "SUNSHINE_CLIENT_WIDTH": "2420",
            "SUNSHINE_CLIENT_HEIGHT": "1668",
            "SUNSHINE_CLIENT_FPS": "120",
            "SUNSHINE_CLIENT_HDR": "true",
        }
        preset, hdr = resolve_client_preset(env=env)
        self.assertTrue(hdr)
        self.assertEqual((preset.primary_mode.width, preset.primary_mode.height), (2420, 1668))
        self.assertEqual(preset.primary_mode.refresh_hz, 120)
        self.assertEqual(len(preset.modes), 2)
        self.assertEqual(preset.modes[1].refresh_hz, 60)

        # Fallback when env vars are absent
        fb_preset, fb_hdr = resolve_client_preset(env={}, fallback="ipad-mini")
        self.assertFalse(fb_hdr)
        self.assertEqual(fb_preset.id, "ipad-mini")

        # resolve_preset('auto') uses SUNSHINE_CLIENT_*
        auto_p = resolve_preset("auto", env=env)
        self.assertEqual(auto_p.primary_mode.width, 2420)


if __name__ == "__main__":
    unittest.main()
