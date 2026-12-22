"""End-to-end CLI tests (dry-run & inspection commands)."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from moonpad.cli import main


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
        rc, out, err = _run_cli(["on", "--preset", "ipad-pro-13", "--position", "left", "--dry-run"])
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


if __name__ == "__main__":
    unittest.main()
