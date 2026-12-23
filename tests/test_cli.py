"""End-to-end CLI tests (dry-run & inspection commands)."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moonpad.cli import _supports_color, main
from moonpad.config import MoonpadConfig, RuntimeState


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(argv)
    return rc, out.getvalue(), err.getvalue()


class TestCli(unittest.TestCase):
    def test_presets_command(self) -> None:
        rc, out, err = _run_cli(["presets"])
        self.assertEqual(rc, 0, err)
        self.assertIn("ipad-pro-13", out)
        self.assertIn("ipad-pro-11", out)
        self.assertIn("tablet-16x10", out)

    def test_edid_export_and_inspect_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = Path(tmp) / "ipad.bin"
            rc, out, err = _run_cli(["edid", "ipad-pro-11-120", "-o", str(bin_path)])
            self.assertEqual(rc, 0, err)
            self.assertTrue(bin_path.exists())
            self.assertIn("Wrote", out)

            rc2, out2, err2 = _run_cli(["edid", "--inspect-file", str(bin_path)])
            self.assertEqual(rc2, 0, err2)
            self.assertIn("Header OK:    True", out2)
            self.assertIn("Checksums OK: True", out2)
            self.assertIn("2420x1668", out2)

    def test_doctor_json(self) -> None:
        rc, out, _err = _run_cli(["doctor", "--json"])
        self.assertIn(rc, (0, 1))
        data = json.loads(out)
        self.assertIsInstance(data, list)
        names = {item["name"] for item in data}
        self.assertIn("System", names)
        self.assertIn("GPU Encoder", names)

    def test_dry_run_on_off_hook(self) -> None:
        from moonpad.hardware import DrmConnector

        fake_connectors = [
            DrmConnector(
                card="card0",
                card_num=0,
                name="eDP-1",
                status="connected",
                enabled="enabled",
                status_path=Path("/sys/class/drm/card0-eDP-1/status"),
                edid_override_path=Path("/sys/kernel/debug/dri/0/eDP-1/edid_override"),
                is_internal=True,
                is_vkms=False,
            ),
            DrmConnector(
                card="card0",
                card_num=0,
                name="HDMI-A-1",
                status="disconnected",
                enabled="disabled",
                status_path=Path("/sys/class/drm/card0-HDMI-A-1/status"),
                edid_override_path=Path("/sys/kernel/debug/dri/0/HDMI-A-1/edid_override"),
                is_internal=False,
                is_vkms=False,
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "XDG_CONFIG_HOME": str(Path(tmp) / "cfg"),
                "XDG_STATE_HOME": str(Path(tmp) / "state"),
            }
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("moonpad.cli.discover_drm_connectors", return_value=fake_connectors),
                mock.patch(
                    "moonpad.virtual_display.discover_drm_connectors",
                    return_value=fake_connectors,
                ),
            ):
                rc, out, err = _run_cli(
                    ["on", "--preset", "ipad-pro-13", "--position", "left", "--dry-run"]
                )
                self.assertEqual(rc, 0, err)
                self.assertIn("[dry-run]", out)
                self.assertIn("sunshine.conf: output_name", out)

                rc_off, out_off, err_off = _run_cli(["off", "--dry-run"])
                self.assertEqual(rc_off, 0, err_off)
                self.assertIn("[dry-run]", out_off)

                rc_hook, out_hook, err_hook = _run_cli(
                    ["hook", "start", "--mode", "extend", "--preset", "2048x1536@60", "--dry-run"]
                )
                self.assertEqual(rc_hook, 0, err_hook)
                self.assertNotIn("systemctl --user restart", out_hook)

    def test_supports_color_respects_no_color_and_dumb_term(self) -> None:
        fake_tty = mock.Mock()
        fake_tty.isatty.return_value = True
        with mock.patch("moonpad.cli.sys.stdout", fake_tty):
            with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=True):
                self.assertTrue(_supports_color())
            with mock.patch.dict(os.environ, {"NO_COLOR": "1", "TERM": "xterm-256color"}, clear=True):
                self.assertFalse(_supports_color())
            with mock.patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
                self.assertFalse(_supports_color())

    def test_config_ignores_unknown_legacy_keys_and_state_persists_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(
                json.dumps({"preset": "ipad-mini", "manage_tailscale": True, "unknown": 123}),
                encoding="utf-8",
            )
            cfg = MoonpadConfig.load(cfg_file)
            self.assertEqual(cfg.preset, "ipad-mini")

            st_file = Path(tmp) / "state.json"
            snap = {"backend": "gnome", "logical_monitors": [{"primary": True, "x": 0, "y": 0}]}
            st = RuntimeState(active=True, mode="extend", layout_snapshot=snap)
            st.save(st_file)
            loaded = RuntimeState.load(st_file)
            self.assertTrue(loaded.active)
            self.assertEqual(loaded.layout_snapshot, snap)
            loaded.clear(st_file)
            self.assertFalse(st_file.exists())

    def test_reactivate_preserves_original_snapshot_and_output(self) -> None:
        from moonpad.cli import _activate_virtual
        from moonpad.layout import LayoutResult
        from moonpad.virtual_display import VirtualDisplayResult

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            cfg_dir = Path(tmp) / "config"
            sunshine_conf = cfg_dir / "sunshine" / "sunshine.conf"
            sunshine_conf.parent.mkdir(parents=True)
            sunshine_conf.write_text("output_name = HDMI-A-1\n", encoding="utf-8")

            orig_snap = {"backend": "gnome", "logical_monitors": [{"primary": True, "x": 0, "y": 0}]}
            with mock.patch.dict(
                os.environ, {"XDG_STATE_HOME": str(state_dir), "XDG_CONFIG_HOME": str(cfg_dir)}
            ):
                RuntimeState(
                    active=True,
                    mode="extend",
                    preset="ipad-pro-13",
                    virtual_connector="HDMI-A-1",
                    primary_output="eDP-1",
                    previous_sunshine_output="eDP-1",
                    layout_snapshot=orig_snap,
                ).save()

                fake_vbackend = mock.Mock()
                fake_vbackend.name = "drm-edid"
                fake_vbackend.enable.return_value = VirtualDisplayResult("drm-edid", "HDMI-A-1")

                fake_lbackend = mock.Mock()
                fake_lbackend.name = "gnome"
                fake_lbackend.apply_extend.return_value = LayoutResult("gnome", "eDP-1", "HDMI-1", [])

                cfg = MoonpadConfig(primary_display="eDP-1")
                with (
                    mock.patch("moonpad.cli.select_virtual_backend", return_value=fake_vbackend),
                    mock.patch("moonpad.cli.select_layout_backend", return_value=fake_lbackend),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    rc = _activate_virtual(
                        cfg,
                        mode="extend",
                        preset_spec="ipad-pro-11",
                        position="left",
                        scale=1.5,
                        connector="auto",
                        restart_service=False,
                        non_interactive=True,
                        dry_run=False,
                    )

                self.assertEqual(rc, 0)
                fake_lbackend.capture_snapshot.assert_not_called()
                updated = RuntimeState.load()
                self.assertEqual(updated.previous_sunshine_output, "eDP-1")
                self.assertEqual(updated.layout_snapshot, orig_snap)
                self.assertEqual(updated.preset, "ipad-pro-11")


if __name__ == "__main__":
    unittest.main()
