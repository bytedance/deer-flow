"""Persistent extension overlay for runtime-installed extensions.

When ``DEER_FLOW_EXTENSIONS_DIR`` names a persistent directory (Docker volume,
Kubernetes PVC), runtime installs live there instead of editing the host's
``pyproject.toml`` / ``uv.lock`` / ``.venv``:

``<root>/manifest.json``
    Ordered install records and the runtime-owned plugin entries: name,
    package, entry point, enabled/required switches, config, provenance
    (exact version, content digest, installer identity, resolved overlay
    dependencies) and the relative ``site_packages`` path.
``<root>/installs/<distribution>/site-packages/``
    The extension package plus the third-party dependencies the host does not
    already provide.

At Gateway startup :func:`overlay_plugin_specs` appends every installed
``site-packages`` directory after the host's own entries
(``site.addsitedir``), so host-provided packages always win and the overlay
only supplies what the host lacks. The manifest doubles as the plugin-entry
source for overlay-installed extensions: ``config.yaml`` stays operator-owned
(read-only ConfigMaps work), and the loader merges both sources.

Nothing is left to ``sys.path`` order. An install is refused when the host
environment or another overlay entry already provides the distribution, or one
of its dependencies, in an incompatible version: every directory on the path
then holds the one version the install was validated against. Host-bundled
packages (Python packages shipped in the image, such as
``deerflow-extension-api`` and ``deerflow-harness``) are never installed into
the overlay; requirements naming them are checked against the host instead, so
an image upgrade that breaks an extension reports a diagnostic at startup
rather than failing later during import. ``required: true`` extensions turn
such problems into startup failures.

The manifest is a second source of plugin entries, so it carries the same
trust rule as the ``plugins:`` list in ``config.yaml``: it is read at startup
only and has no online write API. The CLI is the only writer.
"""

from __future__ import annotations

import csv
import email.parser
import getpass
import hashlib
import importlib.metadata
import json
import logging
import os
import shutil
import site
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from deerflow.extensions.manager import (
    ConfiguredExtension,
    InstalledExtension,
    _lock_file,
    _normalize_distribution,
    _run_uv,
    _same_distribution,
    _validate_entry_point,
)
from deerflow.utils.atomic_write import cleanup_failed_atomic_write

if TYPE_CHECKING:
    from deerflow.extensions.loader import ExtensionSpec

logger = logging.getLogger(__name__)

OVERLAY_ENV = "DEER_FLOW_EXTENSIONS_DIR"
INSTALLER_ENV = "DEER_FLOW_EXTENSIONS_INSTALLER"
_MANIFEST_VERSION = 1
_ENTRY_POINT_GROUP = "deerflow.extensions"
# Packages the host runtime always provides in its own environment. They are
# not on PyPI (the extension-api and harness are workspace packages), so the
# resolver must not try to install them into the overlay.
_HOST_PROVIDED = frozenset({"deerflow-extension-api", "deerflow-harness"})
_ACTIVATED: set[str] = set()
# Reads the interpreter's own distributions. Deliberately dependency-free and
# run with -I, so neither PYTHONPATH nor the project directory can add a path
# entry that would pass for the host environment.
_HOST_PROBE = """\
import json
import re
import sys
from importlib.metadata import distributions

found = {}
for entry in sys.path:
    try:
        candidates = list(distributions(path=[entry]))
    except Exception:
        continue
    for dist in candidates:
        try:
            metadata = dist.metadata
            name = metadata["Name"]
            version = metadata["Version"]
        except Exception:
            continue
        if name and version:
            found.setdefault(re.sub(r"[-_.]+", "-", name).lower(), [version, metadata.get_all("Requires-Dist", [])])
print(json.dumps(found))
"""


@dataclass(frozen=True)
class OverlayIssue:
    """One overlay problem; ``required`` turns it into a startup failure."""

    message: str
    required: bool = False


def overlay_enabled() -> bool:
    return bool(os.environ.get(OVERLAY_ENV, "").strip())


def overlay_root() -> Path | None:
    raw = os.environ.get(OVERLAY_ENV, "").strip()
    return Path(raw).expanduser().resolve() if raw else None


@contextmanager
def _overlay_lock(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    with _lock_file(root / ".lock"):
        yield


def _installer_identity() -> str:
    override = os.environ.get(INSTALLER_ENV, "").strip()
    if override:
        return override
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    try:
        host = socket.gethostname()
    except Exception:
        host = "unknown"
    return f"{user}@{host}"


def _artifact_sha256(dist_info: Path) -> str:
    """Digest of the installed distribution payload from its RECORD hashes.

    Stable for the same wheel content across installs, without depending on
    an index that exposes wheel-file digests. A missing RECORD hash list is
    rejected rather than recorded as an empty digest.
    """
    record = dist_info / "RECORD"
    entries: list[str] = []
    if record.is_file():
        with record.open("r", encoding="utf-8", newline="") as stream:
            for row in csv.reader(stream):
                if len(row) < 2 or not row[1].startswith("sha256="):
                    continue
                digest = row[1][len("sha256=") :].strip()
                if digest:
                    entries.append(f"{row[0]}\0{digest}")
    if not entries:
        raise ValueError(f"installed distribution has no RECORD hashes: {dist_info.name}")
    digest = hashlib.sha256()
    for entry in sorted(entries):
        digest.update(entry.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _manifest_path(root: Path) -> Path:
    return root / "manifest.json"


def _read_manifest(root: Path) -> dict[str, Any]:
    path = _manifest_path(root)
    if not path.is_file():
        return {"version": _MANIFEST_VERSION, "extensions": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("extension overlay manifest is unreadable") from error
    if not isinstance(data, dict) or not isinstance(data.get("extensions"), list):
        raise ValueError("extension overlay manifest is malformed")
    return data


def _write_manifest(root: Path, data: dict[str, Any]) -> None:
    target = _manifest_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(dir=target.parent, prefix=".manifest.", suffix=".tmp")
    temporary = Path(temporary_name)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        cleanup_failed_atomic_write(temporary, fd)
        raise


def _parse_requirement(requirement: str) -> Requirement:
    try:
        parsed = Requirement(requirement)
    except Exception as error:
        raise ValueError("the extension overlay installs PyPI requirements only: a package name with optional version specifiers") from error
    if parsed.url:
        raise ValueError("the extension overlay installs PyPI requirements only, not direct references")
    if parsed.extras:
        raise ValueError("the extension overlay does not support extras on the extension requirement")
    return parsed


def _runtime_python(backend_dir: Path) -> str:
    """The interpreter the Gateway runs, which defines the host environment."""
    candidate = backend_dir / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(candidate) if candidate.is_file() else sys.executable


@dataclass(frozen=True)
class _Package:
    version: str
    requires: tuple[str, ...] = ()


def _host_packages(backend_dir: Path) -> dict[str, _Package]:
    """Snapshot the Gateway interpreter's own distributions, overlay excluded.

    A subprocess that never activates the overlay is what makes "the host
    provides it" mean the image or virtualenv rather than whatever the calling
    process already imported: an install issued from inside a running Gateway
    would otherwise find the overlay's own copy and refuse to upgrade it.
    """
    python = _runtime_python(backend_dir)
    try:
        completed = subprocess.run([python, "-I", "-c", _HOST_PROBE], cwd=backend_dir, capture_output=True, text=True, check=False)
    except OSError as error:
        raise RuntimeError(f"could not inspect the host Python environment with {python}: {error}") from error
    if completed.returncode == 0:
        for line in reversed(completed.stdout.splitlines()):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict):
                return {name: _Package(version, tuple(requires)) for name, (version, requires) in data.items()}
    detail = completed.stderr.strip().splitlines()[-1] if completed.stderr.strip() else f"exit status {completed.returncode}"
    raise RuntimeError(f"could not inspect the host Python environment with {python}: {detail}")


def _runtime_package(name: str) -> _Package | None:
    """Read version and requirements from the same winning distribution."""
    try:
        metadata = importlib.metadata.distribution(name).metadata
        return _Package(metadata["Version"], tuple(metadata.get_all("Requires-Dist", [])))
    except Exception:
        return None


def _satisfies(requirement: Requirement, version: str | None) -> bool:
    if version is None:
        return False
    try:
        return requirement.specifier.contains(version, prereleases=True)
    except Exception:
        return False


def _applicable_requirements(requires: Sequence[str], extras: frozenset[str] = frozenset()) -> list[Requirement]:
    parsed: list[Requirement] = []
    for line in requires:
        try:
            requirement = Requirement(line)
        except Exception:
            continue
        if requirement.marker is not None:
            try:
                if not any(requirement.marker.evaluate({"extra": extra}) for extra in ("", *extras)):
                    continue
            except Exception:
                continue
        parsed.append(requirement)
    return parsed


def _find_dist_info(site_dir: Path, distribution: str) -> Path:
    expected = canonicalize_name(distribution)
    for candidate in sorted(site_dir.glob("*.dist-info")):
        metadata_file = candidate / "METADATA"
        if not metadata_file.is_file():
            continue
        headers = email.parser.Parser().parsestr(metadata_file.read_text(encoding="utf-8"))
        name = headers.get("Name")
        if name and canonicalize_name(name) == expected:
            return candidate
    raise ValueError(f"installed distribution metadata not found for {distribution!r}")


def _iter_distributions(site_dir: Path) -> Iterator[tuple[Path, str, str, list[str]]]:
    for dist_info in sorted(site_dir.glob("*.dist-info")):
        metadata_file = dist_info / "METADATA"
        if not metadata_file.is_file():
            continue
        headers = email.parser.Parser().parsestr(metadata_file.read_text(encoding="utf-8"))
        name = headers.get("Name") or ""
        version = headers.get("Version") or ""
        if name and version:
            yield dist_info, name, version, list(headers.get_all("Requires-Dist") or [])


def _read_distribution_metadata(dist_info: Path) -> tuple[str, str, list[str]]:
    headers = email.parser.Parser().parsestr((dist_info / "METADATA").read_text(encoding="utf-8"))
    name = headers.get("Name") or ""
    version = headers.get("Version") or ""
    if not name or not version:
        raise ValueError("extension distribution metadata is incomplete")
    return name, version, list(headers.get_all("Requires-Dist") or [])


def _read_entry_point(dist_info: Path) -> tuple[str, str]:
    entry_points_file = dist_info / "entry_points.txt"
    if not entry_points_file.is_file():
        raise ValueError("extension declares no entry point")
    # Match importlib.metadata: keep entry-point name case, leave [DEFAULT] in
    # its own group, and do not %-interpolate values.
    discovered = [(entry_point.name, entry_point.value) for entry_point in importlib.metadata.PathDistribution(dist_info).entry_points if entry_point.group == _ENTRY_POINT_GROUP]
    if not discovered:
        raise ValueError("extension declares no entry point")
    if len(discovered) != 1:
        raise ValueError("extension must declare exactly one entry point")
    name, use = discovered[0]
    _validate_entry_point(name, use)
    return name, use


def _run_uv_target(site_dir: Path, arguments: list[str], *, backend_dir: Path) -> None:
    _run_uv(
        [
            "uv",
            "pip",
            "install",
            "--target",
            str(site_dir),
            "--python",
            _runtime_python(backend_dir),
            "--no-cache",
            # The staging directory is usually on another filesystem than uv's
            # download cache (a Docker volume), where every hardlink attempt
            # would warn before falling back to a copy.
            "--link-mode=copy",
            # The host project's resolver settings must not rewrite an overlay
            # dependency: `uv pip install` honours `[tool.uv]` from the working
            # directory, and override-dependencies would silently pin a version
            # the extension's own requirement may not allow. Index selection
            # stays configurable through the UV_* environment.
            "--no-config",
            *arguments,
        ],
        backend_dir,
    )


def _entry_package(entry: dict[str, Any]) -> str:
    value = entry.get("package") or entry.get("distribution") or ""
    return str(value)


def _entry_label(entry: dict[str, Any]) -> str:
    return _entry_package(entry) or str(entry.get("name") or "extension")


def _find_entry(entries: list[Any], identifier: str) -> dict[str, Any] | None:
    matches = [entry for entry in entries if isinstance(entry, dict) and (entry.get("name") == identifier or entry.get("use") == identifier or _same_distribution(_entry_package(entry), identifier))]
    if len(matches) > 1:
        raise ValueError(f"multiple overlay extensions match {identifier!r}")
    return matches[0] if matches else None


def _valid_entries(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry for entry in manifest["extensions"] if isinstance(entry, dict)]


def _installed_packages(root: Path, entry: dict[str, Any]) -> dict[str, _Package]:
    """The manifest can outlive a directory or individual distributions."""
    site_rel = entry.get("site_packages")
    if not isinstance(site_rel, str) or not (root / site_rel).is_dir():
        return {}
    return {canonicalize_name(name): _Package(version, tuple(requires)) for _, name, version, requires in _iter_distributions(root / site_rel)}


def _overlay_packages(
    root: Path,
    entries: list[dict[str, Any]],
    replaced: dict[str, Any] | None,
    staged: dict[str, _Package] | None = None,
) -> dict[str, _Package]:
    """Keep the first available distribution in manifest order, including upgrades in place."""
    resolved: dict[str, _Package] = {}
    for entry in entries:
        packages = (staged or {}) if entry is replaced else _installed_packages(root, entry)
        for name, package in packages.items():
            resolved.setdefault(name, package)
    return resolved


def _entry_requirements(entry: dict[str, Any]) -> list[Requirement]:
    requires = entry.get("requires")
    if not isinstance(requires, list):
        return []
    return _applicable_requirements([str(line) for line in requires])


def _walk_requirements(
    label: str,
    requirements: list[Requirement],
    lookup: Callable[[str], _Package | None],
) -> Iterator[tuple[str, Requirement, _Package | None]]:
    """Check each incoming constraint, expanding each package/extra set once."""
    pending = [(label, req) for req in requirements]
    expanded: set[tuple[str, frozenset[str]]] = set()
    while pending:
        parent, req = pending.pop()
        name = canonicalize_name(req.name)
        selected = lookup(name)
        yield parent, req, selected
        key = (name, frozenset(req.extras))
        if selected is None or key in expanded:
            continue
        expanded.add(key)
        pending.extend((name, child) for child in _applicable_requirements(selected.requires, key[1]))


def _unsatisfied_requirements(entry: dict[str, Any], packages: dict[str, _Package]) -> Iterator[tuple[str, Requirement, str | None]]:
    for parent, requirement, selected in _walk_requirements(_entry_label(entry), _entry_requirements(entry), packages.get):
        version = selected.version if selected else None
        if not _satisfies(requirement, version):
            yield parent, requirement, version


def _check_dependents(
    root: Path,
    entries: list[dict[str, Any]],
    *,
    replaced: dict[str, Any],
    host: dict[str, _Package],
    staged: dict[str, _Package] | None = None,
) -> None:
    """Check shared requirements before publishing an upgrade or removal."""
    action = "removal" if staged is None else "upgrade"
    available = {**_overlay_packages(root, entries, replaced, staged), **host}
    current: dict[str, _Package] | None = None
    for candidate in entries:
        if candidate is replaced:
            continue
        label = _entry_label(candidate)
        # An extra selected only by the consumer can introduce requirements
        # absent from both provider directories. Compare the full graphs so
        # unrelated, already broken entries do not prevent a repair.
        failures = list(_unsatisfied_requirements(candidate, available))
        if not failures:
            continue
        if current is None:
            current = {**_overlay_packages(root, entries, None), **host}
        previous_failures = set(_unsatisfied_requirements(candidate, current))
        for parent, requirement, version in failures:
            if (parent, requirement, version) in previous_failures:
                continue
            package = canonicalize_name(requirement.name)
            previous = current.get(package)
            replacement = version or "nothing"
            if previous and previous.version != version:
                raise ValueError(f"overlay extension {label} requires {requirement}, but this {action} would replace {package} {previous.version} with {replacement}")
            raise ValueError(f"overlay extension {label} requires {requirement} via {parent}, but this {action} would leave {package} unsatisfied (available: {replacement})")


def _pending_requirements(
    label: str,
    requires: list[str],
    *,
    host: dict[str, _Package],
    existing: dict[str, _Package],
) -> list[str]:
    """Return requirements the overlay must install, rejecting conflicts.

    Host-provided bundles and host-satisfied requirements are skipped. A
    requirement naming a package that exists on the host or in an already
    installed overlay extension in an incompatible version is a conflict:
    host and earlier overlay entries win on ``sys.path``, so installing another
    copy would not be the version imported.
    """
    pending: list[str] = []
    for requirement in _applicable_requirements(requires):
        name = canonicalize_name(requirement.name)
        if name in _HOST_PROVIDED and name not in host:
            raise ValueError(f"{label} requires {requirement}, but the host provides nothing for {name}")
        selected = host.get(name) or existing.get(name)
        if selected is None:
            pending.append(str(requirement))
        elif not _satisfies(requirement, selected.version):
            provider = "the host" if name in host else "an installed overlay extension"
            raise ValueError(f"{label} requires {requirement}, but {provider} provides {name} {selected.version}")
        # Validate extras after staging so other pending packages can supply them.
    return pending


def _validate_staged_requirements(
    site_dir: Path,
    *,
    host: dict[str, _Package],
    existing: dict[str, _Package],
    label: str,
    requires: list[str],
) -> dict[str, _Package]:
    """Validate the selected dependency graph, including reused extras."""
    staged: dict[str, _Package] = {}
    for _, name, version, dependencies in _iter_distributions(site_dir):
        package = canonicalize_name(name)
        previous = existing.get(package)
        if previous is not None and previous.version != version and package not in host:
            raise ValueError(f"staged {package} {version} conflicts with installed overlay version {previous.version}")
        staged[package] = _Package(version, tuple(dependencies))

    available = {**staged, **existing, **host}
    for parent, requirement, selected in _walk_requirements(label, _applicable_requirements(requires), available.get):
        name = canonicalize_name(requirement.name)
        if name in _HOST_PROVIDED and name not in host:
            raise ValueError(f"{parent} requires {requirement}, but the host provides nothing for {name}")
        if selected is None or not _satisfies(requirement, selected.version):
            detail = f"available version is {selected.version}" if selected else "no compatible version is available"
            source = label if parent == label else f"{label} via {parent}"
            raise ValueError(f"{source} requires {requirement}, but {detail}")
    return staged


def install_overlay_extension(
    requirement: str,
    *,
    project_root: Path,
    required: bool = False,
    replace: bool = False,
    configured: Sequence[dict[str, Any]] = (),
) -> InstalledExtension:
    """Install one extension into the persistent overlay directory.

    The host virtualenv, ``pyproject.toml``, ``uv.lock`` and ``config.yaml``
    are never touched. An upgrade is transactional: the previous install and
    manifest stay in place until the new manifest is written, and any failure
    restores the previous version.
    """
    root = overlay_root()
    if root is None:
        raise ValueError(f"{OVERLAY_ENV} is not configured")
    parsed = _parse_requirement(requirement)
    distribution = _normalize_distribution(parsed.name)
    if any(_same_distribution(plugin.get("package"), distribution) for plugin in configured):
        raise ValueError(f"config.yaml already configures {distribution}; remove its plugins entry before installing it into the overlay")
    backend_dir = Path(project_root) / "backend"
    host = _host_packages(backend_dir)
    with _overlay_lock(root):
        manifest = _read_manifest(root)
        entries = _valid_entries(manifest)
        existing = next((entry for entry in entries if _same_distribution(_entry_package(entry), distribution)), None)
        if existing is not None and not replace:
            raise FileExistsError(f"extension source is already installed: {distribution}")
        if existing is None and replace:
            raise ValueError(f"extension {distribution!r} is not installed; use install")
        # The host's copy always wins on sys.path, so an overlay install of a
        # distribution the host ships would never be the code that loads.
        host_package = host.get(distribution)
        if host_package is not None:
            raise ValueError(f"the host environment already provides {distribution} {host_package.version}; the overlay installs only extensions the host does not ship")
        providers = _overlay_packages(root, entries, existing)
        shadowed_by = providers.get(distribution)
        if shadowed_by is not None:
            raise ValueError(f"an installed overlay extension already provides {distribution} {shadowed_by.version}; remove that extension first")

        installs = root / "installs"
        installs.mkdir(parents=True, exist_ok=True)
        staging_parent = root / ".staging"
        staging_parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="ext-", dir=staging_parent))
        site_dir = staging / "site-packages"
        site_dir.mkdir()
        try:
            _run_uv_target(site_dir, ["--no-deps", "--", str(parsed)], backend_dir=backend_dir)
            dist_info = _find_dist_info(site_dir, distribution)
            dist_name, version, requires = _read_distribution_metadata(dist_info)
            entry_name, use = _read_entry_point(dist_info)
            if any(plugin.get("name") == entry_name or plugin.get("use") == use for plugin in configured):
                raise ValueError(f"config.yaml already configures extension name {entry_name!r} or entry point {use}")
            for candidate in entries:
                if candidate is existing:
                    continue
                if candidate.get("use") == use:
                    raise ValueError(f"entry point {use} is already provided by overlay extension {_entry_label(candidate)}")
                if candidate.get("name") == entry_name:
                    raise ValueError(f"extension name {entry_name!r} is already used by overlay extension {_entry_label(candidate)}")
            pending = _pending_requirements(dist_name, requires, host=host, existing=providers)
            if pending:
                _run_uv_target(site_dir, ["--", *pending], backend_dir=backend_dir)
            staged = _validate_staged_requirements(site_dir, host=host, existing=providers, label=dist_name, requires=requires)
            if existing is not None:
                _check_dependents(
                    root,
                    entries,
                    replaced=existing,
                    host=host,
                    staged=staged,
                )
            dependencies = {package: pkg.version for package, pkg in staged.items() if package != canonicalize_name(dist_name)}
            artifact_sha256 = _artifact_sha256(dist_info)

            entry = {
                "name": entry_name,
                "package": _normalize_distribution(dist_name),
                "version": version,
                "requirement": str(parsed),
                "use": use,
                "enabled": bool(existing.get("enabled", True)) if existing is not None else True,
                "required": bool(existing.get("required", required)) if existing is not None else required,
                "config": dict(existing.get("config") or {}) if existing is not None else {},
                "site_packages": f"installs/{distribution}/site-packages",
                "requires": requires,
                "dependencies": dependencies,
                "artifact_sha256": artifact_sha256,
                "installed_by": _installer_identity(),
                "installed_at": datetime.now(UTC).isoformat(),
            }
            new_extensions = list(manifest["extensions"])
            if existing is not None:
                index = next(i for i, candidate in enumerate(new_extensions) if candidate is existing)
                new_extensions[index] = entry
            else:
                new_extensions.append(entry)
            new_manifest = {**manifest, "version": manifest.get("version", _MANIFEST_VERSION), "extensions": new_extensions}

            final_dir = installs / distribution
            backup: Path | None = None
            if final_dir.exists():
                backup = installs / f".{distribution}.backup-{uuid.uuid4().hex[:8]}"
                final_dir.rename(backup)
            published = False
            try:
                staging.rename(final_dir)
                published = True
                _write_manifest(root, new_manifest)
            except BaseException:
                if published and final_dir.exists():
                    shutil.rmtree(final_dir, ignore_errors=True)
                if backup is not None and backup.exists():
                    backup.rename(final_dir)
                raise
            else:
                if backup is not None:
                    shutil.rmtree(backup, ignore_errors=True)
            return InstalledExtension(name=entry_name, distribution=entry["package"], use=use)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)


def set_overlay_enabled(identifier: str, *, enabled: bool) -> str | None:
    """Toggle one overlay extension; None means the identifier is not in the overlay."""
    root = overlay_root()
    if root is None:
        return None
    with _overlay_lock(root):
        manifest = _read_manifest(root)
        entry = _find_entry(manifest["extensions"], identifier)
        if entry is None:
            return None
        entry["enabled"] = bool(enabled)
        _write_manifest(root, manifest)
        return str(entry.get("name") or entry.get("use") or identifier)


def set_overlay_config(identifier: str, config: dict[str, Any]) -> str | None:
    """Replace one overlay extension's config; None means it is not in the overlay."""
    root = overlay_root()
    if root is None:
        return None
    with _overlay_lock(root):
        manifest = _read_manifest(root)
        entry = _find_entry(manifest["extensions"], identifier)
        if entry is None:
            return None
        entry["config"] = dict(config)
        _write_manifest(root, manifest)
        return str(entry.get("name") or entry.get("use") or identifier)


def remove_overlay_extension(identifier: str, *, project_root: Path) -> str | None:
    """Uninstall one overlay extension; None means it is not in the overlay."""
    root = overlay_root()
    if root is None:
        return None
    with _overlay_lock(root):
        manifest = _read_manifest(root)
        entry = _find_entry(manifest["extensions"], identifier)
        if entry is None:
            return None
        entries = _valid_entries(manifest)
        if len(entries) > 1:
            _check_dependents(
                root,
                entries,
                replaced=entry,
                host=_host_packages(project_root / "backend"),
            )
        manifest["extensions"] = [candidate for candidate in manifest["extensions"] if candidate is not entry]
        _write_manifest(root, manifest)
        package = _entry_package(entry)
        if package:
            shutil.rmtree(root / "installs" / _normalize_distribution(package), ignore_errors=True)
        return str(entry.get("name") or entry.get("use") or identifier)


def list_overlay_configured() -> tuple[ConfiguredExtension, ...]:
    """Project overlay manifest entries into the operator-visible inventory."""
    root = overlay_root()
    if root is None:
        return ()
    try:
        manifest = _read_manifest(root)
    except ValueError:
        return ()
    configured: list[ConfiguredExtension] = []
    for entry in _valid_entries(manifest):
        package = _entry_package(entry)
        use = entry.get("use")
        if not package or not isinstance(use, str):
            continue
        dependencies = entry.get("dependencies")
        configured.append(
            ConfiguredExtension(
                name=str(entry.get("name") or use),
                distribution=package,
                use=use,
                enabled=bool(entry.get("enabled", True)),
                required=bool(entry.get("required", False)),
                config=dict(entry.get("config") or {}),
                version=str(entry["version"]) if isinstance(entry.get("version"), str) else None,
                artifact_sha256=str(entry["artifact_sha256"]) if isinstance(entry.get("artifact_sha256"), str) else None,
                installed_by=str(entry["installed_by"]) if isinstance(entry.get("installed_by"), str) else None,
                dependencies=dict(dependencies) if isinstance(dependencies, dict) else None,
                origin="overlay",
            )
        )
    return tuple(configured)


def overlay_plugin_specs(configured: Sequence[ExtensionSpec] = ()) -> tuple[list[ExtensionSpec], list[OverlayIssue]]:
    """Activate a single manifest snapshot and return only loadable specs."""
    from deerflow.extensions.loader import ExtensionSpec

    root = overlay_root()
    if root is None:
        return [], []
    try:
        manifest = _read_manifest(root)
    except ValueError as error:
        return [], [OverlayIssue(str(error))]
    entries = _valid_entries(manifest)
    missing = _activate_directories(root, entries)
    lookup = cache(_runtime_package)
    specs: list[ExtensionSpec] = []
    issues: list[OverlayIssue] = []
    for index, entry in enumerate(entries):
        shadow = next(
            (spec for spec in (*configured, *specs) if spec.use == entry.get("use") or (spec.name and spec.name == entry.get("name")) or _same_distribution(spec.package, _entry_package(entry))),
            None,
        )
        if shadow is not None:
            label = entry.get("name") or entry.get("use")
            issues.append(OverlayIssue(f"overlay extension {label} is ignored because {shadow.use} is already configured"))
            continue
        active = bool(entry.get("enabled", True))
        required = bool(entry.get("required", False)) and active
        if active:
            messages = [missing[index]] if index in missing else _compatibility_messages(entry, lookup)
            if messages:
                issues.extend(OverlayIssue(message, required=required) for message in messages)
                continue
        payload = {
            "name": entry.get("name"),
            "package": _entry_package(entry) or None,
            "use": entry.get("use"),
            "enabled": active,
            "required": bool(entry.get("required", False)),
            "config": entry.get("config") or {},
        }
        try:
            specs.append(ExtensionSpec.model_validate(payload))
        except Exception as error:
            issues.append(OverlayIssue(f"overlay extension entry is invalid ({type(error).__name__})", required=required))
    return specs, issues


def _compatibility_messages(entry: dict[str, Any], lookup: Callable[[str], _Package | None]) -> list[str]:
    messages: list[str] = []
    distribution = _entry_label(entry)
    for parent, requirement, selected in _walk_requirements(distribution, _entry_requirements(entry), lookup):
        if selected and _satisfies(requirement, selected.version):
            continue
        detail = f"available version is {requirement.name} {selected.version}" if selected else "no compatible version is installed"
        source = distribution if parent == distribution else f"{distribution} via {parent}"
        messages.append(f"extension {source} requires {requirement}, but {detail}")
    return messages


def _activate_directories(root: Path, entries: list[dict[str, Any]]) -> dict[int, str]:
    """Append every directory in order before validating any requirement.

    Disabled entries still supply shared packages. Keep missing directories
    indexed by manifest position until the operator overrides are resolved.
    """
    missing: dict[int, str] = {}
    for index, entry in enumerate(entries):
        site_rel = entry.get("site_packages")
        if not isinstance(site_rel, str):
            missing[index] = f"extension {_entry_label(entry)}: overlay entry has no site_packages"
            continue
        site_dir = (root / site_rel).resolve()
        if not site_dir.is_dir():
            missing[index] = f"extension {_entry_label(entry)}: overlay directory is missing"
            continue
        key = str(site_dir)
        if key not in _ACTIVATED:
            site.addsitedir(key)
            _ACTIVATED.add(key)
    return missing


def activate_overlay() -> list[OverlayIssue]:
    """Activate the overlay without operator overrides and return diagnostics."""
    _, issues = overlay_plugin_specs()
    return issues
