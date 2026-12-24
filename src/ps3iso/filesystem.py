"""Common filesystem interface shared by the UDF and ISO9660 backends."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Iterator, List, Optional

from .errors import CorruptImageError, ImageError, NotFilesystemError
from .image import ImageReader, check_supported, detect_signatures

_MAX_WARNINGS = 1000
_MAX_WALK_DEPTH = 512


@dataclass
class Node:
    """One file, directory or symlink in an image."""

    name: str
    kind: str  # "dir", "file", "symlink", "other"
    size: int = 0
    mtime: Optional[float] = None
    link_target: Optional[str] = None
    inode: Optional[object] = None


@dataclass
class Segment:
    """A piece of file data.

    ``data is None`` means a hole (output should be sparse or zero-filled).
    ``offset`` is the logical file offset; segments are yielded in order.
    """

    offset: int
    length: int
    data: Optional[bytes] = None


class Filesystem:
    """Read-only interface implemented by UdfVolume and IsoVolume."""

    fs_type = "unknown"
    fs_details = ""

    def __init__(self) -> None:
        self.root: Node = Node("", "dir")
        self.warnings: List[str] = []
        self.volume_label = ""
        self._warned: set = set()
        self._warn_lock = threading.Lock()

    def warn(self, message: str) -> None:
        """Record a diagnostic once, keeping the warning list bounded."""

        with self._warn_lock:
            if message in self._warned:
                return
            self._warned.add(message)
            if len(self.warnings) < _MAX_WARNINGS:
                self.warnings.append(message)

    def children(self, node: Node) -> List[Node]:
        raise NotImplementedError

    def iter_segments(
        self, node: Node, chunk_size: int = 1024 * 1024
    ) -> Iterator[Segment]:
        raise NotImplementedError

    def close(self) -> None:
        pass

    # -- convenience helpers ------------------------------------------------

    def lookup(self, path: str, casefold: bool = False) -> Optional[Node]:
        parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
        node = self.root
        for part in parts:
            if node.kind != "dir":
                return None
            found = None
            for child in self.children(node):
                if child.name == part or (
                    casefold and child.name.casefold() == part.casefold()
                ):
                    found = child
                    break
            if found is None:
                return None
            node = found
        return node

    def read_all(self, node: Node, limit: int = 64 * 1024 * 1024) -> bytes:
        if node.size > limit:
            raise CorruptImageError(
                "refusing to buffer %s (%d bytes) in memory"
                % (node.name or "/", node.size)
            )
        chunks = []
        total = 0
        for segment in self.iter_segments(node):
            if segment.offset < 0 or segment.length < 0:
                raise CorruptImageError(
                    "invalid data segment for %s" % (node.name or "/")
                )
            if total < segment.offset:
                gap = segment.offset - total
                if total + gap > limit:
                    raise CorruptImageError(
                        "refusing to buffer %s (%d bytes) in memory"
                        % (node.name or "/", total + gap)
                    )
                chunks.append(b"\x00" * gap)
                total += gap
            end = segment.offset + segment.length
            if end > limit:
                raise CorruptImageError(
                    "refusing to buffer %s (%d bytes) in memory"
                    % (node.name or "/", end)
                )
            if segment.data is None:
                chunks.append(b"\x00" * segment.length)
            else:
                chunks.append(segment.data)
            total = max(total, end)
        if total < node.size:
            gap = node.size - total
            if total + gap > limit:
                raise CorruptImageError(
                    "refusing to buffer %s (%d bytes) in memory"
                    % (node.name or "/", total + gap)
                )
            chunks.append(b"\x00" * gap)
        return b"".join(chunks)[: node.size]

    def iter_chunks(
        self, node: Node, chunk_size: int = 1024 * 1024
    ) -> Iterator[bytes]:
        for segment in self.iter_segments(node, chunk_size=chunk_size):
            if segment.data is None:
                remaining = segment.length
                while remaining:
                    piece = min(remaining, chunk_size)
                    yield b"\x00" * piece
                    remaining -= piece
            else:
                yield segment.data

    def walk(
        self, node: Optional[Node] = None, path: str = "", _seen: Optional[set] = None
    ) -> Iterator[tuple]:
        """Yield (relative path, node) depth-first.  Symlinks are not followed.

        Implemented with an explicit stack so very deep images report a
        warning instead of hitting Python's recursion limit.
        """

        if node is None:
            node = self.root
        if _seen is None:
            _seen = set()
        stack = [(iter(self.children(node)), path, 0)]
        while stack:
            iterator, parent_path, depth = stack[-1]
            try:
                child = next(iterator)
            except StopIteration:
                stack.pop()
                continue
            child_path = (
                child.name if not parent_path else parent_path + "/" + child.name
            )
            yield child_path, child
            if child.kind != "dir":
                continue
            marker = id(child)
            if marker in _seen:
                self.warn("directory loop detected at %r" % child_path)
                continue
            if depth >= _MAX_WALK_DEPTH:
                self.warn(
                    "directory nesting is too deep at %r; stopping there"
                    % child_path
                )
                continue
            _seen.add(marker)
            stack.append((iter(self.children(child)), child_path, depth + 1))


def open_filesystem(
    path: str, filesystem: str = "auto", strict: bool = False
) -> Filesystem:
    """Open an image and return a filesystem reader.

    ``filesystem`` may be ``auto``, ``udf`` or ``iso9660``.
    """

    from .iso9660 import IsoVolume  # local import avoids a cycle
    from .udf import UdfVolume

    image = ImageReader(path)
    try:
        signatures = detect_signatures(image)
        choice = filesystem.lower()
        if choice not in ("auto", "udf", "iso9660"):
            raise NotFilesystemError(
                "unknown filesystem type %r (use auto, udf or iso9660)"
                % filesystem
            )

        if choice == "auto":
            check_supported(image, signatures)
            errors = []
            if signatures.get("udf"):
                try:
                    return UdfVolume(image, strict=strict)
                except ImageError as exc:
                    errors.append(exc)
            if signatures.get("iso"):
                try:
                    return IsoVolume(image, strict=strict)
                except ImageError as exc:
                    errors.append(exc)
            if errors:
                raise errors[-1]
            raise NotFilesystemError("no supported filesystem found")

        if choice == "udf":
            if not signatures.get("udf"):
                raise NotFilesystemError("image does not contain a UDF filesystem")
            return UdfVolume(image, strict=strict)

        if not signatures.get("iso"):
            raise NotFilesystemError(
                "image does not contain an ISO9660 filesystem"
            )
        return IsoVolume(image, strict=strict)
    except Exception:
        image.close()
        raise
