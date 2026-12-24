"""Minimal, robust ISO9660 + Joliet reader (used by repacked PS3 ISOs)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .errors import CorruptImageError, UnsupportedImageError
from .filesystem import Filesystem, Node, Segment
from .util import (
    both32,
    both16,
    iso_timestamp,
)

SECTOR = 2048


@dataclass
class IsoExtent:
    lba: int
    length: int


@dataclass
class IsoNode(Node):
    extents: List[IsoExtent] = field(default_factory=list)
    _children: Optional[List["IsoNode"]] = None


class IsoVolume(Filesystem):
    fs_type = "ISO9660"

    def __init__(self, image, strict: bool = False):
        super().__init__()
        self.image = image
        self.strict = strict
        self.block_size = SECTOR
        self.pvd: Optional[bytes] = None
        self.svd: Optional[bytes] = None
        self.joliet = False
        self._descriptor: Optional[bytes] = None
        self._dir_cache: Dict[Tuple[Tuple[int, int], ...], List[IsoNode]] = {}
        self._dir_loading: set = set()
        self._parse_descriptors()
        self._parse_volume()
        self.root = self._root_node()

    # -- volume structures --------------------------------------------------

    def _parse_descriptors(self) -> None:
        for sector in range(16, 32):
            offset = sector * SECTOR
            block = self.image.pread(offset, SECTOR)
            if len(block) < SECTOR:
                break
            if block[1:6] != b"CD001":
                if sector == 16 and block[0] not in (0, 1, 2, 3, 255):
                    break
                continue
            dtype = block[0]
            if dtype == 1:
                self.pvd = block
            elif dtype == 2:
                escape = block[88:91]
                if escape[:2] == b"%/" and escape[2:3] in (b"@", b"C", b"E"):
                    if self.svd is None:
                        self.svd = block
            elif dtype == 255:
                break

        if self.pvd is None and self.svd is None:
            raise CorruptImageError("no ISO9660 primary volume descriptor found")
        if self.svd is not None:
            self.joliet = True
            self._descriptor = self.svd
            self.fs_type = "ISO9660 (Joliet)"
        else:
            self._descriptor = self.pvd
            self.fs_type = "ISO9660"

    def _parse_volume(self) -> None:
        descriptor = self._descriptor
        assert descriptor is not None
        block_size = both16(descriptor, 128)
        if block_size not in (512, 1024, 2048, 4096):
            raise UnsupportedImageError(
                "unsupported ISO9660 logical block size %d" % block_size
            )
        if block_size != SECTOR:
            # The volume descriptor itself is always at byte 32768; all other
            # offsets are in logical blocks.  Supporting other sizes is easy,
            # but PS3 images use 2048 and this keeps bounds checks simple.
            raise UnsupportedImageError(
                "ISO9660 images with %d-byte blocks are not supported" % block_size
            )
        self.volume_space_size = both32(descriptor, 80)
        self.block_size = block_size
        raw_label = descriptor[40:72]
        if self.joliet:
            self.volume_label = raw_label.decode("utf-16-be", errors="replace")
        else:
            self.volume_label = raw_label.decode("latin-1", errors="replace")
        self.volume_label = self.volume_label.strip("\x00 ")
        self.fs_details = "Joliet" if self.joliet else "primary volume descriptor"

    def _root_node(self) -> IsoNode:
        descriptor = self._descriptor
        assert descriptor is not None
        root = descriptor[156:190]
        extent, length, mtime = self._parse_record_fields(root)
        if length <= 0:
            raise CorruptImageError("ISO9660 root directory is empty")
        node = IsoNode(
            name="",
            kind="dir",
            size=length,
            mtime=mtime,
            extents=[IsoExtent(extent, length)],
        )
        return node

    # -- directory records --------------------------------------------------

    def _parse_record_fields(self, record: bytes) -> Tuple[int, int, Optional[float]]:
        if len(record) < 34:
            return 0, 0, None
        extent = both32(record, 2)
        length = both32(record, 10)
        mtime = iso_timestamp(record[18:25])
        return extent, length, mtime

    def _read_extent(self, extent: IsoExtent, limit: Optional[int] = None) -> bytes:
        length = extent.length if limit is None else min(extent.length, limit)
        offset = extent.lba * self.block_size
        if offset + length > self.image.size:
            raise CorruptImageError(
                "ISO9660 extent at LBA %d is outside the image" % extent.lba
            )
        chunks = []
        remaining = length
        position = offset
        while remaining:
            piece = min(remaining, 1024 * 1024)
            data = self.image.pread(position, piece)
            if not data:
                break
            chunks.append(data)
            position += len(data)
            remaining -= len(data)
        data = b"".join(chunks)
        if len(data) != length:
            raise CorruptImageError("truncated ISO9660 extent")
        return data

    def _read_node_data(self, node: IsoNode) -> bytes:
        if node.size > 64 * 1024 * 1024:
            raise CorruptImageError(
                "directory %r is unreasonably large (%d bytes)"
                % (node.name or "/", node.size)
            )
        chunks = []
        for extent in node.extents:
            chunks.append(self._read_extent(extent))
        data = b"".join(chunks)
        if len(data) < node.size:
            raise CorruptImageError(
                "directory %r is shorter than its declared size"
                % (node.name or "/")
            )
        return data[: node.size]

    def _decode_name(self, raw: bytes) -> str:
        if self.joliet:
            if len(raw) & 1:
                raw = raw[:-1]
            name = raw.decode("utf-16-be", errors="replace")
        else:
            name = raw.decode("latin-1", errors="replace")
        name = name.split("\x00", 1)[0]
        # Strip the ISO9660 version suffix (usually ";1").
        if ";" in name:
            base, _, version = name.rpartition(";")
            if version.isdigit():
                name = base
        return name

    def _system_use_offset(self, record: bytes) -> int:
        name_len = record[32]
        offset = 33 + name_len
        if name_len % 2 == 0:
            offset += 1
        return offset

    def _parse_susp(self, record: bytes) -> Tuple[Optional[str], Optional[str]]:
        """Return (Rock Ridge name, symlink target) if present."""

        offset = self._system_use_offset(record)
        rr_name_parts: List[str] = []
        rr_name: Optional[str] = None
        symlink_parts: List[str] = []
        symlink: Optional[str] = None

        pos = offset
        while pos + 4 <= len(record):
            signature = record[pos : pos + 2]
            length = record[pos + 2]
            if length < 4 or pos + length > len(record):
                break
            body = record[pos + 4 : pos + length]
            if signature == b"NM" and body:
                flags = body[0]
                part = body[1:].decode("utf-8", errors="replace")
                if flags & 0x01:  # continuation
                    rr_name_parts.append(part)
                else:
                    rr_name_parts.append(part)
                    rr_name = "".join(rr_name_parts)
            elif signature == b"SL" and body:
                # POSIX symlink components.  Volume-root handling is uncommon.
                q = 1
                while q + 2 <= len(body):
                    comp_flags = body[q]
                    comp_len = body[q + 1]
                    q += 2
                    comp = body[q : q + comp_len]
                    q += comp_len
                    if comp_flags & 0x02:
                        symlink_parts.append(".")
                    elif comp_flags & 0x04:
                        symlink_parts.append("..")
                    elif comp_flags & 0x08:
                        symlink_parts.append("")
                    else:
                        symlink_parts.append(
                            comp.decode("utf-8", errors="replace")
                        )
                target = "/".join(symlink_parts)
                if target:
                    symlink = target
            pos += length

        if rr_name:
            rr_name = rr_name.split("\x00", 1)[0]
        if symlink:
            symlink = symlink.split("\x00", 1)[0]
        return rr_name or None, symlink or None

    def _parse_dir(self, node: IsoNode) -> List[IsoNode]:
        data = self._read_node_data(node)
        children: List[IsoNode] = []
        pos = 0
        pending_name: Optional[str] = None
        pending_extents: List[IsoExtent] = []
        pending_mtime: Optional[float] = None
        pending_kind = "file"

        def flush_pending() -> None:
            nonlocal pending_name, pending_extents, pending_mtime, pending_kind
            if pending_name is None:
                return
            size = sum(e.length for e in pending_extents)
            children.append(
                IsoNode(
                    name=pending_name,
                    kind=pending_kind,
                    size=size,
                    mtime=pending_mtime,
                    extents=list(pending_extents),
                )
            )
            pending_name = None
            pending_extents = []
            pending_mtime = None
            pending_kind = "file"

        while pos + 33 <= len(data):
            length = data[pos]
            if length == 0:
                # Move to the next sector boundary.
                pos = ((pos // self.block_size) + 1) * self.block_size
                continue
            if length < 34 or pos + length > len(data):
                self.warn("truncated ISO9660 directory record")
                break
            record = data[pos : pos + length]
            pos += length

            name_len = record[32]
            if name_len == 0 or 33 + name_len > len(record):
                continue
            name_raw = record[33 : 33 + name_len]
            if name_raw in (b"\x00", b"\x01"):
                continue

            extent, size, mtime = self._parse_record_fields(record)
            flags = record[25]
            unit_size = record[26]
            gap = record[27]

            is_dir = bool(flags & 0x02)
            multi = bool(flags & 0x80)
            rr_name, symlink = (None, None)
            if not self.joliet:
                rr_name, symlink = self._parse_susp(record)
            name = rr_name or self._decode_name(name_raw)
            if not name:
                continue

            if unit_size or gap:
                self.warn("skipping interleaved ISO9660 file %r" % name)
                continue

            if multi and is_dir:
                self.warn(
                    "ignoring multi-extent flag on directory %r" % name
                )
                multi = False

            if multi:
                if pending_name is not None and pending_name != name:
                    flush_pending()
                if pending_name is None:
                    pending_name = name
                    pending_mtime = mtime
                    pending_kind = "file"
                pending_extents.append(IsoExtent(extent, size))
                continue

            if pending_name is not None and pending_name == name:
                pending_extents.append(IsoExtent(extent, size))
                flush_pending()
                continue
            flush_pending()

            kind = "symlink" if symlink else ("dir" if is_dir else "file")
            child = IsoNode(
                name=name,
                kind=kind,
                size=0 if kind == "symlink" else size,
                mtime=mtime,
                link_target=symlink,
                extents=[] if kind == "symlink" else [IsoExtent(extent, size)],
            )
            children.append(child)

        flush_pending()
        return children

    def children(self, node: Node) -> List[Node]:
        if not isinstance(node, IsoNode) or node.kind != "dir":
            return []
        if node._children is not None:
            return node._children
        key = tuple((e.lba, e.length) for e in node.extents)
        if key in self._dir_loading:
            self.warn("directory loop detected at %r" % (node.name or "/"))
            return []
        if key in self._dir_cache:
            node._children = self._dir_cache[key]
            return node._children
        self._dir_loading.add(key)
        try:
            result = self._parse_dir(node)
        finally:
            self._dir_loading.discard(key)
        self._dir_cache[key] = result
        node._children = result
        return result

    # -- data ---------------------------------------------------------------

    def iter_segments(self, node: Node, chunk_size: int = 1024 * 1024):
        if not isinstance(node, IsoNode) or node.kind != "file":
            return
        if node.size <= 0:
            return
        offset = 0
        for extent in node.extents:
            if offset >= node.size:
                break
            length = min(extent.length, node.size - offset)
            position = extent.lba * self.block_size
            if position + length > self.image.size:
                raise CorruptImageError(
                    "extent for %r extends beyond the image"
                    % (node.name or "/")
                )
            remaining = length
            while remaining:
                piece = min(remaining, chunk_size)
                data = self.image.pread(position, piece)
                if len(data) != piece:
                    raise CorruptImageError(
                        "truncated file data for %r at offset %d"
                        % (node.name or "/", offset)
                    )
                yield Segment(offset, len(data), data)
                offset += len(data)
                position += len(data)
                remaining -= len(data)
        if offset < node.size:
            raise CorruptImageError(
                "file data for %r is %d bytes shorter than its declared size"
                % (node.name or "/", node.size - offset)
            )

    # -- details ------------------------------------------------------------

    def describe(self) -> dict:
        return {
            "type": self.fs_type,
            "joliet": self.joliet,
            "block_size": self.block_size,
            "volume_space_size": self.volume_space_size,
            "volume_label": self.volume_label,
        }

    def close(self) -> None:
        self.image.close()
