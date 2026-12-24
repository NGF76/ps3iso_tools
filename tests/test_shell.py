"""Tests for the interactive shell, saved commands and history."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ps3iso.cli import main as cli_main
from ps3iso.shell import Shell, ShellExit

from tests.iso_builder import build_ps3_iso


class ShellTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.iso = self.tmp / "shell-game.iso"
        self.iso.write_bytes(build_ps3_iso())
        self.commands = self.tmp / "config/commands.json"
        self.history = self.tmp / "state/history"
        self._cwd = os.getcwd()
        self.out = io.StringIO()
        self.err = io.StringIO()
        self.shell = self._make_shell()

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _make_shell(self, no_history=False):
        return Shell(
            commands_path=self.commands,
            history_path=self.history,
            interactive=False,
            no_history=no_history,
            out=self.out,
            err=self.err,
        )

    def _run(self, shell, line):
        with contextlib.redirect_stdout(io.StringIO()):
            return shell.execute(line)

    def test_save_list_run_and_reload(self):
        code = self.shell.execute('save blur info "%s"' % self.iso)
        self.assertEqual(code, 0)
        self.assertIn("Saved blur", self.out.getvalue())
        self.assertTrue(self.commands.is_file())

        stored = json.loads(self.commands.read_text(encoding="utf-8"))
        self.assertEqual(stored["blur"][0], "info")
        self.assertIn(str(self.iso), stored["blur"])

        # Bare saved names work and accept extra arguments.
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = self.shell.execute("blur --json")
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["title"], "Test Game")

        # A new shell instance reloads the saved command from disk.
        other = self._make_shell()
        self.assertIn("blur", other.saved)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = other.execute("run blur --json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["title_id"], "BCUS00001")

    def test_save_expands_environment_and_home(self):
        with mock.patch.dict(os.environ, {"SHELLTEST_DIR": str(self.tmp)}):
            code = self.shell.execute(
                'save demo info "$SHELLTEST_DIR/shell-game.iso"'
            )
        self.assertEqual(code, 0)
        stored = json.loads(self.commands.read_text(encoding="utf-8"))
        self.assertEqual(stored["demo"], ["info", str(self.iso)])

    def test_save_rejects_reserved_and_invalid_names(self):
        code = self.shell.execute("save info extract somewhere")
        self.assertEqual(code, 2)
        self.assertIn("built-in", self.err.getvalue())

        self.err.seek(0)
        self.err.truncate()
        code = self.shell.execute("save bad/name extract somewhere")
        self.assertEqual(code, 2)
        self.assertIn("may only contain", self.err.getvalue())

    def test_save_requires_force_to_replace(self):
        self.assertEqual(self.shell.execute("save demo version"), 0)
        self.assertEqual(self.shell.execute("save demo version"), 2)
        self.assertEqual(self.shell.execute("save --force demo version"), 0)

        self.shell.execute("forget demo")
        self.assertNotIn("demo", self.shell.saved)
        self.assertEqual(self.shell.execute("forget demo"), 2)

    def test_history_persists_and_suppresses_duplicates(self):
        self._run(self.shell, "version")
        self._run(self.shell, "version")
        self.assertEqual(self.shell.history, ["version"])
        self.assertEqual(
            self.history.read_text(encoding="utf-8").splitlines(), ["version"]
        )

        other = self._make_shell()
        self.assertEqual(other.history, ["version"])
        other.execute("history")
        self.assertIn("version", self.out.getvalue())

    def test_history_export_and_clear(self):
        self._run(self.shell, "version")
        export = self.tmp / "commands.txt"
        code = self.shell.execute("history export %s" % export)
        self.assertEqual(code, 0)
        self.assertIn("version", export.read_text(encoding="utf-8"))

        code = self.shell.execute("history clear")
        self.assertEqual(code, 0)
        self.assertEqual(self.shell.history, [])
        self.assertEqual(self.history.read_text(encoding="utf-8"), "")

    def test_no_history_does_not_write(self):
        shell = self._make_shell(no_history=True)
        self._run(shell, "version")
        self.assertEqual(shell.history, [])
        self.assertFalse(self.history.exists())

    def test_path_shortcut_extracts(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = self.shell.execute(
                '"%s" --dry-run --no-progress' % self.iso
            )
        self.assertEqual(code, 0)
        self.assertIn("Would extract", stdout.getvalue())
        self.assertFalse((self.tmp / "shell-game").exists())

    def test_verify_in_selected_folder(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = self.shell.execute(
                "extract %s --no-progress" % self.iso
            )
        self.assertEqual(code, 0)
        code = self.shell.execute("cd %s" % self.tmp)
        self.assertEqual(code, 0)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = self.shell.execute("verify --json")
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"], str(self.tmp / "shell-game"))
        self.assertTrue(payload["image"].endswith("shell-game.iso"))

    def test_navigation_and_unknown_commands(self):
        code = self.shell.execute("cd %s" % self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(Path.cwd(), self.tmp)

        self.shell.execute("pwd")
        self.assertIn(str(self.tmp), self.out.getvalue())

        self.shell.execute("ls")
        self.assertIn("shell-game.iso", self.out.getvalue())

        code = self.shell.execute("definitely-not-a-command")
        self.assertEqual(code, 2)
        self.assertIn("unknown command", self.err.getvalue())

    def test_rich_banner_and_prompt(self):
        out = io.StringIO()
        shell = Shell(
            commands_path=self.commands,
            history_path=self.history,
            interactive=True,
            no_history=True,
            out=out,
            err=io.StringIO(),
            color_mode="always",
        )
        shell._print_banner()
        self.assertIn("\x1b[", out.getvalue())
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
        self.assertIn("ORBIT CONTROLS", rendered)
        self.assertTrue("✦" in rendered or "*" in rendered)
        for hint in ("Tab", "Ctrl+R", "help", "saved", "exit"):
            self.assertIn(hint, rendered)

        prompt = shell._prompt()
        self.assertIn("\x1b[", prompt)
        visible = re.sub(r"\x1b\[[0-9;]*m", "", prompt)
        visible = visible.replace("\001", "").replace("\002", "")
        self.assertTrue(visible.startswith(("◉ ps3iso [", "o ps3iso [")))
        self.assertTrue(visible.endswith(("] ➜ ", "] -> ")))

    def test_saved_command_recursion_is_stopped(self):
        self.assertEqual(self.shell.execute("save loop loop"), 0)
        self.err.seek(0)
        self.err.truncate()
        code = self.shell.execute("loop")
        self.assertEqual(code, 2)
        self.assertIn("recursion limit", self.err.getvalue())

    def test_tab_completion_commands_saved_and_options(self):
        self.assertEqual(self.shell.execute("save demo version"), 0)

        matches = self.shell._completions_for([], "ex")
        self.assertIn("extract", matches)

        matches = self.shell._completions_for([], "de")
        self.assertIn("demo", matches)

        matches = self.shell._completions_for(["run"], "")
        self.assertIn("demo", matches)
        matches = self.shell._completions_for(["forget"], "de")
        self.assertIn("demo", matches)

        matches = self.shell._completions_for(
            ["extract", "game.iso"], "--f"
        )
        self.assertIn("--force", matches)
        self.assertIn("--filesystem", matches)

        matches = self.shell._completions_for(
            ["extract", "game.iso"], "--in"
        )
        self.assertIn("--include", matches)

        matches = self.shell._completions_for([], "ver")
        self.assertIn("verify", matches)

        matches = self.shell._completions_for(
            ["verify", "folder"], "--qu"
        )
        self.assertIn("--quick", matches)

        matches = self.shell._completions_for(
            ["extract", "game.iso", "--filesystem"], ""
        )
        self.assertEqual(matches, ["auto", "udf", "iso9660"])

        matches = self.shell._completions_for(["save", "demo"], "inf")
        self.assertIn("info", matches)

        matches = self.shell._completions_for(["demo"], "--js")
        self.assertEqual(matches, ["--json"])

    def test_tab_completion_paths(self):
        game = self.tmp / "My Game"
        game.mkdir()
        plain = self.tmp / "afile.bin"
        plain.write_bytes(b"x")

        matches = self.shell._completions_for(
            ["extract"], str(self.tmp) + "/My"
        )
        self.assertEqual(matches, [str(self.tmp) + "/My\\ Game/"])

        matches = self.shell._completions_for(
            ["cd"], str(self.tmp) + "/a"
        )
        self.assertEqual(matches, [])

        matches = self.shell._completions_for(
            ["cd"], str(self.tmp) + "/My"
        )
        self.assertEqual(matches, [str(self.tmp) + "/My\\ Game/"])

        matches = self.shell._completions_for(
            ["extract"], str(self.tmp) + "/af"
        )
        self.assertEqual(matches, [str(self.tmp) + "/afile.bin"])

    def test_typo_suggestions(self):
        self.err.seek(0)
        self.err.truncate()
        code = self.shell.execute("extrakt something")
        self.assertEqual(code, 2)
        self.assertIn("did you mean", self.err.getvalue())
        self.assertIn("extract", self.err.getvalue())

    def test_exit_raises(self):
        with self.assertRaises(ShellExit) as caught:
            self.shell.execute("exit")
        self.assertEqual(caught.exception.code, 0)

    def test_run_from_stdin_stops_at_exit(self):
        shell = self._make_shell()
        stdout = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("version\nexit\nversion\n")):
            with contextlib.redirect_stdout(stdout):
                code = shell.run()
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue().count("0.1.0"), 1)

    def test_cli_shell_command(self):
        stdout = io.StringIO()
        env = {
            "XDG_CONFIG_HOME": str(self.tmp / "cli-config"),
            "XDG_STATE_HOME": str(self.tmp / "cli-state"),
        }
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(stdout):
                code = cli_main(["shell", "--no-history", "-c", "version"])
        self.assertEqual(code, 0)
        self.assertIn("0.1.0", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
