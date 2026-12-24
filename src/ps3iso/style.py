"""Terminal presentation helpers: adaptive color, symbols and styling.

Output is styled only when it is useful and safe: colors are enabled for
interactive terminals (or explicitly with ``--color always``) and Unicode
symbols are used only when the stream encoding can represent them.  Redirected
output and test streams therefore stay plain and script-friendly.
"""

from __future__ import annotations

import os
import re
import sys
from typing import List, Optional, Sequence, TextIO, Tuple

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_OPTION_LINE_RE = re.compile(r"^(\s+)(\S.*?)(\s{2,})(\S.*)$")
_STANDALONE_OPTION_RE = re.compile(r"^(\s+)(-\S.*?)\s*$")

_RESET = "\x1b[0m"
_COLOR_MODES = ("auto", "always", "never")

# Neon nebula palette (256-color ANSI) used by the "otherworld" interface.
_CYAN = "38;5;51"
_SKY = "38;5;117"
_VIOLET = "38;5;141"
_MAGENTA = "38;5;207"
_MINT = "38;5;85"
_AMBER = "38;5;220"
_CORAL = "38;5;203"
_STEEL = "38;5;110"
_MUTED = "38;5;240"
_STARLIGHT = "38;5;231"
_COSMIC_RAMP = (51, 45, 39, 63, 99, 135, 141, 177, 213, 207)

_UNICODE = {
    "ok": "✦",
    "fail": "✘",
    "warn": "⚠",
    "bullet": "·",
    "arrow": "➜",
    "ellipsis": "…",
    "separator": "─",
    "dot": "•",
    "focus": "◈",
    "star": "✦",
    "spark": "✧",
    "orbit": "◉",
    "gate": "❖",
    "diamond": "◇",
    "wave": "≋",
    "comet": "☄",
}
_ASCII = {
    "ok": "+",
    "fail": "x",
    "warn": "!",
    "bullet": "-",
    "arrow": "->",
    "ellipsis": "...",
    "separator": "-",
    "dot": "*",
    "focus": ">",
    "star": "*",
    "spark": "+",
    "orbit": "o",
    "gate": "#",
    "diamond": "<>",
    "wave": "~",
    "comet": "*",
}


def resolve_color_mode(value: Optional[str]) -> str:
    """Normalise a ``--color`` value, defaulting to ``auto``."""

    if value in _COLOR_MODES:
        return value
    return "auto"


def _stream_isatty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def _color_enabled(stream: TextIO, mode: str) -> bool:
    mode = resolve_color_mode(mode)
    if mode == "never":
        return False
    if mode == "always":
        return True
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    force = os.environ.get("CLICOLOR_FORCE") or os.environ.get("FORCE_COLOR")
    if force and str(force).lower() not in ("0", "false", "no"):
        return True
    return _stream_isatty(stream)


def _unicode_enabled(stream: TextIO) -> bool:
    encoding = getattr(stream, "encoding", None)
    if not encoding:
        return False
    lowered = encoding.lower().replace("_", "-")
    return "utf" in lowered


class Theme:
    """Small, dependency-free styling helper bound to a terminal capability."""

    def __init__(
        self, color: bool = False, unicode: bool = True, tty: bool = False
    ) -> None:
        self.color = bool(color)
        self.unicode = bool(unicode)
        self.tty = bool(tty)

    @classmethod
    def detect(
        cls, stream: Optional[TextIO] = None, mode: str = "auto"
    ) -> "Theme":
        target = stream if stream is not None else sys.stdout
        return cls(
            color=_color_enabled(target, mode),
            unicode=_unicode_enabled(target),
            tty=_stream_isatty(target),
        )

    @property
    def rich(self) -> bool:
        """True when output should use the pretty (rather than plain) layout."""

        return self.color or self.tty

    def paint(self, text: object, *codes: str) -> str:
        value = str(text)
        if not self.color or not codes or not value:
            return value
        return "\x1b[%sm%s%s" % (";".join(codes), value, _RESET)

    # -- colors and emphasis ------------------------------------------------

    def bold(self, text: object) -> str:
        return self.paint(text, "1")

    def dim(self, text: object) -> str:
        return self.paint(text, "2", _MUTED)

    def heading(self, text: object) -> str:
        return self.paint(text, "1", _SKY)

    def accent(self, text: object) -> str:
        return self.paint(text, "1", _CYAN)

    def label(self, text: object) -> str:
        return self.paint(text, _STEEL)

    def success(self, text: object) -> str:
        return self.paint(text, "1", _MINT)

    def warning(self, text: object) -> str:
        return self.paint(text, "1", _AMBER)

    def error(self, text: object) -> str:
        return self.paint(text, "1", _CORAL)

    def info(self, text: object) -> str:
        return self.paint(text, _SKY)

    def muted(self, text: object) -> str:
        return self.paint(text, "2", _MUTED)

    def magenta(self, text: object) -> str:
        return self.paint(text, _MAGENTA)

    def yellow(self, text: object) -> str:
        return self.paint(text, _AMBER)

    def violet(self, text: object) -> str:
        return self.paint(text, "1", _VIOLET)

    def starlight(self, text: object) -> str:
        return self.paint(text, "1", _STARLIGHT)

    def gradient(self, text: object, *, bold: bool = False) -> str:
        """Color *text* across a cyan → violet → magenta nebula ramp."""

        value = str(text)
        if not self.color or not value:
            return value
        span = max(1, len(value) - 1)
        last = len(_COSMIC_RAMP) - 1
        output = []
        for index, char in enumerate(value):
            if char.isspace():
                output.append(char)
                continue
            color = _COSMIC_RAMP[round(index * last / span)]
            code = "1;38;5;%d" % color if bold else "38;5;%d" % color
            output.append("\x1b[%sm%s%s" % (code, char, _RESET))
        return "".join(output)

    # -- symbols and layout -------------------------------------------------

    def icon(self, name: str) -> str:
        table = _UNICODE if self.unicode else _ASCII
        return table.get(name, _UNICODE.get(name, ""))

    def rule(self, width: int = 44) -> str:
        char = self.icon("separator") or "-"
        return self.gradient(char * max(1, width))

    def visible_len(self, text: str) -> int:
        return len(_ANSI_RE.sub("", text))

    def pad(self, text: str, width: int, align: str = "left") -> str:
        visible = self.visible_len(text)
        gap = max(0, width - visible)
        if align == "right":
            return " " * gap + text
        return text + " " * gap


def brand_header(
    theme: Theme,
    version: str,
    author: str,
    tagline: Optional[str] = None,
    width: int = 58,
) -> str:
    """Render the cosmic identity banner used by help and the shell."""

    if not theme.rich:
        text = "ps3iso %s (developed by %s)" % (version, author)
        if tagline:
            text += "\n" + tagline
        return text

    width = max(44, width)
    if theme.unicode:
        tl, tr, bl, br, h, v = "╭", "╮", "╰", "╯", "─", "│"
    else:
        tl, tr, bl, br, h, v = "+", "+", "+", "+", "-", "|"
    star = theme.icon("star") or "*"
    spark = (theme.icon("spark") or "+") if theme.unicode else "*"
    gate = theme.icon("gate") or "#"
    dash_count = max(4, width - 10)

    def border(left: str, right: str, first: str, second: str) -> str:
        return (
            "  "
            + left
            + h
            + " "
            + theme.gradient(first)
            + " "
            + theme.gradient(h * dash_count)
            + " "
            + theme.gradient(second)
            + " "
            + h
            + right
        )

    content_width = width - 4

    def interior(content: str) -> str:
        return (
            "  "
            + theme.violet(v)
            + " "
            + theme.pad(content, content_width)
            + " "
            + theme.violet(v)
        )

    title = (
        theme.accent(gate)
        + "  "
        + theme.gradient("PS3ISO", bold=True)
        + "  "
        + theme.violet("//")
        + " "
        + theme.violet("ARCHIVE GATE")
    )
    revision = theme.starlight("v" + version)
    gap = max(1, content_width - theme.visible_len(title) - theme.visible_len(revision))
    top_content = title + " " * gap + revision

    author_line = (
        theme.muted("Developed by ") + theme.starlight(author)
    )
    right_tag = theme.muted("XENO CORE")
    gap = max(
        1,
        content_width - theme.visible_len(author_line) - theme.visible_len(right_tag),
    )
    bottom_content = author_line + " " * gap + right_tag

    lines = [
        border(tl, tr, star, spark),
        interior(top_content),
        interior(bottom_content),
        border(bl, br, spark, star),
    ]
    if tagline:
        for line in tagline.splitlines():
            lines.append("  " + theme.info(line))
    return "\n".join(lines)


def format_key_values(
    theme: Theme,
    rows: Sequence[Tuple[str, str]],
    *,
    indent: str = "  ",
    min_label_width: int = 12,
) -> List[str]:
    """Render aligned ``Label: value`` lines with hanging indentation.

    The label column is shared by every summary (info, extract, verify) so the
    layout stays predictable.  Multi-line values are indented under the value
    column rather than under the label.
    """

    if not rows:
        return []
    width = max(
        min_label_width, max(len(str(label)) + 1 for label, _value in rows)
    )
    value_indent = indent + " " * (width + 1)
    lines: List[str] = []
    for label, value in rows:
        shown = (str(label) + ":").ljust(width)
        value_lines = str(value).splitlines() or [""]
        lines.append(indent + theme.label(shown) + " " + value_lines[0])
        for extra in value_lines[1:]:
            lines.append(value_indent + extra)
    return lines


def format_panel(
    theme: Theme,
    rows: Sequence[Tuple[str, str]],
    *,
    indent: str = "  ",
    min_label_width: int = 12,
) -> List[str]:
    """Render summary rows with a glowing data-spine rail on rich terminals."""

    lines = format_key_values(
        theme, rows, indent=indent, min_label_width=min_label_width
    )
    if not theme.rich:
        return lines
    rail = theme.violet("│" if theme.unicode else "|")
    return [indent + rail + line for line in lines]


def style_help_text(text: str, theme: Optional[Theme]) -> str:
    """Add color to already-formatted argparse/shell help text."""

    if theme is None or not theme.color:
        return text
    lines = []
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("usage:"):
            prefix = theme.heading("usage:")
            rest = line[line.index("usage:") + len("usage:") :]
            match = re.match(r"(\s+)(\S+)(.*)$", rest)
            if match:
                leading, prog, tail = match.groups()
                line = prefix + leading + theme.accent(prog) + tail
            else:
                line = prefix + rest
        elif (
            stripped
            and not line[:1].isspace()
            and stripped.endswith(":")
            and len(stripped) <= 40
        ):
            section = stripped[:-1].strip().lower()
            line = theme.heading(line)
        else:
            match = _OPTION_LINE_RE.match(line)
            if match:
                indent, invocation, gap, description = match.groups()
                if invocation.startswith("-"):
                    line = indent + theme.info(invocation) + gap + description
                elif section and section != "examples":
                    line = indent + theme.info(invocation) + gap + description
            else:
                standalone = _STANDALONE_OPTION_RE.match(line)
                if standalone:
                    indent, invocation = standalone.groups()
                    line = indent + theme.info(invocation)
        lines.append(line)
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


__all__ = [
    "Theme",
    "brand_header",
    "format_key_values",
    "format_panel",
    "resolve_color_mode",
    "style_help_text",
]
