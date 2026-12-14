"""Build small PS3-style ISO9660 + Joliet images for tests.

The images produced here mimic the layout written by Estwald's ``makeps3iso``:
an ISO9660 primary volume descriptor in sector 16, a Joliet supplementary
volume descriptor in sector 17, path tables, and the ``PlayStation3`` title
header at byte offset 0x800.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

SECTOR = 2048
PVD_SECTOR = 16
SVD_SECTOR = 17
DATA_START = 20


@dataclass
class Spec:
    name: str
    kind: str  # "dir", "file", "symlink"
    data: bytes = b""
    children: List["Spec"] = field(default_factory=list)
    link_target: Optional[str] = None


def directory(name: str, *children: Spec) -> Spec:
    return Spec(name=name, kind="dir", children=list(children))


def file(name: str, data: bytes) -> Spec:
    return Spec(name=name, kind="file", data=data)


def symlink(name: str, target: str) -> Spec:
    return Spec(name=name, kind="symlink", link_target=target)


# ---------------------------------------------------------------------------
# Both-byte-order helpers
# ---------------------------------------------------------------------------


def _both16(value: int) -> bytes:
    return struct.pack("<H", value) + struct.pack(">H", value)


def _both32(value: int) -> bytes:
    return struct.pack("<I", value) + struct.pack(">I", value)


def _dir_date() -> bytes:
    # 2020-01-02 03:04:05 UTC
    return bytes([120, 1, 2, 3, 4, 5, 0])


def _volume_date() -> bytes:
    return b"2020010203040500" + bytes([0])


def _joliet_name(name: str) -> bytes:
    return name.encode("utf-16-be")


def _primary_name(name: str, is_dir: bool) -> bytes:
    allowed = []
    for char in name.upper():
        if char.isascii() and (char.isalnum() or char in "._-"):
            allowed.append(char)
        else:
            allowed.append("_")
    text = "".join(allowed) or "_"
    if not is_dir:
        text = text + ";1"
    return text.encode("ascii")


def _pad_record(record: bytearray) -> bytes:
    if len(record) & 1:
        record.append(0)
    return bytes(record)


def _record(
    name: bytes,
    extent: int,
    size: int,
    flags: int,
    volume_sequence: int = 1,
) -> bytes:
    length = 33 + len(name)
    if len(name) % 2 == 0:
        length += 1
    record = bytearray(length)
    record[0] = length
    record[1] = 0
    record[2:10] = _both32(extent)
    record[10:18] = _both32(size)
    record[18:25] = _dir_date()
    record[25] = flags
    record[26] = 0
    record[27] = 0
    record[28:32] = _both16(volume_sequence)
    record[32] = len(name)
    record[33 : 33 + len(name)] = name
    return _pad_record(record)


def _path_table_entry(
    name: bytes, extent: int, parent: int, big_endian: bool
) -> bytes:
    if big_endian:
        number = struct.pack(">I", extent)
        parent_raw = struct.pack(">H", parent)
    else:
        number = struct.pack("<I", extent)
        parent_raw = struct.pack("<H", parent)
    entry = bytearray()
    entry.append(len(name))
    entry.append(0)
    entry += number
    entry += parent_raw
    entry += name
    if len(entry) & 1:
        entry.append(0)
    return bytes(entry)


@dataclass
class _Node:
    spec: Spec
    parent: Optional["_Node"] = None
    children: List["_Node"] = field(default_factory=list)
    number: int = 0
    primary_extent: int = 0
    primary_size: int = 0
    joliet_extent: int = 0
    joliet_size: int = 0
    data_extent: int = 0


class IsoImageBuilder:
    def __init__(self, root: Spec, volume_label: str = "PS3VOLUME"):
        self.root_spec = root
        self.volume_label = volume_label
        self.root: Optional[_Node] = None
        self._all: List[_Node] = []
        self._primary_names: Dict[int, bytes] = {}
        self._joliet_names: Dict[int, bytes] = {}
        self._total_sectors = 0
        self._primary_path_size = 0
        self._joliet_path_size = 0
        self._primary_path_extent = 0
        self._joliet_path_extent = 0
        self._primary_m_path_extent = 0
        self._joliet_m_path_extent = 0

    # -- layout -------------------------------------------------------------

    def _index_tree(self) -> None:
        self._all = []

        def visit(spec: Spec, parent: Optional[_Node]) -> _Node:
            node = _Node(spec=spec, parent=parent)
            self._all.append(node)
            if spec.kind == "dir":
                for child in spec.children:
                    node.children.append(visit(child, node))
            return node

        self.root = visit(self.root_spec, None)
        assert self.root is not None

        # Assign path-table directory numbers (breadth-first).
        queue = [self.root]
        counter = 1
        while queue:
            node = queue.pop(0)
            node.number = counter
            counter += 1
            queue.extend(node.children)

        # Names must be known before directory sizes are calculated, because
        # the name length affects the size of each directory record.
        for node in self._all:
            if node.spec.kind == "dir":
                self._primary_names[id(node)] = _primary_name(node.spec.name, True)
                self._joliet_names[id(node)] = _joliet_name(node.spec.name)
            elif node.spec.kind == "file":
                self._primary_names[id(node)] = _primary_name(node.spec.name, False)
                self._joliet_names[id(node)] = (
                    _joliet_name(node.spec.name) + ";1".encode("utf-16-be")
                )
            else:
                self._primary_names[id(node)] = _primary_name(node.spec.name, False)
                self._joliet_names[id(node)] = _joliet_name(node.spec.name)

        for node in self._all:
            node.primary_size = self._primary_dir_size(node)
            node.joliet_size = self._joliet_dir_size(node)

    def _primary_dir_size(self, node: _Node) -> int:
        total = 0
        total += len(_record(b"\x00", 0, 0, 0x02))
        total += len(_record(b"\x01", 0, 0, 0x02))
        for child in node.children:
            name = self._primary_names.get(id(child)) or _primary_name(
                child.spec.name, child.spec.kind == "dir"
            )
            total += len(_record(name, 0, 0, 0))
        return (total + SECTOR - 1) // SECTOR * SECTOR

    def _joliet_dir_size(self, node: _Node) -> int:
        total = 0
        total += len(_record(b"\x00", 0, 0, 0x02))
        total += len(_record(b"\x01", 0, 0, 0x02))
        for child in node.children:
            name = self._joliet_names.get(id(child)) or _joliet_name(
                child.spec.name
            )
            total += len(_record(name, 0, 0, 0))
        return (total + SECTOR - 1) // SECTOR * SECTOR

    def _path_table_size(self, big_names: bool) -> int:
        total = 0
        for node in self._all:
            if node.spec.kind != "dir":
                continue
            if node is self.root:
                name = b"\x00"
            else:
                name = (
                    self._joliet_names[id(node)]
                    if big_names
                    else self._primary_names[id(node)]
                )
            entry = 8 + len(name)
            if entry & 1:
                entry += 1
            total += entry
        return total

    def _assign_extents(self) -> None:
        self._primary_path_size = self._path_table_size(False)
        self._joliet_path_size = self._path_table_size(True)
        self._primary_path_extent = DATA_START
        self._primary_m_path_extent = DATA_START + 1
        self._joliet_path_extent = DATA_START + 2
        self._joliet_m_path_extent = DATA_START + 3

        cursor = DATA_START + 4
        for node in self._all:
            if node.spec.kind != "dir":
                continue
            node.primary_extent = cursor
            cursor += node.primary_size // SECTOR

        for node in self._all:
            if node.spec.kind != "dir":
                continue
            node.joliet_extent = cursor
            cursor += node.joliet_size // SECTOR

        for node in self._all:
            if node.spec.kind not in ("file", "symlink"):
                continue
            data = (
                node.spec.data
                if node.spec.kind == "file"
                else _rock_ridge_symlink_data(node.spec.link_target or "")
            )
            node.data_extent = cursor if data else 0
            cursor += (len(data) + SECTOR - 1) // SECTOR

        self._total_sectors = max(cursor + 1, DATA_START + 8, 64)

    # -- records ------------------------------------------------------------

    def _primary_name_for(self, node: _Node) -> bytes:
        return self._primary_names[id(node)]

    def _joliet_name_for(self, node: _Node) -> bytes:
        return self._joliet_names[id(node)]

    def _primary_directory_data(self, node: _Node) -> bytes:
        parent = node.parent or node
        records = bytearray()
        records += _record(
            b"\x00", node.primary_extent, node.primary_size, 0x02
        )
        records += _record(
            b"\x01", parent.primary_extent, parent.primary_size, 0x02
        )
        for child in node.children:
            name = self._primary_name_for(child)
            if child.spec.kind == "dir":
                extent = child.primary_extent
                size = child.primary_size
                flags = 0x02
            else:
                extent = child.data_extent
                size = len(child.spec.data) if child.spec.kind == "file" else 0
                flags = 0
            records += _record(name, extent, size, flags)
        records += b"\x00" * (node.primary_size - len(records))
        return bytes(records)

    def _joliet_directory_data(self, node: _Node) -> bytes:
        parent = node.parent or node
        records = bytearray()
        records += _record(b"\x00", node.joliet_extent, node.joliet_size, 0x02)
        records += _record(
            b"\x01", parent.joliet_extent, parent.joliet_size, 0x02
        )
        for child in node.children:
            name = self._joliet_name_for(child)
            if child.spec.kind == "dir":
                extent = child.joliet_extent
                size = child.joliet_size
                flags = 0x02
            else:
                extent = child.data_extent
                size = len(child.spec.data) if child.spec.kind == "file" else 0
                flags = 0
            records += _record(name, extent, size, flags)
        records += b"\x00" * (node.joliet_size - len(records))
        return bytes(records)

    def _path_table(self, big_names: bool, big_endian: bool) -> bytes:
        table = bytearray()
        for node in self._all:
            if node.spec.kind != "dir":
                continue
            if node is self.root:
                name = b"\x00"
            else:
                name = (
                    self._joliet_names[id(node)]
                    if big_names
                    else self._primary_names[id(node)]
                )
            extent = node.joliet_extent if big_names else node.primary_extent
            parent = node.parent or node
            table += _path_table_entry(name, extent, parent.number, big_endian)
        size = self._joliet_path_size if big_names else self._primary_path_size
        table += b"\x00" * (size - len(table))
        return bytes(table)

    # -- descriptors --------------------------------------------------------

    def _pvd(self) -> bytes:
        block = bytearray(SECTOR)
        block[0] = 1
        block[1:6] = b"CD001"
        block[6] = 1
        block[8:40] = b" " * 32
        block[40:72] = self.volume_label.encode("ascii", errors="replace")[:32].ljust(
            32, b" "
        )
        block[80:88] = _both32(self._total_sectors)
        block[120:124] = _both16(1)
        block[124:128] = _both16(1)
        block[128:132] = _both16(SECTOR)
        block[132:140] = _both32(self._primary_path_size)
        block[140:144] = struct.pack("<I", self._primary_path_extent)
        block[144:148] = struct.pack("<I", 0)
        block[148:152] = struct.pack(">I", self._primary_m_path_extent)
        block[152:156] = struct.pack(">I", 0)
        block[156:190] = _record(
            b"\x00", self.root.primary_extent, self.root.primary_size, 0x02
        )
        block[190:318] = b" " * 128
        block[318:446] = b" " * 128
        block[446:574] = b" " * 128
        block[574:702] = b"ps3iso-tools".ljust(128, b" ")
        block[702:739] = b" " * 37
        block[739:776] = b" " * 37
        block[776:813] = b" " * 37
        block[813:830] = _volume_date()
        block[830:847] = _volume_date()
        block[847:864] = b"0" * 16 + b"\x00"
        block[864:881] = b"0" * 16 + b"\x00"
        block[881] = 1
        return bytes(block)

    def _svd(self) -> bytes:
        block = bytearray(SECTOR)
        block[0] = 2
        block[1:6] = b"CD001"
        block[6] = 1
        block[8:40] = b" " * 32
        name = self.volume_label.encode("utf-16-be")[:32]
        block[40:72] = name.ljust(32, b"\x00")
        block[80:88] = _both32(self._total_sectors)
        block[88:91] = b"%/E"
        block[120:124] = _both16(1)
        block[124:128] = _both16(1)
        block[128:132] = _both16(SECTOR)
        block[132:140] = _both32(self._joliet_path_size)
        block[140:144] = struct.pack("<I", self._joliet_path_extent)
        block[144:148] = struct.pack("<I", 0)
        block[148:152] = struct.pack(">I", self._joliet_m_path_extent)
        block[152:156] = struct.pack(">I", 0)
        block[156:190] = _record(
            b"\x00", self.root.joliet_extent, self.root.joliet_size, 0x02
        )
        block[190:318] = b" " * 128
        block[318:446] = b" " * 128
        block[446:574] = b" " * 128
        block[574:702] = b"ps3iso-tools".ljust(128, b" ")
        block[702:739] = b" " * 37
        block[739:776] = b" " * 37
        block[776:813] = b" " * 37
        block[813:830] = _volume_date()
        block[830:847] = _volume_date()
        block[847:864] = b"0" * 16 + b"\x00"
        block[864:881] = b"0" * 16 + b"\x00"
        block[881] = 1
        return bytes(block)

    # -- assembly -----------------------------------------------------------

    def build(self) -> bytes:
        self._index_tree()
        self._assign_extents()
        image = bytearray(self._total_sectors * SECTOR)

        def put(sector: int, data: bytes) -> None:
            start = sector * SECTOR
            if start + len(data) > len(image):
                raise ValueError("write past end of image")
            image[start : start + len(data)] = data

        # PS3 disc header used by makeps3iso and extractps3iso.
        header = b"PlayStation3"
        image[0x800 : 0x800 + len(header)] = header
        image[0x810:0x81C] = b"BCUS-00001  "
        image[0x81C] = 0

        put(PVD_SECTOR, self._pvd())
        put(SVD_SECTOR, self._svd())
        terminator = bytearray(SECTOR)
        terminator[0] = 255
        terminator[1:6] = b"CD001"
        terminator[6] = 1
        put(SVD_SECTOR + 1, bytes(terminator))
        put(self._primary_path_extent, self._path_table(False, False))
        put(self._primary_m_path_extent, self._path_table(False, True))
        put(self._joliet_path_extent, self._path_table(True, False))
        put(self._joliet_m_path_extent, self._path_table(True, True))

        for node in self._all:
            if node.spec.kind != "dir":
                continue
            put(node.primary_extent, self._primary_directory_data(node))
            put(node.joliet_extent, self._joliet_directory_data(node))

        for node in self._all:
            if node.spec.kind == "file":
                put(node.data_extent, node.spec.data)
            elif node.spec.kind == "symlink":
                data = _rock_ridge_symlink_data(node.spec.link_target or "")
                put(node.data_extent, data)

        return bytes(image)


def _rock_ridge_symlink_data(target: str) -> bytes:
    """Encode a Rock Ridge SL entry as file data (only used in tests)."""

    body = bytearray()
    body.append(0)  # flags
    for part in target.split("/"):
        if part == "":
            body += bytes([0x08, 0])
        elif part == "..":
            body += bytes([0x04, 0])
        elif part == ".":
            body += bytes([0x02, 0])
        else:
            raw = part.encode("utf-8")
            body += bytes([0, len(raw)]) + raw
    length = len(body) + 4
    if length & 1:
        body.append(0)
        length += 1
    return bytes([ord("S"), ord("L"), length, 1]) + bytes(body)


def make_ps3_tree() -> Spec:
    param = _param_sfo("Test Game", "BCUS00001")
    return directory(
        "",
        directory(
            "PS3_GAME",
            file("PARAM.SFO", param),
            file("EBOOT.BIN", b"EBOOT" * 20),
            file("ICON0.PNG", b"\x89PNG\r\n\x1a\n" + b"icon"),
            directory(
                "USRDIR",
                file("data.bin", bytes((i * 73 + 11) & 0xFF for i in range(10000))),
                file("empty.bin", b""),
                file("readme.txt", b"hello from ISO9660\n"),
                file("caf\u00e9.txt", b"unicode name\n"),
            ),
        ),
        directory("PS3_UPDATE"),
        file("PS3_DISC.SFB", b"SFB"),
    )


def _param_sfo(title: str, title_id: str) -> bytes:
    import struct

    fields = [
        ("TITLE", title.encode("utf-8") + b"\x00", 0x0404),
        ("TITLE_ID", title_id.encode("utf-8") + b"\x00", 0x0404),
    ]
    key_table = bytearray()
    data_table = bytearray()
    entries = []
    for key, value, fmt in fields:
        key_offset = len(key_table)
        key_table += key.encode("ascii") + b"\x00"
        data_offset = len(data_table)
        data_table += value
        data_table += b"\x00" * (-len(data_table) % 4)
        entries.append((key_offset, fmt, len(value), len(value), data_offset))
    key_table += b"\x00" * (-len(key_table) % 4)
    header_size = 20 + 16 * len(entries)
    key_start = header_size
    data_start = key_start + len(key_table)
    out = bytearray(b"\x00PSF")
    out += struct.pack("<IIII", 0x00000101, key_start, data_start, len(entries))
    for key_offset, fmt, length, max_len, data_offset in entries:
        out += struct.pack("<HHIII", key_offset, fmt, length, max_len, data_offset)
    out += key_table
    out += data_table
    return bytes(out)


def build_ps3_iso() -> bytes:
    return IsoImageBuilder(make_ps3_tree()).build()


if __name__ == "__main__":  # pragma: no cover
    import sys

    path = sys.argv[1] if len(sys.argv) > 1 else "test-iso9660.iso"
    with open(path, "wb") as handle:
        handle.write(build_ps3_iso())
    print("wrote %s" % path)
