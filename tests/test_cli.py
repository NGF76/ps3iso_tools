"""End-to-end tests for the command-line interface."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from ps3iso import __version__
from ps3iso.cli import main

from tests.iso_builder import build_ps3_iso


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.iso = self.tmp / "cli-game.iso"
        self.iso.write_bytes(build_ps3_iso())

    def tearDown(self):
        self._tmp.cleanup()

    def run_cli(self, *args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_version(self):
        code, out, _err = self.run_cli("version")
        self.assertEqual(code, 0)
        self.assertIn(__version__, out)
        self.assertIn("NGF76", out)
        self.assertNotIn("\x1b[", out)

    def test_help_has_branding_commands_and_examples(self):
        code, out, err = self.run_cli("--help")
        self.assertEqual(code, 0, err)
        self.assertIn("Developed by NGF76", out)
        self.assertIn("usage: ps3iso", out)
        self.assertIn("commands:", out)
        self.assertIn("examples:", out)
        self.assertIn("extract", out)
        self.assertNotIn("\x1b[", out)

    def test_help_color_always_keeps_readable_text(self):
        code, out, err = self.run_cli("--color", "always", "extract", "--help")
        self.assertEqual(code, 0, err)
        self.assertIn("\x1b[", out)
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", out)
        self.assertIn("usage: ps3iso extract", rendered)
        self.assertIn("--filesystem", rendered)
        self.assertIn("examples:", rendered)

    def test_global_color_option_before_shortcut(self):
        output = self.tmp / "colored-shortcut"
        code, out, err = self.run_cli(
            "--color",
            "always",
            str(self.iso),
            "-o",
            str(output),
            "--dry-run",
            "--no-progress",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("\x1b[", out)
        self.assertIn("Would extract", out)
        self.assertFalse(output.exists())

    def test_rich_info_and_tree_layout(self):
        code, out, err = self.run_cli("--color", "always", "info", str(self.iso))
        self.assertEqual(code, 0, err)
        self.assertIn("\x1b[", out)
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", out)
        lines = rendered.splitlines()
        self.assertIn("Test Game", lines[0])
        self.assertIn("BCUS00001", lines[0])
        self.assertTrue(set(lines[1].strip()) <= {"─", "-", "✦", "*", " "})
        self.assertTrue("✦" in lines[1] or "*" in lines[1])
        self.assertIn("  Filesystem:  ISO9660 (Joliet)", rendered)
        self.assertIn("  Image size:  ", rendered)

        code, out, err = self.run_cli(
            "--color", "always", "list", str(self.iso), "--tree"
        )
        self.assertEqual(code, 0, err)
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", out)
        self.assertIn("PS3_GAME/", rendered)
        self.assertTrue("❖ PS3_GAME/" in rendered or "# PS3_GAME/" in rendered)
        self.assertTrue("✧ PARAM.SFO" in rendered or "+ PARAM.SFO" in rendered)
        self.assertIn("\x1b[", out)
        self.assertTrue(" · " in rendered or " - " in rendered)
        self.assertNotIn("  ·  ", rendered)
        self.assertNotIn("  -  ", rendered)
        self.assertIn("directories", rendered)

        code, out, err = self.run_cli(
            "--color", "always", "list", str(self.iso), "--flat"
        )
        self.assertEqual(code, 0, err)
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", out)
        self.assertIn("KiB", rendered)

    def test_rich_verify_uses_structured_success_and_failure(self):
        output = self.tmp / "rich-verify"
        manifest = self.tmp / "rich-verify.json"
        code, _out, err = self.run_cli(
            "extract",
            str(self.iso),
            "-o",
            str(output),
            "--manifest",
            str(manifest),
            "--no-progress",
        )
        self.assertEqual(code, 0, err)

        code, out, err = self.run_cli(
            "--color", "always", "verify", str(output), "--manifest", str(manifest)
        )
        self.assertEqual(code, 0, err)
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", out)
        self.assertIn("Verification passed", rendered)
        self.assertIn("Mode:", rendered)
        self.assertIn("full (SHA-256)", rendered)
        self.assertIn("Checked:", rendered)

        target = output / "PS3_GAME/PARAM.SFO"
        target.write_bytes(b"broken")
        code, _out, err = self.run_cli(
            "--color", "always", "verify", str(output), "--manifest", str(manifest)
        )
        self.assertEqual(code, 1)
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", err)
        self.assertIn("Verification failed", rendered)
        self.assertIn("Checked:", rendered)
        self.assertIn("Problems:", rendered)
        self.assertIn("size mismatch", rendered)

    def test_rich_error_uses_error_icon_layout(self):
        code, _out, err = self.run_cli(
            "--color", "always", "info", str(self.tmp / "missing.iso")
        )
        self.assertEqual(code, 3)
        self.assertNotIn("ps3iso: error:", err)
        self.assertIn("error:", err)
        self.assertIn("image not found", err)

    def test_json_output_never_contains_color_codes(self):
        output = self.tmp / "json-colored"
        code, out, err = self.run_cli(
            "extract",
            str(self.iso),
            "-o",
            str(output),
            "--json",
            "--color",
            "always",
            "--no-progress",
        )
        self.assertEqual(code, 0, err)
        self.assertNotIn("\x1b[", out)
        payload = json.loads(out)
        self.assertEqual(payload["title"], "Test Game")

    def test_info_json(self):
        code, out, _err = self.run_cli("info", str(self.iso), "--json")
        self.assertEqual(code, 0)
        info = json.loads(out)
        self.assertEqual(info["filesystem"], "ISO9660 (Joliet)")
        self.assertEqual(info["title"], "Test Game")
        self.assertEqual(info["title_id"], "BCUS00001")
        self.assertEqual(info["files"], 8)
        self.assertEqual(info["dirs"], 3)

    def test_list_json(self):
        code, out, _err = self.run_cli("list", str(self.iso), "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        paths = {entry["path"] for entry in payload["entries"]}
        self.assertIn("PS3_GAME/PARAM.SFO", paths)
        self.assertIn("PS3_GAME/USRDIR/café.txt", paths)

    def test_extract_and_shortcut(self):
        output = self.tmp / "cli-out"
        code, out, err = self.run_cli(
            "extract", str(self.iso), "-o", str(output), "--no-progress"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Test Game", out)
        self.assertTrue((output / "PS3_GAME/PARAM.SFO").is_file())

        shortcut = self.tmp / "shortcut"
        code, _out, err = self.run_cli(
            str(self.iso), "-o", str(shortcut), "--no-progress"
        )
        self.assertEqual(code, 0, err)
        self.assertTrue((shortcut / "PS3_DISC.SFB").is_file())

    def test_extract_json(self):
        output = self.tmp / "cli-json"
        code, out, err = self.run_cli(
            "extract",
            str(self.iso),
            "-o",
            str(output),
            "--json",
            "--no-progress",
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["output"], str(output))
        self.assertEqual(payload["files"], 8)
        self.assertEqual(payload["title"], "Test Game")
        self.assertTrue((output / "PS3_GAME/PARAM.SFO").is_file())

    def test_dry_run_writes_nothing(self):
        output = self.tmp / "dry-run"
        code, out, err = self.run_cli(
            "extract", str(self.iso), "-o", str(output), "--dry-run", "--no-progress"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Would extract", out)
        self.assertFalse(output.exists())

    def test_directory_input(self):
        # The folder contains exactly one ISO, so naming the ISO is optional.
        code, out, err = self.run_cli("info", str(self.tmp), "--json")
        self.assertEqual(code, 0, err)
        info = json.loads(out)
        self.assertEqual(info["title"], "Test Game")
        self.assertTrue(info["image"].endswith("cli-game.iso"))

        output = self.tmp / "folder-out"
        code, out, err = self.run_cli(
            str(self.tmp), "-o", str(output), "--no-progress"
        )
        self.assertEqual(code, 0, err)
        self.assertTrue((output / "PS3_GAME/PARAM.SFO").is_file())

    def test_errors_are_reported(self):
        code, _out, err = self.run_cli(
            "info", str(self.tmp / "missing.iso")
        )
        self.assertEqual(code, 3)
        self.assertIn("ps3iso: error:", err)

    def test_selective_extract_manifest_and_verify(self):
        output = self.tmp / "selected-out"
        manifest = self.tmp / "selected.json"
        code, out, err = self.run_cli(
            "extract",
            str(self.iso),
            "-o",
            str(output),
            "--include",
            "PS3_GAME/PARAM.SFO",
            "--manifest",
            str(manifest),
            "--no-progress",
        )
        self.assertEqual(code, 0, err)
        self.assertTrue((output / "PS3_GAME/PARAM.SFO").is_file())
        self.assertFalse((output / "PS3_GAME/USRDIR").exists())
        self.assertTrue(manifest.is_file())
        self.assertIn("Manifest:", out)

        code, out, err = self.run_cli(
            "verify", "--manifest", str(manifest), "--json"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["files"], 1)

        # Changing a file without changing its size is caught by the hash.
        target = output / "PS3_GAME/PARAM.SFO"
        data = bytearray(target.read_bytes())
        data[0] ^= 0xFF
        target.write_bytes(bytes(data))
        code, out, err = self.run_cli("verify", str(output), "--manifest", str(manifest))
        self.assertEqual(code, 1)
        self.assertIn("checksum mismatch", err)

    def test_verify_directly_against_image(self):
        output = self.tmp / "image-verify"
        code, _out, err = self.run_cli(
            "extract", str(self.iso), "-o", str(output), "--no-progress"
        )
        self.assertEqual(code, 0, err)

        # The containing folder also works instead of naming the ISO.
        code, out, err = self.run_cli(
            "verify", str(output), "--image", str(self.tmp), "--json"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["files"], 8)
        self.assertEqual(payload["directories"], 3)
        self.assertEqual(payload["mode"], "full")
        self.assertIsNone(payload["manifest"])
        self.assertTrue(payload["image"].endswith("cli-game.iso"))

        # Same size, different content: only full verification catches it.
        target = output / "PS3_GAME/EBOOT.BIN"
        original = target.read_bytes()
        tampered = bytearray(original)
        tampered[0] ^= 0xFF
        target.write_bytes(bytes(tampered))

        code, out, err = self.run_cli(
            "verify", str(output), "--image", str(self.iso), "--quick", "--json"
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["ok"])

        code, out, _err = self.run_cli(
            "verify", str(output), "--image", str(self.iso), "--json"
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertTrue(
            any("checksum mismatch" in error for error in payload["errors"]),
            payload["errors"],
        )
        target.write_bytes(original)

        (output / "extra.txt").write_text("extra", encoding="utf-8")
        code, out, err = self.run_cli(
            "verify", str(output), "--image", str(self.iso), "--json"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["extra"], 1)
        code, out, _err = self.run_cli(
            "verify",
            str(output),
            "--image",
            str(self.iso),
            "--strict",
            "--json",
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertTrue(
            any(
                "not present in the image" in error
                for error in payload["errors"]
            ),
            payload["errors"],
        )

        (output / "PS3_GAME/ICON0.PNG").unlink()
        code, out, _err = self.run_cli(
            "verify", str(output), "--image", str(self.iso), "--json"
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertTrue(
            any(
                "missing file: PS3_GAME/ICON0.PNG" in error
                for error in payload["errors"]
            ),
            payload["errors"],
        )

    def test_verify_image_defaults_to_folder_next_to_image(self):
        code, _out, err = self.run_cli(str(self.iso), "--no-progress")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.tmp / "cli-game").is_dir())

        code, out, err = self.run_cli(
            "verify", "--image", str(self.iso), "--json"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"], str(self.tmp / "cli-game"))

    def test_verify_auto_discovers_selected_folder(self):
        code, _out, err = self.run_cli(str(self.iso), "--no-progress")
        self.assertEqual(code, 0, err)
        output = self.tmp / "cli-game"
        self.assertTrue((output / "PS3_GAME").is_dir())

        # Passing the folder containing the ISO works without --image or a
        # separate output folder argument.
        code, out, err = self.run_cli("verify", str(self.tmp), "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"], str(output))
        self.assertTrue(payload["image"].endswith("cli-game.iso"))
        self.assertIsNone(payload["manifest"])
        self.assertEqual(payload["mode"], "full")

        cwd = os.getcwd()
        try:
            # A bare `verify` in the selected folder works too.
            os.chdir(self.tmp)
            code, out, err = self.run_cli("verify", "--json")
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["ok"])

            # Selecting the extracted folder finds the sibling ISO.
            os.chdir(output)
            code, out, err = self.run_cli("verify", "--json")
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["output"], str(output))
            self.assertTrue(payload["image"].endswith("cli-game.iso"))
        finally:
            os.chdir(cwd)

        # Selecting the ISO file directly uses the folder next to it.
        code, out, err = self.run_cli("verify", str(self.iso), "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["ok"])

        # Automatic verification performs full hashing by default.
        target = output / "PS3_GAME/PARAM.SFO"
        original = target.read_bytes()
        tampered = bytearray(original)
        tampered[0] ^= 0xFF
        target.write_bytes(bytes(tampered))

        code, out, _err = self.run_cli("verify", str(self.tmp), "--json")
        self.assertEqual(code, 1)
        self.assertTrue(
            any(
                "checksum mismatch" in error
                for error in json.loads(out)["errors"]
            )
        )
        code, out, err = self.run_cli(
            "verify", str(self.tmp), "--quick", "--json"
        )
        self.assertEqual(code, 0, err)
        target.write_bytes(original)

    def test_verify_custom_folder_and_in_place_extraction(self):
        custom = self.tmp / "My Backup"
        code, _out, err = self.run_cli(
            "extract", str(self.iso), "-o", str(custom), "--no-progress"
        )
        self.assertEqual(code, 0, err)

        code, out, err = self.run_cli("verify", str(self.tmp), "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"], str(custom))

        # Extracted files can also sit directly beside the ISO.
        in_place = self.tmp / "in-place"
        in_place.mkdir()
        iso = in_place / "disc.iso"
        iso.write_bytes(build_ps3_iso())
        code, _out, err = self.run_cli(
            "extract",
            str(iso),
            "-o",
            str(in_place),
            "--continue",
            "--no-progress",
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(iso.is_file())
        self.assertTrue((in_place / "PS3_GAME").is_dir())

        code, out, err = self.run_cli(
            "verify", str(in_place), "--strict", "--json"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"], str(in_place))
        self.assertTrue(payload["image"].endswith("disc.iso"))
        self.assertEqual(payload["extra"], 0)

        code, out, err = self.run_cli(
            "verify", "--image", str(iso), "--strict", "--json"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["output"], str(in_place))
        self.assertTrue(payload["ok"])

    def test_verify_source_validation(self):
        code, _out, err = self.run_cli("verify", str(self.tmp))
        self.assertEqual(code, 4)
        self.assertIn("no extracted folder found", err)

        isolated = self.tmp / "no-image-parent" / "folder"
        isolated.mkdir(parents=True)
        code, _out, err = self.run_cli("verify", str(isolated))
        self.assertEqual(code, 3)
        self.assertIn("no .iso image found", err)

        manifest = self.tmp / "empty.json"
        manifest.write_text("{}", encoding="utf-8")
        code, _out, err = self.run_cli(
            "verify",
            str(self.tmp),
            "--manifest",
            str(manifest),
            "--image",
            str(self.iso),
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot be used together", err)

        code, _out, err = self.run_cli(
            "verify", str(self.tmp), "--image", str(self.iso), "--jobs", "0"
        )
        self.assertEqual(code, 2)
        self.assertIn("--jobs must be at least 1", err)

    def test_extract_verify_manifest_option(self):
        output = self.tmp / "verified-out"
        manifest = self.tmp / "verified.json"
        code, out, err = self.run_cli(
            "extract",
            str(self.iso),
            "-o",
            str(output),
            "--manifest",
            str(manifest),
            "--verify-manifest",
            str(manifest),
            "--no-progress",
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(manifest.read_text(encoding="utf-8"))["entries"])

    def test_extract_json_reports_new_fields(self):
        output = self.tmp / "json-new"
        code, out, err = self.run_cli(
            "extract",
            str(self.iso),
            "-o",
            str(output),
            "--exclude",
            "PS3_GAME/USRDIR/**",
            "--json",
            "--no-progress",
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["failed"], 0)
        self.assertFalse(payload["verified"])
        self.assertIsNone(payload["manifest"])
        self.assertGreater(payload["skipped"], 0)

    def test_force_and_continue_conflict(self):
        code, _out, err = self.run_cli(
            "extract",
            str(self.iso),
            "-o",
            str(self.tmp / "x"),
            "--force",
            "--continue",
            "--no-progress",
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot be used together", err)


if __name__ == "__main__":
    unittest.main()
