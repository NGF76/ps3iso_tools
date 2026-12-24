"""Random-access reading of an ISO image, including split .iso.0/.iso.1 parts."""

from __future__ import annotations

import bisect
import math
import os
import re
import threading
from pathlib import Path
from typing import List, Sequence

from .errors import EncryptedImageError, ImageError, NotFilesystemError
from .util import tag_checksum_ok, u16le

SECTOR = 2048
_PART_RE = re.compile(r"^(?P<base>.+\.iso)\.(?P<num>\d{1,3})$", re.IGNORECASE)
_PREAD = getattr(os, "pread", None)


def _existing_parts(base: Path, directory_entries: Sequence[str]) -> List[Path]:
    """Collect base.N parts in numeric order."""

    base_name = base.name
    found = {}
    for entry in sorted(directory_entries):
        match = re.match(
            r"^%s\.(\d+)$" % re.escape(base_name), entry, re.IGNORECASE
        )
        if not match:
            continue
        number = int(match.group(1))
        if number in found:
            raise ImageError(
                "multiple split image parts use number %d: %s and %s"
                % (number, found[number].name, entry)
            )
        found[number] = base.parent / entry
    if not found:
        return []

    # Prefer a 0-based sequence when part 0 exists, otherwise 1-based.
    start = 0 if 0 in found else 1
    missing = [i for i in range(start, max(found) + 1) if i not in found]
    if missing:
        raise ImageError(
            "split ISO is missing part %s (found %s)"
            % (
                ", ".join("%s.%d" % (base.name, i) for i in missing[:5]),
                ", ".join(sorted(str(p.name) for p in found.values())),
            )
        )
    return [found[i] for i in range(start, max(found) + 1)]


def _list_directory(path: Path) -> List[str]:
    try:
        return sorted(os.listdir(path))
    except OSError as exc:
        raise ImageError("cannot inspect image folder %s: %s" % (path, exc)) from exc


def find_images(directory: str | Path) -> List[Path]:
    """Return one path per ISO file or split-image set in *directory*."""

    given = Path(directory).expanduser()
    try:
        entries = sorted(given.iterdir())
    except OSError as exc:
        raise ImageError("cannot inspect image folder %s: %s" % (given, exc)) from exc
    images = {}
    for entry in entries:
        try:
            is_file = entry.is_file()
        except OSError:
            is_file = False
        if not is_file:
            continue
        match = _PART_RE.match(entry.name)
        if match:
            images.setdefault(match.group("base").lower(), given / match.group("base"))
        elif entry.suffix.lower() == ".iso":
            images.setdefault(entry.name.lower(), entry)
    return sorted(images.values(), key=lambda image: image.name.casefold())


def resolve_image_path(path: str) -> str:
    """Accept either an image or a directory containing exactly one image.

    Passing the game folder is more convenient than quoting the full ISO name.
    A directory must contain one ``.iso`` file or one split ``.iso.N`` set.
    """

    given = Path(path).expanduser()
    try:
        is_directory = given.is_dir()
    except OSError as exc:
        raise ImageError("cannot inspect image path %s: %s" % (given, exc)) from exc
    if not is_directory:
        return path

    images = find_images(given)
    if not images:
        raise ImageError("no .iso image found in %s" % given)
    if len(images) > 1:
        names = ", ".join(image.name for image in images)
        raise ImageError(
            "multiple images found in %s (%s); pass one explicitly"
            % (given, names)
        )
    return str(images[0])


def discover_parts(path: str) -> List[Path]:
    """Return the ordered list of files that make up an image.

    Accepts a normal ``game.iso`` as well as FAT32-style ``game.iso.0``,
    ``game.iso.1`` and 7-Zip-style ``game.iso.001`` split sets.
    """

    given = Path(resolve_image_path(path)).expanduser()

    try:
        exists = given.exists()
    except OSError as exc:
        raise ImageError("cannot access image %s: %s" % (given, exc)) from exc
    if exists:
        match = _PART_RE.match(given.name)
        if match:
            base = given.parent / match.group("base")
            parts = _existing_parts(base, _list_directory(given.parent))
            if parts:
                return parts
        return [given]

    # Allow the user to pass the base name when the .iso itself is absent but
    # split parts are present next to it.
    if given.suffix.lower() == ".iso":
        directory = given.parent if str(given.parent) else Path(".")
        if directory.exists():
            parts = _existing_parts(given, _list_directory(directory))
            if parts:
                return parts
    raise ImageError("image not found: %s" % given)


class ImageReader:
    """A read-only, thread-safe random-access view over one or more files."""

    def __init__(self, path: str):
        self.parts = discover_parts(path)
        self._fds: List[int] = []
        self._sizes: List[int] = []
        self._read_lock = threading.Lock()
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        try:
            for part in self.parts:
                fd = os.open(str(part), flags)
                self._fds.append(fd)
                size = os.fstat(fd).st_size
                if len(self.parts) > 1 and size == 0:
                    raise ImageError("split image part is empty: %s" % part)
                self._sizes.append(size)
        except OSError as exc:
            self.close()
            raise ImageError("cannot open image: %s" % exc) from exc
        except Exception:
            self.close()
            raise

        self._starts: List[int] = []
        total = 0
        for size in self._sizes:
            self._starts.append(total)
            total += size
        self.size = total
        self.path = self.parts[0] if len(self.parts) == 1 else Path(
            str(self.parts[0]).rsplit(".", 1)[0]
        )
        self._closed = False

        if self.size < SECTOR * 17:
            self.close()
            raise ImageError(
                "image is too small to be a PS3 ISO (%d bytes)" % self.size
            )

    # -- basic access -------------------------------------------------------

    @property
    def part_count(self) -> int:
        return len(self.parts)

    @property
    def is_split(self) -> bool:
        return len(self.parts) > 1

    def _read_at(self, index: int, length: int, offset: int) -> bytes:
        fd = self._fds[index]
        if _PREAD is not None:
            return _PREAD(fd, length, offset)
        # Windows has no os.pread(); serialise seek+read on the shared handle.
        with self._read_lock:
            os.lseek(fd, offset, os.SEEK_SET)
            return os.read(fd, length)

    def pread(self, offset: int, length: int) -> bytes:
        """Read up to *length* bytes at *offset*; short reads at EOF are okay."""

        if self._closed:
            raise ImageError("image is closed")
        if offset < 0:
            raise ImageError("negative image offset")
        if length <= 0 or offset >= self.size:
            return b""
        length = min(length, self.size - offset)

        chunks = []
        remaining = length
        pos = offset
        while remaining > 0:
            index = bisect.bisect_right(self._starts, pos) - 1
            if index < 0:
                index = 0
            local = pos - self._starts[index]
            part_size = self._sizes[index]
            available = part_size - local
            if available <= 0:
                # At a boundary between parts.
                next_pos = self._starts[index] + part_size
                if next_pos <= pos:
                    raise ImageError(
                        "invalid split image layout at offset %d" % pos
                    )
                pos = next_pos
                continue
            want = min(remaining, available)
            try:
                data = self._read_at(index, want, local)
            except InterruptedError:
                continue
            except OSError as exc:
                raise ImageError("read error: %s" % exc) from exc
            if not data:
                break
            chunks.append(data)
            pos += len(data)
            remaining -= len(data)
        return b"".join(chunks)

    def read_exact(self, offset: int, length: int, what: str = "data") -> bytes:
        data = self.pread(offset, length)
        if len(data) != length:
            raise ImageError(
                "unexpected end of image while reading %s (wanted %d bytes at "
                "offset %d, got %d)" % (what, length, offset, len(data))
            )
        return data

    def close(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True
        for fd in getattr(self, "_fds", []):
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds = []

    def __enter__(self) -> "ImageReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Filesystem detection
# ---------------------------------------------------------------------------

_ENTROPY_SAMPLE = 128 * 1024


def _entropy(data: bytes) -> float:
    if not data:
        return 0.0
    counts = [0] * 256
    for byte in data:
        counts[byte] += 1
    total = len(data)
    value = 0.0
    for count in counts:
        if count:
            p = count / total
            value -= p * math.log2(p)
    return value


def detect_signatures(image: ImageReader) -> dict:
    """Look for UDF and ISO9660 volume structures."""

    result = {
        "udf": False,
        "udf_nsr": None,
        "iso": False,
        "iso_pvd": False,
        "iso_svd": False,
        "joliet": False,
        "anchor": False,
    }

    start = 16 * SECTOR
    window = image.pread(start, 16 * SECTOR)
    for index in range(0, min(len(window), 16 * SECTOR), SECTOR):
        block = window[index : index + SECTOR]
        if len(block) < 7:
            break
        ident = block[1:6]
        if ident in (b"BEA01", b"NSR02", b"NSR03", b"TEA01") and block[0] == 0:
            result["udf"] = True
            if ident in (b"NSR02", b"NSR03"):
                result["udf_nsr"] = ident.decode("ascii")
        elif ident == b"CD001":
            result["iso"] = True
            dtype = block[0]
            if dtype == 1:
                result["iso_pvd"] = True
            elif dtype == 2:
                result["iso_svd"] = True
                # Joliet escape sequences live at offset 88 of the descriptor.
                escape = block[88:91]
                if escape[:2] == b"%/" and escape[2:3] in (b"@", b"C", b"E"):
                    result["joliet"] = True

    # Anchor Volume Descriptor Pointer at sector 256 (or the last sector for
    # very small images).
    for sector in (256, max(0, image.size // SECTOR - 1)):
        offset = sector * SECTOR
        block = image.pread(offset, 16)
        if len(block) >= 16 and u16le(block, 0) == 2 and tag_checksum_ok(block):
            result["anchor"] = True
            break

    if result["anchor"]:
        result["udf"] = True
    return result


def looks_encrypted(image: ImageReader) -> bool:
    """Heuristic for images with no recognizable filesystem."""

    sample = image.pread(0, min(_ENTROPY_SAMPLE, image.size))
    if not sample:
        return False
    zero_ratio = sample.count(0) / len(sample)
    entropy = _entropy(sample)
    header = image.pread(0x800, 0x10)
    if header.startswith(b"PlayStation3"):
        return False
    return zero_ratio < 0.01 and entropy > 7.2


def check_supported(image: ImageReader, signatures: dict) -> None:
    if signatures.get("udf") or signatures.get("iso"):
        return
    if looks_encrypted(image):
        raise EncryptedImageError(
            "no UDF or ISO9660 filesystem found; the image looks encrypted "
            "(decrypt it first, for example with ps3dec/3K3Y, then extract the "
            "decrypted .iso)"
        )
    raise NotFilesystemError(
        "no UDF or ISO9660 filesystem found; this does not look like a PS3 "
        "disc image"
    )
