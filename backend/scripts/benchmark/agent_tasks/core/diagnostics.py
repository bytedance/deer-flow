"""Diagnostics that name what went wrong without quoting what the author wrote.

The text of a pydantic ``ValidationError`` quotes input values and the keys an
author chose, and a YAML error quotes the lines around the fault. Both can hold
a credential. The archive and the ordinary commands show the same safe form:
declared field paths, error types and line numbers, never values or messages.

A few harness failures have a fixed reason from a closed set, so that a reader
recognizes them and knows where to look (``controlled_reason``).
"""

from __future__ import annotations

import re
import types
from collections.abc import Mapping, Sequence, Set
from typing import Any, Union, get_args, get_origin

import yaml
from pydantic import BaseModel, ValidationError

from .bundle import _unreadable

_ERROR_TYPE = re.compile(r"[a-z_]{1,64}")
_MAX_ERRORS = 8
_YAML_SUFFIX = " is not valid YAML: "

# The closed set of controlled reasons, with what each one asks the reader to check.
CLEANUP_UNCONFIRMED = "environment cleanup unconfirmed"
PROBE_CLEANUP_UNCONFIRMED = "environment probe cleanup unconfirmed"
MISSING_CAPABILITY = "missing capability"
PREFLIGHT_FAILED = "environment preflight failed"
REASONS = {
    CLEANUP_UNCONFIRMED: "A trial environment may still hold resources. Check environment.json and gateway.log of the last trial before running again.",
    PROBE_CLEANUP_UNCONFIRMED: "No trial ran. A container of the preflight probe may still exist: look in the local Docker engine for a container with a deerflow.bench_probe label before planning again.",
    MISSING_CAPABILITY: "A task requires a capability that the selected environment profile does not declare. Compare the task's requires with the profile.",
    PREFLIGHT_FAILED: "The isolated environment could not be checked. Check the local Docker engine and the images that the profile pins.",
}


def _holds(annotation: Any, kinds: tuple[type, ...]) -> bool:
    """Whether a field of this annotation can hold one of ``kinds``, also as one member of a union."""
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        return any(_holds(member, kinds) for member in get_args(annotation))
    target = origin or annotation
    return isinstance(target, type) and issubclass(target, kinds) and not issubclass(target, str | bytes)


def _nested(annotation: Any) -> bool:
    """A sequence whose items are sequences and never mappings, such as a list of tuples."""
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        members = [member for member in get_args(annotation) if member is not type(None)]
        return bool(members) and all(_nested(member) for member in members)
    if not _holds(annotation, (Sequence, Set)):
        return False
    items = [item for item in get_args(annotation) if item is not Ellipsis]
    return bool(items) and all(_holds(item, (Sequence, Set)) and not _holds(item, (Mapping,)) for item in items)


Names = tuple[set[str], set[str], set[str], set[str]]


def _field_names() -> Names:
    """Every field name that the benchmark's own models declare, and which of them hold a mapping, a sequence or a sequence of sequences.

    A model of another package can be built at run time from text that came
    from outside, so its field names are not counted.
    """
    package = __package__.rpartition(".")[0] + "."
    names: set[str] = set()
    mappings: set[str] = set()
    sequences: set[str] = set()
    nested: set[str] = set()
    flat: set[str] = set()
    pending: list[type[BaseModel]] = [BaseModel]
    while pending:
        model = pending.pop()
        pending.extend(model.__subclasses__())
        if model.__module__.startswith(package):
            names.update(model.model_fields)
            for name, field in model.model_fields.items():
                if _holds(field.annotation, (Mapping,)):
                    mappings.add(name)
                if _holds(field.annotation, (Sequence, Set)):
                    sequences.add(name)
                    (nested if _nested(field.annotation) else flat).add(name)
    # One name can be declared twice. A second number is a position only when every declaration says so.
    return names, mappings, sequences, nested - flat - mappings


def _safe_path(loc: tuple[Any, ...], kind: str, names: Names) -> str:
    known, mappings, sequences, nested = names
    parts: list[str] = []
    indexed = False
    for part in loc:
        # Mapping keys can look like a field name or a numeric list index.
        below_mapping = bool(parts) and parts[-1] in mappings
        if isinstance(part, int):
            # Directly below a declared sequence, or below its index when the items are sequences too.
            # Anywhere else a number can be a key: the items of a list can be mappings.
            safe = bool(parts) and not below_mapping and (parts[-1] in sequences or (indexed and len(parts) > 1 and parts[-2] in nested))
            indexed = safe and parts[-1] in sequences
        else:
            safe = part in known and not below_mapping
            indexed = False
        parts.append(str(part) if safe else "*")
    if kind in ("extra_forbidden", "invalid_key") and parts:
        # The last part is the key that the author wrote.
        parts[-1] = "*"
    return ".".join(parts) or "*"


def validation_detail(error: ValidationError) -> str:
    """Field paths and error types only: nothing the author of the input wrote.

    A path part is shown when it is a field name declared by one of the
    benchmark's models, or an index below a declared sequence. Every other
    part is ``*``: a key of a mapping, an unknown key, a name from another
    package. A number is an index only where a sequence was declared: an
    author can write a number as a key anywhere else. Values and messages are
    dropped.
    """
    names = _field_names()
    items = []
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        kind = item.get("type", "")
        items.append(f"{_safe_path(item.get('loc', ()), kind, names)} {kind if _ERROR_TYPE.fullmatch(kind) else '*'}")
    shown = items[:_MAX_ERRORS]
    if len(items) > len(shown):
        shown.append(f"and {len(items) - len(shown)} more")
    return "; ".join(shown)


def _listed(error: ValidationError) -> str:
    """The list that ``bundle._unreadable`` writes, with the keys in its paths masked."""
    names = _field_names()
    found = [f"{_safe_path(item['loc'], item['type'], names) if item['loc'] else 'record'}: {item['type']}" for item in error.errors(include_url=False, include_context=False, include_input=False)]
    return ", ".join(found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")


def _chain(error: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and all(current is not other for other in seen):
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


def controlled_reason(error: BaseException) -> str | None:
    """A reason from ``REASONS`` when ``error`` is one of the failures it names, else ``None``.

    The messages matched here are composed by the harness. Only the fixed
    reason is returned, never the rest of the message.
    """
    message = str(error)
    if message.startswith("environment cleanup unconfirmed") or message == "Docker cleanup incomplete":
        return CLEANUP_UNCONFIRMED
    if message.startswith("cannot confirm Docker probe cleanup"):
        # The preflight of a plan: no trial exists yet, so there is no trial receipt to point to.
        return PROBE_CLEANUP_UNCONFIRMED
    if message.startswith("unsupported tasks; ") and " capabilities: " in message:
        return MISSING_CAPABILITY
    if message.startswith("Docker preflight failed") or message == "isolated AIO needs Docker Engine 28 or newer":
        return PREFLIGHT_FAILED
    return None


def safe_message(error: BaseException) -> str:
    """The message of ``error`` for a terminal, without input values or author-written keys.

    A validation error is shown as field paths and error types, a YAML error as
    its kind and line: the error itself, or one it was raised from when its
    message quotes that error's text. A harness message that wraps such an
    error without quoting it is kept, with the line or file it names. Any other
    message was composed by the harness and is kept; ``controlled_reason`` says
    whether it is one of the failures with a fixed reason.
    """
    message = str(error)
    for link in _chain(error):
        quoted = link is error or str(link) in message
        if isinstance(link, ValidationError) and quoted:
            return f"invalid input (ValidationError): {validation_detail(link)}"
        if isinstance(link, ValidationError):
            # ``bundle.read_experiment`` names the file and lists the raw paths of the error. Replace that list
            # as a whole and nothing else: a key can spell any word of the message, the file name included.
            head, listed, tail = message.rpartition(_unreadable(link))
            if listed:
                # The list follows the file name, so the last match is the list.
                message = head + _listed(link) + tail
        if isinstance(link, yaml.YAMLError) and quoted:
            # ``spec._read_yaml`` prefixes the path of the file; the rest quotes its lines.
            where, found, _ = message.partition(_YAML_SUFFIX)
            mark = getattr(link, "problem_mark", None)
            line = f" at line {mark.line + 1}" if mark is not None else ""
            return f"{where if found else 'a file'} is not valid YAML ({type(link).__name__}){line}"
    return message
