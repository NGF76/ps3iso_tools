"""Extraction engine: turn a filesystem tree into a normal directory."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .errors import ExtractionError, Ps3IsoError, UsageError
from .filesystem import Filesystem, Node
from .image import resolve_image_path
from .sfo import parse_sfo
from .util import (
    human_size,
    sanitize_component,
    title_id_from_header,
    unique_name,
)

_HASH_CHUNK = 1024 * 1024
_ZERO_BLOCK = b"\x00" * _HASH_CHUNK
_MAX_PLAN_DEPTH = 512


@dataclass
class PlanEntry:
    path: str
    node: Node
    kind: str
    link_to: Optional[str] = None
    link_target: Optional[str] = None


@dataclass
class ExtractionPlan:
    entries: List[PlanEntry] = field(default_factory=list)
    directories: List[Tuple[str, Optional[float]]] = field(default_factory=list)
    files: int = 0
    dirs: int = 0
    symlinks: int = 0
    hardlinks: int = 0
    skipped: int = 0
    total_bytes: int = 0
    warnings: List[str] = field(default_factory=list)


@dataclass
class ExtractionResult:
    output: Path
    files: int
    dirs: int
    symlinks: int
    total_bytes: int
    title: Optional[str] = None
    title_id: Optional[str] = None
    filesystem: str = ""
    warnings: List[str] = field(default_factory=list)
    skipped: int = 0
    elapsed: float = 0.0


@dataclass
class Options:
    force: bool = False
    continue_: bool = False
    verify: bool = False
    dry_run: bool = False
    keep_partial: bool = False
    no_times: bool = False
    symlinks: bool = False
    ignore_space: bool = False
    require_ps3: bool = False
    progress: bool = True
    jobs: int = 1

    def validate(self) -> None:
        if self.force and self.continue_:
            raise UsageError("--force and --continue cannot be used together")
        if self.jobs < 1:
            raise UsageError("--jobs must be at least 1")
        if self.jobs > 32:
            self.jobs = 32


# ---------------------------------------------------------------------------
# PS3 metadata
# ---------------------------------------------------------------------------


def read_ps3_metadata(fs: Filesystem) -> Tuple[Optional[str], Optional[str]]:
    title = None
    title_id = None
    try:
        node = fs.lookup("PS3_GAME/PARAM.SFO", casefold=True)
    except Exception as exc:
        fs.warnings.append("could not look up PARAM.SFO: %s" % exc)
        node = None
    if node is not None and node.kind == "file":
        try:
            data = fs.read_all(node, limit=8 * 1024 * 1024)
            sfo = parse_sfo(data)
            title = sfo.title
            title_id = sfo.title_id
        except Exception as exc:  # a broken SFO must not stop extraction
            fs.warnings.append("could not read PARAM.SFO: %s" % exc)
    if not title_id:
        image = getattr(fs, "image", None)
        if image is not None:
            title_id = title_id_from_header(image)
    return title, title_id


def looks_like_ps3(fs: Filesystem, title_id: Optional[str]) -> bool:
    if title_id:
        return True
    if fs.lookup("PS3_DISC.SFB", casefold=True) is not None:
        return True
    if fs.lookup("PS3_GAME", casefold=True) is not None:
        return True
    if fs.lookup("PS3_GAME/PARAM.SFO", casefold=True) is not None:
        return True
    return False


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def default_output_path(image_path: str) -> Path:
    """Return the folder next to the image that should receive the files."""

    path = Path(image_path).expanduser()
    name = path.name
    lowered = name.lower()
    if lowered.endswith(".iso"):
        stem = name[:-4]
    elif ".iso." in lowered:
        stem = name[: lowered.rfind(".iso.")]
    else:
        stem = path.stem or name
    return path.parent / stem


def _safe_symlink_target(link_path: str, target: str) -> Optional[str]:
    if not target or "\x00" in target:
        return None
    if target.startswith("/") or target.startswith("\\"):
        return None
    # Windows drive-qualified targets are absolute from the extractor's view.
    if len(target) >= 2 and target[1] == ":" and target[0].isalpha():
        return None
    parts = link_path.split("/")[:-1]
    for part in target.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return target


def build_plan(fs: Filesystem, options: Options) -> ExtractionPlan:
    plan = ExtractionPlan()
    inode_paths: Dict[object, str] = {}
    visited: set = set()

    def walk(node: Node, prefix: str, depth: int) -> None:
        marker = id(node)
        if marker in visited:
            plan.warnings.append(
                "directory loop detected at %r; not descending again"
                % (prefix or "/")
            )
            return
        visited.add(marker)
        if depth > _MAX_PLAN_DEPTH:
            plan.warnings.append(
                "directory nesting is too deep at %r; stopping there"
                % (prefix or "/")
            )
            return
        used: set = set()
        try:
            children = list(fs.children(node))
        except Ps3IsoError:
            raise
        for child in children:
            kind = child.kind
            if kind not in ("dir", "file", "symlink"):
                plan.warnings.append(
                    "skipping unsupported entry %r while planning"
                    % ((prefix + "/" + child.name) if prefix else child.name)
                )
                plan.skipped += 1
                continue
            if kind == "symlink" and not options.symlinks:
                plan.warnings.append(
                    "skipping symlink %s (use --symlinks to extract it)"
                    % ((prefix + "/" + child.name) if prefix else child.name)
                )
                plan.skipped += 1
                continue

            name = sanitize_component(child.name)
            name = unique_name(name, used)
            rel = name if not prefix else prefix + "/" + name

            if kind == "dir":
                plan.directories.append((rel, child.mtime))
                plan.dirs += 1
                walk(child, rel, depth + 1)
                continue

            if kind == "symlink":
                target = _safe_symlink_target(rel, child.link_target or "")
                if target is None:
                    plan.warnings.append(
                        "skipping symlink %s with unsafe target %r"
                        % (rel, child.link_target)
                    )
                    plan.skipped += 1
                    continue
                plan.entries.append(
                    PlanEntry(rel, child, kind, link_target=target)
                )
                plan.symlinks += 1
                continue

            link_to = None
            if child.inode is not None:
                previous = inode_paths.get(child.inode)
                if previous is not None:
                    link_to = previous
                    plan.hardlinks += 1
                else:
                    inode_paths[child.inode] = rel
                    plan.total_bytes += max(0, child.size)
            else:
                plan.total_bytes += max(0, child.size)

            plan.entries.append(PlanEntry(rel, child, kind, link_to=link_to))
            if kind == "file":
                plan.files += 1

    walk(fs.root, "", 0)
    plan.directories.append(("", None))
    plan.warnings.extend(fs.warnings)
    return plan


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def check_free_space(parent: Path, required: int, ignore: bool) -> None:
    if ignore or required <= 0:
        return
    existing = _nearest_existing(parent)
    try:
        statvfs = getattr(os, "statvfs", None)
        if statvfs is not None:
            stats = statvfs(str(existing))
            available = stats.f_bavail * stats.f_frsize
        else:  # pragma: no cover - Windows fallback
            available = shutil.disk_usage(str(existing)).free
    except OSError:
        return
    # Keep a small safety margin (metadata, block rounding, temp files).
    margin = max(16 * 1024 * 1024, required // 100)
    if available < required + margin:
        raise ExtractionError(
            "not enough free space at %s: need %s, have %s "
            "(use --ignore-space to override)"
            % (existing, human_size(required + margin), human_size(available))
        )


def _temp_name(destination: Path, suffix: str = "part") -> Path:
    token = uuid.uuid4().hex[:10]
    return destination.with_name(
        ".%s.ps3iso-%s-%s" % (destination.name, suffix, token)
    )


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _safe_makedirs(root: Path, relative: str) -> None:
    """Create *relative* below *root*, refusing to follow symlinks."""

    current = root
    for part in relative.split("/"):
        if not part:
            continue
        current = current / part
        if os.path.lexists(current):
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode):
                raise ExtractionError(
                    "refusing to follow an existing symlink at %s" % current
                )
            if not stat.S_ISDIR(info.st_mode):
                raise ExtractionError(
                    "%s already exists and is not a directory" % current
                )
        else:
            os.mkdir(current, 0o755)


def _remove_path(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _publish(temp: Path, output: Path, force: bool) -> None:
    if not os.path.lexists(output):
        os.replace(temp, output)
        return
    if not force:
        raise ExtractionError(
            "output directory already exists: %s (use --force or --continue)"
            % output
        )
    backup = output.with_name(
        ".%s.ps3iso-old-%s" % (output.name, uuid.uuid4().hex[:8])
    )
    os.replace(output, backup)
    try:
        os.replace(temp, output)
    except Exception:
        # Put the user's previous directory back if publishing failed.
        try:
            os.replace(backup, output)
        except Exception:
            pass
        raise
    try:
        _remove_path(backup)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Hashing and writing
# ---------------------------------------------------------------------------


def _iter_file_segments(fs: Filesystem, node: Node):
    yield from fs.iter_segments(node, chunk_size=_HASH_CHUNK)


def _hash_image_data(fs: Filesystem, node: Node) -> str:
    digest = hashlib.sha256()
    cursor = 0
    for segment in _iter_file_segments(fs, node):
        if segment.offset > cursor:
            remaining = segment.offset - cursor
            while remaining:
                piece = min(remaining, _HASH_CHUNK)
                digest.update(_ZERO_BLOCK[:piece])
                remaining -= piece
        if segment.data is None:
            remaining = segment.length
            while remaining:
                piece = min(remaining, _HASH_CHUNK)
                digest.update(_ZERO_BLOCK[:piece])
                remaining -= piece
        else:
            digest.update(segment.data)
        cursor = segment.offset + segment.length
    if cursor < node.size:
        remaining = node.size - cursor
        while remaining:
            piece = min(remaining, _HASH_CHUNK)
            digest.update(_ZERO_BLOCK[:piece])
            remaining -= piece
    return digest.hexdigest()


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    if size < 0:  # pragma: no cover - defensive
        raise ExtractionError("negative file size for %s" % path)
    return digest.hexdigest()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise ExtractionError("short write while extracting a file")
        view = view[written:]


def _extract_file(
    fs: Filesystem,
    entry: PlanEntry,
    root: Path,
    options: Options,
    progress: "Progress",
) -> None:
    node = entry.node
    destination = root / entry.path
    if entry.link_to is not None:
        _extract_hardlink(fs, entry, root, options, progress)
        return

    if options.continue_ and os.path.lexists(destination):
        try:
            info = os.lstat(destination)
        except OSError:
            info = None
        if info is not None and stat.S_ISDIR(info.st_mode):
            raise ExtractionError(
                "cannot overwrite directory %s with a file" % destination
            )
        if (
            info is not None
            and stat.S_ISREG(info.st_mode)
            and info.st_size == node.size
        ):
            if not options.verify:
                progress.add(node.size, entry.path, skipped=True)
                return
            if _hash_file(destination) == _hash_image_data(fs, node):
                progress.add(node.size, entry.path, skipped=True)
                return

    temp = _temp_name(destination)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = -1
    digest = hashlib.sha256() if options.verify else None
    cursor = 0
    try:
        fd = os.open(temp, flags, 0o644)
        for segment in _iter_file_segments(fs, node):
            if segment.offset > cursor and digest is not None:
                remaining = segment.offset - cursor
                while remaining:
                    piece = min(remaining, _HASH_CHUNK)
                    digest.update(_ZERO_BLOCK[:piece])
                    remaining -= piece
            if segment.data is None:
                if digest is not None:
                    remaining = segment.length
                    while remaining:
                        piece = min(remaining, _HASH_CHUNK)
                        digest.update(_ZERO_BLOCK[:piece])
                        remaining -= piece
            else:
                os.lseek(fd, segment.offset, os.SEEK_SET)
                _write_all(fd, segment.data)
                if digest is not None:
                    digest.update(segment.data)
            cursor = segment.offset + segment.length
        if digest is not None and cursor < node.size:
            remaining = node.size - cursor
            while remaining:
                piece = min(remaining, _HASH_CHUNK)
                digest.update(_ZERO_BLOCK[:piece])
                remaining -= piece
        os.ftruncate(fd, node.size)
        os.close(fd)
        fd = -1

        if options.verify:
            expected = _hash_image_data(fs, node)
            if digest is None or digest.hexdigest() != expected:
                raise ExtractionError(
                    "verification failed for %s" % entry.path
                )

        if not options.no_times and node.mtime:
            try:
                os.utime(temp, (node.mtime, node.mtime))
            except OSError:
                pass
        os.replace(temp, destination)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not options.keep_partial:
            try:
                os.unlink(temp)
            except OSError:
                pass
        raise
    progress.add(node.size, entry.path)


def _extract_hardlink(
    fs: Filesystem,
    entry: PlanEntry,
    root: Path,
    options: Options,
    progress: "Progress",
) -> None:
    assert entry.link_to is not None
    destination = root / entry.path
    source = root / entry.link_to
    try:
        source_info = os.lstat(source)
    except OSError:
        source_info = None
    try:
        destination_info = os.lstat(destination)
    except OSError:
        destination_info = None
    if (
        source_info is not None
        and destination_info is not None
        and source_info.st_ino == destination_info.st_ino
        and source_info.st_dev == destination_info.st_dev
    ):
        progress.add(0, entry.path, skipped=True)
        return
    if source_info is None:
        raise ExtractionError(
            "hard link target disappeared while extracting: %s" % entry.link_to
        )
    temp = _temp_name(destination, "link")
    try:
        os.link(source, temp)
        if (
            not options.no_times
            and entry.node.mtime
            and os.path.lexists(temp)
        ):
            try:
                os.utime(temp, (entry.node.mtime, entry.node.mtime))
            except OSError:
                pass
        os.replace(temp, destination)
    except Exception:
        if not options.keep_partial:
            try:
                os.unlink(temp)
            except OSError:
                pass
        raise
    progress.add(0, entry.path)


def _extract_symlink(entry: PlanEntry, root: Path, options: Options) -> None:
    destination = root / entry.path
    target = entry.link_target
    if target is None:
        return
    if os.path.lexists(destination):
        try:
            if os.readlink(destination) == target:
                return
        except OSError:
            pass
    temp = _temp_name(destination, "symlink")
    try:
        os.symlink(target, temp)
        os.replace(temp, destination)
    except Exception:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------


class Progress:
    def __init__(self, total_files: int, total_bytes: int, enabled: bool):
        self.total_files = total_files
        self.total_bytes = total_bytes
        self.enabled = enabled and total_files > 0
        self.lock = threading.Lock()
        self.files = 0
        self.bytes = 0
        self.started = time.monotonic()
        self._last_render = 0.0
        self._tty = bool(getattr(sys.stderr, "isatty", lambda: False)())
        self._dirty = False

    def add(self, count: int, path: str = "", skipped: bool = False) -> None:
        with self.lock:
            self.files += 1
            self.bytes += max(0, count)
            now = time.monotonic()
            should_render = self.enabled and self._tty and (
                now - self._last_render >= 0.08 or self.files == self.total_files
            )
            if should_render:
                self._last_render = now
                elapsed = max(0.001, now - self.started)
                rate = self.bytes / elapsed
                label = path
                if len(label) > 56:
                    label = "..." + label[-53:]
                line = "  %d/%d  %s  %s/s  %s" % (
                    self.files,
                    self.total_files,
                    human_size(self.bytes),
                    human_size(rate),
                    label,
                )
                width = shutil.get_terminal_size((100, 24)).columns
                sys.stderr.write("\r" + line[: max(0, width - 1)].ljust(width - 1))
                sys.stderr.flush()
                self._dirty = True

    def finish(self) -> None:
        if self._dirty and self._tty:
            sys.stderr.write("\r" + " " * (shutil.get_terminal_size((100, 24)).columns - 1) + "\r")
            sys.stderr.flush()
            self._dirty = False


# ---------------------------------------------------------------------------
# Main extraction
# ---------------------------------------------------------------------------


def extract(
    image_path: str,
    output_path: Optional[str] = None,
    *,
    filesystem: str = "auto",
    options: Optional[Options] = None,
    fs: Optional[Filesystem] = None,
    owns_fs: bool = False,
) -> ExtractionResult:
    """Extract *image_path* into a directory."""

    from .filesystem import open_filesystem

    options = options or Options()
    options.validate()

    image_path = resolve_image_path(image_path)
    if fs is None:
        fs = open_filesystem(image_path, filesystem=filesystem)
        owns_fs = True

    started = time.monotonic()
    try:
        title, title_id = read_ps3_metadata(fs)
        if options.require_ps3 and not looks_like_ps3(fs, title_id):
            raise ExtractionError(
                "this image does not look like a PS3 game "
                "(no PARAM.SFO, PS3_DISC.SFB or PlayStation3 header)"
            )

        output = (
            Path(output_path).expanduser()
            if output_path
            else default_output_path(image_path)
        )
        if not output.is_absolute():
            output = Path.cwd() / output

        if output.exists() and not output.is_dir() and not options.force:
            raise ExtractionError(
                "output path exists and is not a directory: %s" % output
            )
        image = getattr(fs, "image", None)
        if image is not None and output.resolve() in {
            part.resolve() for part in getattr(image, "parts", [])
        }:
            raise UsageError("output path cannot be the image itself")
        if options.force and output.exists() and output.is_dir():
            resolved = output.resolve()
            if resolved == Path(resolved.anchor) or resolved == Path.cwd().resolve():
                raise UsageError(
                    "refusing to replace %s with --force; choose a dedicated "
                    "output directory" % output
                )
            for part in getattr(image, "parts", []):
                if _is_within(part.resolve(), resolved):
                    raise UsageError(
                        "refusing to replace %s with --force because it contains "
                        "the image; choose another output directory" % output
                    )

        plan = build_plan(fs, options)

        if options.dry_run:
            elapsed = time.monotonic() - started
            return ExtractionResult(
                output=output,
                files=plan.files,
                dirs=plan.dirs,
                symlinks=plan.symlinks,
                total_bytes=plan.total_bytes,
                title=title,
                title_id=title_id,
                filesystem=fs.fs_type,
                warnings=plan.warnings,
                skipped=plan.skipped,
                elapsed=elapsed,
            )

        check_free_space(output.parent, plan.total_bytes, options.ignore_space)

        output.parent.mkdir(parents=True, exist_ok=True)

        temp_root: Optional[Path] = None
        extract_root: Path
        if options.continue_:
            if os.path.lexists(output):
                info = os.lstat(output)
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    raise ExtractionError(
                        "cannot --continue because %s is not a real directory"
                        % output
                    )
            else:
                output.mkdir()
            extract_root = output
        else:
            if os.path.lexists(output) and not options.force:
                raise ExtractionError(
                    "output directory already exists: %s "
                    "(use --force to replace it or --continue to resume)"
                    % output
                )
            temp_root = Path(
                tempfile.mkdtemp(
                    prefix=".%s.ps3iso-tmp-" % output.name,
                    dir=str(output.parent),
                )
            )
            extract_root = temp_root

        try:
            _create_directories(
                fs, extract_root, plan, options, allow_existing=options.continue_
            )
            _extract_entries(
                fs, extract_root, plan, options
            )
            _apply_directory_times(extract_root, plan, options)
        except Exception:
            if temp_root is not None and not options.keep_partial:
                shutil.rmtree(temp_root, ignore_errors=True)
            raise

        if temp_root is not None:
            try:
                _publish(temp_root, output, options.force)
            except Exception:
                if not options.keep_partial:
                    shutil.rmtree(temp_root, ignore_errors=True)
                raise

        elapsed = time.monotonic() - started
        warnings = list(plan.warnings)
        if len(warnings) < len(fs.warnings):
            warnings = list(fs.warnings)
        return ExtractionResult(
            output=output,
            files=plan.files,
            dirs=plan.dirs,
            symlinks=plan.symlinks,
            total_bytes=plan.total_bytes,
            title=title,
            title_id=title_id,
            filesystem=fs.fs_type,
            warnings=warnings,
            skipped=plan.skipped,
            elapsed=elapsed,
        )
    finally:
        if owns_fs:
            fs.close()


def _create_directories(
    fs: Filesystem,
    root: Path,
    plan: ExtractionPlan,
    options: Options,
    allow_existing: bool,
) -> None:
    if allow_existing:
        for relative, _mtime in sorted(plan.directories):
            _safe_makedirs(root, relative)
        return
    for relative, _mtime in plan.directories:
        if relative:
            (root / relative).mkdir(parents=True, exist_ok=True)


def _extract_entries(
    fs: Filesystem,
    root: Path,
    plan: ExtractionPlan,
    options: Options,
) -> None:
    progress = Progress(
        plan.files + plan.hardlinks + plan.symlinks,
        plan.total_bytes,
        options.progress,
    )
    file_entries = [
        entry for entry in plan.entries if entry.link_to is None
    ]
    link_entries = [entry for entry in plan.entries if entry.link_to is not None]

    files = [entry for entry in file_entries if entry.kind == "file"]
    symlinks = [entry for entry in file_entries if entry.kind == "symlink"]
    try:
        if options.jobs <= 1 or len(files) <= 1:
            for entry in files:
                _extract_file(fs, entry, root, options, progress)
        else:
            with ThreadPoolExecutor(max_workers=options.jobs) as pool:
                futures = [
                    pool.submit(_extract_file, fs, entry, root, options, progress)
                    for entry in files
                ]
                for future in as_completed(futures):
                    try:
                        future.result()
                    except Exception:
                        for pending in futures:
                            pending.cancel()
                        raise
        for entry in symlinks:
            _extract_symlink(entry, root, options)
            progress.add(0, entry.path)
        for entry in link_entries:
            _extract_hardlink(fs, entry, root, options, progress)
    finally:
        progress.finish()


def _apply_directory_times(
    root: Path, plan: ExtractionPlan, options: Options
) -> None:
    if options.no_times:
        return
    directories = [(path, mtime) for path, mtime in plan.directories if mtime]
    directories.sort(key=lambda item: item[0].count("/"), reverse=True)
    for relative, mtime in directories:
        if not mtime:
            continue
        target = root if not relative else root / relative
        try:
            os.utime(target, (mtime, mtime))
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Listing / info helpers
# ---------------------------------------------------------------------------


def collect_info(fs: Filesystem, image_path: str) -> dict:
    files = 0
    dirs = 0
    symlinks = 0
    total_bytes = 0
    for _path, node in fs.walk():
        if node.kind == "file":
            files += 1
            total_bytes += max(0, node.size)
        elif node.kind == "dir":
            dirs += 1
        elif node.kind == "symlink":
            symlinks += 1
    title, title_id = read_ps3_metadata(fs)
    image = getattr(fs, "image", None)
    return {
        "image": str(Path(image_path)),
        "size": getattr(image, "size", None),
        "parts": getattr(image, "part_count", 1),
        "filesystem": fs.fs_type,
        "revision": getattr(fs, "udf_revision", None) or None,
        "volume_label": fs.volume_label,
        "title": title,
        "title_id": title_id,
        "files": files,
        "dirs": dirs,
        "symlinks": symlinks,
        "bytes": total_bytes,
        "warnings": list(fs.warnings),
    }


def iter_list_entries(fs: Filesystem):
    for path, node in fs.walk():
        yield {
            "path": path,
            "type": node.kind,
            "size": node.size,
            "mtime": node.mtime,
            "target": node.link_target,
        }
