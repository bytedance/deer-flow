"""Exceptions a ZIP member read can raise for a damaged or unsupported archive."""

from __future__ import annotations

import zipfile
import zlib


def load_archive_extract_errors() -> tuple[type[BaseException], ...]:
    """Return the errors a corrupt, encrypted, or unsupported ZIP member can raise."""
    errors: list[type[BaseException]] = [
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        EOFError,
        RuntimeError,
    ]
    # LZMA support is an optional extension on CPython builds. Import it
    # lazily so a build without _lzma can still load the skills module and
    # install archives that use the codecs that are available.
    try:
        import lzma
    except ImportError:
        pass
    else:
        errors.append(lzma.LZMAError)
    try:
        from compression.zstd import ZstdError
    except ImportError:
        pass
    else:
        errors.append(ZstdError)
    return tuple(errors)


ARCHIVE_EXTRACT_ERRORS = load_archive_extract_errors()
