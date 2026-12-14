"""Exception hierarchy used by ps3iso."""

from __future__ import annotations


class Ps3IsoError(Exception):
    """Base class for all expected errors."""

    exit_code = 1


class UsageError(Ps3IsoError):
    """Bad command-line usage or invalid output path."""

    exit_code = 2


class ImageError(Ps3IsoError):
    """The image cannot be opened or read."""

    exit_code = 3


class NotFilesystemError(ImageError):
    """The image does not contain a supported filesystem."""


class EncryptedImageError(NotFilesystemError):
    """The image looks like an encrypted PS3 disc image."""


class CorruptImageError(ImageError):
    """A filesystem structure is malformed or truncated."""


class UnsupportedImageError(ImageError):
    """The image uses a filesystem feature this tool does not implement."""


class ExtractionError(Ps3IsoError):
    """Writing the extracted files failed."""

    exit_code = 4
