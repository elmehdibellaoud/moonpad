"""Tests for layout backends and Sunshine config / Sidecar app integration."""

import json
import tempfile
import unittest
from pathlib import Path

from moonpad.edid import DisplayMode
from moonpad.layout import (
    GnomeLayoutBackend,
    HyprlandLayoutBackend,
    KdeLayoutBackend,
    SwayLayoutBackend,
    WlrRandrLayoutBackend,
    X11LayoutBackend,
    drm_to_compositor_name,
)
from moonpad.sunshine import (
    has_moonpad_apps,
    read_sunshine_conf,
    remove_moonpad_apps,
    set_sunshine_keys,
    upsert_moonpad_apps,
)


class TestLayoutBackends(unittest.TestCase):
    def test_drm_to_compositor_name(self) -> None:
        self.assertEqual(drm_to_compositor_name("HDMI-A-1", ["eDP-1", "HDMI-1"]), "HDMI-1")
        self.assertEqual(drm_to_compositor_name("HDMI-A-1", ["eDP-1", "HDMI-A-1"]), "HDMI-A-1")
        self.assertEqual(drm_to_compositor_name("eDP-1", ["eDP-1"]), "eDP-1")

    def test_gnome_extend_only_restore(self) -> None:
        b = GnomeLayoutBackend()
        mode = DisplayMode(2048, 1536, 60)
        ext = b.extend_commands("eDP-1", "HDMI-1", "left", mode, scale=1.5)
        self.assertEqual(
            ext[0],
            [
                "gdctl",
                "set",
                "--logical-monitor",
                "--primary",
                "--monitor",
                "eDP-1",
                "--logical-monitor",
                "--left-of",
                "eDP-1",
                "--scale",
                "1.5",
                "--monitor",
                "HDMI-1",
            ],
        )
        only = b.only_commands("eDP-1", "HDMI-1", mode)
        self.assertIn("HDMI-1", only[0])
        self.assertNotIn("eDP-1", only[0])
        rest = b.restore_commands("eDP-1", "HDMI-1")
        self.assertEqual(
            rest[0],
            ["gdctl", "set", "--logical-monitor", "--primary", "--monitor", "eDP-1"],
        )

    def test_other_backends_build_valid_commands(self) -> None:
        mode = DisplayMode(2420, 1668, 120)
        for backend in (
            KdeLayoutBackend(),
            HyprlandLayoutBackend(),
            SwayLayoutBackend(),
            WlrRandrLayoutBackend(),
            X11LayoutBackend(),
        ):
            with self.subTest(backend=backend.name):
                ext = backend.extend_commands("eDP-1", "HDMI-1", "right", mode, scale=1.0)
                only = backend.only_commands("eDP-1", "HDMI-1", mode, scale=1.0)
                rest = backend.restore_commands("eDP-1", "HDMI-1")
                self.assertTrue(ext and only and rest)


class TestSunshineIntegration(unittest.TestCase):
    def test_sunshine_conf_update_preserves_other_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "sunshine.conf"
            conf.write_text("# comment\ncapture = kms\noutput_name = eDP-1\n", encoding="utf-8")
            set_sunshine_keys(conf, {"output_name": "HDMI-A-1", "encoder": "vaapi"})
            text = conf.read_text(encoding="utf-8")
            self.assertIn("# comment", text)
            parsed = read_sunshine_conf(conf)
            self.assertEqual(parsed["capture"], "kms")
            self.assertEqual(parsed["output_name"], "HDMI-A-1")
            self.assertEqual(parsed["encoder"], "vaapi")

    def test_apps_json_upsert_idempotent_and_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp) / "apps.json"
            apps.write_text(
                json.dumps({"apps": [{"name": "Desktop", "image-path": "desktop.png"}]}),
                encoding="utf-8",
            )
            upsert_moonpad_apps(apps, moonpad_bin="/usr/bin/moonpad", preset="ipad-pro-13", position="left")
            self.assertTrue(has_moonpad_apps(apps))
            # Upsert again with new preset — should update without duplicating
            upsert_moonpad_apps(apps, moonpad_bin="/usr/bin/moonpad", preset="ipad-pro-11", position="right")
            data = json.loads(apps.read_text(encoding="utf-8"))
            names = [a["name"] for a in data["apps"]]
            self.assertEqual(names, ["Desktop", "MoonPad Extended", "MoonPad Tablet Only"])
            ext_app = data["apps"][1]
            self.assertIn("ipad-pro-11", ext_app["prep-cmd"][0]["do"])
            self.assertIn("hook stop", ext_app["prep-cmd"][0]["undo"])

            self.assertTrue(remove_moonpad_apps(apps))
            self.assertFalse(has_moonpad_apps(apps))
            after = json.loads(apps.read_text(encoding="utf-8"))
            self.assertEqual([a["name"] for a in after["apps"]], ["Desktop"])


if __name__ == "__main__":
    unittest.main()
