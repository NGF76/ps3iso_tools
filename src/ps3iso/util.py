"""Small helpers shared by the filesystem readers and the extractor."""

from __future__ import annotations

import datetime as _dt
import hashlib
import math
import re
import struct
from typing import Optional

# ---------------------------------------------------------------------------
# Descriptor tags (ECMA-167 3/7.2)
# ---------------------------------------------------------------------------

TAG_CHECKSUM_OFFSET = 4


def tag_checksum_ok(buf: bytes) -> bool:
    """Return True when the descriptor tag checksum is valid.

    The stored checksum is the sum of the other 15 tag bytes, modulo 256.
    """

    if len(buf) < 16:
        return False
    total = sum(buf[i] for i in range(16) if i != TAG_CHECKSUM_OFFSET)
    return (total & 0xFF) == buf[TAG_CHECKSUM_OFFSET]


_CRC16_TABLE = None


def _crc16_table():
    global _CRC16_TABLE
    if _CRC16_TABLE is None:
        table = []
        for i in range(256):
            r = i << 8
            for _ in range(8):
                if r & 0x8000:
                    r = ((r << 1) ^ 0x1021) & 0xFFFF
                else:
                    r = (r << 1) & 0xFFFF
            table.append(r)
        _CRC16_TABLE = table
    return _CRC16_TABLE


def crc16_ccitt(data: bytes) -> int:
    """CRC-16/XMODEM (poly 0x1021, init 0) as used by UDF descriptors."""

    table = _crc16_table()
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFF) ^ table[((crc >> 8) ^ byte) & 0xFF]
    return crc


# ---------------------------------------------------------------------------
# Little/big endian helpers used by both filesystems
# ---------------------------------------------------------------------------


def u16le(buf: bytes, off: int) -> int:
    return struct.unpack_from("<H", buf, off)[0]


def u16be(buf: bytes, off: int) -> int:
    return struct.unpack_from(">H", buf, off)[0]


def u32le(buf: bytes, off: int) -> int:
    return struct.unpack_from("<I", buf, off)[0]


def u32be(buf: bytes, off: int) -> int:
    return struct.unpack_from(">I", buf, off)[0]


def u64le(buf: bytes, off: int) -> int:
    return struct.unpack_from("<Q", buf, off)[0]


def both16(buf: bytes, off: int) -> int:
    """Read an ISO9660 both-byte-order 16-bit number (little half first)."""

    return u16le(buf, off)


def both32(buf: bytes, off: int) -> int:
    """Read an ISO9660 both-byte-order 32-bit number (little half first)."""

    return u32le(buf, off)


# ---------------------------------------------------------------------------
# Names and timestamps
# ---------------------------------------------------------------------------


def decode_osta_compressed_unicode(data: bytes) -> str:
    """Decode a UDF OSTA CS0 compressed-unicode string.

    The first byte is the compression ID: 8 (one byte per character) or 16
    (big-endian UTF-16).  A few broken writers omit the compression ID; those
    strings are accepted as UTF-8/Latin-1 when they are printable.
    """

    if not data:
        return ""
    comp = data[0]
    payload = data[1:]
    if comp == 16:
        if len(payload) & 1:
            payload = payload[:-1]
        text = payload.decode("utf-16-be", errors="replace")
    elif comp == 8:
        text = payload.decode("latin-1", errors="replace")
    elif comp in (254, 255):
        # Marker used for deleted names in some UDF implementations.
        text = payload.decode("latin-1", errors="replace")
    else:
        # Not a compression ID; assume raw bytes (some old tools do this).
        text = data.decode("utf-8", errors="replace")

    # NUL is the terminator; UDF names cannot contain it.
    text = text.split("\x00", 1)[0]
    return text


def decode_dstring(data: bytes) -> str:
    """Decode a fixed-length UDF dstring, whose last byte holds the length."""

    if not data:
        return ""
    used = data[-1]
    if used == 0:
        return ""
    used = min(used, len(data) - 1)
    return decode_osta_compressed_unicode(data[:used])


def udf_timestamp(raw: bytes) -> Optional[float]:
    """Convert a 12-byte ECMA-167 timestamp to a Unix timestamp."""

    if len(raw) < 12:
        return None
    tz_type = u16le(raw, 0)
    kind = (tz_type >> 12) & 0xF
    if kind == 0:
        return None
    year = u16le(raw, 2)
    month, day, hour, minute, second = raw[4], raw[5], raw[6], raw[7], raw[8]
    if not (1900 <= year <= 2200 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    if hour > 23 or minute > 59 or second > 60:
        return None

    tz_raw = tz_type & 0x0FFF
    if tz_raw & 0x800:
        tz_raw -= 0x1000
    offset_min = tz_raw
    if kind == 2:  # time is UTC, timezone field should be zero
        offset_min = 0

    try:
        tz = _dt.timezone(_dt.timedelta(minutes=offset_min))
        stamp = _dt.datetime(
            year, month, day, hour, minute, min(second, 59), tzinfo=tz
        )
        return stamp.timestamp()
    except (ValueError, OverflowError):
        return None


def iso_timestamp(raw7: bytes) -> Optional[float]:
    """Convert an ISO9660 7-byte directory timestamp."""

    if len(raw7) < 7:
        return None
    year = 1900 + raw7[0]
    month, day, hour, minute, second = raw7[1:6]
    offset_15 = struct.unpack_from("b", raw7, 6)[0]
    if not (1900 <= year <= 2200 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    if hour > 23 or minute > 59 or second > 60:
        return None
    try:
        tz = _dt.timezone(_dt.timedelta(minutes=offset_15 * 15))
        stamp = _dt.datetime(
            year, month, day, hour, minute, min(second, 59), tzinfo=tz
        )
        return stamp.timestamp()
    except (ValueError, OverflowError):
        return None


def iso_timestamp17(raw: bytes) -> Optional[float]:
    """Convert an ISO9660 17-byte volume timestamp.

    The first 16 bytes are the ASCII digits ``YYYYMMDDHHMMSScc`` and the last
    byte is a signed GMT offset in 15-minute units.
    """

    if len(raw) < 17:
        return None
    try:
        digits = raw[:16].decode("ascii")
        year = int(digits[0:4])
        month = int(digits[4:6])
        day = int(digits[6:8])
        hour = int(digits[8:10])
        minute = int(digits[10:12])
        second = int(digits[12:14])
        centis = int(digits[14:16])
    except (UnicodeDecodeError, ValueError):
        return None
    offset_15 = struct.unpack_from("b", raw, 16)[0]
    if not (1900 <= year <= 2200 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    if hour > 23 or minute > 59 or second > 60:
        return None
    try:
        tz = _dt.timezone(_dt.timedelta(minutes=offset_15 * 15))
        stamp = _dt.datetime(
            year,
            month,
            day,
            hour,
            minute,
            min(second, 59),
            centis * 10000,
            tzinfo=tz,
        )
        return stamp.timestamp()
    except (ValueError, OverflowError):
        return None


# ---------------------------------------------------------------------------
# Output paths
# ---------------------------------------------------------------------------

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_component(name: str, max_bytes: int = 255) -> str:
    """Make a single path component safe to create below the output directory.

    Only the separator and NUL need to be changed on Linux, but control
    characters are also replaced so that listings and logs stay readable.
    """

    if not name:
        name = "_"
    name = name.replace("\x00", "_").replace("/", "_").replace("\\", "_")
    name = _CONTROL_RE.sub("_", name)
    if name in (".", ".."):
        name = "_" + name

    encoded = name.encode("utf-8", errors="surrogatepass")
    if len(encoded) > max_bytes:
        digest = hashlib.sha1(encoded).hexdigest()[:10]
        keep = max_bytes - len(digest) - 1
        while keep > 0:
            try:
                prefix = encoded[:keep].decode("utf-8")
                break
            except UnicodeDecodeError:
                keep -= 1
        else:
            prefix = ""
        name = prefix + "~" + digest
    return name


def unique_name(name: str, used: set[str]) -> str:
    """Return a name that does not collide (case-insensitively) with *used*."""

    folded = name.casefold()
    if folded not in used:
        used.add(folded)
        return name

    base, dot, ext = name.rpartition(".")
    counter = 2
    while True:
        if dot and base and len(ext) <= 16:
            candidate = "%s (%d).%s" % (base, counter, ext)
        else:
            candidate = "%s (%d)" % (name, counter)
        if candidate.casefold() not in used:
            used.add(candidate.casefold())
            return candidate
        counter += 1


# ---------------------------------------------------------------------------
# Pretty printing
# ---------------------------------------------------------------------------

_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


def human_size(value: float) -> str:
    if value is None:
        return "?"
    value = float(value)
    if value < 1024:
        return "%d B" % int(value)
    unit = 0
    while value >= 1024 and unit < len(_UNITS) - 1:
        value /= 1024.0
        unit += 1
    if value >= 100:
        return "%.0f %s" % (value, _UNITS[unit])
    if value >= 10:
        return "%.1f %s" % (value, _UNITS[unit])
    return "%.2f %s" % (value, _UNITS[unit])


def human_duration(seconds: float) -> str:
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "?"
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return "%dh %02dm %02ds" % (hours, minutes, secs)
    if minutes:
        return "%dm %02ds" % (minutes, secs)
    return "%ds" % secs


def format_mtime(stamp: Optional[float]) -> str:
    if not stamp:
        return "-"
    try:
        return _dt.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        return "-"


def title_id_from_header(image) -> Optional[str]:
    """Read the title ID that PS3 ISO makers store at byte offset 0x810."""

    try:
        header = image.pread(0x800, 0x30)
    except Exception:
        return None
    if not header.startswith(b"PlayStation3"):
        return None
    candidate = header[0x10:0x20].decode("ascii", errors="ignore").strip("\x00 ")
    match = re.fullmatch(r"([A-Z]{4})-?(\d{5})", candidate)
    if match:
        return match.group(1) + match.group(2)
    return None
