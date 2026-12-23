"""Tests for virtual display helper hardening, readiness polling, and hardware discovery."""

import tempfile
import unittest
from pathlib import Path

from moonpad.edid import DisplayMode, generate_edid
from moonpad.hardware import (
    detect_desktop_environment,
    discover_drm_connectors,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.virtual_display import (
    DrmEdidBackend,
    _atomic_drm_helper_source,
    install_drm_helper,
    sudoers_rule_for_user,
)


class TestVirtualDisplayHardening(unittest.TestCase):
    def test_sudoers_rule_validates_username(self) -> None:
        rule = sudoers_rule_for_user("elmehdi")
        self.assertEqual(
            rule, "elmehdi ALL=(root) NOPASSWD: /usr/local/sbin/moonpad-drm-helper\n"
        )
        for bad in ("", "alice bob", "root\nall", "user;rm", "../etc"):
            with self.subTest(username=bad):
                with self.assertRaises(ValueError):
                    sudoers_rule_for_user(bad)

    def test_install_drm_helper_dry_run_includes_visudo(self) -> None:
        cmds = install_drm_helper("elmehdi", dry_run=True)
        self.assertEqual(len(cmds), 2)
        self.assertIn("visudo -cf", cmds[1])

    def test_helper_script_rejects_internal_panels_and_bad_checksums(self) -> None:
        ns: dict = {}
        exec(compile(_atomic_drm_helper_source(), "moonpad-drm-helper", "exec"), ns)

        valid_edid = generate_edid([DisplayMode(2048, 1536, 60)], name="Test")
        self.assertTrue(ns["validate_edid"](valid_edid))

        corrupted = bytearray(valid_edid)
        corrupted[127] ^= 0xFF
        self.assertFalse(ns["validate_edid"](bytes(corrupted)))
        self.assertFalse(ns["validate_edid"](b"short"))

        for internal in ("eDP-1", "LVDS-1", "DSI-1"):
            with self.subTest(connector=internal):
                with self.assertRaises(SystemExit) as ctx:
                    ns["find_connector"](internal)
                self.assertIn("internal panel", str(ctx.exception))

    def test_drm_wait_connector_connected_polls_status_file(self) -> None:
        backend = DrmEdidBackend()
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp) / "status"
            status.write_text("connected\n", encoding="utf-8")
            self.assertTrue(backend._wait_connector_connected(status, timeout=0.5))

            status.write_text("disconnected\n", encoding="utf-8")
            self.assertFalse(backend._wait_connector_connected(status, timeout=0.05))


class TestHardwareDiscovery(unittest.TestCase):
    def test_discover_and_pick_connectors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_drm = Path(tmp) / "drm"
            debugfs = Path(tmp) / "debug"
            # Create card0 with eDP-1 (connected) and HDMI-A-1 (disconnected)
            (sys_drm / "card0" / "device").mkdir(parents=True)
            (sys_drm / "card0" / "device" / "uevent").write_text("DRIVER=i915\n", encoding="utf-8")

            edp = sys_drm / "card0-eDP-1"
            edp.mkdir()
            (edp / "status").write_text("connected\n", encoding="utf-8")
            (edp / "enabled").write_text("enabled\n", encoding="utf-8")

            hdmi = sys_drm / "card0-HDMI-A-1"
            hdmi.mkdir()
            (hdmi / "status").write_text("disconnected\n", encoding="utf-8")
            (hdmi / "enabled").write_text("disabled\n", encoding="utf-8")

            connectors = discover_drm_connectors(sys_drm=sys_drm, debugfs_dri=debugfs)
            self.assertEqual([c.name for c in connectors], ["HDMI-A-1", "eDP-1"])

            primary = pick_primary_connector(connectors)
            self.assertIsNotNone(primary)
            assert primary is not None
            self.assertEqual(primary.name, "eDP-1")
            self.assertTrue(primary.is_internal)

            virt = pick_virtual_connector(connectors, primary_name=primary.name)
            self.assertIsNotNone(virt)
            assert virt is not None
            self.assertEqual(virt.name, "HDMI-A-1")

            # Add VKMS card1-Virtual-1 and ensure it takes precedence
            (sys_drm / "card1" / "device").mkdir(parents=True)
            (sys_drm / "card1" / "device" / "uevent").write_text("DRIVER=vkms\n", encoding="utf-8")
            vkms = sys_drm / "card1-Virtual-1"
            vkms.mkdir()
            (vkms / "status").write_text("disconnected\n", encoding="utf-8")
            (vkms / "enabled").write_text("disabled\n", encoding="utf-8")

            connectors2 = discover_drm_connectors(sys_drm=sys_drm, debugfs_dri=debugfs)
            virt2 = pick_virtual_connector(connectors2, primary_name="eDP-1")
            self.assertIsNotNone(virt2)
            assert virt2 is not None
            self.assertEqual(virt2.name, "Virtual-1")
            self.assertTrue(virt2.is_vkms)

    def test_detect_desktop_environment(self) -> None:
        self.assertEqual(
            detect_desktop_environment({"HYPRLAND_INSTANCE_SIGNATURE": "abc"}), "hyprland"
        )
        self.assertEqual(detect_desktop_environment({"SWAYSOCK": "/tmp/sway.sock"}), "sway")
        self.assertEqual(
            detect_desktop_environment({"XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}), "gnome"
        )
        self.assertEqual(detect_desktop_environment({"XDG_CURRENT_DESKTOP": "KDE"}), "kde")
        self.assertEqual(
            detect_desktop_environment({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}), "x11"
        )


if __name__ == "__main__":
    unittest.main()
