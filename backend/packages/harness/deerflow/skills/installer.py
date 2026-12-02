"""Shared skill archive installation logic.

Pure business logic — no FastAPI/HTTP dependencies.
Both Gateway and Client delegate to these functions.
"""

import asyncio
import codecs
import concurrent.futures
import logging
import os
import posixpath
import shutil
import stat
import unicodedata
import zipfile
import zlib
from pathlib import Path, PurePosixPath, PureWindowsPath

from deerflow.skills.package_files import MAX_MODEL_BYTES, MAX_MODEL_FILE_BYTES, MAX_MODEL_FILES, is_code_path, is_executable_binary_prefix
from deerflow.skills.permissions import make_skill_tree_sandbox_readable
from deerflow.skills.security_scanner import scan_skill_content
from deerflow.skills.security_static_scanner import (
    StaticFinding,
    StaticScanBlockedError,
    StaticScannerError,
    enforce_static_scan,
    scan_archive_preflight,
    skill_scan_enabled,
)
from deerflow.skills.skillscan.orchestrator import contains_sensitive_package_content
from deerflow.utils.host_paths import windows_incompatible_segment

logger = logging.getLogger(__name__)

# Mirror the path limits export.py applies to installed skills, so an archive
# that cannot be listed or extracted fails as a validation error instead of an
# OS error during installation. Export limits depth relative to the skill root,
# so the archive limit adds the enclosing skill directory component.
_MAX_MEMBER_PATH_BYTES = 1024
_MAX_MEMBER_DEPTH = 33
_MAX_MEMBER_SEGMENT_BYTES = 255


def _host_path_length(path: Path, *, windows: bool | None = None) -> int:
    """Return a path's length in the units the host filesystem limits."""
    if windows is None:
        windows = os.name == "nt"
    if windows:
        # Win32 path limits count UTF-16 code units, not UTF-8 bytes.
        return len(str(path).encode("utf-16-le")) // 2
    return len(os.fsencode(path))


def _host_path_limit(root: Path, *, windows: bool | None = None) -> int:
    """Return the destination filesystem's maximum path length in host units."""
    if windows is None:
        windows = os.name == "nt"
    if windows:
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\FileSystem",
            ) as key:
                if winreg.QueryValueEx(key, "LongPathsEnabled")[0]:
                    return 32767
        except (ImportError, OSError):
            pass
        return 260
    if hasattr(os, "pathconf"):
        try:
            return os.pathconf(root, "PC_PATH_MAX")
        except (OSError, ValueError):
            pass
    return 4096


_PROMPT_INPUT_DIRS = {"references", "templates"}
_PROMPT_INPUT_SUFFIXES = frozenset({".json", ".markdown", ".md", ".rst", ".txt", ".yaml", ".yml"})


class SkillAlreadyExistsError(ValueError):
    """Raised when a skill with the same name is already installed."""


class SkillSecurityScanError(ValueError):
    """Raised when a skill archive fails security scanning."""

    findings: list[StaticFinding]
    skill_name: str | None

    def __init__(self, message: str, *, findings: list[StaticFinding] | None = None, skill_name: str | None = None) -> None:
        super().__init__(message)
        self.findings = [dict(finding) for finding in (findings or [])]
        self.skill_name = skill_name


def is_unsafe_zip_member(info: zipfile.ZipInfo) -> bool:
    """Return True if the zip member path is absolute, attempts directory
    traversal, or contains a colon.

    A colon has no legitimate use in a relative archive member path — zip
    entries always use ``/`` separators, and a real Windows drive prefix
    (``C:\\...``) is already rejected above as absolute. But on Windows/NTFS,
    a colon anywhere else in a path (e.g. ``scripts/run.sh:hidden.txt``)
    addresses an Alternate Data Stream on the preceding path component
    instead of creating a new file: it silently attaches extra content to
    ``scripts/run.sh`` rather than creating a sibling file. That stream is
    invisible to ``Path.rglob()`` / ``os.walk()``-based listing, so it would
    let an archive smuggle content past directory-based security scanning
    while the content still lands on disk. Reject outright rather than
    trying to allow-list "safe" colon positions.
    """
    name = info.filename
    if not name:
        return False
    if "\x00" in name:
        return True
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        return True
    path = PurePosixPath(normalized)
    if path.is_absolute():
        return True
    if PureWindowsPath(name).is_absolute():
        return True
    if ".." in path.parts:
        return True
    if ":" in name:
        return True
    return False


def is_symlink_member(info: zipfile.ZipInfo) -> bool:
    """Detect symlinks based on the external attributes stored in the ZipInfo."""
    mode = info.external_attr >> 16
    return stat.S_ISLNK(mode)


def should_ignore_archive_entry(path: Path) -> bool:
    """Return True for macOS metadata dirs and dotfiles."""
    return path.name.startswith(".") or path.name == "__MACOSX"


def resolve_skill_dir_from_archive(temp_path: Path) -> Path:
    """Locate the single skill root and reject ambiguous nested definitions."""
    items = [p for p in temp_path.iterdir() if not should_ignore_archive_entry(p)]
    if not items:
        raise ValueError("Skill archive is empty")
    skill_dir = items[0] if len(items) == 1 and items[0].is_dir() else temp_path
    for skill_md in temp_path.rglob("SKILL.md"):
        if not skill_md.is_relative_to(skill_dir):
            continue
        if skill_md.parent != skill_dir:
            relative = skill_md.relative_to(skill_dir).as_posix()
            raise SkillSecurityScanError(f"Security scan failed for skill archive: nested SKILL.md is not allowed at {relative}")
    return skill_dir


def resolve_and_validate_skill_dir(temp_path: Path) -> tuple[Path, str, str]:
    """Apply the installer's shared root and frontmatter rules to an extracted tree."""
    from deerflow.skills.frontmatter import split_skill_markdown
    from deerflow.skills.validation import _validate_skill_frontmatter

    skill_dir = resolve_skill_dir_from_archive(temp_path)
    is_valid, message, skill_name = _validate_skill_frontmatter(skill_dir)
    if not is_valid:
        raise ValueError(f"Invalid skill: {message}")
    if not skill_name or "/" in skill_name or "\\" in skill_name or ".." in skill_name:
        raise ValueError(f"Invalid skill name: {skill_name}")
    reason = windows_incompatible_segment(skill_name)
    if reason is not None:
        raise ValueError(f"Invalid skill name: {skill_name} (not portable to Windows: {reason})")

    content = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    parts, error = split_skill_markdown(content)
    if error or parts is None or not isinstance(parts.metadata.get("description"), str):
        raise ValueError(f"Invalid skill: {error or 'Description must be a string'}")
    return skill_dir, skill_name, parts.metadata["description"].strip()


def _load_archive_extract_errors() -> tuple[type[BaseException], ...]:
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


_ARCHIVE_EXTRACT_ERRORS = _load_archive_extract_errors()


def _archive_member_call(op, *args):
    """Translate corrupt/encrypted/unsupported ZIP member errors into ValueError while keeping host OS errors intact."""
    try:
        return op(*args)
    except _ARCHIVE_EXTRACT_ERRORS as exc:
        raise ValueError("File is not a valid ZIP archive") from exc
    except OSError as exc:
        if exc.errno is not None:
            raise
        raise ValueError("File is not a valid ZIP archive") from exc


def safe_extract_skill_archive(
    zip_ref: zipfile.ZipFile,
    dest_path: Path,
    max_total_size: int = 512 * 1024 * 1024,
    max_entries: int = 4096,
) -> None:
    """Safely extract a skill archive with security protections.

    Protections:
    - Reject absolute paths and directory traversal (..).
    - Skip symlink entries instead of materialising them.
    - Enforce a hard limit on total uncompressed size (zip bomb defence).
    - Enforce a hard limit on member count (zip bomb defence by entry count —
      a huge number of tiny/empty members can be cheap to store yet still
      slow to extract, independent of total size).
    - Reject executable binaries (ELF/PE/Mach-O) by magic bytes.
    - Reject member path segments that cannot be created on every host (Windows
      reserved device names, trailing dots or spaces), so an unusable member
      name fails the install instead of leaving a partially installed skill.

    Raises:
        ValueError: If unsafe, damaged, encrypted, or unsupported archive members,
            executable binaries, entry count, or size limit exceeded.
    """
    dest_root = dest_path.resolve()
    host_path_limit = _host_path_limit(dest_root)
    total_written = 0

    infos = zip_ref.infolist()
    if len(infos) > max_entries:
        # Early-abort before any per-member work below — mirrors the same
        # early-abort in skillscan/orchestrator.py::scan_archive_preflight
        # (its comment: "a huge member count is a bounded DoS vector even
        # when the total size is small"). That scan is optional
        # (skill_scan.enabled); this check must hold unconditionally since
        # it lives in the extraction path every install goes through.
        raise ValueError(f"Skill archive contains too many entries ({len(infos)} > {max_entries}).")

    # Validate every member before writing anything, so an archive whose paths
    # cannot form a file tree fails without leaving a partial install.
    planned: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
    seen_files: set[tuple[str, ...]] = set()
    seen_dirs: set[tuple[str, ...]] = set()
    for info in infos:
        if is_unsafe_zip_member(info):
            raise ValueError(f"Archive contains unsafe member path: {info.filename!r}")

        if is_symlink_member(info):
            logger.warning("Skipping symlink entry in skill archive: %s", info.filename)
            continue

        normalized_name = posixpath.normpath(info.filename.replace("\\", "/"))
        parts = PurePosixPath(normalized_name).parts
        if not parts or normalized_name in ("", "."):
            raise ValueError(f"Archive member path is not extractable: {info.filename!r}")
        if len(parts) > _MAX_MEMBER_DEPTH:
            raise ValueError(f"Archive member path is too deep: {info.filename!r}")
        if len(normalized_name.encode("utf-8")) > _MAX_MEMBER_PATH_BYTES:
            raise ValueError(f"Archive member path is too long: {info.filename!r}")
        for segment in parts:
            if len(segment.encode("utf-8")) > _MAX_MEMBER_SEGMENT_BYTES:
                raise ValueError(f"Archive member path segment is too long: {info.filename!r}")
            reason = windows_incompatible_segment(segment)
            if reason is not None:
                # Extraction creates one host path component per segment; a
                # Windows device name cannot become one, and the same names are
                # already refused for support-file writes and skill names.
                raise ValueError(f"Archive member path is not portable to Windows: {info.filename!r} ({reason})")

        if _host_path_length(dest_root.joinpath(*parts)) >= host_path_limit:
            raise ValueError(f"Archive member path is too long for the destination filesystem: {info.filename!r}")

        # Compare NFC+casefolded keys so case-insensitive and normalization-
        # sensitive filesystems cannot turn a distinct path into a collision.
        key = tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)
        if any(key[:index] in seen_files for index in range(1, len(key))):
            raise ValueError(f"Archive member path conflicts with a file member: {info.filename!r}")
        if info.is_dir():
            if key in seen_files:
                raise ValueError(f"Archive contains conflicting member paths: {info.filename!r}")
            seen_dirs.add(key)
        else:
            if key in seen_dirs or key in seen_files:
                raise ValueError(f"Archive contains conflicting member paths: {info.filename!r}")
            seen_files.add(key)
        for index in range(1, len(key)):
            seen_dirs.add(key[:index])
        planned.append((info, parts))

    for info, parts in planned:
        member_path = dest_root.joinpath(*parts)
        if not member_path.resolve().is_relative_to(dest_root):
            raise ValueError(f"Zip entry escapes destination: {info.filename!r}")
        member_path.parent.mkdir(parents=True, exist_ok=True)

        if info.is_dir():
            member_path.mkdir(parents=True, exist_ok=True)
            continue

        with _archive_member_call(zip_ref.open, info) as src, member_path.open("wb") as dst:
            first_chunk = True
            while chunk := _archive_member_call(src.read, 65536):
                if first_chunk and is_executable_binary_prefix(chunk):
                    raise ValueError(f"Archive contains executable binary member: {info.filename!r}")
                first_chunk = False
                total_written += len(chunk)
                if total_written > max_total_size:
                    raise ValueError("Skill archive is too large or appears highly compressed.")
                dst.write(chunk)
        if os.name == "posix":
            member_path.chmod(0o755 if (info.external_attr >> 16) & 0o111 else 0o644)


def _is_prompt_input(rel_path: Path) -> bool:
    return bool(rel_path.parts) and rel_path.parts[0] in _PROMPT_INPUT_DIRS and rel_path.suffix.lower() in _PROMPT_INPUT_SUFFIXES


def _has_shebang(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


async def _is_code_file(path: Path, rel_path: Path) -> bool:
    """Classify code files anywhere in the tree for the executable scan policy.

    Applies :func:`is_code_file` lazily: name checks are pure and stay on the
    event loop; only the shebang sniff for extensionless files reads the file
    and is offloaded.
    """
    if is_code_path(rel_path):
        return True
    return not rel_path.suffix and await asyncio.to_thread(_has_shebang, path)


def _move_staged_skill_into_reserved_target(staging_target: Path, target: Path) -> None:
    installed = False
    reserved = False
    try:
        target.mkdir(mode=0o700)
        reserved = True
        for child in staging_target.iterdir():
            shutil.move(str(child), target / child.name)
        make_skill_tree_sandbox_readable(target)
        installed = True
    except FileExistsError as e:
        raise SkillAlreadyExistsError(f"Skill '{target.name}' already exists") from e
    finally:
        if reserved and not installed and target.exists():
            shutil.rmtree(target)


def _findings_for_file(findings: list[StaticFinding], rel_path: str) -> list[StaticFinding]:
    return [finding for finding in findings if finding.get("file") in {rel_path, None}]


def _read_additional_text(path: Path, rel_path: str, location: str) -> tuple[str, int] | None:
    """Recognize complete UTF-8 text while retaining at most one model input."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    parts = []
    size = 0
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(64 * 1024):
                if b"\0" in chunk:
                    return None
                decoded = decoder.decode(chunk)
                size += len(chunk)
                if size <= MAX_MODEL_FILE_BYTES:
                    parts.append(decoded)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return None
    # A binary asset can have a valid text prefix past the limit, so apply the text budget only after validating EOF.
    if size > MAX_MODEL_FILE_BYTES:
        raise SkillSecurityScanError(f"Security scan failed for {location}: additional text file exceeds the review size limit")
    content = "".join(parts)
    if contains_sensitive_package_content(rel_path, content):
        raise SkillSecurityScanError(f"Security scan blocked {location}: remove sensitive configuration before model review")
    return content, size


def _read_required_text(path: Path, location: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise SkillSecurityScanError(f"Security scan failed for {location}: file must be valid UTF-8") from e


async def _scan_skill_file_or_raise(content: str, rel_path: str, skill_name: str, *, executable: bool, static_findings: list[StaticFinding], app_config=None) -> None:
    location = f"{skill_name}/{rel_path}"
    try:
        result = await scan_skill_content(content, executable=executable, location=location, app_config=app_config, static_findings=static_findings)
    except Exception as e:
        raise SkillSecurityScanError(f"Security scan failed for {location}: {e}") from e

    decision = getattr(result, "decision", None)
    reason = str(getattr(result, "reason", "") or "No reason provided.")
    if decision == "block":
        if rel_path == "SKILL.md":
            raise SkillSecurityScanError(f"Security scan blocked skill '{skill_name}': {reason}")
        raise SkillSecurityScanError(f"Security scan blocked {location}: {reason}")
    if executable and decision != "allow":
        raise SkillSecurityScanError(f"Security scan rejected executable {location}: {reason}")
    if decision not in {"allow", "warn"}:
        raise SkillSecurityScanError(f"Security scan failed for {location}: invalid scanner decision {decision!r}")


def scan_archive_preflight_or_raise(archive_path: Path, *, app_config=None) -> None:
    if not skill_scan_enabled(app_config):
        return
    result = scan_archive_preflight(archive_path)
    if result["blocked"]:
        critical = [finding for finding in result["findings"] if finding["severity"] == "CRITICAL"]
        raise SkillSecurityScanError(
            f"Static security scan blocked unsafe skill archive: {format_static_archive_findings(critical)}",
            findings=critical,
            skill_name=None,
        )


def format_static_archive_findings(findings: list[StaticFinding]) -> str:
    return "; ".join(f"{finding['rule_id']} ({finding['severity']}) at {finding.get('file') or '<archive>'}: {finding['message']}" for finding in findings)


async def _scan_static_skill_archive_or_raise(skill_dir: Path, skill_name: str, *, app_config=None) -> list[StaticFinding]:
    try:
        return await asyncio.to_thread(enforce_static_scan, skill_dir, skill_name=skill_name, app_config=app_config)
    except StaticScanBlockedError as e:
        raise SkillSecurityScanError(str(e), findings=e.findings, skill_name=e.skill_name) from e
    except StaticScannerError as e:
        raise SkillSecurityScanError(f"Static security scan failed for skill '{skill_name}': {e}", skill_name=skill_name) from e


def _collect_scannable_files(skill_dir: Path) -> list[Path]:
    """Review the required declaration first, then the remaining archive files."""
    skill_md = skill_dir / "SKILL.md"
    others = sorted(candidate for candidate in skill_dir.rglob("*") if candidate != skill_md and candidate.is_file())
    return [skill_md, *others]


async def _prepare_model_review(skill_dir: Path, skill_name: str) -> list[tuple[str, bool, str | None]]:
    """Check the package budget before moderation. Cache only budgeted text."""
    review_files = []
    skill_md = skill_dir / "SKILL.md"
    additional_files = additional_bytes = 0
    for path in await asyncio.to_thread(_collect_scannable_files, skill_dir):
        rel_path = path.relative_to(skill_dir)
        if path != skill_md and path.name == "SKILL.md":
            raise SkillSecurityScanError(f"Security scan failed for skill '{skill_name}': nested SKILL.md is not allowed at {skill_name}/{rel_path.as_posix()}")
        rel_path_posix = rel_path.as_posix()
        executable = await _is_code_file(path, rel_path)
        if path == skill_md or executable or _is_prompt_input(rel_path):
            review_files.append((rel_path_posix, executable, None))
            continue

        # An interpreter can consume text under any name. Require explicit
        # approval for these files even when optional SkillScan is disabled.
        location = f"{skill_name}/{rel_path_posix}"
        additional = await asyncio.to_thread(_read_additional_text, path, rel_path_posix, location)
        if additional is None:
            continue
        content, size = additional
        additional_files += 1
        additional_bytes += size
        if additional_files > MAX_MODEL_FILES or additional_bytes > MAX_MODEL_BYTES:
            raise SkillSecurityScanError(f"Security scan failed for {location}: additional text exceeds the package review budget")
        review_files.append((rel_path_posix, True, content))
    return review_files


async def _scan_skill_archive_contents_or_raise(skill_dir: Path, skill_name: str, *, app_config=None) -> list[StaticFinding]:
    """Run the skill security scanner against all installable text and script files."""
    static_findings = await _scan_static_skill_archive_or_raise(skill_dir, skill_name, app_config=app_config)
    for rel_path, executable, content in await _prepare_model_review(skill_dir, skill_name):
        if content is None:
            content = await asyncio.to_thread(_read_required_text, skill_dir / rel_path, f"{skill_name}/{rel_path}")
        await _scan_skill_file_or_raise(content, rel_path, skill_name, executable=executable, static_findings=_findings_for_file(static_findings, rel_path), app_config=app_config)
    return static_findings


def _run_async_install(coro):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(asyncio.run, coro).result()
    return asyncio.run(coro)
