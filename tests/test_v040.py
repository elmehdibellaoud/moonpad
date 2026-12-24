"""Tests for v0.4.0 upgrades: workflow profiles, custom user presets, QR SVG, and Local Web UI HTTP API."""

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from moonpad.cli import main
from moonpad.completion import generate_completion
from moonpad.config import MoonpadConfig
from moonpad.edid import parse_edid
from moonpad.hardware import DrmConnector
from moonpad.presets import compute_auto_scale, resolve_preset
from moonpad.profiles import (
    custom_presets_from_config,
    delete_custom_preset,
    delete_profile,
    list_profiles,
    resolve_profile,
    save_custom_preset,
    save_profile,
)
from moonpad.tui import TuiActions, TuiController
from moonpad.web import WebActions, create_web_server, qr_svg


class TestWorkflowProfilesAndCustomPresets(unittest.TestCase):
    def test_builtin_and_user_workflow_profiles_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                cfg = MoonpadConfig()
                names = [p.id for p in list_profiles(cfg)]
                self.assertIn("coding", names)
                self.assertIn("drawing", names)
                self.assertIn("movie", names)

                coding = resolve_profile("coding", cfg)
                self.assertEqual(coding.rotate, "90")
                self.assertEqual(coding.tune_profile, "reading")

                saved = save_profile(
                    cfg,
                    "desk-vertical",
                    mode="extend",
                    preset="ipad-pro-11-120",
                    position="left",
                    rotate="270",
                    scale="auto",
                    hdr=True,
                    audio="laptop",
                    tune_profile="usb",
                    description="My desk vertical setup",
                )
                self.assertEqual(saved.id, "desk-vertical")

                reloaded = MoonpadConfig.load()
                loaded_prof = resolve_profile("desk-vertical", reloaded)
                self.assertEqual(loaded_prof.preset, "ipad-pro-11-120")
                self.assertEqual(loaded_prof.rotate, "270")
                self.assertEqual(loaded_prof.tune_profile, "usb")
                self.assertTrue(loaded_prof.hdr)

                self.assertTrue(delete_profile(reloaded, "desk-vertical"))
                self.assertFalse(delete_profile(reloaded, "coding"))  # built-in protected

                with self.assertRaises(ValueError):
                    save_profile(reloaded, "Bad Name!", mode="extend")
                with self.assertRaises(ValueError):
                    save_profile(reloaded, "bad-tune", tune_profile="nonexistent")

    def test_custom_user_tablet_preset_edid_and_autodpi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                cfg = MoonpadConfig()
                save_custom_preset(
                    cfg,
                    "galaxy-tab-s9-ultra",
                    2960,
                    1848,
                    120,
                    diagonal_inches=14.6,
                    hdr_default=True,
                    display_name="Galaxy Tab S9 Ultra",
                )

                reloaded = MoonpadConfig.load()
                custom_map = custom_presets_from_config(reloaded)
                self.assertIn("galaxy-tab-s9-ultra", custom_map)

                preset = resolve_preset("galaxy-tab-s9-ultra", extra_presets=custom_map)
                self.assertEqual((preset.primary_mode.width, preset.primary_mode.height), (2960, 1848))
                self.assertEqual(preset.primary_mode.refresh_hz, 120)
                self.assertTrue(preset.hdr_default)

                # Builds valid 384-byte HDR + DisplayID 1.3 EDID
                raw = preset.build_edid()
                self.assertEqual(len(raw), 384)
                parsed = parse_edid(raw)
                self.assertTrue(parsed.valid_header)
                self.assertTrue(parsed.checksums_ok)
                self.assertTrue(parsed.hdr_capable)
                self.assertEqual(parsed.modes[0].source, "displayid")

                # Auto-DPI computes ~239 PPI / 110 DPI => 2.0x
                self.assertEqual(compute_auto_scale(preset, primary_logical_dpi=110.0), 2.0)

                self.assertTrue(delete_custom_preset(reloaded, "galaxy-tab-s9-ultra"))
                self.assertEqual(custom_presets_from_config(MoonpadConfig.load()), {})

    def test_profile_cli_and_tui_key_and_completions(self) -> None:
        fake_conns = [
            DrmConnector("card0", 0, "eDP-1", "connected", "enabled", Path("/s/e"), Path("/d/e"), True, False),
            DrmConnector("card0", 0, "HDMI-A-1", "disconnected", "disabled", Path("/s/h"), Path("/d/h"), False, False),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "XDG_CONFIG_HOME": str(Path(tmp) / "cfg"),
                "XDG_STATE_HOME": str(Path(tmp) / "state"),
            }
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("moonpad.cli.discover_drm_connectors", return_value=fake_conns),
                mock.patch("moonpad.virtual_display.discover_drm_connectors", return_value=fake_conns),
            ):
                for argv in (
                    ["profile", "list"],
                    ["profile", "apply", "coding", "--dry-run"],
                    ["on", "--profile", "drawing", "--dry-run"],
                    ["profile", "save-preset", "my-tab", "2560x1600@120", "--diagonal", "11.5", "--hdr"],
                    ["edid", "my-tab"],
                ):
                    with self.subTest(argv=argv):
                        out, err = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = main(argv)
                        self.assertEqual(rc, 0, err.getvalue())

        ctrl = TuiController.from_config(MoonpadConfig())
        actions = TuiActions(
            enable_extend=lambda _c: "ok",
            enable_only=lambda _c: "ok",
            enable_mirror=lambda _c: "ok",
            disable=lambda _c: "ok",
            save_config=lambda _c: "ok",
        )
        self.assertTrue(ctrl.handle_key("w", actions))
        self.assertEqual(ctrl.rotate, "90")  # 'coding' is first built-in profile

        for shell in ("bash", "zsh", "fish"):
            script = generate_completion(shell)
            self.assertIn("profile", script)
            self.assertIn("web", script)
            self.assertIn("coding", script)


class TestLocalWebUiAndQr(unittest.TestCase):
    def test_qr_svg_generator(self) -> None:
        svg_short = qr_svg("http://127.0.0.1:47995/")
        self.assertTrue(svg_short.startswith("<svg "))
        self.assertIn("<rect ", svg_short)
        svg_long = qr_svg("http://192.168.1.42:47995/?token=987654&mode=sidecar")
        self.assertIn("</svg>", svg_long)
        with self.assertRaises(ValueError):
            qr_svg("x" * 200)

    def test_web_server_html_auth_and_rest_api(self) -> None:
        calls: list[tuple[str, object]] = []
        actions = WebActions(
            enable_extend=lambda b: (calls.append(("on", b)) or "extended ok"),
            enable_only=lambda b: (calls.append(("only", b)) or "only ok"),
            enable_mirror=lambda: (calls.append(("mirror", None)) or "mirror ok"),
            disable=lambda b: (calls.append(("off", b)) or "off ok"),
            apply_profile=lambda n: (calls.append(("profile", n)) or f"profile {n} ok"),
            apply_tune=lambda p: (calls.append(("tune", p)) or f"tune {p} ok"),
            save_config=lambda b: (calls.append(("save", b)) or "saved ok"),
        )
        server = create_web_server(
            MoonpadConfig(), actions, host="127.0.0.1", port=0, token="424242"
        )
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. Index HTML loads without token (UI prompts for PIN)
            with urlopen(f"{base}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("MoonPad", html)
                self.assertIn("Visual Display Arrangement", html)

            # 2. API without token => 401
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"{base}/api/status")
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # 3. API with X-MoonPad-Token => 200 + full JSON payload + QR SVG
            req = Request(f"{base}/api/status", headers={"X-MoonPad-Token": "424242"})
            with urlopen(req) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("version", data)
                self.assertTrue(data["network"]["auth_required"])
                self.assertIn("<svg ", data["network"]["qr_svg"])
                self.assertGreaterEqual(len(data["options"]["profiles"]), 5)

            # 4. API with query ?token=... works too
            with urlopen(f"{base}/api/profiles?token=424242") as resp:
                pdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(any(p["id"] == "coding" for p in pdata["profiles"]))

            with urlopen(f"{base}/api/doctor?token=424242") as resp:
                ddata = json.loads(resp.read().decode("utf-8"))
                self.assertIsInstance(ddata["checks"], list)

            # 5. POST actions dispatch cleanly
            def _post(path: str, payload: dict) -> dict:
                r = Request(
                    f"{base}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-MoonPad-Token": "424242"},
                    method="POST",
                )
                with urlopen(r) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            self.assertTrue(_post("/api/on", {"preset": "ipad-pro-13", "position": "left", "scale": "auto"})["ok"])
            self.assertTrue(_post("/api/only", {"preset": "ipad-mini", "rotate": "90"})["ok"])
            self.assertTrue(_post("/api/mirror", {})["ok"])
            self.assertTrue(_post("/api/profile/apply", {"name": "coding"})["ok"])
            self.assertTrue(_post("/api/tune", {"profile": "reading"})["ok"])
            self.assertTrue(_post("/api/config/save", {"position": "above"})["ok"])
            self.assertTrue(_post("/api/off", {"name": "default"})["ok"])

            kinds = [k for k, _ in calls]
            self.assertEqual(kinds, ["on", "only", "mirror", "profile", "tune", "save", "off"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
