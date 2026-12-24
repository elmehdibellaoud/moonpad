"""Tests for v0.5.0 field hardening: helper v2 VKMS, sudo -n -l check, native backends, Sunshine log probing."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moonpad.cli import main
from moonpad.config import MoonpadConfig
from moonpad.doctor import run_doctor
from moonpad.hardware import DrmConnector
from moonpad.presets import resolve_preset
from moonpad.sunshine import (
    parse_sunshine_display_log,
    probe_sunshine_output_name,
    resolve_sunshine_output_value,
)
from moonpad.virtual_display import (
    HELPER_VERSION,
    GnomeNativeVirtualBackend,
    KdeNativeVirtualBackend,
    VirtualDisplayError,
    VkmsVirtualBackend,
    _atomic_drm_helper_source,
    _GNOME_VIRTUAL_HOLDER_SCRIPT,
    check_drm_helper_status,
)


class TestHelperV2AndSudoCheck(unittest.TestCase):
    def test_helper_v2_source_compiles_and_validates_vkms_names(self) -> None:
        src = _atomic_drm_helper_source()
        ns: dict = {}
        exec(compile(src, "moonpad-drm-helper", "exec"), ns)
        self.assertEqual(ns["MOONPAD_HELPER_VERSION"], HELPER_VERSION)
        self.assertEqual(ns["validate_vkms_name"]("moonpad"), "moonpad")
        self.assertEqual(ns["validate_vkms_name"]("moonpad-ipad_1"), "moonpad-ipad_1")
        for bad in ("", "../etc", "bad name", "UPPER", "a;b"):
            with self.subTest(name=bad):
                with self.assertRaises(SystemExit):
                    ns["validate_vkms_name"](bad)

    def test_check_drm_helper_status_uses_sudo_nl_for_0750_sudoers_d(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "moonpad-drm-helper"
            missing_sudoers = Path(tmp) / "unreadable_sudoers"
            helper.write_text(_atomic_drm_helper_source(), encoding="utf-8")

            fake_ok = mock.Mock(returncode=0, stdout=f"(root) NOPASSWD: {helper}\n", stderr="")
            with (
                mock.patch("moonpad.virtual_display.os.geteuid", return_value=1000),
                mock.patch("moonpad.virtual_display.shutil.which", return_value="/usr/bin/sudo"),
                mock.patch("moonpad.virtual_display.subprocess.run", return_value=fake_ok),
            ):
                st = check_drm_helper_status(helper_path=helper, sudoers_path=missing_sudoers)
            self.assertTrue(st.ready)
            self.assertEqual(st.method, "sudo-l")
            self.assertEqual(st.installed_version, HELPER_VERSION)
            self.assertTrue(st.supports_vkms)
            self.assertFalse(st.outdated)

            # Legacy v1 helper (no MOONPAD_HELPER_VERSION) detected as outdated
            helper.write_text("#!/usr/bin/env python3\n# legacy v1\n", encoding="utf-8")
            with (
                mock.patch("moonpad.virtual_display.os.geteuid", return_value=1000),
                mock.patch("moonpad.virtual_display.shutil.which", return_value="/usr/bin/sudo"),
                mock.patch("moonpad.virtual_display.subprocess.run", return_value=fake_ok),
            ):
                st_old = check_drm_helper_status(helper_path=helper, sudoers_path=missing_sudoers)
            self.assertTrue(st_old.ready)
            self.assertEqual(st_old.installed_version, 1)
            self.assertTrue(st_old.outdated)
            self.assertFalse(st_old.supports_vkms)

    def test_vkms_backend_uses_helper_v2_when_installed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "moonpad-drm-helper"
            helper.write_text(_atomic_drm_helper_source(), encoding="utf-8")
            backend = VkmsVirtualBackend()
            preset = resolve_preset("ipad-pro-13")
            with (
                mock.patch("moonpad.virtual_display.HELPER_BIN_PATH", helper),
                mock.patch("moonpad.virtual_display.os.geteuid", return_value=1000),
                mock.patch("moonpad.virtual_display.check_vkms_status") as m_st,
            ):
                m_st.return_value = mock.Mock(loaded=False, configfs_available=True, module_available=True)
                res = backend.enable(preset, dry_run=True, non_interactive=True, slot_name="ipad")
                dis = backend.disable("Virtual-1", dry_run=True, non_interactive=True, extra=res.extra)

            joined_en = "\n".join(res.commands)
            self.assertIn(f"sudo -n {helper} vkms-load", joined_en)
            self.assertIn(f"sudo -n {helper} vkms-create moonpad-ipad", joined_en)
            self.assertTrue(any(f"vkms-remove moonpad-ipad" in c for c in dis))


class TestNativeHardeningAndSunshineProbe(unittest.TestCase):
    def test_gnome_holder_script_has_mainloop_and_stream_start(self) -> None:
        compile(_GNOME_VIRTUAL_HOLDER_SCRIPT, "gnome-holder", "exec")
        self.assertIn("GLib.MainLoop()", _GNOME_VIRTUAL_HOLDER_SCRIPT)
        self.assertIn("PipeWireStreamAdded", _GNOME_VIRTUAL_HOLDER_SCRIPT)
        self.assertIn('stream.call_sync("Start"', _GNOME_VIRTUAL_HOLDER_SCRIPT)

        gb = GnomeNativeVirtualBackend()
        with mock.patch.object(gb, "_gi_available", return_value=False):
            with self.assertRaises(VirtualDisplayError) as ctx:
                gb.enable(resolve_preset("ipad-pro-13"), dry_run=False)
            self.assertIn("python3-gi", str(ctx.exception))

    def test_kde_native_gdbus_fallback(self) -> None:
        kb = KdeNativeVirtualBackend()
        with mock.patch(
            "moonpad.virtual_display.shutil.which",
            side_effect=lambda name: "/usr/bin/gdbus" if name == "gdbus" else None,
        ):
            cmd = kb._build_kwin_call("create", ["MoonPad", "2048", "1536"])
        self.assertIsNotNone(cmd)
        assert cmd is not None
        self.assertEqual(cmd[0], "/usr/bin/gdbus")
        self.assertIn("org.kde.KWin.VirtualOutput.create", cmd)

    def test_parse_sunshine_display_log_and_output_modes(self) -> None:
        sample_log = (
            "[info] Monitor 0 is eDP-1\n"
            "[info] Monitor 1 is HDMI-A-1\n"
            "[info] KMS display [2]: DP-1\n"
            "[info] Found display [HDMI-A-2]\n"
        )
        parsed = parse_sunshine_display_log(sample_log)
        self.assertEqual(parsed["eDP-1"], "0")
        self.assertEqual(parsed["HDMI-A-1"], "1")
        self.assertEqual(parsed["DP-1"], "2")
        self.assertEqual(parsed["HDMI-A-2"], "HDMI-A-2")

        conns = [
            DrmConnector("card0", 0, "eDP-1", "connected", "enabled", Path("/s/e"), Path("/d/e"), True, False),
            DrmConnector("card0", 0, "DP-1", "disconnected", "disabled", Path("/s/d"), Path("/d/d"), False, False),
        ]
        # Auto mode uses log mapping
        p_log = probe_sunshine_output_name("DP-1", connectors=conns, output_mode="auto", log_text=sample_log)
        self.assertEqual(p_log.source, "sunshine-log")
        self.assertEqual(p_log.recommended_value, "2")

        # Forced modes
        self.assertEqual(
            resolve_sunshine_output_value("DP-1", connectors=conns, output_mode="index"),
            "1",
        )
        self.assertEqual(
            resolve_sunshine_output_value("DP-1", connectors=conns, output_mode="name"),
            "DP-1",
        )

    def test_doctor_audio_zero_sinks_is_info_and_cli_probe_apply_dry_run(self) -> None:
        with (
            mock.patch("moonpad.doctor.detect_audio_backend", return_value="wpctl"),
            mock.patch("moonpad.doctor.list_audio_sinks", return_value=[]),
        ):
            checks = run_doctor(MoonpadConfig())
        audio_chk = next(c for c in checks if c.name == "Audio Routing")
        self.assertEqual(audio_chk.status, "INFO")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["tune", "--probe-output", "--apply", "--dry-run"])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn("[dry-run] sunshine.conf: output_name", out.getvalue())


if __name__ == "__main__":
    unittest.main()
