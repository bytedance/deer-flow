"""File conversion utilities.

Converts document files (PDF, PPTX, XLS, XLSX, DOCX) to Markdown. A loaded
extension can register a converter for further suffixes
(``DocumentConverterRegistry`` in ``deerflow-extension-api``).

PDF conversion strategy (auto mode):
  1. Try pymupdf4llm if installed — better heading detection, faster on most files.
  2. If output is suspiciously short (< _MIN_CHARS_PER_PAGE chars/page, or < 200 chars
     total when page count is unavailable), treat as image-based and fall back to MarkItDown.
  3. If pymupdf4llm is not installed, use MarkItDown directly (existing behaviour).

Configuration resolution and all document parsing run in a thread pool via
asyncio.to_thread() so config reads, compressed Office files and small PDFs cannot
block the serving event loop. Source byte size does not bound parsing time.

No FastAPI or HTTP dependencies — pure utility functions.
"""

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from deerflow.config.app_config import get_app_config
from deerflow.utils.file_io import await_drained, run_file_io

# Backward-compat re-exports — outline extraction moved to file_outline.py.
from deerflow.utils.file_outline import (  # noqa: F401
    MAX_OUTLINE_ENTRIES,
    extract_outline,
)

if TYPE_CHECKING:
    from deerflow_extension_api import DocumentConverter

logger = logging.getLogger(__name__)

# File extensions DeerFlow converts to markdown itself. Callers deciding whether
# a file is converted ask is_convertible_suffix(), which adds the suffixes of
# converters registered by extensions.
# MarkItDown handles the modern XML Office formats, but not the legacy binary
# .doc/.ppt formats: those uploads are stored as-is and never advertise a
# markdown companion. Convert them to .docx/.pptx before uploading.
CONVERTIBLE_EXTENSIONS = {
    ".pdf",
    ".pptx",
    ".xls",
    ".xlsx",
    ".docx",
}


def _extension_converter(suffix: str) -> "tuple[str, str, DocumentConverter] | None":
    """Return ``(source, name, convert)`` of the extension converter for *suffix*, if any."""
    from deerflow.extensions import get_loaded_extensions

    for source, (name, suffixes, convert) in get_loaded_extensions().document_converters:
        if suffix in suffixes:
            return source, name, convert
    return None


def is_convertible_suffix(suffix: str) -> bool:
    """Whether a file with this suffix gets a Markdown companion.

    True for DeerFlow's own formats and for the suffixes of converters
    registered by the loaded extensions. A registered suffix never overlaps a
    built-in one: the registry rejects it.
    """
    suffix = suffix.lower()
    return suffix in CONVERTIBLE_EXTENSIONS or _extension_converter(suffix) is not None


def _convert_with_extension(file_path: Path, source: str, name: str, convert: "DocumentConverter") -> str:
    """Run an extension's converter; it bounds its own time and memory."""
    try:
        text = convert(file_path)
    except asyncio.CancelledError as exc:
        # The converter's own work was cancelled. A caller's cancellation reaches
        # the await in convert_file_to_markdown, never this worker thread, so this
        # is a failed conversion and must not end the upload as a cancellation.
        raise RuntimeError(f"Document converter {name!r} from extension {source} was cancelled by its own operation") from exc
    if not isinstance(text, str):
        raise TypeError(f"Document converter {name!r} from extension {source} returned {type(text).__name__}, not text")
    return text


# If pymupdf4llm produces fewer characters *per page* than this threshold,
# the PDF is likely image-based or encrypted — fall back to MarkItDown.
# Rationale: normal text PDFs yield 200-2000 chars/page; image-based PDFs
# yield close to 0. 50 chars/page gives a wide safety margin.
# Falls back to absolute 200-char check when page count is unavailable.
_MIN_CHARS_PER_PAGE = 50


def _pymupdf_output_too_sparse(text: str, file_path: Path) -> bool:
    """Return True if pymupdf4llm output is suspiciously short (image-based PDF).

    Uses chars-per-page rather than an absolute threshold so that both short
    documents (few pages, few chars) and long documents (many pages, many chars)
    are handled correctly.
    """
    chars = len(text.strip())
    doc = None
    pages: int | None = None
    try:
        import pymupdf

        doc = pymupdf.open(str(file_path))
        pages = len(doc)
    except Exception:
        pass
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
    if pages is not None and pages > 0:
        return (chars / pages) < _MIN_CHARS_PER_PAGE
    # Fallback: absolute threshold when page count is unavailable
    return chars < 200


def _convert_pdf_with_pymupdf4llm(file_path: Path) -> str | None:
    """Attempt PDF conversion with pymupdf4llm.

    Returns the markdown text, or None if pymupdf4llm is not installed or
    if conversion fails (e.g. encrypted/corrupt PDF).
    """
    try:
        import pymupdf4llm
    except ImportError:
        return None

    try:
        return pymupdf4llm.to_markdown(str(file_path))
    except Exception:
        logger.exception("pymupdf4llm failed to convert %s; falling back to MarkItDown", file_path.name)
        return None


def _convert_with_markitdown(file_path: Path) -> str:
    """Convert any supported file to markdown text using MarkItDown."""
    from markitdown import MarkItDown

    md = MarkItDown()
    return md.convert(str(file_path)).text_content


def _do_convert(file_path: Path, pdf_converter: str) -> str:
    """Synchronous conversion — run outside the calling event loop.

    Args:
        file_path: Path to the file.
        pdf_converter: "auto" | "pymupdf4llm" | "markitdown"
    """
    is_pdf = file_path.suffix.lower() == ".pdf"

    if is_pdf and pdf_converter != "markitdown":
        # Try pymupdf4llm first (auto or explicit)
        pymupdf_text = _convert_pdf_with_pymupdf4llm(file_path)

        if pymupdf_text is not None:
            # pymupdf4llm is installed
            if pdf_converter == "pymupdf4llm":
                # Explicit — use as-is regardless of output length
                return pymupdf_text
            # auto mode: fall back if output looks like a failed parse.
            # Use chars-per-page to distinguish image-based PDFs (near 0) from
            # legitimately short documents.
            if not _pymupdf_output_too_sparse(pymupdf_text, file_path):
                return pymupdf_text
            logger.warning(
                "pymupdf4llm produced only %d chars for %s (likely image-based PDF); falling back to MarkItDown",
                len(pymupdf_text.strip()),
                file_path.name,
            )
        # pymupdf4llm not installed or fallback triggered → use MarkItDown

    return _convert_with_markitdown(file_path)


async def convert_file_to_markdown(file_path: Path, output_path: Path | None = None) -> Path | None:
    """Convert a supported document file to Markdown.

    PDF files are handled with a two-converter strategy (see module docstring).
    A suffix registered by an extension goes to that extension's converter.
    Parsing is offloaded for every source size: a small compressed document
    can still require seconds of synchronous work.

    Args:
        file_path: Path to the file to convert.
        output_path: Optional destination for the generated ``.md`` file.
            When omitted, writes to ``file_path`` with a ``.md`` suffix.
            Callers that track per-request filename uniqueness should pass a
            pre-claimed path so companion markdown cannot clobber other uploads.

    Returns:
        Path to the generated .md file, or None if conversion failed.
    """

    def convert_source() -> str:
        suffix = file_path.suffix.lower()
        # DeerFlow's own formats first: an extension cannot take them over.
        if suffix not in CONVERTIBLE_EXTENSIONS and (registered := _extension_converter(suffix)) is not None:
            return _convert_with_extension(file_path, *registered)
        return _do_convert(file_path, _get_pdf_converter())

    try:
        # Config resolution also stats and hashes files, including cache hits.
        # Keep it in the same drained worker as parsing.
        # Compressed size cannot predict parsing cost (e.g. a small XLSX can
        # contain many cells). Always offload, and drain across cancellation so
        # the caller retains its source until the converter finishes reading.
        text = await await_drained(asyncio.to_thread(convert_source))

        md_path = output_path if output_path is not None else file_path.with_suffix(".md")
        # Drain the write-back across caller cancellation: run_file_io awaits
        # run_in_executor, so a plain await would unwind while the worker is
        # still writing and leave the partial output behind for the caller's
        # scope to trip over. await_drained delivers the cancellation only
        # after the worker finished, so the cleanup below sees a settled file.
        try:
            await await_drained(run_file_io(md_path.write_text, text, encoding="utf-8"))
        except asyncio.CancelledError:
            try:
                await await_drained(run_file_io(md_path.unlink, missing_ok=True))
            except Exception:
                # Cleanup must not shadow the cancellation: an unlink failure
                # escaping this handler used to be swallowed by the broad
                # handler below as an ordinary conversion failure, leaving
                # both the caller's cancellation and the staging file behind.
                logger.exception("Failed to remove partial conversion output %s after cancellation", md_path)
            raise

        logger.info("Converted %s to markdown: %s (%d chars)", file_path.name, md_path.name, len(text))
        return md_path
    except Exception as e:
        logger.error("Failed to convert %s to markdown: %s", file_path.name, e)
        return None


# Regex for bold-only lines that look like section headings.
# Targets SEC filing structural headings that pymupdf4llm renders as **bold**
# rather than # Markdown headings (because they use same font size as body text,
# distinguished only by bold+caps formatting).
#
# Pattern requires ALL of:
#   1. Entire line is a single **...** block (no surrounding prose)
#   2. Starts with a recognised structural keyword:
#      - ITEM / PART / SECTION (with optional number/letter after)
#      - SCHEDULE, EXHIBIT, APPENDIX, ANNEX, CHAPTER

_ALLOWED_PDF_CONVERTERS = {"auto", "pymupdf4llm", "markitdown"}


def _get_uploads_config_value(key: str, default: object) -> object:
    """Read a value from the uploads config, supporting dict and attribute access."""
    cfg = get_app_config()
    uploads_cfg = getattr(cfg, "uploads", None)
    if isinstance(uploads_cfg, dict):
        return uploads_cfg.get(key, default)
    return getattr(uploads_cfg, key, default)


def _get_pdf_converter() -> str:
    """Read pdf_converter setting from app config, defaulting to 'auto'.

    Normalizes the value to lowercase and validates it against the allowed set
    so that values like 'AUTO' or 'MarkItDown' from config.yaml don't silently
    fall through to unexpected behaviour.
    """
    try:
        raw = str(_get_uploads_config_value("pdf_converter", "auto")).strip().lower()
        if raw not in _ALLOWED_PDF_CONVERTERS:
            logger.warning("Invalid pdf_converter value %r; falling back to 'auto'", raw)
            return "auto"
        return raw
    except Exception:
        pass
    return "auto"
