"""Command-line interface for ps3iso."""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path
from typing import List, Optional

from . import __author__, __version__
from .errors import ExtractionError, Ps3IsoError, UsageError
from .extract import (
    Options,
    collect_info,
    extract,
    iter_list_entries,
    verify_manifest,
)
from .filesystem import open_filesystem
from .image import resolve_image_path
from .util import human_duration, human_size

_COMMANDS = {"extract", "list", "info", "verify", "version", "shell"}


def _default_jobs() -> int:
    return max(1, min(4, os.cpu_count() or 1))


def _add_filesystem_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--filesystem",
        choices=("auto", "udf", "iso9660"),
        default="auto",
        help="filesystem to read (default: auto, prefer UDF)",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ps3iso",
        description="Extract PlayStation 3 game ISO images into normal folders.",
        epilog="Developed by %s." % __author__,
    )
    parser.add_argument(
        "--version",
        action="version",
        version="ps3iso %s (developed by %s)" % (__version__, __author__),
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    extract_parser = subparsers.add_parser(
        "extract",
        help="extract all files from a PS3 ISO",
        description="Extract a PS3 ISO/UDF image into a directory.",
    )
    extract_parser.add_argument(
        "image", help="ISO file, split .iso.0 set, or folder containing the ISO"
    )
    extract_parser.add_argument(
        "-o",
        "--output",
        help="output directory (default: the ISO name without .iso)",
    )
    _add_filesystem_option(extract_parser)
    extract_parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="replace an existing output directory",
    )
    extract_parser.add_argument(
        "--continue",
        dest="continue_",
        action="store_true",
        help="resume into an existing output directory (add --verify to re-check files)",
    )
    extract_parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=_default_jobs(),
        metavar="N",
        help="number of files to write in parallel (default: %(default)s)",
    )
    extract_parser.add_argument(
        "--verify",
        action="store_true",
        help="verify extracted files against the image",
    )
    extract_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be extracted without writing anything",
    )
    extract_parser.add_argument(
        "--keep-partial",
        action="store_true",
        help="keep a partial temporary directory if extraction fails",
    )
    extract_parser.add_argument(
        "--no-times",
        action="store_true",
        help="do not restore file modification times",
    )
    extract_parser.add_argument(
        "--symlinks",
        action="store_true",
        help="recreate symlinks (unsafe targets are skipped)",
    )
    extract_parser.add_argument(
        "--ignore-space",
        action="store_true",
        help="skip the free-space check",
    )
    extract_parser.add_argument(
        "--require-ps3",
        action="store_true",
        help="fail if the image does not look like a PS3 game",
    )
    extract_parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="GLOB",
        help="extract only paths matching GLOB (repeatable; ** crosses folders)",
    )
    extract_parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="skip paths matching GLOB (repeatable)",
    )
    extract_parser.add_argument(
        "--manifest",
        metavar="FILE",
        help="write a JSON SHA-256 manifest of the extracted files",
    )
    extract_parser.add_argument(
        "--verify-manifest",
        metavar="FILE",
        help="verify the extracted folder against an existing manifest",
    )
    extract_parser.add_argument(
        "--retries",
        type=int,
        default=2,
        metavar="N",
        help="retry failed reads/writes N times (default: %(default)s)",
    )
    extract_parser.add_argument(
        "--skip-errors",
        action="store_true",
        help="continue past files that cannot be extracted",
    )
    extract_parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="print each file as it is written or skipped",
    )
    extract_parser.add_argument(
        "--no-progress",
        dest="progress",
        action="store_false",
        help="disable the progress display",
    )
    extract_parser.add_argument(
        "--json",
        action="store_true",
        help="print a JSON result instead of a summary",
    )
    extract_parser.set_defaults(progress=True)

    list_parser = subparsers.add_parser(
        "list",
        help="list files in a PS3 ISO",
        description="List the filesystem contents of a PS3 ISO.",
    )
    list_parser.add_argument(
        "image", help="ISO file, split image, or folder containing the ISO"
    )
    _add_filesystem_option(list_parser)
    list_parser.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )

    info_parser = subparsers.add_parser(
        "info",
        help="show information about a PS3 ISO",
        description="Show filesystem and PS3 metadata for an image.",
    )
    info_parser.add_argument(
        "image", help="ISO file, split image, or folder containing the ISO"
    )
    _add_filesystem_option(info_parser)
    info_parser.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )

    verify_parser = subparsers.add_parser(
        "verify",
        help="verify an extracted folder against a manifest",
        description="Check files, sizes and SHA-256 hashes against a manifest.",
    )
    verify_parser.add_argument(
        "output",
        nargs="?",
        help="extracted game folder (default: the output path stored in the manifest)",
    )
    verify_parser.add_argument(
        "--manifest",
        required=True,
        metavar="FILE",
        help="manifest JSON written by extract --manifest",
    )
    verify_parser.add_argument(
        "--quick",
        action="store_true",
        help="check types and sizes without hashing file contents",
    )
    verify_parser.add_argument(
        "--strict",
        action="store_true",
        help="fail when the folder contains files not listed in the manifest",
    )
    verify_parser.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a summary",
    )

    subparsers.add_parser(
        "version",
        help="print the version",
        description="Print the ps3iso version.",
    )

    shell_parser = subparsers.add_parser(
        "shell",
        help="start the interactive shell",
        description="Start an interactive shell with saved commands and history.",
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
    return parser


def _print_warnings(warnings: list[str], limit: int = 20) -> None:
    if not warnings:
        return
    print("", file=sys.stderr)
    for message in warnings[:limit]:
        print("warning: %s" % message, file=sys.stderr)
    remaining = len(warnings) - limit
    if remaining > 0:
        print("warning: ... and %d more warning(s)" % remaining, file=sys.stderr)


def _format_info(info: dict) -> str:
    lines = []
    lines.append("Image:       %s" % info["image"])
    if info.get("size") is not None:
        lines.append("Image size:  %s" % human_size(info["size"]))
    if info.get("parts", 1) > 1:
        lines.append("Parts:       %d" % info["parts"])
    filesystem = info.get("filesystem") or "unknown"
    revision = info.get("revision")
    if revision:
        filesystem += " (%s)" % revision
    lines.append("Filesystem:  %s" % filesystem)
    if info.get("volume_label"):
        lines.append("Volume:      %s" % info["volume_label"])
    if info.get("title"):
        lines.append("Title:       %s" % info["title"])
    if info.get("title_id"):
        lines.append("Title ID:    %s" % info["title_id"])
    lines.append(
        "Contents:    %d files, %d directories, %d symlinks"
        % (info.get("files", 0), info.get("dirs", 0), info.get("symlinks", 0))
    )
    lines.append("Data size:   %s" % human_size(info.get("bytes", 0)))
    return "\n".join(lines)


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
    if result.failures:
        print("", file=sys.stderr)
        for message in result.failures[:100]:
            print("ps3iso: failed: %s" % message, file=sys.stderr)
        remaining = len(result.failures) - 100
        if remaining > 0:
            print(
                "ps3iso: ... and %d more failed file(s)" % remaining,
                file=sys.stderr,
            )
    _print_warnings(result.warnings)
    return 1 if result.failed else 0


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
        for entry in entries:
            path = entry["path"]
            kind = entry["type"]
            if kind == "dir":
                print(path + "/")
            elif kind == "symlink":
                print("%s -> %s" % (path, entry.get("target") or ""))
            else:
                print("%12d  %s" % (entry["size"], path))
        _print_warnings(list(fs.warnings))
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
            print(_format_info(info))
            _print_warnings(info.get("warnings") or [])
        return 0
    finally:
        fs.close()


def _command_verify(args: argparse.Namespace) -> int:
    manifest = Path(args.manifest).expanduser()
    output = args.output
    if not output:
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ExtractionError("cannot read manifest %s: %s" % (manifest, exc))
        except ValueError as exc:
            raise ExtractionError(
                "manifest %s is not valid JSON: %s" % (manifest, exc)
            )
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
    )
    if args.json:
        payload = {
            "manifest": str(manifest),
            "output": str(Path(output).expanduser()),
            "ok": check.ok,
            "checked": check.checked,
            "files": check.files,
            "directories": check.dirs,
            "symlinks": check.symlinks,
            "extra": check.extra,
            "errors": check.errors,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if check.ok else 1

    if check.ok:
        print(
            "Verified %d entries (%d files, %d directories, %d symlinks)."
            % (check.checked, check.files, check.dirs, check.symlinks)
        )
        if check.extra:
            print(
                "Note: %d file(s)/folder(s) in the output are not listed in "
                "the manifest." % check.extra
            )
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
    return 1


def _command_shell(args: argparse.Namespace) -> int:
    from .shell import Shell, ShellExit

    shell = Shell(no_history=args.no_history)
    try:
        if args.shell_command is not None:
            return shell.execute(args.shell_command)
        return shell.run()
    except ShellExit as exc:
        return exc.code


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    # Allow ``ps3iso game.iso`` as a shortcut for ``ps3iso extract game.iso``.
    if args_list and args_list[0] not in _COMMANDS and not args_list[0].startswith("-"):
        args_list.insert(0, "extract")

    parser = _build_parser()
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code or 0)

    if args.command is None:
        if sys.stdin.isatty():
            from .shell import main as shell_main

            return shell_main()
        parser.print_help()
        return 0
    if args.command == "version":
        print("ps3iso %s (developed by %s)" % (__version__, __author__))
        return 0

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
        print("ps3iso: error: %s" % exc, file=sys.stderr)
        return getattr(exc, "exit_code", 1)
    except KeyboardInterrupt:
        print("ps3iso: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0
    except OSError as exc:
        print("ps3iso: error: %s" % exc, file=sys.stderr)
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
