"""Tests for terminal styling helpers and the progress display."""

from __future__ import annotations

import contextlib
import io
import os
import re
import unittest
from unittest import mock

from ps3iso.extract import Progress
from ps3iso.style import (
    Theme,
    brand_header,
    format_key_values,
    style_help_text,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class FakeStream(io.StringIO):
    def __init__(self, tty: bool, encoding: str = "utf-8") -> None:
        super().__init__()
        self._tty = tty
        self._encoding = encoding

    @property
    def encoding(self):
        return self._encoding

    def isatty(self) -> bool:
        return self._tty


def _clean_env(**extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("NO_COLOR", "CLICOLOR_FORCE", "FORCE_COLOR", "TERM")
    }
    env.update(extra)
    return mock.patch.dict(os.environ, env, clear=True)


class StyleTests(unittest.TestCase):
    def test_theme_detects_tty_color_and_unicode(self):
        with _clean_env(TERM="xterm-256color"):
            tty = Theme.detect(FakeStream(True, "utf-8"))
            self.assertTrue(tty.color)
            self.assertTrue(tty.unicode)
            self.assertTrue(tty.tty)
            self.assertTrue(tty.rich)

            piped = Theme.detect(FakeStream(False, "utf-8"))
            self.assertFalse(piped.color)
            self.assertTrue(piped.unicode)
            self.assertFalse(piped.tty)
            self.assertFalse(piped.rich)

            ascii_tty = Theme.detect(FakeStream(True, "ascii"))
            self.assertTrue(ascii_tty.color)
            self.assertFalse(ascii_tty.unicode)
            self.assertTrue(ascii_tty.rich)

    def test_no_color_and_explicit_modes(self):
        with _clean_env(TERM="xterm-256color", NO_COLOR="1"):
            self.assertFalse(Theme.detect(FakeStream(True)).color)
            self.assertTrue(
                Theme.detect(FakeStream(True), mode="always").color
            )
        with _clean_env(TERM="dumb"):
            self.assertFalse(Theme.detect(FakeStream(True)).color)
        with _clean_env(TERM="xterm-256color", FORCE_COLOR="1"):
            self.assertTrue(Theme.detect(FakeStream(False)).color)
        with _clean_env(TERM="xterm-256color"):
            self.assertFalse(
                Theme.detect(FakeStream(True), mode="never").color
            )

    def test_brand_header_and_help_styling(self):
        theme = Theme(color=True, unicode=True, tty=True)
        header = brand_header(theme, "1.2.3", "NGF76", "Tagline")
        self.assertIn("\x1b[", header)
        self.assertIn("1.2.3", header)
        self.assertIn("NGF76", header)
        self.assertIn("─", header)
        self.assertIn("Tagline", header)

        plain = brand_header(Theme(color=False, tty=False), "1.2.3", "NGF76")
        self.assertEqual(plain, "ps3iso 1.2.3 (developed by NGF76)")
        self.assertNotIn("\x1b[", plain)

        sample = (
            "usage: ps3iso extract [-h]\n"
            "\n"
            "commands:\n"
            "  extract     extract an image\n"
            "\n"
            "options:\n"
            "  --filesystem {auto,udf}\n"
            "                        filesystem to read\n"
            "  --verify    check files\n"
            "\n"
            "examples:\n"
            "  ps3iso extract game.iso\n"
        )
        styled = style_help_text(sample, theme)
        self.assertIn("\x1b[", styled)
        rendered = _ANSI_RE.sub("", styled)
        self.assertEqual(rendered, sample)
        lines = styled.splitlines()
        self.assertIn("\x1b[", lines[3])  # command name in commands section
        self.assertIn("\x1b[", lines[6])  # standalone option line
        self.assertIn("\x1b[", lines[8])  # option with inline description
        self.assertNotIn("\x1b[36m", lines[11])  # examples stay plain

    def test_key_value_rows_share_aligned_label_column(self):
        theme = Theme(color=True, unicode=True, tty=True)
        lines = format_key_values(
            theme, [("Filesystem", "UDF"), ("Output", "/games/Blur")]
        )
        rendered = [_ANSI_RE.sub("", line) for line in lines]
        self.assertEqual(
            rendered,
            [
                "  Filesystem:  UDF",
                "  Output:      /games/Blur",
            ],
        )
        self.assertTrue(all("\x1b[" in line for line in lines))

        plain = format_key_values(
            Theme(color=False, unicode=False),
            [("Mode", "full (SHA-256)"), ("Checked", "3 entries")],
        )
        self.assertEqual(
            plain,
            [
                "  Mode:        full (SHA-256)",
                "  Checked:     3 entries",
            ],
        )

    def test_key_value_rows_hang_multiline_values(self):
        lines = format_key_values(
            Theme(color=False, unicode=False), [("Note", "first\nsecond")]
        )
        self.assertEqual(
            lines,
            [
                "  Note:        first",
                "               second",
            ],
        )

    def test_progress_bar_is_colored_and_stays_within_width(self):
        stream = FakeStream(True, "utf-8")
        with _clean_env(TERM="xterm-256color"), mock.patch(
            "ps3iso.extract.shutil.get_terminal_size",
            return_value=os.terminal_size((80, 24)),
        ), contextlib.redirect_stderr(stream):
            progress = Progress(4, 10 * 1024 * 1024, True, color_mode="auto")
            progress.add(
                4 * 1024 * 1024,
                "PS3_GAME/USRDIR/a_really_long_file_name_that_needs_clipping.bin",
            )
            progress.finish()
        output = stream.getvalue()
        self.assertIn("\x1b[", output)
        self.assertIn("█", output)
        self.assertIn("40%", output)
        self.assertIn("…", output)
        frames = [part for part in output.split("\r") if part.strip()]
        visible_theme = Theme(color=False, unicode=False)
        for frame in frames:
            self.assertLessEqual(visible_theme.visible_len(frame), 79)

    def test_progress_verbose_plain_format_is_preserved(self):
        stream = FakeStream(False, "utf-8")
        with contextlib.redirect_stderr(stream):
            progress = Progress(
                3, 10, False, verbose=True, color_mode="never"
            )
            progress.add(1, "written.txt")
            progress.add(1, "skipped.txt", skipped=True)
            progress.add(0, "broken.txt", failed=True)
        output = stream.getvalue()
        self.assertIn("write  written.txt", output)
        self.assertIn("skip   skipped.txt", output)
        self.assertIn("FAILED broken.txt", output)
        self.assertNotIn("\x1b[", output)


if __name__ == "__main__":
    unittest.main()
