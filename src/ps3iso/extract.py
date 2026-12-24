"""Extraction engine: turn a filesystem tree into a normal directory."""

from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import json
import os
import re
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
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import __author__, __version__
from .errors import (
    CorruptImageError,
    ExtractionError,
    ImageError,
    Ps3IsoError,
    UsageError,
)
from .filesystem import Filesystem, Node
from .image import find_images, resolve_image_path
from .sfo import parse_sfo
from .style import Theme, resolve_color_mode
from .util import (
    human_duration,
    human_size,
    sanitize_component,
    title_id_from_header,
    unique_name,
)

_HASH_CHUNK = 4 * 1024 * 1024
_ZERO_BLOCK = b"\x00" * _HASH_CHUNK
_MAX_PLAN_DEPTH = 512
_MANIFEST_FORMAT = "ps3iso-manifest"
_MANIFEST_VERSION = 1
_MAX_FAILURES_REPORTED = 100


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
    failed: int = 0
    failures: List[str] = field(default_factory=list)
    manifest: Optional[Path] = None
    verified: bool = False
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
    include: List[str] = field(default_factory=list)
    exclude: List[str] = field(default_factory=list)
    manifest: Optional[str] = None
    verify_manifest: Optional[str] = None
    retries: int = 2
    skip_errors: bool = False
    verbose: bool = False
    color: str = "auto"

    def validate(self) -> None:
        if self.force and self.continue_:
            raise UsageError("--force and --continue cannot be used together")
        if self.jobs < 1:
            raise UsageError("--jobs must be at least 1")
        if self.jobs > 32:
            self.jobs = 32
        if self.retries < 0:
            raise UsageError("--retries cannot be negative")
        if self.retries > 10:
            self.retries = 10
        if self.dry_run and (self.manifest or self.verify_manifest):
            raise UsageError(
                "--manifest and --verify-manifest cannot be used with --dry-run"
            )
        for pattern in list(self.include) + list(self.exclude):
            if not pattern or not pattern.strip():
                raise UsageError("empty --include/--exclude pattern")


# ---------------------------------------------------------------------------
# PS3 metadata
# ---------------------------------------------------------------------------


def read_ps3_metadata(fs: Filesystem) -> Tuple[Optional[str], Optional[str]]:
    title = None
    title_id = None
    try:
        node = fs.lookup("PS3_GAME/PARAM.SFO", casefold=True)
    except Exception as exc:
        fs.warn("could not look up PARAM.SFO: %s" % exc)
        node = None
    if node is not None and node.kind == "file":
        try:
            data = fs.read_all(node, limit=8 * 1024 * 1024)
            sfo = parse_sfo(data)
            title = sfo.title
            title_id = sfo.title_id
        except Exception as exc:  # a broken SFO must not stop extraction
            fs.warn("could not read PARAM.SFO: %s" % exc)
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


# ---------------------------------------------------------------------------
# Selective extraction (include/exclude globs)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=256)
def _compile_glob(pattern: str):
    """Compile a shell-style glob for image paths.

    ``*`` and ``?`` stay inside one path component, while ``**`` crosses
    directory separators.  Patterns without a slash match a file or directory
    name at any depth, so ``--include '*.bin'`` behaves as users expect.
    """

    pattern = pattern.strip().replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.strip("/")
    if not pattern:
        return None
    basename_only = "/" not in pattern

    parts = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    parts.append("(?:.*/)?")
                    index += 1
                else:
                    parts.append(".*")
                continue
            parts.append("[^/]*")
        elif char == "?":
            parts.append("[^/]")
        elif char == "[":
            end = index + 1
            if end < len(pattern) and pattern[end] in "!^":
                end += 1
            if end < len(pattern) and pattern[end] == "]":
                end += 1
            while end < len(pattern) and pattern[end] != "]":
                end += 1
            if end >= len(pattern):
                parts.append(re.escape(char))
            else:
                body = pattern[index + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append("[%s]" % body)
                index = end
        else:
            parts.append(re.escape(char))
        index += 1

    try:
        return re.compile("^%s$" % "".join(parts)), basename_only
    except re.error:
        # Malformed character ranges such as [z-a] are treated literally.
        return re.compile("^%s$" % re.escape(pattern)), basename_only


class PathFilter:
    """Apply ``--include``/``--exclude`` globs to relative image paths."""

    def __init__(self, include: List[str], exclude: List[str]) -> None:
        self.includes = [
            compiled
            for compiled in (_compile_glob(item) for item in include)
            if compiled is not None
        ]
        self.excludes = [
            compiled
            for compiled in (_compile_glob(item) for item in exclude)
            if compiled is not None
        ]

    @property
    def active(self) -> bool:
        return bool(self.includes or self.excludes)

    @staticmethod
    def _matches(patterns, path: str) -> bool:
        if not patterns:
            return False
        name = path.rsplit("/", 1)[-1]
        for regex, basename_only in patterns:
            if regex.match(name if basename_only else path):
                return True
        return False

    def excluded(self, path: str) -> bool:
        if not self.excludes:
            return False
        parts = path.split("/")
        for length in range(1, len(parts) + 1):
            if self._matches(self.excludes, "/".join(parts[:length])):
                return True
        return False

    def included(self, path: str) -> bool:
        if not self.includes:
            return True
        parts = path.split("/")
        # A pattern that selects a directory also selects everything below it.
        for length in range(1, len(parts) + 1):
            if self._matches(self.includes, "/".join(parts[:length])):
                return True
        return False

    def directly_included(self, path: str) -> bool:
        if not self.includes:
            return True
        return self._matches(self.includes, path)


def build_plan(fs: Filesystem, options: Options) -> ExtractionPlan:
    plan = ExtractionPlan()
    inode_paths: Dict[object, str] = {}
    visited: set = set()
    path_filter = PathFilter(options.include, options.exclude)
    candidate_directories: List[Tuple[str, Optional[float]]] = []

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

            name = sanitize_component(child.name)
            name = unique_name(name, used)
            rel = name if not prefix else prefix + "/" + name

            if path_filter.excluded(rel):
                plan.skipped += 1
                continue

            if kind == "dir":
                # Keep every directory that might lead to a selected file and
                # prune the rest once the walk is complete.
                candidate_directories.append((rel, child.mtime))
                walk(child, rel, depth + 1)
                continue

            if not path_filter.included(rel):
                plan.skipped += 1
                continue

            if kind == "symlink" and not options.symlinks:
                plan.warnings.append(
                    "skipping symlink %s (use --symlinks to extract it)" % rel
                )
                plan.skipped += 1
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

    if path_filter.includes:
        needed: set = set()
        for entry in plan.entries:
            parts = entry.path.split("/")[:-1]
            for length in range(1, len(parts) + 1):
                needed.add("/".join(parts[:length]))
        for relative, _mtime in candidate_directories:
            if path_filter.directly_included(relative):
                needed.add(relative)
        kept = [
            (relative, mtime)
            for relative, mtime in candidate_directories
            if relative in needed
        ]
    else:
        kept = candidate_directories

    plan.directories = kept
    plan.dirs = len(kept)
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


class _DigestStore:
    """Thread-safe path -> SHA-256 map used to build manifests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: Dict[str, str] = {}

    def put(self, path: str, digest: Optional[str]) -> None:
        if digest is None:
            return
        with self._lock:
            self._values[path] = digest

    def get(self, path: str) -> Optional[str]:
        with self._lock:
            return self._values.get(path)


def _needs_digest(options: Options) -> bool:
    return bool(options.verify or options.manifest)


def _extract_file(
    fs: Filesystem,
    entry: PlanEntry,
    root: Path,
    options: Options,
    progress: "Progress",
    digests: _DigestStore,
) -> None:
    node = entry.node
    destination = root / entry.path
    if entry.link_to is not None:
        _extract_hardlink(fs, entry, root, options, progress, digests)
        return

    need_digest = _needs_digest(options)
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
            if not need_digest:
                progress.add(node.size, entry.path, skipped=True)
                return
            output_digest = _hash_file(destination)
            if not options.verify or output_digest == _hash_image_data(fs, node):
                digests.put(entry.path, output_digest)
                progress.add(node.size, entry.path, skipped=True)
                return
            # A damaged file in --continue mode is rewritten below.

    temp = _temp_name(destination)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = -1
    digest = hashlib.sha256() if need_digest else None
    cursor = 0
    write_position = 0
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
                if segment.offset != write_position:
                    os.lseek(fd, segment.offset, os.SEEK_SET)
                _write_all(fd, segment.data)
                write_position = segment.offset + len(segment.data)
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
            assert digest is not None
            # Read the finished file back: this catches real write errors,
            # not just a mismatch between two in-memory copies of the image.
            actual = _hash_file(temp)
            if actual != digest.hexdigest():
                raise ExtractionError(
                    "verification failed for %s (written data does not match "
                    "the image)" % entry.path
                )

        digests.put(entry.path, digest.hexdigest() if digest is not None else None)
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
    digests: _DigestStore,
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
        _record_hardlink_digest(source, entry, options, digests)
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
    _record_hardlink_digest(source, entry, options, digests)
    progress.add(0, entry.path)


def _record_hardlink_digest(
    source: Path,
    entry: PlanEntry,
    options: Options,
    digests: _DigestStore,
) -> None:
    if not _needs_digest(options):
        return
    assert entry.link_to is not None
    digest = digests.get(entry.link_to)
    if digest is None:
        digest = _hash_file(source)
    digests.put(entry.path, digest)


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


def _extract_file_safe(
    fs: Filesystem,
    entry: PlanEntry,
    root: Path,
    options: Options,
    progress: "Progress",
    digests: _DigestStore,
) -> Optional[Tuple[str, str]]:
    """Extract one file, retrying transient failures and optionally skipping."""

    attempts = max(1, options.retries + 1)
    last_error: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            _extract_file(fs, entry, root, options, progress, digests)
            return None
        except UsageError:
            raise
        except CorruptImageError as exc:
            # Structural corruption is deterministic; do not waste retries.
            last_error = exc
            break
        except (OSError, ImageError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(min(2.0, 0.1 * (2 ** attempt)))
                continue
            break
        except Ps3IsoError as exc:
            last_error = exc
            break
        except Exception as exc:
            last_error = exc
            break

    if options.skip_errors:
        progress.add(0, entry.path, failed=True)
        return (entry.path, str(last_error))
    if last_error is None:  # pragma: no cover - defensive
        raise ExtractionError("failed to extract %s" % entry.path)
    raise last_error


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------


class Progress:
    def __init__(
        self,
        total_files: int,
        total_bytes: int,
        enabled: bool,
        verbose: bool = False,
        color_mode: str = "auto",
    ):
        self.total_files = total_files
        self.total_bytes = total_bytes
        self.enabled = enabled and total_files > 0
        self.verbose = verbose
        self.lock = threading.Lock()
        self.files = 0
        self.bytes = 0
        self.skipped = 0
        self.failed = 0
        self.started = time.monotonic()
        self._last_render = 0.0
        self.theme = Theme.detect(sys.stderr, resolve_color_mode(color_mode))
        self._tty = self.theme.tty and not verbose
        self._dirty = False

    def _write_verbose(self, path: str, skipped: bool, failed: bool) -> None:
        theme = self.theme
        if theme.rich:
            if failed:
                line = "  %s %s" % (
                    theme.error(theme.icon("fail")),
                    theme.error(path),
                )
            elif skipped:
                line = "  %s %s" % (
                    theme.dim(theme.icon("bullet")),
                    theme.dim(path),
                )
            else:
                line = "  %s %s" % (
                    theme.success(theme.icon("ok")),
                    path,
                )
        else:
            if failed:
                status = "FAILED"
            elif skipped:
                status = "skip"
            else:
                status = "write"
            line = "%-6s %s" % (status, path)
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except OSError:
            pass

    def add(
        self,
        count: int,
        path: str = "",
        skipped: bool = False,
        failed: bool = False,
    ) -> None:
        with self.lock:
            self.files += 1
            self.bytes += max(0, count)
            if skipped:
                self.skipped += 1
            if failed:
                self.failed += 1
            if self.verbose and path:
                self._write_verbose(path, skipped, failed)
            now = time.monotonic()
            should_render = self.enabled and self._tty and (
                now - self._last_render >= 0.08
                or self.files == self.total_files
            )
            if should_render:
                self._last_render = now
                self._render(now, path)

    def _render(self, now: float, path: str) -> None:
        elapsed = max(0.001, now - self.started)
        rate = self.bytes / elapsed
        if self.total_bytes > 0:
            fraction = min(1.0, self.bytes / self.total_bytes)
        elif self.total_files:
            fraction = min(1.0, self.files / self.total_files)
        else:
            fraction = 0.0
        percent = int(fraction * 100)
        width = shutil.get_terminal_size((100, 24)).columns
        theme = self.theme
        if width >= 110:
            bar_width = 24
        elif width >= 90:
            bar_width = 20
        else:
            bar_width = 14
        filled = int(round(fraction * bar_width))
        if theme.unicode:
            filled_char, empty_char = "█", "░"
        else:
            filled_char, empty_char = "#", "-"
        if 0 < filled < bar_width:
            comet = theme.icon("star") or filled_char
            bar = (
                theme.gradient(filled_char * (filled - 1))
                + theme.starlight(comet)
                + theme.dim(empty_char * (bar_width - filled))
            )
        else:
            bar = theme.gradient(filled_char * filled) + theme.dim(
                empty_char * (bar_width - filled)
            )
        if self.total_bytes > 0:
            amount = "%s / %s" % (
                human_size(self.bytes),
                human_size(self.total_bytes),
            )
        else:
            amount = human_size(self.bytes)
        parts = [
            theme.magenta(theme.icon("orbit")),
            theme.accent("%3d%%" % percent),
            bar,
            amount,
            theme.info("%s/s" % human_size(rate)),
        ]
        if rate > 0 and self.total_bytes > self.bytes:
            parts.append(
                theme.dim(
                    "ETA %s"
                    % human_duration((self.total_bytes - self.bytes) / rate)
                )
            )
        parts.append(
            theme.dim("%d/%d" % (self.files, self.total_files))
        )
        line = "  ".join(parts)
        if path:
            single = path.replace("\n", " ").replace("\r", " ")
            remaining = width - 1 - theme.visible_len(line) - 2
            if remaining >= 6:
                if len(single) > remaining:
                    ellipsis = theme.icon("ellipsis")
                    if len(ellipsis) >= remaining:
                        single = single[-remaining:]
                    else:
                        single = ellipsis + single[-(remaining - len(ellipsis)) :]
                line += "  " + theme.dim(single)
        padding = " " * max(0, width - 1 - theme.visible_len(line))
        try:
            sys.stderr.write("\r" + line + padding)
            sys.stderr.flush()
            self._dirty = True
        except OSError:
            pass

    def finish(self) -> None:
        if self._dirty and self._tty:
            try:
                sys.stderr.write(
                    "\r"
                    + " " * (shutil.get_terminal_size((100, 24)).columns - 1)
                    + "\r"
                )
                sys.stderr.flush()
            except OSError:
                pass
            self._dirty = False


# ---------------------------------------------------------------------------
# Manifests and verification
# ---------------------------------------------------------------------------


@dataclass
class VerificationCheck:
    ok: bool
    checked: int = 0
    files: int = 0
    dirs: int = 0
    symlinks: int = 0
    extra: int = 0
    errors: List[str] = field(default_factory=list)
    manifest: Optional[Path] = None
    image: Optional[Path] = None
    warnings: List[str] = field(default_factory=list)


# Kept as a public alias for code using the original result name.
ManifestCheck = VerificationCheck


def _check_output_directory(output_path: Path) -> None:
    if not output_path.exists():
        raise ExtractionError("output directory does not exist: %s" % output_path)
    if not output_path.is_dir():
        raise ExtractionError("output is not a directory: %s" % output_path)


def _looks_like_extracted_folder(path: Path) -> bool:
    """Return whether *path* has the markers of an extracted PS3 disc root."""

    try:
        if not path.is_dir():
            return False
        game = path / "PS3_GAME"
        if game.is_dir() and not game.is_symlink():
            return True
        disc = path / "PS3_DISC.SFB"
        return disc.is_file() and not disc.is_symlink()
    except OSError:
        return False


def _default_or_in_place_output(image: Path) -> Path:
    """Pick the default extracted folder next to *image*, or its parent."""

    default = default_output_path(str(image))
    if default.is_dir():
        return default
    if _looks_like_extracted_folder(image.parent):
        return image.parent
    return default


def _select_extracted_folder(folder: Path, image: Path) -> Path:
    """Find the extracted disc folder inside a folder holding *image*."""

    default = default_output_path(str(image))
    if default.is_dir():
        return default
    try:
        children = sorted(folder.iterdir(), key=lambda entry: entry.name.casefold())
    except OSError as exc:
        raise ExtractionError(
            "cannot inspect folder %s: %s" % (folder, exc)
        ) from exc
    candidates = []
    for child in children:
        if (
            child.is_dir()
            and not child.is_symlink()
            and _looks_like_extracted_folder(child)
        ):
            candidates.append(child)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        names = ", ".join(candidate.name for candidate in candidates)
        raise ExtractionError(
            "multiple extracted folders found in %s (%s); pass the folder "
            "explicitly" % (folder, names)
        )
    raise ExtractionError(
        "no extracted folder found for %s in %s (expected %s); extract it first"
        % (image.name, folder, default)
    )


def _find_matching_parent_image(folder: Path) -> Path:
    """Find the source image next to an extracted folder."""

    parent = folder.parent
    if parent == folder:
        images: List[Path] = []
    else:
        images = find_images(parent)
    if not images:
        raise ImageError(
            "no .iso image found in %s or its parent folder; pass --image IMAGE"
            % folder
        )
    matching = [
        image
        for image in images
        if default_output_path(str(image)).name.casefold()
        == folder.name.casefold()
    ]
    if len(matching) == 1:
        return matching[0]
    if len(images) == 1:
        return images[0]
    names = ", ".join(image.name for image in images)
    raise ImageError(
        "multiple images found next to %s (%s); pass --image IMAGE"
        % (folder, names)
    )


def resolve_verify_targets(
    output: Optional[str | Path] = None,
    image: Optional[str | Path] = None,
) -> Tuple[Path, Path]:
    """Resolve the extracted folder and source image used by ``verify``.

    The user can select a folder containing an ISO and its extracted folder,
    an extracted folder next to its ISO, an image file, or a folder with the
    extraction in place.  Explicit ``--image`` and output arguments still take
    priority.
    """

    if image is not None:
        resolved = Path(resolve_image_path(str(image))).expanduser()
        if output is not None:
            return Path(output).expanduser(), resolved
        return _default_or_in_place_output(resolved), resolved

    selected = Path(output).expanduser() if output is not None else Path.cwd()
    if not selected.is_absolute():
        selected = Path.cwd() / selected
    if not selected.exists():
        raise ExtractionError("output directory does not exist: %s" % selected)
    if not selected.is_dir():
        resolved = Path(resolve_image_path(str(selected))).expanduser()
        return _default_or_in_place_output(resolved), resolved

    inside_images = find_images(selected)
    selected_is_root = _looks_like_extracted_folder(selected)
    if inside_images:
        if selected_is_root:
            if len(inside_images) == 1:
                return selected, inside_images[0]
            names = ", ".join(item.name for item in inside_images)
            raise ImageError(
                "multiple images found in %s (%s); pass one explicitly"
                % (selected, names)
            )
        chosen: Optional[Path] = None
        if len(inside_images) == 1:
            chosen = inside_images[0]
        else:
            with_output = [
                item
                for item in inside_images
                if default_output_path(str(item)).is_dir()
            ]
            if len(with_output) == 1:
                chosen = with_output[0]
            else:
                names = ", ".join(item.name for item in inside_images)
                raise ImageError(
                    "multiple images found in %s (%s); pass one explicitly"
                    % (selected, names)
                )
        assert chosen is not None
        return _select_extracted_folder(selected, chosen), chosen

    source = _find_matching_parent_image(selected)
    return selected, source


def _run_hash_jobs(
    jobs: Sequence[Callable[[], str]], workers: Optional[int]
) -> List[Tuple[Optional[str], Optional[str]]]:
    """Run hash callables in parallel, returning ``(digest, error)`` results."""

    if not jobs:
        return []
    worker_count = (
        min(4, max(1, os.cpu_count() or 1))
        if workers is None
        else max(1, workers)
    )
    worker_count = min(worker_count, len(jobs))

    def run(job: Callable[[], str]) -> Tuple[Optional[str], Optional[str]]:
        try:
            return (job(), None)
        except (Ps3IsoError, OSError) as exc:
            return (None, str(exc))

    if worker_count <= 1:
        return [run(job) for job in jobs]
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(run, job) for job in jobs]
        return [future.result() for future in futures]


def _resolve_aux_path(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_manifest_payload(
    *,
    image_path: str,
    output: Path,
    fs: Filesystem,
    plan: ExtractionPlan,
    digests: _DigestStore,
    failed_paths: set,
    title: Optional[str],
    title_id: Optional[str],
) -> dict:
    entries = []
    for relative, _mtime in plan.directories:
        if relative:
            entries.append({"path": relative, "type": "dir"})

    files = dirs = symlinks = total_bytes = 0
    for entry in plan.entries:
        if entry.path in failed_paths:
            continue
        if entry.kind == "symlink":
            entries.append(
                {
                    "path": entry.path,
                    "type": "symlink",
                    "target": entry.link_target,
                }
            )
            symlinks += 1
            continue
        digest = digests.get(entry.path)
        if digest is None:
            try:
                digest = _hash_file(output / entry.path)
            except OSError:
                digest = None
        item = {
            "path": entry.path,
            "type": "file",
            "size": max(0, entry.node.size),
            "sha256": digest,
        }
        if entry.link_to is not None:
            item["hardlink_of"] = entry.link_to
        entries.append(item)
        files += 1
        total_bytes += max(0, entry.node.size)

    # Count directories that actually survived filtering.
    dirs = sum(1 for path, _mtime in plan.directories if path)
    entries.sort(key=lambda item: item["path"])
    return {
        "format": _MANIFEST_FORMAT,
        "version": _MANIFEST_VERSION,
        "tool": "ps3iso %s" % __version__,
        "author": __author__,
        "created": _utc_now(),
        "image": str(image_path),
        "output": str(output),
        "filesystem": fs.fs_type,
        "title": title,
        "title_id": title_id,
        "summary": {
            "files": files,
            "directories": dirs,
            "symlinks": symlinks,
            "bytes": total_bytes,
        },
        "entries": entries,
    }


def write_manifest(
    manifest_path: str,
    *,
    image_path: str,
    output: Path,
    fs: Filesystem,
    plan: ExtractionPlan,
    digests: _DigestStore,
    failures: List[Tuple[str, str]],
    title: Optional[str] = None,
    title_id: Optional[str] = None,
) -> Path:
    target = _resolve_aux_path(manifest_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = _build_manifest_payload(
        image_path=image_path,
        output=output,
        fs=fs,
        plan=plan,
        digests=digests,
        failed_paths={path for path, _message in failures},
        title=title,
        title_id=title_id,
    )
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    temporary = target.with_name(
        ".%s.ps3iso-tmp-%s" % (target.name, uuid.uuid4().hex[:8])
    )
    try:
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return target


def _safe_manifest_path(value: str) -> Optional[str]:
    if not value or "\x00" in value:
        return None
    value = value.replace("\\", "/")
    if value.startswith("/"):
        return None
    if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
        return None
    parts = []
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return "/".join(parts)


def _actual_paths(root: Path, errors: Optional[List[str]] = None) -> set:
    actual = set()

    def onerror(exc: OSError) -> None:
        if errors is not None:
            errors.append(
                "cannot scan folder %s: %s"
                % (getattr(exc, "filename", None) or root, exc)
            )

    for directory, dirnames, filenames in os.walk(
        root, followlinks=False, onerror=onerror
    ):
        # os.walk does not descend into symlinked directories, but they are
        # recorded in dirnames and included here.
        for name in list(dirnames) + list(filenames):
            full = os.path.join(directory, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if rel and rel != ".":
                actual.add(rel)
    return actual


def verify_manifest(
    output: str | Path,
    manifest_path: str | Path,
    *,
    quick: bool = False,
    strict: bool = False,
    workers: Optional[int] = None,
) -> VerificationCheck:
    """Check an extracted folder against a manifest written by ``--manifest``."""

    output_path = Path(output).expanduser()
    manifest_file = Path(manifest_path).expanduser()
    try:
        text = manifest_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExtractionError(
            "cannot read manifest %s: %s" % (manifest_file, exc)
        ) from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ExtractionError(
            "manifest %s is not valid JSON: %s" % (manifest_file, exc)
        ) from exc
    if not isinstance(payload, dict) or not isinstance(
        payload.get("entries"), list
    ):
        raise ExtractionError(
            "manifest %s does not contain an entries list" % manifest_file
        )
    _check_output_directory(output_path)

    check = VerificationCheck(ok=True, manifest=manifest_file)
    expected: set = set()
    hash_targets: List[Path] = []
    hash_checks: List[Tuple[str, int, str]] = []
    inode_jobs: Dict[Tuple[int, int], int] = {}
    for raw in payload["entries"]:
        if not isinstance(raw, dict):
            check.errors.append("manifest contains a non-object entry")
            continue
        original = raw.get("path")
        if not isinstance(original, str):
            check.errors.append("manifest entry has no path")
            continue
        relative = _safe_manifest_path(original)
        if relative is None:
            check.errors.append("unsafe manifest path: %r" % original)
            continue
        if relative in expected:
            check.errors.append("duplicate manifest path: %s" % relative)
            continue
        expected.add(relative)
        target = output_path.joinpath(*relative.split("/"))
        kind = raw.get("type", "file")
        check.checked += 1

        if kind == "dir":
            check.dirs += 1
            if not target.is_dir() or target.is_symlink():
                check.errors.append("missing directory: %s" % relative)
            continue

        if kind == "symlink":
            check.symlinks += 1
            if not target.is_symlink():
                check.errors.append("missing symlink: %s" % relative)
                continue
            try:
                actual_target = os.readlink(target)
            except OSError as exc:
                check.errors.append("cannot read symlink %s: %s" % (relative, exc))
                continue
            if actual_target != raw.get("target"):
                check.errors.append(
                    "symlink target mismatch: %s (expected %r, found %r)"
                    % (relative, raw.get("target"), actual_target)
                )
            continue

        if kind != "file":
            check.errors.append(
                "unknown entry type %r for %s" % (kind, relative)
            )
            continue

        check.files += 1
        try:
            info = os.lstat(target)
        except OSError:
            check.errors.append("missing file: %s" % relative)
            continue
        if not stat.S_ISREG(info.st_mode):
            check.errors.append("not a regular file: %s" % relative)
            continue
        expected_size = raw.get("size")
        if isinstance(expected_size, int) and info.st_size != expected_size:
            check.errors.append(
                "size mismatch: %s (expected %d, found %d)"
                % (relative, expected_size, info.st_size)
            )
            continue
        expected_hash = raw.get("sha256")
        if not quick and isinstance(expected_hash, str) and expected_hash:
            key = (info.st_dev, info.st_ino) if info.st_ino else None
            job_index = inode_jobs.get(key) if key is not None else None
            if job_index is None:
                job_index = len(hash_targets)
                hash_targets.append(target)
                if key is not None:
                    inode_jobs[key] = job_index
            hash_checks.append((relative, job_index, expected_hash.lower()))

    hash_results = _run_hash_jobs(
        [lambda target=target: _hash_file(target) for target in hash_targets],
        workers,
    )
    for relative, job_index, expected_hash in hash_checks:
        digest, error = hash_results[job_index]
        if error is not None:
            check.errors.append("cannot read %s: %s" % (relative, error))
        elif digest is None or digest.lower() != expected_hash:
            check.errors.append("checksum mismatch: %s" % relative)

    actual = _actual_paths(output_path, check.errors)
    check.extra = len(actual - expected)
    if strict and check.extra:
        check.errors.append("%d file(s) not listed in the manifest" % check.extra)

    check.ok = not check.errors
    return check


def verify_image(
    output: str | Path,
    image_path: str | Path,
    *,
    filesystem: str = "auto",
    quick: bool = False,
    strict: bool = False,
    workers: Optional[int] = None,
) -> VerificationCheck:
    """Verify an extracted folder directly against a PS3 image.

    No manifest is required: directory and file layout, sizes, symlinks and,
    unless *quick* is set, SHA-256 hashes are compared with the source image.
    """

    from .filesystem import open_filesystem

    output_path = Path(output).expanduser()
    _check_output_directory(output_path)
    resolved_image = resolve_image_path(str(image_path))
    fs = open_filesystem(resolved_image, filesystem=filesystem)
    try:
        plan = build_plan(
            fs,
            Options(progress=False, jobs=1, symlinks=True),
        )
        check = VerificationCheck(
            ok=True,
            image=Path(resolved_image),
            warnings=list(plan.warnings),
        )
        expected: set = set()
        image_jobs: List[Callable[[], str]] = []
        image_jobs_by_path: Dict[str, int] = {}
        disk_jobs: List[Callable[[], str]] = []
        disk_jobs_by_inode: Dict[Tuple[int, int], int] = {}
        hash_checks: List[Tuple[str, int, int]] = []

        for relative, _mtime in plan.directories:
            if not relative:
                continue
            expected.add(relative)
            check.checked += 1
            check.dirs += 1
            target = output_path.joinpath(*relative.split("/"))
            if not target.is_dir() or target.is_symlink():
                check.errors.append("missing directory: %s" % relative)

        for entry in plan.entries:
            relative = entry.path
            expected.add(relative)
            target = output_path.joinpath(*relative.split("/"))

            if entry.kind == "symlink":
                if not os.path.lexists(target):
                    # Normal extraction skips symlinks unless --symlinks is
                    # given, so an absent symlink is not considered damage.
                    continue
                check.checked += 1
                check.symlinks += 1
                if not target.is_symlink():
                    check.errors.append("not a symlink: %s" % relative)
                    continue
                try:
                    actual_target = os.readlink(target)
                except OSError as exc:
                    check.errors.append(
                        "cannot read symlink %s: %s" % (relative, exc)
                    )
                    continue
                if actual_target != entry.link_target:
                    check.errors.append(
                        "symlink target mismatch: %s (expected %r, found %r)"
                        % (relative, entry.link_target, actual_target)
                    )
                continue

            if entry.kind != "file":
                continue
            check.checked += 1
            check.files += 1
            try:
                info = os.lstat(target)
            except OSError:
                check.errors.append("missing file: %s" % relative)
                continue
            if not stat.S_ISREG(info.st_mode):
                check.errors.append("not a regular file: %s" % relative)
                continue
            expected_size = max(0, entry.node.size)
            if info.st_size != expected_size:
                check.errors.append(
                    "size mismatch: %s (expected %d, found %d)"
                    % (relative, expected_size, info.st_size)
                )
                continue
            if quick:
                continue

            source_key = (
                entry.link_to if entry.link_to is not None else relative
            )
            image_job = image_jobs_by_path.get(source_key)
            if image_job is None:
                image_job = len(image_jobs)
                image_jobs.append(
                    lambda node=entry.node: _hash_image_data(fs, node)
                )
                image_jobs_by_path[source_key] = image_job
            image_jobs_by_path[relative] = image_job

            inode_key = (
                (info.st_dev, info.st_ino) if info.st_ino else None
            )
            disk_job = (
                disk_jobs_by_inode.get(inode_key)
                if inode_key is not None
                else None
            )
            if disk_job is None:
                disk_job = len(disk_jobs)
                disk_jobs.append(lambda path=target: _hash_file(path))
                if inode_key is not None:
                    disk_jobs_by_inode[inode_key] = disk_job
            hash_checks.append((relative, image_job, disk_job))

        hash_results = _run_hash_jobs(image_jobs + disk_jobs, workers)
        disk_offset = len(image_jobs)
        for relative, image_job, disk_job in hash_checks:
            image_digest, image_error = hash_results[image_job]
            disk_digest, disk_error = hash_results[disk_offset + disk_job]
            if image_error is not None:
                check.errors.append(
                    "cannot read image data for %s: %s"
                    % (relative, image_error)
                )
            elif disk_error is not None:
                check.errors.append(
                    "cannot read %s: %s" % (relative, disk_error)
                )
            elif (
                image_digest is None
                or disk_digest is None
                or image_digest.lower() != disk_digest.lower()
            ):
                check.errors.append("checksum mismatch: %s" % relative)

        actual = _actual_paths(output_path, check.errors)
        # When the image and extraction share a folder, its own image files
        # are expected residents of the output folder, not extra files.
        ignored: set = set()
        image_reader = getattr(fs, "image", None)
        if image_reader is not None:
            try:
                resolved_output = output_path.resolve()
            except OSError:
                resolved_output = output_path.absolute()
            for part in getattr(image_reader, "parts", []):
                try:
                    relative_part = part.resolve().relative_to(resolved_output)
                except (OSError, ValueError):
                    continue
                parts = relative_part.parts
                for index in range(1, len(parts) + 1):
                    ignored.add("/".join(parts[:index]))
        check.extra = len(actual - expected - ignored)
        if strict and check.extra:
            check.errors.append(
                "%d file(s)/folder(s) in the output are not present in the image"
                % check.extra
            )
        check.ok = not check.errors
        return check
    finally:
        fs.close()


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
            failures, digests = _extract_entries(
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

        manifest_path: Optional[Path] = None
        if options.manifest:
            manifest_path = write_manifest(
                options.manifest,
                image_path=image_path,
                output=output,
                fs=fs,
                plan=plan,
                digests=digests,
                failures=failures,
                title=title,
                title_id=title_id,
            )

        verified = False
        if options.verify_manifest:
            check = verify_manifest(output, options.verify_manifest)
            verified = check.ok
            if not check.ok:
                details = "; ".join(check.errors[:5])
                if len(check.errors) > 5:
                    details += "; and %d more" % (len(check.errors) - 5)
                raise ExtractionError(
                    "manifest verification failed: %s" % details
                )

        elapsed = time.monotonic() - started
        warnings = list(plan.warnings)
        if len(warnings) < len(fs.warnings):
            warnings = list(fs.warnings)
        failure_messages = [
            "%s: %s" % (path, message) for path, message in failures
        ]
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
            failed=len(failures),
            failures=failure_messages,
            manifest=manifest_path,
            verified=verified,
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
) -> Tuple[List[Tuple[str, str]], _DigestStore]:
    progress = Progress(
        plan.files + plan.hardlinks + plan.symlinks,
        plan.total_bytes,
        options.progress,
        verbose=options.verbose,
        color_mode=options.color,
    )
    digests = _DigestStore()
    failures: List[Tuple[str, str]] = []
    file_entries = [entry for entry in plan.entries if entry.link_to is None]
    link_entries = [entry for entry in plan.entries if entry.link_to is not None]

    files = [entry for entry in file_entries if entry.kind == "file"]
    symlinks = [entry for entry in file_entries if entry.kind == "symlink"]
    try:
        if options.jobs <= 1 or len(files) <= 1:
            for entry in files:
                failure = _extract_file_safe(
                    fs, entry, root, options, progress, digests
                )
                if failure is not None:
                    failures.append(failure)
        else:
            with ThreadPoolExecutor(max_workers=options.jobs) as pool:
                futures = [
                    pool.submit(
                        _extract_file_safe,
                        fs,
                        entry,
                        root,
                        options,
                        progress,
                        digests,
                    )
                    for entry in files
                ]
                for future in as_completed(futures):
                    try:
                        failure = future.result()
                    except Exception:
                        for pending in futures:
                            pending.cancel()
                        raise
                    if failure is not None:
                        failures.append(failure)
        for entry in symlinks:
            try:
                _extract_symlink(entry, root, options)
            except UsageError:
                raise
            except (OSError, Ps3IsoError) as exc:
                if not options.skip_errors:
                    raise
                failures.append((entry.path, str(exc)))
                progress.add(0, entry.path, failed=True)
            else:
                progress.add(0, entry.path)
        for entry in link_entries:
            failure = _extract_file_safe(
                fs, entry, root, options, progress, digests
            )
            if failure is not None:
                failures.append(failure)
    finally:
        progress.finish()
    failures.sort()
    return failures, digests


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
