"""Read-only UDF 2.50 reader, including the metadata partition used by PS3."""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

from .errors import (
    CorruptImageError,
    ImageError,
    UnsupportedImageError,
)
from .filesystem import Filesystem, Node, Segment
from .util import (
    crc16_ccitt,
    decode_dstring,
    decode_osta_compressed_unicode,
    tag_checksum_ok,
    u16le,
    u32le,
    u64le,
    udf_timestamp,
)

SECTOR = 2048
MAX_DEPTH = 128

TAG_AVDP = 2
TAG_VDP = 3
TAG_PVD = 1
TAG_PD = 5
TAG_LVD = 6
TAG_TD = 8
TAG_FSD = 256
TAG_FID = 257
TAG_AED = 258
TAG_IE = 259
TAG_TE = 260
TAG_FE = 261
TAG_EFE = 266

MAP_TYPE1 = 1
MAP_TYPE2 = 2

UDF_ID_METADATA = "*UDF Metadata Partition"
UDF_ID_VIRTUAL = "*UDF Virtual Partition"
UDF_ID_SPARABLE = "*UDF Sparable Partition"

ICB_DIR = 4
ICB_FILE = 5
ICB_SYMLINK = 12


@dataclass(frozen=True)
class LBAddr:
    block: int
    part_ref: int


@dataclass(frozen=True)
class LongAD:
    length: int
    addr: LBAddr


@dataclass(frozen=True)
class Extent:
    kind: int  # 0 recorded, 1 allocated hole, 2 unallocated hole
    part_ref: int
    block: int
    length: int


@dataclass
class DescriptorTag:
    ident: int
    version: int
    location: int
    crc_len: int
    checksum_ok: bool
    crc_ok: bool


@dataclass
class PartDesc:
    number: int
    start: int
    length: int
    contents: str
    access_type: int


@dataclass
class Type1Map:
    partition_number: int
    partition: PartDesc


@dataclass
class MetadataMap:
    partition_number: int
    physical_ref: int
    metadata_file_loc: int
    metadata_mirror_loc: int
    metadata_bitmap_loc: int
    uuid: int = 0


@dataclass
class FeInfo:
    part_ref: int
    block: int
    file_type: int
    flags: int
    info_length: int
    mtime: Optional[float]
    extents: List[Extent] = field(default_factory=list)
    inline_data: Optional[bytes] = None
    link_count: int = 1


@dataclass
class UdfNode(Node):
    fe: Optional[FeInfo] = None
    _children: Optional[List["UdfNode"]] = None


class _MetadataPartition:
    """Translate metadata-partition block addresses to physical blocks."""

    def __init__(
        self,
        volume: "UdfVolume",
        fe: FeInfo,
        mirror: Optional["_MetadataPartition"] = None,
    ):
        self.volume = volume
        self.fe = fe
        self.mirror = mirror
        self.size = fe.info_length
        self.limit = (self.size + SECTOR - 1) // SECTOR * SECTOR
        self.extents = [e for e in fe.extents if e.length > 0]
        if not self.extents:
            raise CorruptImageError("metadata file has no data extents")
        for extent in self.extents:
            if extent.kind != 0:
                raise CorruptImageError(
                    "metadata file contains an unrecorded extent"
                )
        self.starts: List[int] = []
        total = 0
        for extent in self.extents:
            self.starts.append(total)
            total += extent.length
        self.mapped_size = total
        if total < self.size:
            self.volume.warn(
                "metadata file extents (%d bytes) are shorter than its "
                "declared size (%d bytes)" % (total, self.size)
            )

    def read(self, offset: int, length: int) -> bytes:
        try:
            return self._read(offset, length)
        except Exception as exc:
            if self.mirror is not None:
                self.volume.warn(
                    "metadata read failed (%s); trying the metadata mirror" % exc
                )
                return self.mirror._read(offset, length)
            raise

    def _read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.limit:
            raise CorruptImageError(
                "metadata read outside the metadata partition "
                "(offset=%d length=%d limit=%d)"
                % (offset, length, self.limit)
            )
        chunks: List[bytes] = []
        pos = offset
        remaining = length
        while remaining:
            index = bisect.bisect_right(self.starts, pos) - 1
            if index < 0 or index >= len(self.extents):
                raise CorruptImageError("metadata extent lookup failed")
            extent = self.extents[index]
            delta = pos - self.starts[index]
            available = extent.length - delta
            if available <= 0:
                raise CorruptImageError("metadata extent lookup made no progress")
            take = min(remaining, available)
            data = self.volume._read_type1(
                extent.part_ref,
                extent.block * SECTOR + delta,
                take,
                "metadata partition",
            )
            chunks.append(data)
            pos += take
            remaining -= take
        return b"".join(chunks)


class UdfVolume(Filesystem):
    fs_type = "UDF"

    def __init__(self, image, strict: bool = False):
        super().__init__()
        self.image = image
        self.strict = strict
        self.block_size = SECTOR
        self.parts: Dict[int, PartDesc] = {}
        self.maps: List[object] = []
        self.metadata_by_ref: Dict[int, _MetadataPartition] = {}
        self.pvd: Optional[bytes] = None
        self.lvds: List[bytes] = []
        self.udf_revision = ""
        self._fe_cache: Dict[Tuple[int, int], FeInfo] = {}
        self._dir_loading: set = set()

        self._parse_anchor()
        self._resolve_partition_maps()
        self._load_metadata()
        self._load_file_set()

    # -- diagnostics --------------------------------------------------------

    def _fail_or_warn(self, message: str) -> None:
        if self.strict:
            raise CorruptImageError(message)
        self.warn(message)

    def _tag(self, data: bytes, what: str) -> DescriptorTag:
        if len(data) < 16:
            raise CorruptImageError("truncated %s descriptor tag" % what)
        ident = u16le(data, 0)
        version = u16le(data, 2)
        location = u32le(data, 12)
        crc = u16le(data, 8)
        crc_len = u16le(data, 10)
        checksum_ok = tag_checksum_ok(data)
        crc_ok = False
        if crc_len:
            if 16 + crc_len <= len(data):
                crc_ok = crc16_ccitt(data[16 : 16 + crc_len]) == crc
        else:
            crc_ok = crc == 0

        if not checksum_ok:
            self._fail_or_warn("bad tag checksum in %s" % what)
        if version not in (2, 3):
            self._fail_or_warn(
                "unexpected descriptor version %d in %s" % (version, what)
            )
        if not crc_ok:
            self._fail_or_warn("bad descriptor CRC in %s" % what)
        return DescriptorTag(
            ident=ident,
            version=version,
            location=location,
            crc_len=crc_len,
            checksum_ok=checksum_ok,
            crc_ok=crc_ok,
        )

    # -- volume descriptors -------------------------------------------------

    def _read_tagged_abs(self, offset: int, what: str) -> Tuple[bytes, DescriptorTag]:
        data = self.image.pread(offset, SECTOR)
        if len(data) < 16:
            raise CorruptImageError("truncated %s" % what)
        tag = self._tag(data, what)
        return data, tag

    def _parse_anchor(self) -> None:
        sectors = self.image.size // SECTOR
        candidates = [256, sectors - 1, sectors - 257, sectors - 256, 512]
        seen = set()
        anchor = None
        weak_anchor = None
        for sector in candidates:
            if sector < 0 or sector in seen:
                continue
            seen.add(sector)
            offset = sector * SECTOR
            data = self.image.pread(offset, SECTOR)
            if len(data) < 16 or u16le(data, 0) != TAG_AVDP:
                continue
            if tag_checksum_ok(data):
                anchor = data
                break
            if weak_anchor is None:
                weak_anchor = data
        if anchor is None:
            anchor = weak_anchor
        if anchor is None:
            raise CorruptImageError("UDF anchor volume descriptor pointer not found")

        main_len = u32le(anchor, 16)
        main_loc = u32le(anchor, 20)
        reserve_len = u32le(anchor, 24)
        reserve_loc = u32le(anchor, 28)
        if main_len and main_loc:
            try:
                self._read_vds_sequence(main_loc, main_len)
            except Exception as exc:
                self.warn("main volume descriptor sequence is unreadable: %s" % exc)
        if not self.lvds and reserve_len and reserve_loc:
            self._read_vds_sequence(reserve_loc, reserve_len)
        if not self.lvds:
            raise CorruptImageError("UDF volume descriptor sequence has no LVD")

    def _read_vds_sequence(self, location: int, length: int) -> None:
        visited = set()
        next_extent: Optional[Tuple[int, int]] = (location, length)
        while next_extent:
            loc, length = next_extent
            next_extent = None
            if loc in visited:
                raise CorruptImageError("loop in UDF volume descriptor sequence")
            visited.add(loc)
            length = min(length, 4 * 1024 * 1024)
            data = self.image.pread(loc * SECTOR, length)
            if not data:
                raise CorruptImageError("empty UDF volume descriptor sequence")
            for pos in range(0, len(data) - 15, SECTOR):
                block = data[pos : pos + SECTOR]
                if len(block) < 16:
                    break
                ident = u16le(block, 0)
                if ident == 0:
                    continue
                try:
                    tag = self._tag(block, "volume descriptor")
                except CorruptImageError:
                    if self.strict:
                        raise
                    continue
                if tag.ident == TAG_TD:
                    return
                if tag.ident == TAG_PVD:
                    self.pvd = block
                elif tag.ident == TAG_PD:
                    self._parse_partition_desc(block)
                elif tag.ident == TAG_LVD:
                    self.lvds.append(block)
                elif tag.ident == TAG_VDP:
                    vdp_len = u32le(block, 20)
                    vdp_loc = u32le(block, 24)
                    if vdp_len and vdp_loc:
                        next_extent = (vdp_loc, vdp_len)
                # USD, LVID and implementation-use descriptors are not needed.
            if next_extent is None:
                return

    def _parse_partition_desc(self, block: bytes) -> None:
        number = u16le(block, 22)
        contents = block[25:48].split(b"\x00", 1)[0].decode(
            "ascii", errors="replace"
        )
        access_type = u32le(block, 184)
        start = u32le(block, 188)
        length = u32le(block, 192)
        if length == 0:
            self.warn("partition %d has zero length" % number)
        if (start + length) * SECTOR > self.image.size:
            self.warn(
                "partition %d extends beyond the image (%d blocks at %d)"
                % (number, length, start)
            )
        self.parts[number] = PartDesc(
            number=number,
            start=start,
            length=length,
            contents=contents,
            access_type=access_type,
        )

    def _parse_lvd(self, block: bytes) -> Tuple[LongAD, List[object], str]:
        block_size = u32le(block, 212)
        if block_size != SECTOR:
            raise UnsupportedImageError(
                "UDF logical block size %d is not supported (PS3 images use 2048)"
                % block_size
            )
        contents = LongAD(
            length=u32le(block, 248),
            addr=LBAddr(u32le(block, 252), u16le(block, 256)),
        )
        map_table_len = u32le(block, 264)
        num_maps = u32le(block, 268)
        if num_maps > 64 or map_table_len > SECTOR - 440:
            raise CorruptImageError("invalid UDF partition map table")
        pos = 440
        end = pos + map_table_len
        maps: List[object] = []
        for _ in range(num_maps):
            if pos + 2 > end:
                raise CorruptImageError("truncated UDF partition map table")
            map_type = block[pos]
            map_len = block[pos + 1]
            if map_len < 2 or pos + map_len > end:
                raise CorruptImageError("invalid UDF partition map length")
            if map_type == MAP_TYPE1:
                if map_len != 6:
                    self.warn("unexpected type 1 partition map length %d" % map_len)
                maps.append(
                    ("type1", u16le(block, pos + 2), u16le(block, pos + 4))
                )
            elif map_type == MAP_TYPE2:
                if map_len != 64:
                    self.warn("unexpected type 2 partition map length %d" % map_len)
                ident = block[pos + 5 : pos + 28].split(b"\x00", 1)[0].decode(
                    "ascii", errors="replace"
                )
                maps.append(
                    {
                        "type": map_type,
                        "ident": ident,
                        "volseq": u16le(block, pos + 36),
                        "partition": u16le(block, pos + 38),
                        "metadata_loc": u32le(block, pos + 40),
                        "mirror_loc": u32le(block, pos + 44),
                        "bitmap_loc": u32le(block, pos + 48),
                        "alloc_unit": u32le(block, pos + 52),
                        "align_unit": u16le(block, pos + 56),
                        "flags": block[pos + 58],
                    }
                )
            else:
                raise UnsupportedImageError(
                    "unsupported UDF partition map type %d" % map_type
                )
            pos += map_len

        revision = u16le(block, 240) if len(block) >= 242 else 0
        if revision:
            major = revision >> 8
            minor = ((revision >> 4) & 0xF) * 10 + (revision & 0xF)
            self.udf_revision = "%d.%02d" % (major, minor)
        label = decode_dstring(block[84:212])
        return contents, maps, label

    def _resolve_partition_maps(self) -> None:
        if not self.lvds:
            raise CorruptImageError("no UDF logical volume descriptor")
        lvd = self.lvds[0]
        contents, raw_maps, label = self._parse_lvd(lvd)
        self.lvd_contents = contents
        if label:
            self.volume_label = label
        elif self.pvd is not None:
            self.volume_label = decode_dstring(self.pvd[24:56])

        # First resolve all physical (type 1) maps so a metadata map can find
        # its physical partition regardless of map ordering.
        type1_by_partition: Dict[int, int] = {}
        resolved: List[object] = [None] * len(raw_maps)  # type: ignore[list-item]
        for index, raw in enumerate(raw_maps):
            if isinstance(raw, tuple):
                _, _volseq, partition_number = raw
                part = self.parts.get(partition_number)
                if part is None:
                    raise CorruptImageError(
                        "partition map references missing partition %d"
                        % partition_number
                    )
                resolved[index] = Type1Map(partition_number, part)
                type1_by_partition.setdefault(partition_number, index)

        for index, raw in enumerate(raw_maps):
            if isinstance(raw, tuple):
                continue
            ident = raw["ident"]
            partition_number = raw["partition"]
            if ident == UDF_ID_METADATA:
                physical_ref = type1_by_partition.get(partition_number)
                if physical_ref is None:
                    raise CorruptImageError(
                        "metadata partition map has no physical partition"
                    )
                resolved[index] = MetadataMap(
                    partition_number=partition_number,
                    physical_ref=physical_ref,
                    metadata_file_loc=raw["metadata_loc"],
                    metadata_mirror_loc=raw["mirror_loc"],
                    metadata_bitmap_loc=raw["bitmap_loc"],
                    uuid=index,
                )
            elif ident in (UDF_ID_VIRTUAL, UDF_ID_SPARABLE):
                raise UnsupportedImageError(
                    "this image uses a %s, which is not supported" % ident
                )
            else:
                raise UnsupportedImageError(
                    "unsupported UDF type 2 partition map %r" % ident
                )
        self.maps = resolved
        if not resolved:
            raise CorruptImageError("UDF volume has no partition maps")

    # -- metadata partition -------------------------------------------------

    def _load_metadata(self) -> None:
        for index, partition_map in enumerate(self.maps):
            if not isinstance(partition_map, MetadataMap):
                continue
            primary = None
            mirror = None
            primary_error = None
            try:
                primary_fe = self._read_file_entry(
                    LBAddr(partition_map.metadata_file_loc, partition_map.physical_ref),
                    what="metadata file entry",
                )
                primary = _MetadataPartition(self, primary_fe)
            except Exception as exc:
                primary_error = exc

            if partition_map.metadata_mirror_loc != 0xFFFFFFFF:
                try:
                    mirror_fe = self._read_file_entry(
                        LBAddr(
                            partition_map.metadata_mirror_loc,
                            partition_map.physical_ref,
                        ),
                        what="metadata mirror entry",
                    )
                    mirror = _MetadataPartition(self, mirror_fe)
                except Exception:
                    mirror = None

            if primary is None:
                if mirror is not None:
                    self.warn(
                        "primary metadata file is unreadable (%s); using mirror"
                        % primary_error
                    )
                    primary = mirror
                    mirror = None
                else:
                    raise CorruptImageError(
                        "cannot read metadata file for partition map %d: %s"
                        % (index, primary_error)
                    )
            if mirror is not None:
                primary.mirror = mirror
                mirror.mirror = None
            self.metadata_by_ref[index] = primary

    # -- primitive reads ----------------------------------------------------

    def _read_type1(
        self, part_ref: int, byte_offset: int, length: int, what: str
    ) -> bytes:
        if part_ref < 0 or part_ref >= len(self.maps):
            raise CorruptImageError("invalid partition reference %d" % part_ref)
        partition_map = self.maps[part_ref]
        if not isinstance(partition_map, Type1Map):
            raise CorruptImageError(
                "partition reference %d is not a physical partition" % part_ref
            )
        part = partition_map.partition
        if byte_offset < 0 or length < 0:
            raise CorruptImageError("negative partition read")
        if byte_offset + length > part.length * SECTOR:
            raise CorruptImageError(
                "read outside partition %d (%d + %d > %d bytes)"
                % (part.number, byte_offset, length, part.length * SECTOR)
            )
        absolute = part.start * SECTOR + byte_offset
        if absolute + length > self.image.size:
            raise CorruptImageError(
                "read outside the image at offset %d (%d bytes)" % (absolute, length)
            )
        data = self.image.pread(absolute, length)
        if len(data) != length:
            raise CorruptImageError("short read from physical partition")
        return data

    def read_partition(
        self, part_ref: int, byte_offset: int, length: int, what: str = "data"
    ) -> bytes:
        if part_ref < 0 or part_ref >= len(self.maps):
            raise CorruptImageError("invalid partition reference %d" % part_ref)
        partition_map = self.maps[part_ref]
        if isinstance(partition_map, Type1Map):
            return self._read_type1(part_ref, byte_offset, length, what)
        if isinstance(partition_map, MetadataMap):
            metadata = self.metadata_by_ref.get(part_ref)
            if metadata is None:
                raise CorruptImageError("metadata partition is not initialized")
            return metadata.read(byte_offset, length)
        raise UnsupportedImageError("unsupported partition reference")

    def _read_lad(self, lad: LongAD, what: str) -> bytes:
        length = lad.length
        if length == 0:
            return b""
        return self.read_partition(
            lad.addr.part_ref, lad.addr.block * SECTOR, length, what
        )

    # -- file entries -------------------------------------------------------

    @staticmethod
    def _long_ad(data: bytes, offset: int) -> LongAD:
        return LongAD(
            length=u32le(data, offset),
            addr=LBAddr(u32le(data, offset + 4), u16le(data, offset + 8)),
        )

    def _read_file_entry(
        self, addr: LBAddr, depth: int = 0, what: str = "file entry"
    ) -> FeInfo:
        if depth > 16:
            raise CorruptImageError("too many indirect file entries")
        key = (addr.part_ref, addr.block)
        cached = self._fe_cache.get(key)
        if cached is not None:
            return cached

        block = self.read_partition(
            addr.part_ref, addr.block * SECTOR, SECTOR, what
        )
        tag = self._tag(block, what)

        if tag.ident == TAG_IE:
            indirect = self._long_ad(block, 36)
            return self._read_file_entry(indirect.addr, depth + 1, what)
        if tag.ident == TAG_TE:
            raise CorruptImageError("terminal file entry has no data")
        if tag.ident not in (TAG_FE, TAG_EFE):
            raise CorruptImageError(
                "expected a file entry at %d/%d, found tag %d"
                % (addr.part_ref, addr.block, tag.ident)
            )

        is_extended = tag.ident == TAG_EFE
        file_type = block[27]
        flags = u16le(block, 34)
        info_length = u64le(block, 56)
        mtime = udf_timestamp(block[92:104] if is_extended else block[84:96])
        link_count = u16le(block, 50 if is_extended else 48)

        if is_extended:
            base = 216
            ext_attr_len = u32le(block, 208)
            ad_len = u32le(block, 212)
        else:
            base = 176
            ext_attr_len = u32le(block, 168)
            ad_len = u32le(block, 172)

        if ext_attr_len > SECTOR - base:
            self._fail_or_warn(
                "extended attributes in %s are out of bounds" % what
            )
            ext_attr_len = min(ext_attr_len, max(0, SECTOR - base))
        ad_start = base + ext_attr_len
        if ad_start > SECTOR:
            raise CorruptImageError("allocation descriptors are out of bounds")
        available = SECTOR - ad_start
        inline_data = None
        extents: List[Extent] = []

        ad_type = flags & 0x0007
        if ad_type == 3:  # data stored in the ICB itself
            inline_data = block[ad_start : ad_start + min(ad_len, available)]
        elif ad_type in (0, 1, 2):
            if ad_len > available:
                self._fail_or_warn(
                    "allocation descriptors in %s do not fit in the file entry"
                    % what
                )
            ad_bytes = block[ad_start : ad_start + min(ad_len, available)]
            extents = self._parse_extents(ad_bytes, ad_type, addr.part_ref)
        else:
            raise CorruptImageError(
                "unsupported UDF allocation descriptor type %d" % ad_type
            )

        if info_length > 0 and info_length > self.image.size * 64:
            self._fail_or_warn(
                "%s declares an implausible size (%d bytes)" % (what, info_length)
            )

        result = FeInfo(
            part_ref=addr.part_ref,
            block=addr.block,
            file_type=file_type,
            flags=flags,
            info_length=info_length,
            mtime=mtime,
            extents=extents,
            inline_data=inline_data,
            link_count=link_count,
        )
        self._fe_cache[key] = result
        return result

    def _read_aed(
        self, part_ref: int, block_number: int, ad_type: int, depth: int
    ) -> List[Extent]:
        if depth > 32:
            raise CorruptImageError("too many allocation extent descriptors")
        block = self.read_partition(
            part_ref, block_number * SECTOR, SECTOR, "allocation extent descriptor"
        )
        tag = self._tag(block, "allocation extent descriptor")
        if tag.ident != TAG_AED:
            raise CorruptImageError(
                "expected an allocation extent descriptor, found tag %d"
                % tag.ident
            )
        length = min(u32le(block, 20), SECTOR - 24)
        return self._parse_extents(
            block[24 : 24 + length], ad_type, part_ref, depth + 1
        )

    def _parse_extents(
        self,
        data: bytes,
        ad_type: int,
        base_part_ref: int,
        depth: int = 0,
    ) -> List[Extent]:
        if depth > 32:
            raise CorruptImageError("too many chained allocation descriptors")
        size = {0: 8, 1: 16, 2: 20}[ad_type]
        extents: List[Extent] = []
        pos = 0
        while pos + size <= len(data):
            raw_length = u32le(data, pos)
            kind = raw_length >> 30
            length = raw_length & 0x3FFFFFFF
            if kind == 3:
                if ad_type == 0:
                    part_ref = base_part_ref
                    block = u32le(data, pos + 4)
                elif ad_type == 1:
                    block = u32le(data, pos + 4)
                    part_ref = u16le(data, pos + 8)
                else:  # extended allocation descriptor
                    block = u32le(data, pos + 12)
                    part_ref = u16le(data, pos + 16)
                pos += size
                extents.extend(
                    self._read_aed(part_ref, block, ad_type, depth + 1)
                )
                continue

            if ad_type == 2:
                part_ref = u16le(data, pos + 16)
                block = u32le(data, pos + 12)
                # Extended allocation descriptors add recorded/information
                # lengths.  For extraction, the recorded length is the amount
                # of real data in the extent.
                recorded = u32le(data, pos + 4)
                if recorded and recorded < length:
                    length = recorded
            elif ad_type == 1:
                part_ref = u16le(data, pos + 8)
                block = u32le(data, pos + 4)
            else:
                part_ref = base_part_ref
                block = u32le(data, pos + 4)

            if length:
                extents.append(Extent(kind, part_ref, block, length))
            pos += size
        return extents

    # -- nodes and directories ---------------------------------------------

    def _node_from_fe(self, name: str, fe: FeInfo, depth: int) -> UdfNode:
        if fe.file_type == ICB_DIR:
            kind = "dir"
        elif fe.file_type == ICB_FILE:
            kind = "file"
        elif fe.file_type == ICB_SYMLINK:
            kind = "symlink"
        else:
            kind = "other"

        node = UdfNode(
            name=name,
            kind=kind,
            size=fe.info_length,
            mtime=fe.mtime,
            fe=fe,
            inode=(fe.part_ref, fe.block) if kind in ("file", "symlink") else None,
        )
        if kind == "symlink":
            try:
                data = self._read_fe_data(fe, limit=65536)
                node.link_target = self._parse_symlink(data)
            except Exception as exc:
                self._fail_or_warn(
                    "cannot read symlink %r: %s" % (name, exc)
                )
                node.kind = "other"
            if not node.link_target:
                node.kind = "other"
                self.warn("ignoring empty symlink %r" % name)
        return node

    def _read_fe_data(self, fe: FeInfo, limit: int) -> bytes:
        if fe.inline_data is not None:
            return fe.inline_data[: min(len(fe.inline_data), fe.info_length, limit)]
        chunks = []
        total = 0
        for segment in self._iter_fe_segments(fe):
            if segment.data is None:
                piece = b"\x00" * segment.length
            else:
                piece = segment.data
            chunks.append(piece)
            total += len(piece)
            if total > limit:
                raise CorruptImageError("file data is too large to buffer")
        return b"".join(chunks)[: min(fe.info_length, limit)]

    def _parse_symlink(self, data: bytes) -> Optional[str]:
        parts: List[str] = []
        absolute = False
        pos = 0
        while pos + 4 <= len(data):
            component_type = data[pos]
            length = data[pos + 1]
            # file version at pos + 2 is unused
            pos += 4
            if pos + length > len(data):
                break
            raw = data[pos : pos + length]
            pos += length
            if component_type in (1, 5):
                absolute = True
                parts = []
            elif component_type == 2:
                parts.append("..")
            elif component_type == 3:
                parts.append(".")
            elif component_type == 4:
                parts.append(decode_osta_compressed_unicode(raw))
        if not parts:
            return "/" if absolute else None
        target = "/".join(parts)
        return "/" + target if absolute else target

    def children(self, node: Node) -> List[Node]:
        if not isinstance(node, UdfNode) or node.kind != "dir" or node.fe is None:
            return []
        if node._children is not None:
            return node._children
        key = (node.fe.part_ref, node.fe.block)
        if key in self._dir_loading:
            self.warn("directory loop detected at %r" % (node.name or "/"))
            return []
        self._dir_loading.add(key)
        try:
            result = self._parse_directory(node)
        finally:
            self._dir_loading.discard(key)
        node._children = result
        return result

    def _parse_directory(self, node: UdfNode) -> List[UdfNode]:
        if node.fe is None:
            return []
        data = self.read_all(node, limit=256 * 1024 * 1024)
        result: List[UdfNode] = []
        pos = 0
        while pos + 38 <= len(data):
            if data[pos : pos + 2] == b"\x00\x00":
                break
            name_len = data[pos + 19]
            imp_len = u16le(data, pos + 36)
            rec_len = (38 + imp_len + name_len + 3) & ~3
            if rec_len < 38 or pos + rec_len > len(data):
                self.warn("truncated file identifier descriptor")
                break
            record = data[pos : pos + rec_len]
            tag = self._tag(record, "file identifier descriptor")
            if tag.ident != TAG_FID:
                self.warn(
                    "invalid file identifier descriptor tag %d; stopping directory"
                    % tag.ident
                )
                break

            characteristics = record[18]
            if characteristics & 0x04:  # deleted
                pos += rec_len
                continue
            if characteristics & 0x08:  # parent
                pos += rec_len
                continue
            if name_len == 0:
                pos += rec_len
                continue
            name_raw = record[38 + imp_len : 38 + imp_len + name_len]
            name = decode_osta_compressed_unicode(name_raw)
            if not name or name in (".", ".."):
                pos += rec_len
                continue

            icb = self._long_ad(record, 20)
            if icb.length == 0:
                self.warn("ignoring %r with an empty ICB" % name)
                pos += rec_len
                continue
            try:
                fe = self._read_file_entry(icb.addr, what="entry for %r" % name)
            except Exception as exc:
                self._fail_or_warn("cannot read %r: %s" % (name, exc))
                pos += rec_len
                continue

            child = self._node_from_fe(name, fe, 1)
            if child.kind == "dir":
                child_key = (fe.part_ref, fe.block)
                if child_key in self._dir_loading:
                    self.warn("skipping recursive directory %r" % name)
                    pos += rec_len
                    continue
            result.append(child)
            pos += rec_len
        return result

    # -- file data ----------------------------------------------------------

    def _iter_fe_segments(
        self, fe: FeInfo, chunk_size: int = 1024 * 1024
    ) -> Iterator[Segment]:
        remaining = fe.info_length
        file_offset = 0
        if fe.inline_data is not None:
            data = fe.inline_data[: min(len(fe.inline_data), remaining)]
            if data:
                yield Segment(0, len(data), data)
                file_offset = len(data)
                remaining -= len(data)
            if remaining:
                raise CorruptImageError(
                    "inline file data is %d bytes shorter than its declared size"
                    % remaining
                )
            return

        for extent in fe.extents:
            if remaining <= 0:
                break
            take = min(extent.length, remaining)
            if take <= 0:
                continue
            if extent.kind == 0:
                position = extent.block * SECTOR
                done = 0
                while done < take:
                    piece_len = min(chunk_size, take - done)
                    try:
                        data = self.read_partition(
                            extent.part_ref,
                            position + done,
                            piece_len,
                            "file data",
                        )
                    except CorruptImageError as exc:
                        raise CorruptImageError(
                            "cannot read file data at block %d: %s"
                            % (extent.block, exc)
                        ) from exc
                    except (ImageError, OSError) as exc:
                        raise CorruptImageError(
                            "read error in file data at block %d: %s"
                            % (extent.block, exc)
                        ) from exc
                    if len(data) != piece_len:
                        raise CorruptImageError(
                            "short read in file data at block %d" % extent.block
                        )
                    yield Segment(file_offset + done, len(data), data)
                    done += len(data)
            else:
                yield Segment(file_offset, take, None)
            file_offset += take
            remaining -= take

        if remaining:
            raise CorruptImageError(
                "file data is %d bytes shorter than its declared size" % remaining
            )

    def iter_segments(self, node: Node, chunk_size: int = 1024 * 1024):
        if not isinstance(node, UdfNode) or node.fe is None:
            return
        if node.kind not in ("file", "dir", "symlink"):
            return
        yield from self._iter_fe_segments(node.fe, chunk_size=chunk_size)

    # -- volume setup -------------------------------------------------------

    def _load_file_set(self) -> None:
        contents = getattr(self, "lvd_contents", None)
        if contents is None or contents.length == 0:
            raise CorruptImageError("logical volume has no file set location")
        fsd = self._read_lad(contents, "file set descriptor")
        if len(fsd) < 16:
            raise CorruptImageError("file set descriptor is truncated")
        tag = self._tag(fsd, "file set descriptor")
        if tag.ident != TAG_FSD:
            raise CorruptImageError(
                "expected a file set descriptor, found tag %d" % tag.ident
            )
        root_icb = self._long_ad(fsd, 400)
        root_fe = self._read_file_entry(root_icb.addr, what="root directory")
        if root_fe.file_type != ICB_DIR:
            raise CorruptImageError("root ICB is not a directory")
        self.root = UdfNode(
            name="",
            kind="dir",
            size=root_fe.info_length,
            mtime=root_fe.mtime,
            fe=root_fe,
        )

    # -- details ------------------------------------------------------------

    def describe(self) -> dict:
        maps = []
        for index, partition_map in enumerate(self.maps):
            if isinstance(partition_map, Type1Map):
                maps.append(
                    {
                        "ref": index,
                        "type": "physical",
                        "partition": partition_map.partition_number,
                        "start": partition_map.partition.start,
                        "blocks": partition_map.partition.length,
                    }
                )
            elif isinstance(partition_map, MetadataMap):
                maps.append(
                    {
                        "ref": index,
                        "type": "metadata",
                        "partition": partition_map.partition_number,
                        "metadata_file_block": partition_map.metadata_file_loc,
                    }
                )
        return {
            "type": "UDF",
            "revision": self.udf_revision,
            "block_size": self.block_size,
            "volume_label": self.volume_label,
            "partition_maps": maps,
            "metadata_partition": any(
                isinstance(m, MetadataMap) for m in self.maps
            ),
        }

    def close(self) -> None:
        self.image.close()
