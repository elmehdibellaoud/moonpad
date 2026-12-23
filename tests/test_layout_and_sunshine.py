"""Tests for layout backends, snapshot restore, and Sunshine integration."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moonpad.edid import DisplayMode
from moonpad.layout import (
    GnomeLayoutBackend,
    HyprlandLayoutBackend,
    KdeLayoutBackend,
    OutputGeometry,
    SwayLayoutBackend,
    WlrRandrLayoutBackend,
    X11LayoutBackend,
    drm_to_compositor_name,
    match_mode_id,
    parse_gdctl_show,
    parse_kscreen_outputs,
    parse_sway_outputs,
    parse_xrandr_query,
)
from moonpad.sunshine import (
    configure_gnome_cursor_fix,
    has_moonpad_apps,
    read_sunshine_conf,
    remove_moonpad_apps,
    restart_sunshine,
    set_sunshine_keys,
    upsert_moonpad_apps,
)

SAMPLE_GDCTL_SHOW = """
Monitors:
├──Monitor eDP-1 (Built-in display)
│  ├──Modes:
│  │  ├──2560x1600@60.000 (current, preferred)
│  │  └──1920x1200@60.000
│  └──Vendor: BOE
├──Monitor DP-1 (Dell U2723QE)
│  ├──Modes:
│  │  └──3840x2160@60.000 (current, preferred)
│  └──Vendor: DEL
└──Monitor HDMI-1 (iPad Pro 13)
   └──Modes:
      ├──2048x1536@60.004 (preferred)
      └──2048x1536@119.998
Logical monitors:
├──Logical monitor #1
│  ├──Position: (0, 0)
│  ├──Scale: 1.5
│  ├──Transform: normal
│  ├──Primary: yes
│  └──Monitors: (1)
│     └──eDP-1 (Built-in display)
└──Logical monitor #2
   ├──Position: (1707, 0)
   ├──Scale: 2.0
   ├──Transform: 90
   ├──Primary: no
   └──Monitors: (1)
      └──DP-1 (Dell U2723QE)
""".strip()

SAMPLE_KSCREEN_OUTPUT = (
    "\x1b[01;32mOutput: 1 eDP-1\x1b[0;0m\n"
    "        enabled\n"
    "        connected\n"
    "        priority 1\n"
    "        Geometry: 0,0 1707x1067\n"
    "        Scale: 1.5\n"
    "        Modes:  0:2560x1600@60*!  1:1920x1200@60\n"
    "Output: 2 DP-1\n"
    "        enabled\n"
    "        connected\n"
    "        priority 2\n"
    "        Geometry: 1707,0 1920x1080\n"
    "        Scale: 1\n"
    "        Modes:  0:1920x1080@60*!\n"
)


class TestLayoutBackends(unittest.TestCase):
    def test_drm_to_compositor_name(self) -> None:
        self.assertEqual(drm_to_compositor_name("HDMI-A-1", ["eDP-1", "HDMI-1"]), "HDMI-1")
        self.assertEqual(drm_to_compositor_name("HDMI-A-1", ["eDP-1", "HDMI-A-1"]), "HDMI-A-1")
        self.assertEqual(drm_to_compositor_name("eDP-1", ["eDP-1"]), "eDP-1")
        # Must NOT alias HDMI-A-2 onto a different existing HDMI-1 port
        self.assertEqual(drm_to_compositor_name("HDMI-A-2", ["eDP-1", "HDMI-1"]), "HDMI-2")
        # Reverse mapping when compositor exposes HDMI-A-1
        self.assertEqual(drm_to_compositor_name("HDMI-1", ["eDP-1", "HDMI-A-1"]), "HDMI-A-1")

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

    def test_gnome_gdctl_parse_mode_match_and_snapshot_restore(self) -> None:
        parsed = parse_gdctl_show(SAMPLE_GDCTL_SHOW)
        self.assertIn("eDP-1", parsed["monitors"])
        self.assertEqual(parsed["monitors"]["eDP-1"]["current_mode"], "2560x1600@60.000")
        self.assertEqual(len(parsed["logical_monitors"]), 2)
        self.assertEqual(parsed["logical_monitors"][0]["scale"], 1.5)
        self.assertTrue(parsed["logical_monitors"][0]["primary"])
        self.assertEqual(parsed["logical_monitors"][1]["transform"], "90")

        hdmi_modes = parsed["monitors"]["HDMI-1"]["modes"]
        self.assertEqual(match_mode_id(hdmi_modes, DisplayMode(2048, 1536, 60)), "2048x1536@60.004")
        self.assertEqual(
            match_mode_id(hdmi_modes, DisplayMode(2048, 1536, 120)), "2048x1536@119.998"
        )
        self.assertIsNone(match_mode_id(hdmi_modes, DisplayMode(1920, 1080, 60)))

        b = GnomeLayoutBackend()
        with mock.patch.object(b, "_query_gdctl", return_value=parsed):
            snap = b.capture_snapshot(exclude_output="HDMI-1")
        rest = b.restore_commands("eDP-1", "HDMI-1", snapshot=snap)
        cmd = rest[0]
        self.assertIn("eDP-1", cmd)
        self.assertIn("DP-1", cmd)
        self.assertNotIn("HDMI-1", cmd)
        self.assertIn("1.5", cmd)
        self.assertIn("2560x1600@60.000", cmd)
        self.assertIn("3840x2160@60.000", cmd)
        self.assertIn("90", cmd)

        ext = b.extend_commands(
            "eDP-1",
            "HDMI-1",
            "right",
            DisplayMode(2048, 1536, 120),
            scale=1.0,
            mode_id="2048x1536@119.998",
            primary_scale=1.5,
        )
        self.assertIn("--mode", ext[0])
        self.assertIn("2048x1536@119.998", ext[0])
        self.assertIn("1.5", ext[0])

    def test_kde_dynamic_geometry_and_snapshot_restore(self) -> None:
        outputs = parse_kscreen_outputs(SAMPLE_KSCREEN_OUTPUT)
        self.assertEqual(len(outputs), 2)
        self.assertEqual(outputs[0]["name"], "eDP-1")
        self.assertEqual((outputs[0]["width"], outputs[0]["height"]), (1707, 1067))
        self.assertEqual(outputs[0]["scale"], 1.5)
        self.assertEqual(outputs[0]["current_mode"], "2560x1600@60")

        b = KdeLayoutBackend()
        geom = OutputGeometry("eDP-1", x=0, y=0, width=1707, height=1067, scale=1.5)
        mode = DisplayMode(2048, 1536, 60)

        ext_right = b.extend_commands("eDP-1", "HDMI-1", "right", mode, scale=1.0, primary_geometry=geom)
        self.assertIn("output.HDMI-1.position.1707,0", ext_right[0])

        ext_below = b.extend_commands("eDP-1", "HDMI-1", "below", mode, scale=1.0, primary_geometry=geom)
        self.assertIn("output.HDMI-1.position.0,1067", ext_below[0])

        # Scaled virtual monitor (2048 / 2.0 = 1024 logical width) placed left of primary
        ext_left = b.extend_commands("eDP-1", "HDMI-1", "left", mode, scale=2.0, primary_geometry=geom)
        self.assertIn("output.HDMI-1.position.-1024,0", ext_left[0])

        with mock.patch.object(b, "_query_outputs", return_value=outputs):
            snap = b.capture_snapshot(exclude_output="HDMI-1")
        rest = b.restore_commands("eDP-1", "HDMI-1", snapshot=snap)[0]
        self.assertIn("output.eDP-1.mode.2560x1600@60", rest)
        self.assertIn("output.eDP-1.scale.1.5", rest)
        self.assertIn("output.DP-1.enable", rest)
        self.assertIn("output.HDMI-1.disable", rest)

    def test_sway_dynamic_geometry_and_snapshot_restore(self) -> None:
        raw = json.dumps(
            [
                {
                    "name": "eDP-1",
                    "active": True,
                    "scale": 1.5,
                    "rect": {"x": 0, "y": 0, "width": 1707, "height": 1067},
                    "current_mode": {"width": 2560, "height": 1600, "refresh": 60000},
                },
                {
                    "name": "DP-1",
                    "active": True,
                    "scale": 1.0,
                    "rect": {"x": 1707, "y": 0, "width": 1920, "height": 1080},
                    "current_mode": {"width": 1920, "height": 1080, "refresh": 60000},
                },
            ]
        )
        outputs = parse_sway_outputs(raw)
        self.assertEqual(len(outputs), 2)
        self.assertEqual(outputs[0]["mode"], "2560x1600@60.000Hz")

        b = SwayLayoutBackend()
        geom = OutputGeometry("eDP-1", 0, 0, 1707, 1067, 1.5)
        ext = b.extend_commands("eDP-1", "HEADLESS-1", "right", DisplayMode(2048, 1536, 60), scale=1.0, primary_geometry=geom)
        self.assertEqual(ext[0][-3:], ["pos", "1707", "0"])

        with mock.patch.object(b, "_query_outputs", return_value=outputs):
            snap = b.capture_snapshot(exclude_output="HEADLESS-1")
        rest = b.restore_commands("eDP-1", "HEADLESS-1", snapshot=snap)
        self.assertEqual(len(rest), 3)  # eDP-1, DP-1, disable HEADLESS-1
        self.assertIn("2560x1600@60.000Hz", rest[0])
        self.assertIn("1.5", rest[0])
        self.assertIn("DP-1", rest[1])

    def test_hyprland_snapshot_restore_preserves_scale(self) -> None:
        b = HyprlandLayoutBackend()
        snap = {
            "backend": "hyprland",
            "monitors": [
                {
                    "name": "eDP-1",
                    "width": 2880,
                    "height": 1800,
                    "refresh": 120.0,
                    "x": 0,
                    "y": 0,
                    "scale": 1.5,
                    "transform": 0,
                }
            ],
        }
        rest = b.restore_commands("eDP-1", "MOONPAD-1", snapshot=snap)
        self.assertEqual(
            rest[0],
            ["hyprctl", "keyword", "monitor", "eDP-1,2880x1800@120.00,0x0,1.5"],
        )
        self.assertEqual(rest[1], ["hyprctl", "keyword", "monitor", "MOONPAD-1,disable"])

    def test_x11_parse_and_snapshot_restore(self) -> None:
        sample = (
            "Screen 0: minimum 320 x 200, current 4480 x 1440, maximum 16384 x 16384\n"
            "eDP-1 connected primary 1920x1080+0+0 (normal left inverted right)\n"
            "DP-1 connected 2560x1440+1920+0 (normal left inverted right)\n"
            "HDMI-1 disconnected (normal left inverted right)\n"
        )
        parsed = parse_xrandr_query(sample)
        self.assertEqual(len(parsed), 3)
        self.assertTrue(parsed[0]["primary"])
        self.assertEqual((parsed[1]["width"], parsed[1]["x"]), (2560, 1920))

        b = X11LayoutBackend()
        with mock.patch.object(b, "_query_xrandr", return_value=parsed):
            snap = b.capture_snapshot(exclude_output="HDMI-1")
        rest = b.restore_commands("eDP-1", "HDMI-1", snapshot=snap)[0]
        self.assertIn("eDP-1", rest)
        self.assertIn("DP-1", rest)
        self.assertIn("1920x0", rest)
        self.assertIn("--off", rest)

    def test_wait_for_output_polls_until_ready(self) -> None:
        b = GnomeLayoutBackend()
        calls = [["eDP-1"], ["eDP-1"], ["eDP-1", "HDMI-1"]]
        with mock.patch.object(b, "list_outputs", side_effect=calls):
            self.assertTrue(b.wait_for_output("HDMI-A-1", timeout=1.0, interval=0.01))

        with mock.patch.object(b, "list_outputs", return_value=["eDP-1"]):
            self.assertFalse(b.wait_for_output("HDMI-A-1", timeout=0.05, interval=0.01))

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

    def test_configure_gnome_cursor_fix_supports_wayland_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                paths = configure_gnome_cursor_fix(
                    dry_run=False,
                    shell_units=["org.gnome.Shell@wayland.service"],
                )
            self.assertEqual(len(paths), 2)
            self.assertTrue(paths[0].exists())
            self.assertTrue(paths[1].exists())
            self.assertIn("org.gnome.Shell@wayland.service.d", str(paths[1]))
            self.assertIn("MUTTER_DEBUG_DISABLE_HW_CURSORS=1", paths[1].read_text(encoding="utf-8"))

    def test_restart_sunshine_warns_on_failure(self) -> None:
        fake_fail = mock.Mock(returncode=1, stdout="", stderr="Unit sunshine.service not found.")
        err = io.StringIO()
        with mock.patch("moonpad.sunshine.subprocess.run", return_value=fake_fail):
            with contextlib.redirect_stderr(err):
                restart_sunshine("sunshine.service", enable=False, dry_run=False)
        self.assertIn("WARNING:", err.getvalue())
        self.assertIn("Unit sunshine.service not found.", err.getvalue())


if __name__ == "__main__":
    unittest.main()
