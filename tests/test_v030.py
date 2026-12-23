"""Tests for v0.3.0 upgrades: Auto-DPI, GNOME fractional scaling, tune, wizard, watch, native virtuals, multi-tablet, completions."""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moonpad.cli import _activate_virtual, _deactivate_virtual, main
from moonpad.completion import generate_completion
from moonpad.config import MoonpadConfig, RuntimeState
from moonpad.edid import DisplayMode, generate_edid
from moonpad.hardware import (
    DrmConnector,
    GpuEncoderInfo,
    check_gnome_fractional_scaling,
    enable_gnome_fractional_scaling,
    estimate_primary_logical_dpi,
    pick_virtual_connector,
)
from moonpad.layout import LayoutResult
from moonpad.presets import compute_auto_scale, parse_scale_arg, resolve_preset
from moonpad.sunshine import apply_tune_profile, probe_sunshine_output_name, read_sunshine_conf
from moonpad.tui import TuiController
from moonpad.usb import UsbNetInterface, UsbStatus
from moonpad.virtual_display import (
    GnomeNativeVirtualBackend,
    HyprlandVirtualBackend,
    KdeNativeVirtualBackend,
    VirtualDisplayResult,
    select_virtual_backend,
)
from moonpad.watch import (
    WatchCallbacks,
    WatchController,
    install_watch_service,
    remove_watch_service,
    watch_service_installed,
)
from moonpad.wizard import run_wizard


class TestAutoDpiAndGnomeScaling(unittest.TestCase):
    def test_compute_auto_scale_and_parse(self) -> None:
        self.assertEqual(parse_scale_arg("auto"), "auto")
        self.assertEqual(parse_scale_arg("1.5"), 1.5)
        with self.assertRaises(ValueError):
            parse_scale_arg("not-a-scale")
        with self.assertRaises(ValueError):
            parse_scale_arg("9.0")

        # 2752x2064 @ 13" (~265 PPI) vs 110 DPI laptop => 2.0x
        oled = resolve_preset("ipad-pro-13-native-120")
        self.assertEqual(compute_auto_scale(oled, primary_logical_dpi=110.0), 2.0)

        # 2048x1536 @ 13" (~197 PPI) vs 110 DPI => 1.75x
        pro13 = resolve_preset("ipad-pro-13")
        self.assertEqual(compute_auto_scale(pro13, primary_logical_dpi=110.0), 1.75)

        # 1920x1080 @ 13.3" (~166 PPI) vs 110 DPI => 1.5x
        fhd = resolve_preset("fhd-16x9")
        self.assertEqual(compute_auto_scale(fhd, primary_logical_dpi=110.0), 1.5)

    def test_estimate_primary_logical_dpi_from_sysfs_edid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_drm = Path(tmp)
            (sys_drm / "card0" / "device").mkdir(parents=True)
            (sys_drm / "card0" / "device" / "uevent").write_text("DRIVER=i915\n", encoding="utf-8")
            edp = sys_drm / "card0-eDP-1"
            edp.mkdir()
            (edp / "status").write_text("connected\n", encoding="utf-8")
            (edp / "enabled").write_text("enabled\n", encoding="utf-8")
            # 14" 2560x1600 (~215 PPI physical) at scale 2.0 => ~107.5 logical DPI
            raw = generate_edid([DisplayMode(2560, 1600, 60)], diagonal_inches=14.0)
            (edp / "edid").write_bytes(raw)

            dpi = estimate_primary_logical_dpi("eDP-1", sys_drm=sys_drm, primary_scale=2.0)
            self.assertAlmostEqual(dpi, 108.0, delta=6.0)

    def test_gnome_fractional_scaling_preserves_existing_features(self) -> None:
        fake_get = mock.Mock(returncode=0, stdout="['variable-refresh-rate']\n", stderr="")
        with (
            mock.patch("moonpad.hardware.shutil.which", return_value="/usr/bin/gsettings"),
            mock.patch("moonpad.hardware.subprocess.run", return_value=fake_get),
        ):
            enabled, _ = check_gnome_fractional_scaling()
            self.assertFalse(enabled)
            cmds = enable_gnome_fractional_scaling(dry_run=True)
            self.assertEqual(len(cmds), 1)
            self.assertIn("'variable-refresh-rate'", cmds[0])
            self.assertIn("'scale-monitor-framebuffer'", cmds[0])


class TestSunshineTuneAndProbe(unittest.TestCase):
    def test_apply_tune_profile_for_vaapi_and_nvenc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "sunshine.conf"
            vaapi_gpu = GpuEncoderInfo("intel", "vaapi", "/dev/dri/renderD128", "iHD", "")
            prof, actions = apply_tune_profile(conf, "reading", vaapi_gpu, dry_run=False)
            self.assertEqual(prof.id, "reading")
            self.assertTrue(actions)
            parsed = read_sunshine_conf(conf)
            self.assertEqual(parsed["qp"], "20")
            self.assertEqual(parsed["vaapi_strict_rc_buffer"], "disabled")
            self.assertNotIn("nvenc_preset", parsed)

            nv_gpu = GpuEncoderInfo("nvidia", "nvenc", None, None, "")
            apply_tune_profile(conf, "promotion", nv_gpu, dry_run=False)
            parsed2 = read_sunshine_conf(conf)
            self.assertEqual(parsed2["nvenc_preset"], "1")
            self.assertEqual(parsed2["qp"], "26")

    def test_probe_sunshine_output_name_numeric_vs_connector(self) -> None:
        conns = [
            DrmConnector("card0", 0, "eDP-1", "connected", "enabled", Path("/s/e"), Path("/d/e"), True, False),
            DrmConnector("card0", 0, "HDMI-A-1", "connected", "enabled", Path("/s/h"), Path("/d/h"), False, False),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "sunshine.conf"
            conf.write_text("output_name = 0\n", encoding="utf-8")
            probe_num = probe_sunshine_output_name("HDMI-A-1", conf_path=conf, connectors=conns)
            self.assertEqual(probe_num.kms_index, 1)
            self.assertEqual(probe_num.recommended_value, "1")

            conf.write_text("output_name = eDP-1\n", encoding="utf-8")
            probe_str = probe_sunshine_output_name("HDMI-A-1", conf_path=conf, connectors=conns)
            self.assertEqual(probe_str.recommended_value, "HDMI-A-1")


class TestNativeBackendsAndMultiTablet(unittest.TestCase):
    def test_native_gnome_and_kde_backends_dry_run(self) -> None:
        preset = resolve_preset("ipad-pro-13")
        gb = GnomeNativeVirtualBackend()
        gres = gb.enable(preset, dry_run=True)
        self.assertEqual(gres.backend, "gnome-native")
        self.assertEqual(gres.connector_name, "Meta-0")
        self.assertTrue(gb.disable("Meta-0", dry_run=True, extra={"native_pid": 999999}))

        kb = KdeNativeVirtualBackend()
        kres = kb.enable(preset, dry_run=True, slot_name="ipad")
        self.assertEqual(kres.backend, "kde-native")
        self.assertEqual(kres.connector_name, "Virtual-MoonPad-ipad")
        self.assertTrue(kb.disable(kres.connector_name, dry_run=True))

        self.assertIsInstance(select_virtual_backend("gnome-native"), GnomeNativeVirtualBackend)
        self.assertIsInstance(select_virtual_backend("kde-native"), KdeNativeVirtualBackend)

    def test_hyprland_named_slot_and_connector_exclusion(self) -> None:
        preset = resolve_preset("ipad-mini")
        hb = HyprlandVirtualBackend()
        res = hb.enable(preset, dry_run=True, slot_name="ipad")
        self.assertEqual(res.connector_name, "MOONPAD-IPAD")

        conns = [
            DrmConnector("card0", 0, "eDP-1", "connected", "enabled", Path("/s/e"), Path("/d/e"), True, False),
            DrmConnector("card0", 0, "HDMI-A-1", "disconnected", "disabled", Path("/s/h1"), Path("/d/h1"), False, False),
            DrmConnector("card0", 0, "DP-1", "disconnected", "disabled", Path("/s/d1"), Path("/d/d1"), False, False),
        ]
        second = pick_virtual_connector(conns, primary_name="eDP-1", exclude_names={"HDMI-A-1"})
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.name, "DP-1")

    def test_multi_tablet_named_slots_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "XDG_CONFIG_HOME": str(Path(tmp) / "cfg"),
                "XDG_STATE_HOME": str(Path(tmp) / "state"),
            }
            orig_snap = {"backend": "gnome", "logical_monitors": [{"primary": True, "x": 0, "y": 0}]}
            fake_l = mock.Mock()
            fake_l.name = "gnome"
            fake_l.get_output_geometry.return_value = None
            fake_l.capture_snapshot.return_value = orig_snap
            fake_l.apply_extend.side_effect = [
                LayoutResult("gnome", "eDP-1", "HDMI-1", []),
                LayoutResult("gnome", "eDP-1", "DP-1", []),
            ]
            fake_l.apply_restore.return_value = []

            fake_v = mock.Mock()
            fake_v.name = "drm-edid"
            fake_v.enable.side_effect = [
                VirtualDisplayResult("drm-edid", "HDMI-A-1"),
                VirtualDisplayResult("drm-edid", "DP-1"),
            ]
            fake_v.disable.return_value = []

            cfg = MoonpadConfig(primary_display="eDP-1")
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("moonpad.cli.select_virtual_backend", return_value=fake_v),
                mock.patch("moonpad.cli.select_layout_backend", return_value=fake_l),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                _activate_virtual(
                    cfg,
                    mode="extend",
                    preset_spec="ipad-pro-13",
                    position="right",
                    scale="auto",
                    connector="auto",
                    restart_service=False,
                    non_interactive=True,
                    dry_run=False,
                    slot_name="ipad",
                )
                _activate_virtual(
                    cfg,
                    mode="extend",
                    preset_spec="ipad-mini",
                    position="left",
                    scale=1.5,
                    connector="auto",
                    restart_service=False,
                    non_interactive=True,
                    dry_run=False,
                    slot_name="phone",
                )
                st = RuntimeState.load()
                self.assertEqual(set(st.all_sessions().keys()), {"ipad", "phone"})
                self.assertEqual(st.layout_snapshot, orig_snap)
                # Second enable excluded the first slot's connector
                _, kw2 = fake_v.enable.call_args_list[1]
                self.assertEqual(kw2["exclude_connectors"], {"HDMI-A-1"})

                # Disable only 'ipad' -> 'phone' stays active
                _deactivate_virtual(
                    cfg, restart_service=False, non_interactive=True, dry_run=False, slot_name="ipad"
                )
                st2 = RuntimeState.load()
                self.assertEqual(set(st2.all_sessions().keys()), {"phone"})
                self.assertTrue(st2.active)

                # Disable remaining slots -> state cleared & full snapshot restored
                _deactivate_virtual(
                    cfg, restart_service=False, non_interactive=True, dry_run=False, disable_all=True
                )
                st3 = RuntimeState.load()
                self.assertFalse(st3.active)
                self.assertEqual(st3.all_sessions(), {})


class TestWizardWatchAndCompletions(unittest.TestCase):
    def test_wizard_dry_run_scripted_flow(self) -> None:
        answers = iter(
            [
                "auto",       # preset
                "left",       # position
                "90",         # rotation
                "auto",       # scale
                "y",          # hdr
                "tablet",     # audio
                "drm-edid",   # virtual backend
                "reading",    # sunshine tune profile
                "n",          # install helper (if prompted)
                "y",          # install app
                "y",          # install recovery
                "y",          # apply now
            ]
        )
        out_lines: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "XDG_CONFIG_HOME": str(Path(tmp) / "cfg"),
                "XDG_STATE_HOME": str(Path(tmp) / "state"),
            }
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("moonpad.wizard.detect_desktop_environment", return_value="kde"),
                mock.patch("moonpad.wizard.HELPER_BIN_PATH", Path(tmp) / "no-helper"),
            ):
                plan = run_wizard(
                    MoonpadConfig(),
                    dry_run=True,
                    input_fn=lambda _p: next(answers, ""),
                    output_fn=out_lines.append,
                )
        self.assertEqual(plan.preset, "auto")
        self.assertEqual(plan.position, "left")
        self.assertEqual(plan.rotate, "90")
        self.assertEqual(plan.scale, "auto")
        self.assertTrue(plan.hdr)
        self.assertEqual(plan.audio, "tablet")
        self.assertEqual(plan.tune_profile, "reading")

    def test_watch_controller_usb_attach_detach_and_crash_recovery(self) -> None:
        ctrl = WatchController()
        log: list[str] = []
        cbs = WatchCallbacks(
            on_attach=lambda k: log.append(f"attach:{k}"),
            on_detach=lambda: log.append("detach"),
            on_recover=lambda _r: log.append("recover"),
            log=lambda _m: None,
        )

        usb_empty = UsbStatus([], [], [], True, False, False)
        usb_ipad = UsbStatus(
            [UsbNetInterface("enp0u1", "ipheth", "172.20.10.2", "ios")],
            [],
            [],
            True,
            False,
            False,
        )

        # Plug in iPad -> attaches
        ev1 = ctrl.step(usb=usb_ipad, state=RuntimeState(active=False), sunshine_active=True, callbacks=cbs, dry_run=True)
        self.assertEqual(ev1, ["attach:ios"])
        self.assertTrue(ctrl.attached_by_watch)

        # Unplug iPad -> detaches
        ev2 = ctrl.step(usb=usb_empty, state=RuntimeState(active=True), sunshine_active=True, callbacks=cbs, dry_run=True)
        self.assertEqual(ev2, ["detach"])
        self.assertFalse(ctrl.attached_by_watch)

        # Sunshine crashes while active -> recovers
        ev3 = ctrl.step(usb=usb_ipad, state=RuntimeState(active=True), sunshine_active=False, callbacks=cbs, dry_run=True)
        self.assertEqual(ev3, ["recover"])
        self.assertEqual(log, ["attach:ios", "detach", "recover"])

        # Watch systemd service install/remove
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}),
                mock.patch("moonpad.watch.shutil.which", return_value=None),
            ):
                self.assertFalse(watch_service_installed())
                install_watch_service("/usr/bin/moonpad", dry_run=False)
                self.assertTrue(watch_service_installed())
                remove_watch_service(dry_run=False)
                self.assertFalse(watch_service_installed())

    def test_completions_and_tui_auto_scale_and_cli_subcommands(self) -> None:
        for shell in ("bash", "zsh", "fish"):
            script = generate_completion(shell)
            self.assertIn("moonpad", script)
            self.assertIn("wizard", script)
            self.assertIn("tune", script)
            self.assertIn("watch", script)
            self.assertIn("ipad-pro-13-native-120", script)

        ctrl = TuiController.from_config(MoonpadConfig(scale=1.0))
        self.assertEqual(ctrl.adjust_scale(-1), "auto")
        self.assertEqual(ctrl.adjust_scale(1), 1.0)

        for argv in (
            ["tune", "list"],
            ["tune", "apply", "reading", "--dry-run"],
            ["tune", "--probe-output"],
            ["watch", "status"],
            ["watch", "install", "--dry-run"],
            ["completion", "bash"],
            ["completion", "zsh"],
            ["completion", "fish"],
        ):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = main(argv)
                self.assertEqual(rc, 0, err.getvalue())


if __name__ == "__main__":
    unittest.main()
