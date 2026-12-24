"""Command-line interface for ps3iso."""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path
from typing import List, Optional, Tuple

from . import __author__, __version__
from .errors import ExtractionError, Ps3IsoError, UsageError
from .extract import (
    Options,
    collect_info,
    extract,
    iter_list_entries,
    resolve_verify_targets,
    verify_image,
    verify_manifest,
)
from .filesystem import open_filesystem
from .image import resolve_image_path
from .style import (
    Theme,
    brand_header,
    format_panel,
    resolve_color_mode,
    style_help_text,
)
from .util import human_duration, human_size

_COMMANDS = {"extract", "list", "info", "verify", "version", "shell"}
_COLOR_CHOICES = ("auto", "always", "never")


class StyledArgumentParser(argparse.ArgumentParser):
    """ArgumentParser with themed, readable help output."""

    def __init__(self, *args, banner=None, **kwargs):
        kwargs.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        super().__init__(*args, **kwargs)
        self._theme: Optional[Theme] = None
        self._banner = banner

    def _current_theme(self) -> Theme:
        if self._theme is not None:
            return self._theme
        return Theme.detect(sys.stdout)

    def format_help(self) -> str:
        theme = self._current_theme()
        text = super().format_help()
        if self._banner is not None:
            header = self._banner(theme).rstrip("\n")
            return header + "\n\n" + style_help_text(text, theme).lstrip("\n")
        return style_help_text(text, theme)

    def format_usage(self) -> str:
        return style_help_text(super().format_usage(), self._current_theme())


def _set_theme(parser: argparse.ArgumentParser, theme: Optional[Theme]) -> None:
    parser._theme = theme  # type: ignore[attr-defined]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for subparser in action.choices.values():
                _set_theme(subparser, theme)


def _default_jobs() -> int:
    return max(1, min(4, os.cpu_count() or 1))


def _add_filesystem_option(container) -> None:
    container.add_argument(
        "--filesystem",
        choices=("auto", "udf", "iso9660"),
        default="auto",
        help="filesystem to read (default: auto, prefer UDF)",
    )


def _add_color_option(container, *, root: bool = False) -> None:
    kwargs = {
        "choices": _COLOR_CHOICES,
        "metavar": "WHEN",
        "help": (
            "when to colorize output: auto, always or never "
            "(default: auto; NO_COLOR is respected)"
        ),
    }
    if not root:
        kwargs["default"] = argparse.SUPPRESS
    container.add_argument("--color", **kwargs)


def _build_parser(theme: Optional[Theme] = None) -> argparse.ArgumentParser:
    tagline = (
        "Extract PlayStation 3 game ISO images into normal folders.\n"
        "Reads decrypted UDF 2.50 and ISO9660/Joliet images directly."
    )
    parser = StyledArgumentParser(
        prog="ps3iso",
        banner=lambda current: brand_header(
            current, __version__, __author__, tagline
        ),
        epilog=(
            "examples:\n"
            '  ps3iso "/games/Blur"                 extract a game folder\n'
            "  ps3iso game.iso -o Blur --manifest Blur.json\n"
            "  ps3iso info game.iso\n"
            "  ps3iso list game.iso --tree\n"
            '  ps3iso verify "/games/Blur"          verify in one step\n'
            "  ps3iso verify Blur --manifest Blur.json\n"
            "  ps3iso shell\n"
            "\n"
            "Output is plain when piped. Use --color always|never to override "
            "automatic color.\n"
            "Developed by %s." % __author__
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version="ps3iso %s (developed by %s)" % (__version__, __author__),
    )
    _add_color_option(parser, root=True)
    subparsers = parser.add_subparsers(
        dest="command",
        metavar="<command>",
        title="commands",
        parser_class=StyledArgumentParser,
    )

    # -- extract ------------------------------------------------------------
    extract_parser = subparsers.add_parser(
        "extract",
        help="extract a PS3 ISO into a folder",
        description="Extract a PS3 ISO/UDF image into a directory.",
        epilog=(
            "examples:\n"
            "  ps3iso extract game.iso -o Blur\n"
            "  ps3iso extract \"/games/Blur\" --include 'PS3_GAME/**'\n"
            "  ps3iso extract game.iso -o Blur --manifest Blur.json --verify\n"
        ),
    )
    input_group = extract_parser.add_argument_group("input")
    input_group.add_argument(
        "image", help="ISO file, split .iso.0 set, or folder containing the ISO"
    )
    _add_filesystem_option(input_group)

    output_group = extract_parser.add_argument_group("output")
    output_group.add_argument(
        "-o",
        "--output",
        help="output directory (default: the ISO name without .iso)",
    )
    output_group.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="replace an existing output directory",
    )
    output_group.add_argument(
        "--continue",
        dest="continue_",
        action="store_true",
        help="resume into an existing output directory (add --verify to re-check files)",
    )
    output_group.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be extracted without writing anything",
    )
    output_group.add_argument(
        "--keep-partial",
        action="store_true",
        help="keep a partial temporary directory if extraction fails",
    )
    output_group.add_argument(
        "--no-times",
        action="store_true",
        help="do not restore file modification times",
    )
    output_group.add_argument(
        "--symlinks",
        action="store_true",
        help="recreate symlinks (unsafe targets are skipped)",
    )
    output_group.add_argument(
        "--ignore-space",
        action="store_true",
        help="skip the free-space check",
    )

    selection_group = extract_parser.add_argument_group("selection")
    selection_group.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="GLOB",
        help="extract only paths matching GLOB (repeatable; ** crosses folders)",
    )
    selection_group.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="skip paths matching GLOB (repeatable)",
    )

    integrity_group = extract_parser.add_argument_group("integrity")
    integrity_group.add_argument(
        "--verify",
        action="store_true",
        help="verify extracted files against the image",
    )
    integrity_group.add_argument(
        "--manifest",
        metavar="FILE",
        help="write a JSON SHA-256 manifest of the extracted files",
    )
    integrity_group.add_argument(
        "--verify-manifest",
        metavar="FILE",
        help="verify the extracted folder against an existing manifest",
    )
    integrity_group.add_argument(
        "--require-ps3",
        action="store_true",
        help="fail if the image does not look like a PS3 game",
    )

    reliability_group = extract_parser.add_argument_group("reliability")
    reliability_group.add_argument(
        "--retries",
        type=int,
        default=2,
        metavar="N",
        help="retry failed reads/writes N times (default: %(default)s)",
    )
    reliability_group.add_argument(
        "--skip-errors",
        action="store_true",
        help="continue past files that cannot be extracted",
    )

    display_group = extract_parser.add_argument_group("performance and display")
    display_group.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=_default_jobs(),
        metavar="N",
        help="number of files to write in parallel (default: %(default)s)",
    )
    display_group.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="print each file as it is written or skipped",
    )
    display_group.add_argument(
        "--no-progress",
        dest="progress",
        action="store_false",
        help="disable the progress display",
    )
    display_group.add_argument(
        "--json",
        action="store_true",
        help="print a JSON result instead of a summary",
    )
    _add_color_option(display_group)
    extract_parser.set_defaults(progress=True)

    # -- list ---------------------------------------------------------------
    list_parser = subparsers.add_parser(
        "list",
        help="list files in a PS3 ISO",
        description="List the filesystem contents of a PS3 ISO.",
        epilog=(
            "examples:\n"
            "  ps3iso list game.iso --tree\n"
            "  ps3iso list game.iso --flat\n"
            "  ps3iso list game.iso --json\n"
        ),
    )
    input_group = list_parser.add_argument_group("input")
    input_group.add_argument(
        "image", help="ISO file, split image, or folder containing the ISO"
    )
    _add_filesystem_option(input_group)
    display_group = list_parser.add_argument_group("display")
    view_group = display_group.add_mutually_exclusive_group()
    view_group.add_argument(
        "--tree",
        dest="view",
        action="store_const",
        const="tree",
        help="display entries as a folder tree",
    )
    view_group.add_argument(
        "--flat",
        dest="view",
        action="store_const",
        const="flat",
        help="display full paths one per line (default when piped)",
    )
    display_group.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a listing",
    )
    _add_color_option(display_group)
    list_parser.set_defaults(view="auto")

    # -- info ---------------------------------------------------------------
    info_parser = subparsers.add_parser(
        "info",
        help="show information about a PS3 ISO",
        description="Show filesystem and PS3 metadata for an image.",
        epilog=(
            "examples:\n"
            "  ps3iso info game.iso\n"
            '  ps3iso info "/games/Blur"\n'
            "  ps3iso info game.iso --json\n"
        ),
    )
    input_group = info_parser.add_argument_group("input")
    input_group.add_argument(
        "image", help="ISO file, split image, or folder containing the ISO"
    )
    _add_filesystem_option(input_group)
    display_group = info_parser.add_argument_group("display")
    display_group.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a summary",
    )
    _add_color_option(display_group)

    # -- verify -------------------------------------------------------------
    verify_parser = subparsers.add_parser(
        "verify",
        help="verify extracted files against their image or a manifest",
        description=(
            "Verify an extracted game folder against its source image or a "
            "manifest.\n\n"
            "Just select the folder containing the ISO and its extracted "
            "folder and run again:\n"
            "  ps3iso verify\n"
            "  ps3iso verify \"/path/to/Game Folder\"\n"
            "The ISO, extracted folder and in-place extraction are found "
            "automatically."
        ),
        epilog=(
            "examples:\n"
            "  ps3iso verify\n"
            '  ps3iso verify "/games/Blur"\n'
            "  ps3iso verify --image Blur.iso\n"
            "  ps3iso verify Blur --manifest Blur.json\n"
            "  ps3iso verify Blur --image Blur.iso --quick\n"
            "  ps3iso verify Blur --image Blur.iso --strict\n"
        ),
    )
    input_group = verify_parser.add_argument_group("input")
    input_group.add_argument(
        "output",
        nargs="?",
        help=(
            "folder containing the ISO/extracted game, extracted folder, or "
            "ISO file (default: current folder)"
        ),
    )
    input_group.add_argument(
        "--manifest",
        metavar="FILE",
        help="manifest JSON written by extract --manifest",
    )
    input_group.add_argument(
        "-i",
        "--image",
        metavar="IMAGE",
        help="source PS3 ISO image, split image, or image folder",
    )
    _add_filesystem_option(input_group)
    options_group = verify_parser.add_argument_group("verification")
    options_group.add_argument(
        "--quick",
        action="store_true",
        help="check types and sizes without hashing file contents",
    )
    options_group.add_argument(
        "--strict",
        action="store_true",
        help="fail when the folder contains extra files not in the source",
    )
    options_group.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=_default_jobs(),
        metavar="N",
        help="number of files to hash in parallel (default: %(default)s)",
    )
    display_group = verify_parser.add_argument_group("display")
    display_group.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a summary",
    )
    _add_color_option(display_group)

    # -- version ------------------------------------------------------------
    version_parser = subparsers.add_parser(
        "version",
        help="print the version",
        description="Print the ps3iso version.",
    )
    _add_color_option(version_parser)

    # -- shell --------------------------------------------------------------
    shell_parser = subparsers.add_parser(
        "shell",
        help="start the interactive shell",
        description="Start an interactive shell with saved commands and history.",
        epilog=(
            "examples:\n"
            "  ps3iso shell\n"
            '  ps3iso shell -c "info game.iso"\n'
        ),
    )
    shell_parser.add_argument(
        "-c",
        "--command",
        dest="shell_command",
        help="run one shell command and exit",
    )
    shell_parser.add_argument(
        "--no-history",
        action="store_true",
        help="do not load or save command history",
    )
    _add_color_option(shell_parser)

    _set_theme(parser, theme)
    return parser


def _prescan_color_mode(args: List[str]) -> str:
    mode: Optional[str] = None
    for index, token in enumerate(args):
        if token == "--color" and index + 1 < len(args):
            mode = args[index + 1]
        elif token.startswith("--color="):
            mode = token.split("=", 1)[1]
    return resolve_color_mode(mode)


def _normalise_argv(args: List[str]) -> List[str]:
    """Allow ``ps3iso game.iso`` and ``ps3iso --color always game.iso``."""

    if not args or args[0] in _COMMANDS:
        return args
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--color":
            index += 2
            continue
        if token.startswith("--color=") or token in ("-h", "--help", "--version"):
            index += 1
            continue
        break
    if (
        index < len(args)
        and args[index] not in _COMMANDS
        and not args[index].startswith("-")
    ):
        args = list(args)
        args.insert(index, "extract")
    return args


def _theme_for(args: argparse.Namespace, stream) -> Theme:
    return Theme.detect(stream, getattr(args, "color", "auto"))


def _print_warnings(
    warnings: list[str], limit: int = 20, theme: Optional[Theme] = None
) -> None:
    if not warnings:
        return
    if theme is not None and theme.rich:
        prefix = "  %s" % theme.warning(theme.icon("warn"))
    elif theme is not None:
        prefix = theme.warning("warning:")
    else:
        prefix = "warning:"
    print("", file=sys.stderr)
    for message in warnings[:limit]:
        print("%s %s" % (prefix, message), file=sys.stderr)
    remaining = len(warnings) - limit
    if remaining > 0:
        print(
            "%s ... and %d more warning(s)" % (prefix, remaining),
            file=sys.stderr,
        )


def _print_failures(failures: list[str], theme: Theme) -> None:
    if not failures:
        return
    print("", file=sys.stderr)
    if theme.rich:
        prefix = "  %s" % theme.error(theme.icon("fail"))
        for message in failures[:100]:
            print("%s %s" % (prefix, message), file=sys.stderr)
        remaining = len(failures) - 100
        if remaining > 0:
            print(
                "  %s ... and %d more failed file(s)"
                % (theme.dim(theme.icon("ellipsis")), remaining),
                file=sys.stderr,
            )
        return
    prefix = "ps3iso: failed:"
    for message in failures[:100]:
        print("%s %s" % (prefix, message), file=sys.stderr)
    remaining = len(failures) - 100
    if remaining > 0:
        print(
            "ps3iso: ... and %d more failed file(s)" % remaining,
            file=sys.stderr,
        )


def _print_rows(
    rows: List[Tuple[str, str]], theme: Theme, *, stream=None
) -> None:
    target = stream if stream is not None else sys.stdout
    for line in format_panel(theme, rows):
        print(line, file=target)


def _info_rows(info: dict) -> List[Tuple[str, str]]:
    rows: List[Tuple[str, str]] = [("Image", str(info["image"]))]
    if info.get("size") is not None:
        rows.append(("Image size", human_size(info["size"])))
    if info.get("parts", 1) > 1:
        rows.append(("Parts", str(info["parts"])))
    filesystem = info.get("filesystem") or "unknown"
    revision = info.get("revision")
    if revision:
        filesystem += " (%s)" % revision
    rows.append(("Filesystem", filesystem))
    if info.get("volume_label"):
        rows.append(("Volume", str(info["volume_label"])))
    rows.append(
        (
            "Contents",
            "%d files, %d directories, %d symlinks"
            % (
                info.get("files", 0),
                info.get("dirs", 0),
                info.get("symlinks", 0),
            ),
        )
    )
    rows.append(("Data size", human_size(info.get("bytes", 0))))
    return rows


def _format_info(info: dict, theme: Optional[Theme] = None) -> str:
    theme = theme if theme is not None else Theme(color=False, unicode=False)
    if not theme.rich:
        lines = []
        if info.get("title"):
            lines.append("Title:       %s" % info["title"])
        if info.get("title_id"):
            lines.append("Title ID:    %s" % info["title_id"])
        for label, value in _info_rows(info):
            lines.append("%-12s %s" % (label + ":", value))
        return "\n".join(lines)

    lines: List[str] = []
    title = info.get("title")
    title_id = info.get("title_id")
    if title or title_id:
        header_parts = []
        if title:
            header_parts.append(theme.accent(title))
        if title_id:
            header_parts.append(theme.magenta(title_id))
        separator = " %s " % theme.violet(theme.icon("diamond"))
        header = separator.join(header_parts)
        beacon = theme.magenta(theme.icon("orbit"))
        lines.append("  " + beacon + "  " + header)
        rule_width = min(64, max(46, theme.visible_len(header) + 4))
        lines.append("  " + theme.constellation(rule_width, theme.icon("star")))
    rows: List[Tuple[str, str]] = []
    for label, value in _info_rows(info):
        if label == "Filesystem":
            value = theme.info(value)
        elif label in ("Image size", "Data size"):
            value = theme.starlight(value)
        rows.append((label, value))
    lines.extend(format_panel(theme, rows))
    return "\n".join(lines)


def _extract_summary(result, args, theme: Theme) -> None:
    verb = "Would extract" if args.dry_run else "Extracted"
    label = result.title or ""
    if result.title_id:
        label = ("%s (%s)" % (label, result.title_id)).strip()
    if args.dry_run:
        mark = theme.magenta(theme.icon("focus"))
        verb_text = theme.accent(verb)
    else:
        mark = theme.success(theme.icon("ok"))
        verb_text = theme.success(verb)
    headline = "  %s  %s" % (mark, verb_text)
    if label:
        headline += "  " + theme.starlight(label)
    print(headline)
    print("  " + theme.constellation(48, theme.icon("star")))

    rows: List[Tuple[str, str]] = [
        ("Filesystem", theme.info(result.filesystem)),
        ("Output", str(result.output)),
    ]
    contents = "%d files, %d directories" % (result.files, result.dirs)
    if result.symlinks:
        contents += ", %d symlinks" % result.symlinks
    rows.append(("Contents", contents))
    if result.skipped:
        rows.append(("Skipped", "%d filtered" % result.skipped))
    if result.failed:
        rows.append(("Failed", theme.error(str(result.failed))))

    if args.dry_run:
        rows.append(("Data size", human_size(result.total_bytes)))
    else:
        elapsed = max(0.001, result.elapsed)
        rate = human_size(result.total_bytes / elapsed)
        rows.append(
            (
                "Wrote",
                "%s in %s (%s/s)"
                % (
                    human_size(result.total_bytes),
                    human_duration(result.elapsed),
                    rate,
                ),
            )
        )
        if result.manifest:
            rows.append(("Manifest", str(result.manifest)))
        if result.verified:
            rows.append(("Verified", theme.success("manifest matches")))
    _print_rows(rows, theme)


def _command_extract(args: argparse.Namespace) -> int:
    image_path = resolve_image_path(args.image)
    options = Options(
        force=args.force,
        continue_=args.continue_,
        verify=args.verify,
        dry_run=args.dry_run,
        keep_partial=args.keep_partial,
        no_times=args.no_times,
        symlinks=args.symlinks,
        ignore_space=args.ignore_space,
        require_ps3=args.require_ps3,
        progress=args.progress,
        jobs=args.jobs,
        include=args.include,
        exclude=args.exclude,
        manifest=args.manifest,
        verify_manifest=args.verify_manifest,
        retries=args.retries,
        skip_errors=args.skip_errors,
        verbose=args.verbose,
        color=resolve_color_mode(getattr(args, "color", "auto")),
    )
    result = extract(
        image_path,
        args.output,
        filesystem=args.filesystem,
        options=options,
    )
    if args.json:
        payload = {
            "image": str(Path(image_path)),
            "output": str(result.output),
            "filesystem": result.filesystem,
            "title": result.title,
            "title_id": result.title_id,
            "files": result.files,
            "directories": result.dirs,
            "symlinks": result.symlinks,
            "bytes": result.total_bytes,
            "skipped": result.skipped,
            "failed": result.failed,
            "failures": result.failures,
            "manifest": str(result.manifest) if result.manifest else None,
            "verified": result.verified,
            "dry_run": bool(args.dry_run),
            "elapsed": result.elapsed,
            "warnings": result.warnings,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 1 if result.failed else 0

    out_theme = _theme_for(args, sys.stdout)
    err_theme = _theme_for(args, sys.stderr)
    if out_theme.rich:
        _extract_summary(result, args, out_theme)
    else:
        if args.dry_run:
            header = "Would extract"
        else:
            header = "Extracted"
        if result.title or result.title_id:
            label = result.title or ""
            if result.title_id:
                label = ("%s (%s)" % (label, result.title_id)).strip()
            print("Game: %s" % label)
        print("Filesystem: %s" % result.filesystem)
        details = []
        if result.skipped:
            details.append("%d skipped/filtered" % result.skipped)
        if result.failed:
            details.append("%d failed" % result.failed)
        print(
            "%s %d files, %d directories%s into %s%s"
            % (
                header,
                result.files,
                result.dirs,
                (" and %d symlinks" % result.symlinks) if result.symlinks else "",
                result.output,
                (" (%s)" % ", ".join(details)) if details else "",
            )
        )
        if not args.dry_run:
            elapsed = max(0.001, result.elapsed)
            rate = human_size(result.total_bytes / elapsed)
            print(
                "Wrote %s in %s (%s/s)"
                % (
                    human_size(result.total_bytes),
                    human_duration(result.elapsed),
                    rate,
                )
            )
            if result.manifest:
                print("Manifest: %s" % result.manifest)
            if result.verified:
                print("Manifest verified successfully.")
        else:
            print("Data size: %s" % human_size(result.total_bytes))
    _print_failures(result.failures, err_theme)
    _print_warnings(result.warnings, theme=err_theme)
    return 1 if result.failed else 0


def _tree_rows(entries: list, theme: Theme):
    root = {"children": {}}
    for entry in entries:
        parts = str(entry["path"]).split("/")
        current = root
        for index, part in enumerate(parts):
            child = current["children"].get(part)
            if child is None:
                child = {
                    "name": part,
                    "type": "dir" if index < len(parts) - 1 else entry["type"],
                    "size": entry.get("size"),
                    "target": entry.get("target"),
                    "children": {},
                }
                current["children"][part] = child
            if index == len(parts) - 1:
                child["type"] = entry["type"]
                child["size"] = entry.get("size")
                child["target"] = entry.get("target")
            current = child

    rows = []

    def walk(node: dict, prefix: str) -> None:
        children = sorted(
            node["children"].values(),
            key=lambda item: (item["type"] != "dir", item["name"].casefold()),
        )
        for index, child in enumerate(children):
            last = index == len(children) - 1
            if theme.unicode:
                connector = "└── " if last else "├── "
                extension = "    " if last else "│   "
            else:
                connector = "`-- " if last else "|-- "
                extension = "    " if last else "|   "
            kind = child["type"]
            size = None
            if kind == "dir":
                name = theme.accent(child["name"] + "/")
            elif kind == "symlink":
                target = child.get("target") or ""
                name = theme.magenta(child["name"]) + theme.dim(
                    " %s %s" % (theme.icon("arrow"), target)
                )
            else:
                name = theme.starlight(child["name"])
                size = human_size(child.get("size") or 0)
            if theme.rich:
                if kind == "dir":
                    mark = theme.violet(theme.icon("gate"))
                elif kind == "symlink":
                    mark = theme.magenta(theme.icon("orbit"))
                else:
                    mark = theme.muted(theme.icon("spark"))
                name = mark + " " + name
            left = theme.dim(prefix) + theme.violet(connector) + name
            rows.append((theme.visible_len(left), left, size))
            if kind == "dir":
                walk(child, prefix + extension)

    walk(root, "")
    return rows


def _print_tree(entries: list, theme: Theme) -> None:
    rows = _tree_rows(entries, theme)
    if not rows:
        return
    width = max(visible for visible, _left, _size in rows)
    for visible, left, size in rows:
        if size is not None:
            print(
                "%s  %s"
                % (left + " " * (width - visible), theme.violet(size.rjust(10)))
            )
        else:
            print(left)

    files = sum(1 for entry in entries if entry["type"] == "file")
    dirs = sum(1 for entry in entries if entry["type"] == "dir")
    symlinks = sum(1 for entry in entries if entry["type"] == "symlink")
    total = sum(
        max(0, entry.get("size") or 0)
        for entry in entries
        if entry["type"] == "file"
    )
    parts = []
    if files:
        parts.append("%d file%s" % (files, "" if files == 1 else "s"))
    if dirs:
        parts.append("%d director%s" % (dirs, "y" if dirs == 1 else "ies"))
    if symlinks:
        parts.append("%d symlink%s" % (symlinks, "" if symlinks == 1 else "s"))
    if total:
        parts.append(human_size(total))
    print()
    separator = " %s " % theme.dim(theme.icon("bullet"))
    spark = theme.violet(theme.icon("spark"))
    print("  " + spark + " " + separator.join(parts))


def _command_list(args: argparse.Namespace) -> int:
    image_path = resolve_image_path(args.image)
    fs = open_filesystem(image_path, filesystem=args.filesystem)
    try:
        entries = list(iter_list_entries(fs))
        if args.json:
            payload = {
                "image": str(Path(image_path)),
                "filesystem": fs.fs_type,
                "entries": entries,
                "warnings": list(fs.warnings),
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        out_theme = _theme_for(args, sys.stdout)
        err_theme = _theme_for(args, sys.stderr)
        view = getattr(args, "view", "auto")
        if view == "auto":
            view = (
                "tree"
                if getattr(sys.stdout, "isatty", lambda: False)()
                else "flat"
            )
        if view == "tree":
            _print_tree(entries, out_theme)
        else:
            for entry in entries:
                path = entry["path"]
                kind = entry["type"]
                if kind == "dir":
                    shown = path + "/"
                    if out_theme.rich:
                        print(
                            "%s %s"
                            % (
                                out_theme.violet(out_theme.icon("gate")),
                                out_theme.accent(shown),
                            )
                        )
                    else:
                        print(shown)
                elif kind == "symlink":
                    target = entry.get("target") or ""
                    if out_theme.rich:
                        print(
                            "%s %s%s%s"
                            % (
                                out_theme.magenta(out_theme.icon("orbit")),
                                out_theme.magenta(path),
                                out_theme.dim(" -> "),
                                out_theme.info(target),
                            )
                        )
                    else:
                        print("%s -> %s" % (path, target))
                else:
                    if out_theme.rich:
                        print(
                            "%s %s  %s"
                            % (
                                out_theme.muted(out_theme.icon("spark")),
                                out_theme.violet(
                                    "%10s" % human_size(entry["size"])
                                ),
                                out_theme.starlight(path),
                            )
                        )
                    else:
                        print("%12d  %s" % (entry["size"], path))
        _print_warnings(list(fs.warnings), theme=err_theme)
        return 0
    finally:
        fs.close()


def _command_info(args: argparse.Namespace) -> int:
    image_path = resolve_image_path(args.image)
    fs = open_filesystem(image_path, filesystem=args.filesystem)
    try:
        info = collect_info(fs, image_path)
        if args.json:
            print(json.dumps(info, indent=2, ensure_ascii=False))
        else:
            out_theme = _theme_for(args, sys.stdout)
            err_theme = _theme_for(args, sys.stderr)
            print(_format_info(info, out_theme))
            _print_warnings(info.get("warnings") or [], theme=err_theme)
        return 0
    finally:
        fs.close()


def _command_verify(args: argparse.Namespace) -> int:
    if args.jobs < 1:
        raise UsageError("--jobs must be at least 1")
    workers = min(32, args.jobs)
    manifest = Path(args.manifest).expanduser() if args.manifest else None
    image = args.image
    if manifest and image:
        raise UsageError("--manifest and --image cannot be used together")

    output = args.output
    if manifest is not None:
        if not output:
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
            except OSError as exc:
                raise ExtractionError(
                    "cannot read manifest %s: %s" % (manifest, exc)
                ) from exc
            except ValueError as exc:
                raise ExtractionError(
                    "manifest %s is not valid JSON: %s" % (manifest, exc)
                ) from exc
            if not isinstance(payload, dict) or not payload.get("output"):
                raise UsageError(
                    "output directory is required because the manifest has no "
                    "'output' field"
                )
            output = str(payload["output"])
        check = verify_manifest(
            output,
            manifest,
            quick=args.quick,
            strict=args.strict,
            workers=workers,
        )
        source_label = "Manifest"
        source_display = str(manifest)
        extra_note = "%d not listed in the manifest" % check.extra
    else:
        output_path, image_path = resolve_verify_targets(output, image)
        output = str(output_path)
        check = verify_image(
            output_path,
            str(image_path),
            filesystem=args.filesystem,
            quick=args.quick,
            strict=args.strict,
            workers=workers,
        )
        source_label = "Image"
        source_display = (
            str(check.image)
            if check.image is not None
            else str(image_path)
        )
        extra_note = "%d not present in the image" % check.extra

    if args.json:
        payload = {
            "manifest": str(manifest) if manifest is not None else None,
            "image": source_display if check.image is not None else None,
            "output": str(Path(output).expanduser()),
            "ok": check.ok,
            "mode": "quick" if args.quick else "full",
            "checked": check.checked,
            "files": check.files,
            "directories": check.dirs,
            "symlinks": check.symlinks,
            "extra": check.extra,
            "errors": check.errors,
            "warnings": check.warnings,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if check.ok else 1

    out_theme = _theme_for(args, sys.stdout)
    err_theme = _theme_for(args, sys.stderr)
    if out_theme.rich:
        if check.ok:
            print(
                "  %s  %s"
                % (
                    out_theme.success(out_theme.icon("ok")),
                    out_theme.success("Verification passed"),
                )
            )
            print("  " + out_theme.constellation(48, out_theme.icon("diamond")))
            rows = [
                (
                    "Mode",
                    "quick (types and sizes)"
                    if args.quick
                    else "full (SHA-256)",
                ),
                ("Checked", "%d entries" % check.checked),
                (
                    "Contents",
                    "%d files, %d directories, %d symlinks"
                    % (check.files, check.dirs, check.symlinks),
                ),
                ("Output", str(Path(output).expanduser())),
                (source_label, source_display),
            ]
            if check.extra:
                rows.append(("Extra", extra_note))
            _print_rows(rows, out_theme)
            _print_warnings(check.warnings, theme=err_theme)
            return 0

        print(
            "  %s  %s"
            % (
                err_theme.error(err_theme.icon("fail")),
                err_theme.error("Verification failed"),
            ),
            file=sys.stderr,
        )
        print(
            "  " + err_theme.constellation(48, err_theme.icon("diamond")),
            file=sys.stderr,
        )
        _print_rows(
            [
                ("Checked", "%d entries" % check.checked),
                ("Problems", err_theme.error(str(len(check.errors)))),
                ("Output", str(Path(output).expanduser())),
                (source_label, source_display),
            ],
            err_theme,
            stream=sys.stderr,
        )
        print("", file=sys.stderr)
        for message in check.errors[:50]:
            print(
                "  %s %s"
                % (err_theme.error(err_theme.icon("fail")), message),
                file=sys.stderr,
            )
        remaining = len(check.errors) - 50
        if remaining > 0:
            print(
                "  %s ... and %d more"
                % (err_theme.dim(err_theme.icon("ellipsis")), remaining),
                file=sys.stderr,
            )
        _print_warnings(check.warnings, theme=err_theme)
        return 1

    if check.ok:
        print(
            "Verified %d entries (%d files, %d directories, %d symlinks)."
            % (check.checked, check.files, check.dirs, check.symlinks)
        )
        if check.extra:
            print(
                "Note: %d file(s)/folder(s) in the output are %s."
                % (
                    check.extra,
                    "not present in the image"
                    if manifest is None
                    else "not listed in the manifest",
                )
            )
        _print_warnings(check.warnings, theme=err_theme)
        return 0

    print(
        "Verification failed: %d problem(s) in %d checked entries."
        % (len(check.errors), check.checked),
        file=sys.stderr,
    )
    for message in check.errors[:50]:
        print("ps3iso: %s" % message, file=sys.stderr)
    remaining = len(check.errors) - 50
    if remaining > 0:
        print("ps3iso: ... and %d more" % remaining, file=sys.stderr)
    _print_warnings(check.warnings, theme=err_theme)
    return 1


def _command_version(args: argparse.Namespace) -> int:
    theme = _theme_for(args, sys.stdout)
    if theme.rich:
        print(
            "  %s  %s %s  %s  developed by %s"
            % (
                theme.magenta(theme.icon("orbit")),
                theme.accent("ps3iso"),
                theme.bold(__version__),
                theme.violet(theme.icon("diamond")),
                theme.starlight(__author__),
            )
        )
    else:
        print("ps3iso %s (developed by %s)" % (__version__, __author__))
    return 0


def _print_error(message, theme: Theme) -> None:
    if theme.rich:
        print(
            "  %s %s %s"
            % (
                theme.error(theme.icon("fail")),
                theme.error("error:"),
                message,
            ),
            file=sys.stderr,
        )
        return
    prefix = "ps3iso: %s" % (theme.error("error:") if theme.color else "error:")
    print("%s %s" % (prefix, message), file=sys.stderr)


def _command_shell(args: argparse.Namespace) -> int:
    from .shell import Shell, ShellExit

    shell = Shell(
        no_history=args.no_history,
        color_mode=getattr(args, "color", "auto"),
    )
    try:
        if args.shell_command is not None:
            return shell.execute(args.shell_command)
        return shell.run()
    except ShellExit as exc:
        return exc.code


def main(argv: Optional[List[str]] = None) -> int:
    args_list = _normalise_argv(list(sys.argv[1:] if argv is None else argv))

    help_theme = Theme.detect(sys.stdout, _prescan_color_mode(args_list))
    parser = _build_parser(theme=help_theme)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code or 0)

    if args.command is None:
        if sys.stdin.isatty():
            from .shell import main as shell_main

            return shell_main(color_mode=getattr(args, "color", "auto") or "auto")
        parser.print_help()
        return 0
    if args.command == "version":
        return _command_version(args)

    try:
        if args.command == "extract":
            return _command_extract(args)
        if args.command == "list":
            return _command_list(args)
        if args.command == "info":
            return _command_info(args)
        if args.command == "verify":
            return _command_verify(args)
        if args.command == "shell":
            return _command_shell(args)
        parser.error("unknown command %r" % args.command)
        return 2
    except Ps3IsoError as exc:
        _print_error(exc, _theme_for(args, sys.stderr))
        return getattr(exc, "exit_code", 1)
    except KeyboardInterrupt:
        err_theme = _theme_for(args, sys.stderr)
        if err_theme.rich:
            print(
                "  %s %s"
                % (err_theme.warning(err_theme.icon("warn")), "interrupted"),
                file=sys.stderr,
            )
        else:
            print("ps3iso: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0
    except OSError as exc:
        _print_error(exc, _theme_for(args, sys.stderr))
        return 1
    except Exception as exc:  # pragma: no cover - last-resort diagnostics
        if os.environ.get("PS3ISO_DEBUG"):
            traceback.print_exc()
        else:
            print("ps3iso: unexpected error: %s" % exc, file=sys.stderr)
            print(
                "Set PS3ISO_DEBUG=1 for a traceback.",
                file=sys.stderr,
            )
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
