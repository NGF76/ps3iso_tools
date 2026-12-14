"""Parser for PlayStation 3 PARAM.SFO files."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .errors import CorruptImageError
from .util import u16le, u32le

SFO_MAGIC = b"\x00PSF"

# Parameter data formats.  Retail PARAM.SFO files use 0x0204 for most text
# values (TITLE, TITLE_ID, APP_VER, ...) and 0x0404 for others; both store
# UTF-8 bytes, not UTF-16.
FMT_UTF8 = 0x0404
FMT_UTF8_RETAIL = 0x0204
FMT_INT32 = 0x0402
FMT_STRING = 0x0004


@dataclass
class Sfo:
    values: Dict[str, Any] = field(default_factory=dict)
    title: Optional[str] = None
    title_id: Optional[str] = None

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)


def parse_sfo(data: bytes) -> Sfo:
    """Parse a PARAM.SFO blob.

    Bad individual entries are ignored; a structurally invalid header raises
    CorruptImageError so that callers can decide whether to treat it as fatal.
    """

    if len(data) < 20 or data[:4] != SFO_MAGIC:
        raise CorruptImageError("PARAM.SFO has an invalid magic")
    version = u32le(data, 4)
    key_table = u32le(data, 8)
    data_table = u32le(data, 12)
    count = u32le(data, 16)
    if key_table > len(data) or data_table > len(data) or count > 4096:
        raise CorruptImageError("PARAM.SFO header is out of bounds")
    if 20 + count * 16 > len(data):
        raise CorruptImageError("PARAM.SFO entry table is truncated")

    values: Dict[str, Any] = {}
    for i in range(count):
        off = 20 + i * 16
        key_off = u16le(data, off)
        fmt = u16le(data, off + 2)
        length = u32le(data, off + 4)
        max_len = u32le(data, off + 8)
        data_off = u32le(data, off + 12)

        key_pos = key_table + key_off
        if key_pos >= len(data):
            continue
        end = data.find(b"\x00", key_pos, min(len(data), key_pos + 256))
        if end < 0:
            continue
        key = data[key_pos:end].decode("utf-8", errors="replace")
        if not key:
            continue

        value_pos = data_table + data_off
        if value_pos > len(data):
            continue
        available = len(data) - value_pos
        length = min(length, available, max_len if max_len else available)
        raw = data[value_pos : value_pos + length]

        if fmt in (FMT_UTF8, FMT_UTF8_RETAIL, FMT_STRING):
            value = raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        elif fmt == FMT_INT32 and len(raw) >= 4:
            value = struct.unpack_from("<I", raw, 0)[0]
        else:
            value = raw
        values[key] = value

    title = values.get("TITLE")
    title_id = values.get("TITLE_ID")
    if isinstance(title, bytes):
        title = title.decode("utf-8", errors="replace")
    if isinstance(title_id, bytes):
        title_id = title_id.decode("ascii", errors="replace")
    if title_id is not None:
        title_id = str(title_id).strip("\x00 ")
    if title is not None:
        title = str(title).strip("\x00 ")

    return Sfo(values=values, title=title or None, title_id=title_id or None)
