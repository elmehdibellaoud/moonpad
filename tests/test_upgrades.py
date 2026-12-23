"""Tests for v0.2.0 upgrades: rotation, Niri/COSMIC, VKMS, USB, audio/uinput, safeguards, TUI/tray."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moonpad.audio_input import (
    apply_audio_routing,
    check_uinput_access,
    parse_pactl_sinks,
    parse_wpctl_status_sinks,
    restore_audio_routing,
)
from moonpad.cli import main
from moonpad.config import MoonpadConfig, RuntimeState
from moonpad.edid import DisplayMode, generate_edid
from moonpad.hardware import DrmConnector, check_vkms_status, detect_desktop_environment
from moonpad.layout import (
    CosmicLayoutBackend,
    GnomeLayoutBackend,
    HyprlandLayoutBackend,
    KdeLayoutBackend,
    NiriLayoutBackend,
    OutputGeometry,
    SwayLayoutBackend,
    WlrRandrLayoutBackend,
    X11LayoutBackend,
    parse_cosmic_randr_list,
    parse_niri_outputs,
)
from moonpad.presets import resolve_preset
from moonpad.safeguard import (
    check_stale_session,
    confirm_or_rollback,
    install_sleep_recovery,
    remove_sleep_recovery,
    sleep_recovery_installed,
)
from moonpad.sunshine import upsert_moonpad_apps
from moonpad.tray import tray_available
from moonpad.tui import TuiActions, TuiController
from moonpad.usb import (
    build_iproxy_commands,
    discover_usb_interfaces,
    start_android_adb_reverse,
    stop_android_adb_reverse,
)
from moonpad.virtual_display import VkmsVirtualBackend, _atomic_drm_helper_source


class TestRotationAndNewBackends(unittest.TestCase):
    def test_all_backends_support_portrait_rotation(self) -> None:
        mode = DisplayMode(2048, 1536, 60)
        for backend in (
            GnomeLayoutBackend(),
            KdeLayoutBackend(),
            HyprlandLayoutBackend(),
            SwayLayoutBackend(),
            NiriLayoutBackend(),
            CosmicLayoutBackend(),
            WlrRandrLayoutBackend(),
            X11LayoutBackend(),
        ):
            with self.subTest(backend=backend.name):
                ext = backend.extend_commands("eDP-1", "HDMI-1", "right", mode, scale=1.0, rotate="90")
                only = backend.only_commands("eDP-1", "HDMI-1", mode, scale=1.0, rotate="270")
                flat_ext = " ".join(" ".join(c) for c in ext)
                flat_only = " ".join(" ".join(c) for c in only)
                self.assertTrue(
                    any(tok in flat_ext for tok in ("90", "left", "transform,1", "rotate90")),
                    flat_ext,
                )
                self.assertTrue(
                    any(tok in flat_only for tok in ("270", "right", "transform,3", "rotate270")),
                    flat_only,
                )

    def test_portrait_swaps_logical_dimensions_for_left_placement(self) -> None:
        geom = OutputGeometry("eDP-1", x=0, y=0, width=1920, height=1080, scale=1.0)
        mode = DisplayMode(2048, 1536, 60)
        kde = KdeLayoutBackend()
        # Rotated 90 deg: logical width becomes 1536 instead of 2048
        cmd = kde.extend_commands("eDP-1", "HDMI-1", "left", mode, scale=1.0, rotate="90", primary_geometry=geom)[0]
        self.assertIn("output.HDMI-1.position.-1536,0", cmd)

    def test_niri_parse_and_snapshot_restore(self) -> None:
        sample = json.dumps(
            {
                "eDP-1": {
                    "modes": [{"width": 2560, "height": 1600, "refresh_rate": 60000}],
                    "current_mode": 0,
                    "logical": {"x": 0, "y": 0, "width": 1707, "height": 1067, "scale": 1.5, "transform": "Normal"},
                },
                "DP-1": {
                    "modes": [{"width": 1920, "height": 1080, "refresh_rate": 60000}],
                    "current_mode": 0,
                    "logical": {"x": 1707, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "transform": "Normal"},
                },
            }
        )
        outputs = parse_niri_outputs(sample)
        self.assertEqual(len(outputs), 2)
        b = NiriLayoutBackend()
        with mock.patch.object(b, "_query_outputs", return_value=outputs):
            snap = b.capture_snapshot(exclude_output="HDMI-1")
        rest = b.restore_commands("eDP-1", "HDMI-1", snapshot=snap)
        flat = " ".join(" ".join(c) for c in rest)
        self.assertIn("2560x1600@60.000", flat)
        self.assertIn("DP-1", flat)
        self.assertIn("HDMI-1 off", flat)

    def test_cosmic_parse_and_snapshot_restore(self) -> None:
        sample = (
            "eDP-1\n"
            "  Position: 0, 0\n"
            "  Scale: 1.5\n"
            "  Transform: normal\n"
            "  Modes:\n"
            "    2560x1600 @ 60.000 Hz (current) (preferred)\n"
        )
        outputs = parse_cosmic_randr_list(sample)
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0]["mode_w"], 2560)
        b = CosmicLayoutBackend()
        with mock.patch.object(b, "_query_outputs", return_value=outputs):
            snap = b.capture_snapshot(exclude_output="HDMI-1")
        rest = b.restore_commands("eDP-1", "HDMI-1", snapshot=snap)
        flat = " ".join(" ".join(c) for c in rest)
        self.assertIn("cosmic-randr mode eDP-1 2560 1600", flat)
        self.assertIn("cosmic-randr disable HDMI-1", flat)

    def test_detect_niri_and_cosmic_desktops(self) -> None:
        self.assertEqual(detect_desktop_environment({"NIRI_SOCKET": "/run/user/1000/niri.sock"}), "niri")
        self.assertEqual(detect_desktop_environment({"XDG_CURRENT_DESKTOP": "COSMIC"}), "cosmic")


class TestVkmsAndHelper384(unittest.TestCase):
    def test_vkms_backend_dry_run_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mod = Path(tmp) / "vkms_mod"
            cfs = Path(tmp) / "vkms_cfs"
            mod.mkdir()
            cfs.mkdir()
            st = check_vkms_status(sys_module=mod, configfs_vkms=cfs)
            self.assertTrue(st.loaded)
            self.assertTrue(st.configfs_available)

        backend = VkmsVirtualBackend()
        preset = resolve_preset("ipad-pro-13")
        with mock.patch("moonpad.virtual_display.check_vkms_status") as m_st:
            m_st.return_value = mock.Mock(loaded=False, configfs_available=True, module_available=True)
            res = backend.enable(preset, dry_run=True)
        self.assertEqual(res.backend, "vkms")
        self.assertTrue(any("modprobe vkms" in c for c in res.commands))
        self.assertTrue(any("vkms-configfs" in c for c in res.commands))

    def test_drm_helper_accepts_384_byte_hdr_displayid_edid(self) -> None:
        ns: dict = {}
        exec(compile(_atomic_drm_helper_source(), "moonpad-drm-helper", "exec"), ns)
        raw_384 = generate_edid([DisplayMode(2752, 2064, 120)], name="OLED", hdr=True)
        self.assertEqual(len(raw_384), 384)
        self.assertTrue(ns["validate_edid"](raw_384))


class TestUsbAudioSafeguardAndTui(unittest.TestCase):
    def test_usb_interface_discovery_and_adb_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_net = Path(tmp) / "net"
            drv_root = Path(tmp) / "drivers"
            (drv_root / "ipheth").mkdir(parents=True)
            (drv_root / "rndis_host").mkdir(parents=True)

            ios_if = sys_net / "enp0s20f0u1"
            (ios_if / "device").mkdir(parents=True)
            (ios_if / "device" / "driver").symlink_to(drv_root / "ipheth")

            and_if = sys_net / "usb0"
            (and_if / "device").mkdir(parents=True)
            (and_if / "device" / "driver").symlink_to(drv_root / "rndis_host")

            ips = {"enp0s20f0u1": "172.20.10.2", "usb0": "192.168.42.10"}
            ifaces = discover_usb_interfaces(sys_net=sys_net, ip_resolver=ips.get)
            self.assertEqual(len(ifaces), 2)
            by_name = {i.name: i for i in ifaces}
            self.assertEqual(by_name["enp0s20f0u1"].kind, "ios")
            self.assertEqual(by_name["enp0s20f0u1"].ipv4, "172.20.10.2")
            self.assertEqual(by_name["usb0"].kind, "android")

        fwd = start_android_adb_reverse(dry_run=True)
        self.assertEqual(len(fwd), 4)
        self.assertIn("adb reverse tcp:47989 tcp:47989", fwd)
        rem = stop_android_adb_reverse(dry_run=True)
        self.assertEqual(len(rem), 4)
        iproxy = build_iproxy_commands(udid="00008130-ABCD")
        self.assertEqual(iproxy[0], ["iproxy", "-u", "00008130-ABCD", "47984:47984"])

    def test_audio_parsers_routing_and_uinput(self) -> None:
        pactl_out = (
            "42\talsa_output.pci-0000.analog-stereo\tPipeWire\ts32le\tRUNNING\n"
            "55\tsink-sunshine-stereo\tPipeWire\tfloat32le\tIDLE\n"
        )
        sinks = parse_pactl_sinks(pactl_out, default_sink="alsa_output.pci-0000.analog-stereo")
        self.assertEqual(len(sinks), 2)
        self.assertTrue(sinks[0].is_default)
        self.assertTrue(sinks[1].is_sunshine)

        wpctl_out = (
            "Audio\n"
            " ├─ Devices:\n"
            " │      40. Built-in Audio\n"
            " ├─ Sinks:\n"
            " │  *   42. Built-in Audio Analog Stereo [vol: 0.70]\n"
            " │      55. Sunshine Virtual Sink [vol: 1.00]\n"
            " └─ Sources:\n"
        )
        wsinks = parse_wpctl_status_sinks(wpctl_out)
        self.assertEqual(len(wsinks), 2)
        self.assertTrue(wsinks[0].is_default)
        self.assertTrue(wsinks[1].is_sunshine)

        with mock.patch("moonpad.audio_input.list_audio_sinks", return_value=sinks):
            prev, cmds = apply_audio_routing("tablet", dry_run=True, backend="pactl")
        self.assertEqual(prev, "alsa_output.pci-0000.analog-stereo")
        self.assertEqual(cmds, ["pactl set-default-sink sink-sunshine-stereo"])

        rcmds = restore_audio_routing(prev, dry_run=True, backend="pactl")
        self.assertEqual(rcmds, ["pactl set-default-sink alsa_output.pci-0000.analog-stereo"])

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no_uinput"
            self.assertFalse(check_uinput_access(missing).ok)
            present = Path(tmp) / "fake_uinput"
            present.write_text("", encoding="utf-8")
            self.assertTrue(check_uinput_access(present).ok)

    def test_safeguard_confirm_rollback_stale_and_install(self) -> None:
        rolled_back = []
        ok = confirm_or_rollback(
            5,
            lambda: rolled_back.append(True),
            input_stream=io.StringIO("y\n"),
            output_stream=io.StringIO(),
        )
        self.assertTrue(ok)
        self.assertEqual(rolled_back, [])

        ok2 = confirm_or_rollback(
            5,
            lambda: rolled_back.append(True),
            input_stream=io.StringIO("n\n"),
            output_stream=io.StringIO(),
        )
        self.assertFalse(ok2)
        self.assertEqual(rolled_back, [True])

        st = RuntimeState(active=True, mode="only", virtual_backend="drm-edid", virtual_connector="HDMI-A-1")
        disc = DrmConnector("card0", 0, "HDMI-A-1", "disconnected", "disabled", Path("/x"), Path("/y"), False, False)
        self.assertTrue(check_stale_session(st, [disc]).stale)

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}),
                mock.patch("moonpad.safeguard.shutil.which", return_value=None),
            ):
                self.assertFalse(sleep_recovery_installed())
                install_sleep_recovery("/usr/bin/moonpad", dry_run=False)
                self.assertTrue(sleep_recovery_installed())
                remove_sleep_recovery(dry_run=False)
                self.assertFalse(sleep_recovery_installed())

    def test_tui_controller_and_tray_probe(self) -> None:
        cfg = MoonpadConfig(preset="ipad-pro-13", position="right", rotate="normal", scale=1.0, hdr=False)
        ctrl = TuiController.from_config(cfg)
        calls: list[str] = []
        actions = TuiActions(
            enable_extend=lambda c: (calls.append(f"ext:{c.preset}:{c.rotate}:{c.hdr}") or "ext ok"),
            enable_only=lambda c: (calls.append("only") or "only ok"),
            enable_mirror=lambda c: (calls.append("mirror") or "mirror ok"),
            disable=lambda c: (calls.append("off") or "off ok"),
            save_config=lambda c: (calls.append("save") or "saved"),
        )
        self.assertTrue(ctrl.handle_key("r", actions))
        self.assertEqual(ctrl.rotate, "90")
        self.assertTrue(ctrl.handle_key("h", actions))
        self.assertTrue(ctrl.hdr)
        self.assertTrue(ctrl.handle_key("+", actions))
        self.assertEqual(ctrl.scale, 1.25)
        self.assertTrue(ctrl.handle_key("a", actions))
        self.assertEqual(ctrl.audio, "laptop")
        self.assertTrue(ctrl.handle_key("1", actions))
        self.assertEqual(calls[-1], "ext:ipad-pro-13:90:True")
        self.assertTrue(ctrl.handle_key("s", actions))
        self.assertFalse(ctrl.handle_key("q", actions))

        ok, detail = tray_available()
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(detail, str)

    def test_apps_json_includes_auto_rotate_hdr_audio_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp) / "apps.json"
            upsert_moonpad_apps(
                apps,
                moonpad_bin="/usr/bin/moonpad",
                preset="auto",
                position="left",
                scale=1.5,
                rotate="90",
                hdr=True,
                audio="tablet",
            )
            data = json.loads(apps.read_text(encoding="utf-8"))
            do_cmd = data["apps"][0]["prep-cmd"][0]["do"]
            self.assertIn("--preset auto", do_cmd)
            self.assertIn("--rotate 90", do_cmd)
            self.assertIn("--hdr", do_cmd)
            self.assertIn("--audio tablet", do_cmd)

    def test_cli_new_subcommands_dry_run(self) -> None:
        for argv in (
            ["usb", "status"],
            ["usb", "start", "--dry-run"],
            ["usb", "start", "--ios", "--dry-run"],
            ["usb", "stop", "--dry-run"],
            ["audio", "list"],
            ["safeguard", "status"],
            ["safeguard", "install", "--dry-run"],
            ["edid", "4k-120", "--hdr"],
        ):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = main(argv)
                self.assertEqual(rc, 0, err.getvalue())

    def test_hook_start_auto_matches_sunshine_client_env(self) -> None:
        fake_conns = [
            DrmConnector("card0", 0, "eDP-1", "connected", "enabled", Path("/s/e"), Path("/d/e"), True, False),
            DrmConnector("card0", 0, "HDMI-A-1", "disconnected", "disabled", Path("/s/h"), Path("/d/h"), False, False),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "XDG_CONFIG_HOME": str(Path(tmp) / "cfg"),
                "XDG_STATE_HOME": str(Path(tmp) / "state"),
                "SUNSHINE_CLIENT_WIDTH": "2752",
                "SUNSHINE_CLIENT_HEIGHT": "2064",
                "SUNSHINE_CLIENT_FPS": "120",
                "SUNSHINE_CLIENT_HDR": "true",
            }
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("moonpad.cli.discover_drm_connectors", return_value=fake_conns),
                mock.patch("moonpad.virtual_display.discover_drm_connectors", return_value=fake_conns),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = main(["hook", "start", "--mode", "extend", "--preset", "auto", "--rotate", "90", "--dry-run"])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("2752x2064@120", out.getvalue())
            self.assertIn("HDR10", out.getvalue())
            self.assertIn("rotate=90", out.getvalue())
            self.assertIn("384B EDID", out.getvalue())


if __name__ == "__main__":
    unittest.main()
