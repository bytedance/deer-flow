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
from typing import get_origin

import yaml
from pydantic import BaseModel, ValidationError

_ERROR_TYPE = re.compile(r"[a-z_]{1,64}")
_MAX_ERRORS = 8
_YAML_SUFFIX = " is not valid YAML: "

# The closed set of controlled reasons, with what each one asks the reader to check.
CLEANUP_UNCONFIRMED = "environment cleanup unconfirmed"
MISSING_CAPABILITY = "missing capability"
PREFLIGHT_FAILED = "environment preflight failed"
REASONS = {
    CLEANUP_UNCONFIRMED: "A trial environment may still hold resources. Check environment.json and gateway.log of the last trial before running again.",
    MISSING_CAPABILITY: "A task requires a capability that the selected environment profile does not declare. Compare the task's requires with the profile.",
    PREFLIGHT_FAILED: "The isolated environment could not be checked. Check the local Docker engine and the images that the profile pins.",
}


def _field_names() -> tuple[set[str], set[str]]:
    """Every field name that the benchmark's own models declare.

    A model of another package can be built at run time from text that came
    from outside, so its field names are not counted.
    """
    package = __package__.rpartition(".")[0] + "."
    names: set[str] = set()
    mappings: set[str] = set()
    pending: list[type[BaseModel]] = [BaseModel]
    while pending:
        model = pending.pop()
        pending.extend(model.__subclasses__())
        if model.__module__.startswith(package):
            names.update(model.model_fields)
            mappings.update(name for name, field in model.model_fields.items() if get_origin(field.annotation) is dict)
    return names, mappings


def validation_detail(error: ValidationError) -> str:
    """Field paths and error types only: nothing the author of the input wrote.

    A path part is shown when it is a list index or a field name declared by
    one of the benchmark's models. Every other part is ``*``: a key of a
    mapping, an unknown key, a name from another package. Values and messages
    are dropped.
    """
    known, mappings = _field_names()
    items = []
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        parts = []
        for part in item.get("loc", ()):
            # Mapping keys can look like a field name or a numeric list index.
            safe = isinstance(part, int) or part in known
            parts.append(str(part) if safe and not (parts and parts[-1] in mappings) else "*")
        kind = item.get("type", "")
        if kind == "extra_forbidden" and parts:
            parts[-1] = "*"
        path = ".".join(parts) or "*"
        items.append(f"{path} {kind if _ERROR_TYPE.fullmatch(kind) else '*'}")
    shown = items[:_MAX_ERRORS]
    if len(items) > len(shown):
        shown.append(f"and {len(items) - len(shown)} more")
    return "; ".join(shown)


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
    if message.startswith("environment cleanup unconfirmed") or message == "Docker cleanup incomplete" or message.startswith("cannot confirm Docker probe cleanup"):
        return CLEANUP_UNCONFIRMED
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
        if isinstance(link, yaml.YAMLError) and quoted:
            # ``spec._read_yaml`` prefixes the path of the file; the rest quotes its lines.
            where, found, _ = message.partition(_YAML_SUFFIX)
            mark = getattr(link, "problem_mark", None)
            line = f" at line {mark.line + 1}" if mark is not None else ""
            return f"{where if found else 'a file'} is not valid YAML ({type(link).__name__}){line}"
    return message
