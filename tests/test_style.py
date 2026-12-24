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
    format_panel,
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
        self.assertIn("\x1b[", lines[11])  # example command is highlighted

    def test_cosmic_brand_header_alignment_and_fallbacks(self):
        for unicode in (True, False):
            theme = Theme(color=True, unicode=unicode, tty=True)
            header = brand_header(
                theme, "1.2.3", "NGF76", "First line\nSecond line"
            )
            lines = header.splitlines()
            frame = lines[:7]  # starfield, frame, horizon, frame, starfield
            widths = [theme.visible_len(line) for line in frame]
            self.assertEqual(len(set(widths)), 1, widths)
            rendered = _ANSI_RE.sub("", header)
            self.assertIn("PS3ISO", rendered)
            self.assertIn("NGF76", rendered)
            self.assertIn("First line", rendered)
            self.assertIn("Second line", rendered)
            self.assertIn("ARCHIVE GATE", rendered)
            if unicode:
                self.assertIn("✦", rendered)
                self.assertIn("✧", rendered)
                self.assertIn("╭", rendered)
            else:
                self.assertNotIn("✦", rendered)
                self.assertIn("+", rendered)

    def test_starfield_and_constellation_are_adaptive(self):
        rich = Theme(color=True, unicode=True, tty=True)
        field = rich.starfield(58)
        self.assertEqual(rich.visible_len(field), 58)
        self.assertIn("✦", _ANSI_RE.sub("", field))
        self.assertIn("\x1b[", field)
        reversed_field = rich.starfield(58, reverse=True)
        self.assertEqual(rich.visible_len(reversed_field), 58)
        self.assertNotEqual(_ANSI_RE.sub("", field), _ANSI_RE.sub("", reversed_field))

        ascii_field = Theme(color=True, unicode=False, tty=True).starfield(58)
        rendered = _ANSI_RE.sub("", ascii_field)
        self.assertEqual(len(rendered), 58)
        self.assertTrue(set(rendered) <= {" ", ".", "*", "+"})

        rule = rich.constellation(48, "✦")
        self.assertEqual(rich.visible_len(rule), 48)
        self.assertIn("✦", _ANSI_RE.sub("", rule))
        plain = Theme(color=False, unicode=False)
        self.assertEqual(plain.constellation(12, "*"), "-" * 12)

    def test_gradient_spans_nebula_colors_without_changing_text(self):
        theme = Theme(color=True, unicode=True, tty=True)
        styled = theme.gradient("PS3ISO", bold=True)
        self.assertEqual(_ANSI_RE.sub("", styled), "PS3ISO")
        self.assertIn("38;5;51", styled)  # cyan start
        self.assertIn("38;5;207", styled)  # magenta end
        self.assertIn("1;38;5;", styled)  # bold ramp for titles
        plain = Theme(color=False, unicode=True)
        self.assertEqual(plain.gradient("PS3ISO"), "PS3ISO")
        self.assertEqual(plain.gradient(""), "")

    def test_format_panel_adds_data_spine_only_when_rich(self):
        theme = Theme(color=True, unicode=True, tty=True)
        lines = format_panel(
            theme, [("Mode", "full"), ("Output", "/games/Blur")]
        )
        rendered = [_ANSI_RE.sub("", line) for line in lines]
        self.assertEqual(
            rendered,
            [
                "  │  Mode:        full",
                "  │  Output:      /games/Blur",
            ],
        )
        self.assertTrue(all("\x1b[" in line for line in lines))
        plain = format_panel(
            Theme(color=False, unicode=False), [("Mode", "full")]
        )
        self.assertEqual(plain, ["  Mode:        full"])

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
        self.assertIn("✦", output)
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
