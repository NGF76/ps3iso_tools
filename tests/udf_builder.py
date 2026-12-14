"""Build small UDF 2.50 images with a metadata partition, for tests.

This is intentionally a test fixture, not a general-purpose UDF writer.  It
produces enough structure for Linux/7-Zip/ps3iso to read, including the UDF
2.50 metadata partition used by Blu-ray and PS3 discs.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

SECTOR = 2048
PARTITION_START = 512
METADATA_FE_BLOCK = 0
FSD_BLOCK = 1
METADATA_DATA_START = 2


# ---------------------------------------------------------------------------
# Tree specification
# ---------------------------------------------------------------------------


@dataclass
class Spec:
    name: str
    kind: str  # "dir", "file", "symlink"
    data: bytes = b""
    children: List["Spec"] = field(default_factory=list)
    extent_count: int = 1
    inline: bool = False
    link_target: Optional[str] = None


def directory(name: str, *children: Spec) -> Spec:
    return Spec(name=name, kind="dir", children=list(children))


def file(name: str, data: bytes, extent_count: int = 1, inline: bool = False) -> Spec:
    return Spec(name=name, kind="file", data=data, extent_count=extent_count, inline=inline)


def symlink(name: str, target: str) -> Spec:
    return Spec(name=name, kind="symlink", link_target=target)


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------


def _dstring(text: str, size: int) -> bytes:
    raw = text.encode("latin-1", errors="replace")[: size - 2]
    buf = bytearray(size)
    buf[0] = 8
    buf[1 : 1 + len(raw)] = raw
    buf[size - 1] = 1 + len(raw)
    return bytes(buf)


def _regid(ident: str, revision: Optional[int] = None) -> bytes:
    buf = bytearray(32)
    raw = ident.encode("ascii")[:23]
    buf[1 : 1 + len(raw)] = raw
    if revision is not None:
        struct.pack_into("<H", buf, 24, revision)
    return bytes(buf)


def _timestamp() -> bytes:
    # 2020-01-02 03:04:05 UTC
    return struct.pack("<HH8B", 0x2000, 2020, 1, 2, 3, 4, 5, 0, 0, 0)


def _finish_tag(block: bytearray, ident: int, location: int, desc_len: int) -> None:
    desc_len = min(max(desc_len, 16), len(block))
    struct.pack_into("<H", block, 0, ident)
    struct.pack_into("<H", block, 2, 2)
    block[4] = 0
    block[5] = 0
    struct.pack_into("<H", block, 6, 1)
    struct.pack_into("<H", block, 8, 0)
    struct.pack_into("<H", block, 10, desc_len - 16)
    struct.pack_into("<I", block, 12, location)
    from ps3iso.util import crc16_ccitt, tag_checksum_ok

    struct.pack_into("<H", block, 8, crc16_ccitt(bytes(block[16:desc_len])))
    block[4] = sum(block[i] for i in range(16) if i != 4) & 0xFF
    assert tag_checksum_ok(bytes(block))


def _new_block() -> bytearray:
    return bytearray(SECTOR)


def _encode_name(name: str) -> bytes:
    try:
        raw = name.encode("latin-1")
        return b"\x08" + raw
    except UnicodeEncodeError:
        return b"\x10" + name.encode("utf-16-be")


def _long_ad(length: int, block: int, part_ref: int) -> bytes:
    return struct.pack("<IIH6s", length, block, part_ref, b"\x00" * 6)


def _short_ad(length: int, block: int) -> bytes:
    return struct.pack("<II", length, block)


# ---------------------------------------------------------------------------
# Image builder
# ---------------------------------------------------------------------------


class UdfImageBuilder:
    def __init__(
        self,
        root: Spec,
        *,
        fragmented_metadata: bool = False,
        volume_label: str = "PS3ISO_TEST",
    ):
        self.root = root
        self.fragmented_metadata = fragmented_metadata
        self.volume_label = volume_label
        self.nodes: List[Spec] = []
        self.parent: Dict[int, Optional[int]] = {}
        self.fe_blocks: Dict[int, int] = {}
        self.dir_data_blocks: Dict[int, int] = {}
        self.dir_data: Dict[int, bytes] = {}
        self.file_extents: Dict[int, List[Tuple[int, int]]] = {}
        self.metadata_map: List[int] = []
        self.partition_blocks = 0
        self.image_sectors = 0
        self.data: Optional[bytearray] = None

    # -- layout -------------------------------------------------------------

    def _index_tree(self) -> None:
        self.nodes = []
        self.parent = {}

        def visit(node: Spec, parent_index: Optional[int]) -> int:
            index = len(self.nodes)
            self.nodes.append(node)
            self.parent[index] = parent_index
            if node.kind == "dir":
                for child in node.children:
                    visit(child, index)
            return index

        visit(self.root, None)

    def _assign_metadata_blocks(self) -> None:
        metadata_block = 0
        for index, node in enumerate(self.nodes):
            if node.kind in ("dir", "file", "symlink"):
                self.fe_blocks[index] = metadata_block
                metadata_block += 1

        # Build directory data first so its lengths are known.
        for index, node in enumerate(self.nodes):
            if node.kind != "dir":
                continue
            self.dir_data[index] = self._build_directory_data(index)

        for index, node in enumerate(self.nodes):
            if node.kind != "dir":
                continue
            raw = self.dir_data[index]
            blocks = (len(raw) + SECTOR - 1) // SECTOR
            self.dir_data_blocks[index] = metadata_block
            metadata_block += blocks

        self.metadata_logical_blocks = metadata_block

        if self.fragmented_metadata and metadata_block > 2:
            split = metadata_block // 2
            gap = 5
            mapping = []
            for logical in range(metadata_block):
                if logical < split:
                    physical = METADATA_DATA_START + logical
                else:
                    physical = METADATA_DATA_START + logical + gap
                mapping.append(physical)
            self.metadata_map = mapping
            self.metadata_physical_end = METADATA_DATA_START + metadata_block + gap
        else:
            self.metadata_map = [
                METADATA_DATA_START + logical
                for logical in range(metadata_block)
            ]
            self.metadata_physical_end = METADATA_DATA_START + metadata_block

    def _build_directory_data(self, index: int) -> bytes:
        node = self.nodes[index]
        parent_index = self.parent[index]
        out = bytearray()

        # "." entry (parent FID)
        parent_fe = 0 if parent_index is None else self.fe_blocks[parent_index]
        out += self._make_fid(
            "", 0x08, parent_fe, block_hint=self.dir_data_blocks.get(index, 0)
        )
        for child in node.children:
            child_index = self.nodes.index(child)
            characteristics = 0x02 if child.kind == "dir" else 0
            out += self._make_fid(
                child.name,
                characteristics,
                self.fe_blocks[child_index],
                block_hint=self.dir_data_blocks.get(index, 0),
            )
        return bytes(out)

    def _make_fid(
        self, name: str, characteristics: int, fe_block: int, block_hint: int
    ) -> bytes:
        encoded = _encode_name(name) if name else b""
        rec_len = (38 + len(encoded) + 3) & ~3
        block = bytearray(rec_len)
        struct.pack_into("<H", block, 16, 1)  # file version
        block[18] = characteristics
        block[19] = len(encoded)
        block[20:36] = _long_ad(SECTOR, fe_block, 1)
        struct.pack_into("<H", block, 36, 0)
        block[38 : 38 + len(encoded)] = encoded
        _finish_tag(block, 0x101, block_hint, rec_len)
        return bytes(block)

    def _assign_file_data(self) -> None:
        data_start = max(self.metadata_physical_end + 4, METADATA_DATA_START + 8)
        cursor = data_start
        for index, node in enumerate(self.nodes):
            if node.kind != "file" or not node.data:
                self.file_extents[index] = []
                continue
            if node.inline:
                self.file_extents[index] = []
                continue
            pieces = self._split_data(node.data, node.extent_count)
            extents = []
            for piece_number, piece in enumerate(pieces):
                blocks = (len(piece) + SECTOR - 1) // SECTOR
                extents.append((cursor, len(piece), piece))
                cursor += blocks
                if piece_number != len(pieces) - 1:
                    cursor += 1  # deliberately non-contiguous
            self.file_extents[index] = extents

        self.partition_blocks = max(cursor, self.metadata_physical_end) + 32

    @staticmethod
    def _split_data(data: bytes, extent_count: int) -> List[bytes]:
        if extent_count <= 1 or len(data) <= SECTOR:
            return [data]
        extent_count = min(extent_count, max(1, len(data) // SECTOR))
        chunk_blocks = max(1, (len(data) + extent_count * SECTOR - 1) // (extent_count * SECTOR))
        chunk = chunk_blocks * SECTOR
        pieces = [data[i : i + chunk] for i in range(0, len(data), chunk)]
        return pieces

    # -- descriptors --------------------------------------------------------

    def _build_file_entry(
        self, index: int, physical_location: int
    ) -> bytes:
        node = self.nodes[index]
        block = _new_block()

        if node.kind == "dir":
            file_type = 4
            data_blocks = self.dir_data_blocks[index]
            info = len(self.dir_data[index])
            ad_type = 0
            ad_bytes = _short_ad(info, data_blocks)
        elif node.kind == "symlink":
            file_type = 12
            data = self._symlink_data(node.link_target or "")
            info = len(data)
            ad_type = 3
            ad_bytes = data
        else:
            file_type = 5
            info = len(node.data)
            if node.inline:
                ad_type = 3
                ad_bytes = node.data
            else:
                ad_type = 1
                ad_bytes = b"".join(
                    _long_ad(ext_len, phys_block, 0)
                    for phys_block, ext_len, _piece in self.file_extents[index]
                )

        logical_blocks = (info + SECTOR - 1) // SECTOR
        base = 216
        struct.pack_into("<I", block, 16 + 0, 0)  # prior direct entries
        struct.pack_into("<H", block, 16 + 4, 1)  # strategy type
        struct.pack_into("<H", block, 16 + 6, 0)
        struct.pack_into("<H", block, 16 + 8, 0)
        block[16 + 11] = file_type
        struct.pack_into("<H", block, 16 + 18, ad_type)
        struct.pack_into("<I", block, 36, 0)  # uid
        struct.pack_into("<I", block, 40, 0)  # gid
        struct.pack_into("<I", block, 44, 0x1FF)  # permissions
        struct.pack_into("<H", block, 48, 1)  # link count
        struct.pack_into("<Q", block, 56, info)
        struct.pack_into("<Q", block, 64, info)  # object size
        struct.pack_into("<Q", block, 72, logical_blocks)
        block[80:92] = _timestamp()  # access
        block[92:104] = _timestamp()  # modification
        block[104:116] = _timestamp()  # creation
        block[116:128] = _timestamp()  # attributes
        struct.pack_into("<Q", block, 200, index + 1)  # unique id
        struct.pack_into("<I", block, 208, 0)  # extended attr length
        struct.pack_into("<I", block, 212, len(ad_bytes))
        if base + 0 + len(ad_bytes) > SECTOR:
            raise ValueError("file entry data does not fit in one UDF block")
        block[base : base + len(ad_bytes)] = ad_bytes
        _finish_tag(block, 0x10A, physical_location, base + len(ad_bytes))
        return bytes(block)

    def _build_metadata_fe(self) -> bytes:
        block = _new_block()
        metadata_len = self.metadata_logical_blocks * SECTOR
        runs = self._metadata_runs()
        ad_bytes = b"".join(_short_ad(length, start) for start, length in runs)
        info = metadata_len
        struct.pack_into("<H", block, 16 + 8, 0)
        block[16 + 11] = 0xFA  # metadata file
        struct.pack_into("<H", block, 16 + 18, 0)  # short ADs
        struct.pack_into("<I", block, 44, 0x1FF)
        struct.pack_into("<H", block, 48, 1)
        struct.pack_into("<Q", block, 56, info)
        struct.pack_into("<Q", block, 64, info)
        struct.pack_into("<Q", block, 72, (info + SECTOR - 1) // SECTOR)
        block[80:92] = _timestamp()
        block[92:104] = _timestamp()
        block[104:116] = _timestamp()
        block[116:128] = _timestamp()
        struct.pack_into("<Q", block, 200, 0xFFFF)
        struct.pack_into("<I", block, 208, 0)
        struct.pack_into("<I", block, 212, len(ad_bytes))
        block[216 : 216 + len(ad_bytes)] = ad_bytes
        _finish_tag(block, 0x10A, METADATA_FE_BLOCK, 216 + len(ad_bytes))
        return bytes(block)

    def _metadata_runs(self) -> List[Tuple[int, int]]:
        runs = []
        run_start = None
        run_len = 0
        previous = None
        for logical in range(len(self.metadata_map)):
            physical = self.metadata_map[logical]
            if previous is None or physical != previous + 1:
                if run_start is not None:
                    runs.append((run_start, run_len * SECTOR))
                run_start = physical
                run_len = 1
            else:
                run_len += 1
            previous = physical
        if run_start is not None:
            runs.append((run_start, run_len * SECTOR))
        return runs

    @staticmethod
    def _symlink_data(target: str) -> bytes:
        out = bytearray()
        for part in target.split("/"):
            if part == "":
                out += struct.pack("<BBH", 1, 0, 0)
            elif part == "..":
                out += struct.pack("<BBH", 2, 0, 0)
            elif part == ".":
                out += struct.pack("<BBH", 3, 0, 0)
            else:
                raw = part.encode("latin-1")
                out += struct.pack("<BBH", 4, len(raw), 0)
                out += raw
        return bytes(out)

    def _build_fsd(self) -> bytes:
        block = _new_block()
        block[16:28] = _timestamp()
        struct.pack_into("<HH", block, 28, 2, 2)
        struct.pack_into("<I", block, 32, 1)
        struct.pack_into("<I", block, 36, 1)
        struct.pack_into("<I", block, 40, 1)
        struct.pack_into("<I", block, 44, 1)
        block[48:112] = bytes(64)
        block[112:240] = _dstring(self.volume_label, 128)
        block[240:304] = bytes(64)
        block[304:336] = _dstring("PS3ISO", 32)
        block[400:416] = _long_ad(SECTOR, 0, 1)
        block[416:448] = _regid("*OSTA UDF Compliant", 0x0250)
        _finish_tag(block, 0x100, FSD_BLOCK, 512)
        return bytes(block)

    def _build_pvd(self) -> bytes:
        block = _new_block()
        struct.pack_into("<I", block, 16, 0)
        struct.pack_into("<I", block, 20, 0)
        block[24:56] = _dstring(self.volume_label, 32)
        struct.pack_into("<HHHH", block, 56, 1, 1, 2, 2)
        struct.pack_into("<II", block, 64, 1, 1)
        block[72:200] = _dstring(self.volume_label, 128)
        block[200:264] = bytes([0]) + b"OSTA Compressed Unicode".ljust(63, b"\x00")
        block[264:328] = bytes([0]) + b"OSTA Compressed Unicode".ljust(63, b"\x00")
        block[376:388] = _timestamp()
        block[388:420] = _regid("*ps3iso-tests")
        block[420:452] = _regid("*ps3iso-tests")
        _finish_tag(block, 0x0001, 32, SECTOR)
        return bytes(block)

    def _build_partition_desc(self) -> bytes:
        block = _new_block()
        struct.pack_into("<I", block, 16, 1)
        struct.pack_into("<HH", block, 20, 1, 0)
        block[24:56] = _regid("+NSR03")
        # partitionContentsUse left zero (read-only image)
        struct.pack_into("<I", block, 184, 1)  # read-only
        struct.pack_into("<I", block, 188, PARTITION_START)
        struct.pack_into("<I", block, 192, self.partition_blocks)
        block[196:228] = _regid("*ps3iso-tests")
        _finish_tag(block, 0x0005, 33, SECTOR)
        return bytes(block)

    def _build_lvd(self) -> bytes:
        block = _new_block()
        struct.pack_into("<I", block, 16, 1)
        block[20:84] = bytes([0]) + b"OSTA Compressed Unicode".ljust(63, b"\x00")
        block[84:212] = _dstring(self.volume_label, 128)
        struct.pack_into("<I", block, 212, SECTOR)
        block[216:248] = _regid("*OSTA UDF Compliant", 0x0250)
        block[248:264] = _long_ad(SECTOR, FSD_BLOCK, 0)
        struct.pack_into("<I", block, 264, 70)
        struct.pack_into("<I", block, 268, 2)
        block[272:304] = _regid("*ps3iso-tests")
        block[432:440] = b"\x00" * 8  # no integrity sequence extent
        pos = 440
        # Type 1 partition map
        block[pos] = 1
        block[pos + 1] = 6
        struct.pack_into("<HH", block, pos + 2, 1, 0)
        pos += 6
        # Type 2 metadata partition map
        block[pos] = 2
        block[pos + 1] = 64
        block[pos + 4 : pos + 36] = _regid("*UDF Metadata Partition")
        struct.pack_into("<HH", block, pos + 36, 1, 0)
        struct.pack_into("<I", block, pos + 40, METADATA_FE_BLOCK)
        struct.pack_into("<I", block, pos + 44, 0xFFFFFFFF)
        struct.pack_into("<I", block, pos + 48, 0xFFFFFFFF)
        struct.pack_into("<I", block, pos + 52, 0)
        struct.pack_into("<H", block, pos + 56, 0)
        block[pos + 58] = 0
        _finish_tag(block, 0x0006, 34, SECTOR)
        return bytes(block)

    def _build_usd(self) -> bytes:
        block = _new_block()
        struct.pack_into("<I", block, 16, 1)
        struct.pack_into("<I", block, 20, 0)
        _finish_tag(block, 0x0007, 35, SECTOR)
        return bytes(block)

    def _build_td(self) -> bytes:
        block = _new_block()
        _finish_tag(block, 0x0008, 36, SECTOR)
        return bytes(block)

    def _build_anchor(self, location: int) -> bytes:
        block = _new_block()
        struct.pack_into("<II", block, 16, 5 * SECTOR, 32)
        struct.pack_into("<II", block, 24, 5 * SECTOR, 37)
        _finish_tag(block, 0x0002, location, SECTOR)
        return bytes(block)

    @staticmethod
    def _vrs(ident: str) -> bytes:
        block = _new_block()
        block[0] = 0
        block[1:6] = ident.encode("ascii")
        block[6] = 1
        return bytes(block)

    # -- assembly -----------------------------------------------------------

    def build(self) -> bytes:
        self._index_tree()
        self._assign_metadata_blocks()
        self._assign_file_data()

        self.image_sectors = PARTITION_START + self.partition_blocks + 300
        image = bytearray(self.image_sectors * SECTOR)

        def put(sector: int, data: bytes) -> None:
            end = (sector + 1) * SECTOR
            if end > len(image):
                raise ValueError("write past end of image")
            image[sector * SECTOR : sector * SECTOR + len(data)] = data

        # Volume recognition sequence
        put(16, self._vrs("BEA01"))
        put(17, self._vrs("NSR03"))
        put(18, self._vrs("TEA01"))

        # Volume descriptor sequence and its reserve copy
        vds = [
            self._build_pvd(),
            self._build_partition_desc(),
            self._build_lvd(),
            self._build_usd(),
            self._build_td(),
        ]
        for index, descriptor in enumerate(vds):
            put(32 + index, descriptor)
            put(37 + index, descriptor)

        # Anchors
        put(256, self._build_anchor(256))
        put(self.image_sectors - 1, self._build_anchor(self.image_sectors - 1))
        put(
            self.image_sectors - 257,
            self._build_anchor(self.image_sectors - 257),
        )

        # Metadata file entry and FSD in the physical partition.
        base = PARTITION_START
        put(base + METADATA_FE_BLOCK, self._build_metadata_fe())
        put(base + FSD_BLOCK, self._build_fsd())

        # Metadata content blocks (file entries and directory data).
        metadata_blocks: Dict[int, bytes] = {}
        for index, node in enumerate(self.nodes):
            metadata_blocks[self.fe_blocks[index]] = self._build_file_entry(
                index, self.fe_blocks[index]
            )
        for index, node in enumerate(self.nodes):
            if node.kind != "dir":
                continue
            raw = self.dir_data[index]
            first = self.dir_data_blocks[index]
            for offset in range(0, len(raw), SECTOR):
                metadata_blocks[first + offset // SECTOR] = raw[offset : offset + SECTOR]

        for logical, physical in enumerate(self.metadata_map):
            data = metadata_blocks.get(logical, b"\x00" * SECTOR)
            put(base + physical, data)

        # File data
        for index, extents in self.file_extents.items():
            for physical, ext_len, piece in extents:
                payload = piece + b"\x00" * (ext_len - len(piece))
                put(base + physical, payload)

        self.data = image
        return bytes(image)


# ---------------------------------------------------------------------------
# A representative PS3 fixture tree
# ---------------------------------------------------------------------------


def _param_sfo(title: str, title_id: str) -> bytes:
    fields = [
        ("TITLE", title.encode("utf-8") + b"\x00"),
        ("TITLE_ID", title_id.encode("ascii") + b"\x00"),
    ]
    key_table = bytearray()
    data_table = bytearray()
    entries = []
    for key, value in fields:
        key_offset = len(key_table)
        key_table += key.encode("ascii") + b"\x00"
        data_offset = len(data_table)
        data_table += value + b"\x00" * (-len(value) % 4)
        entries.append((key_offset, 0x0404, len(value), len(value), data_offset))
    key_table += b"\x00" * (-len(key_table) % 4)
    key_start = 20 + 16 * len(entries)
    data_start = key_start + len(key_table)
    out = bytearray(b"\x00PSF")
    out += struct.pack("<IIII", 0x00000101, key_start, data_start, len(entries))
    for entry in entries:
        out += struct.pack("<HHIII", *entry)
    out += key_table
    out += data_table
    return bytes(out)


def make_ps3_tree() -> Spec:
    param = _param_sfo("Test Game", "BCUS00001")
    data = bytes((i * 73 + 11) & 0xFF for i in range(10000))
    return directory(
        "",
        directory(
            "PS3_GAME",
            file("PARAM.SFO", param),
            file("EBOOT.BIN", b"EBOOT" * 20),
            file("ICON0.PNG", b"\x89PNG\r\n\x1a\n" + b"icon"),
            directory(
                "USRDIR",
                file("data.bin", data, extent_count=2),
                file("empty.bin", b""),
                file("inline.txt", b"inline data", inline=True),
                file("caf\u00e9.txt", b"unicode name\n"),
            ),
        ),
        directory("PS3_UPDATE"),
        file("PS3_DISC.SFB", b"SFB"),
    )


def build_ps3_udf(fragmented_metadata: bool = False) -> bytes:
    return UdfImageBuilder(
        make_ps3_tree(), fragmented_metadata=fragmented_metadata
    ).build()


if __name__ == "__main__":  # pragma: no cover
    import sys

    path = sys.argv[1] if len(sys.argv) > 1 else "test-udf.iso"
    fragmented = "--fragmented" in sys.argv
    with open(path, "wb") as handle:
        handle.write(build_ps3_udf(fragmented_metadata=fragmented))
    print("wrote %s" % path)
