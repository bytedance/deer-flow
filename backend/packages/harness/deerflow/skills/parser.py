import logging
import re
from pathlib import Path

import yaml

from deerflow.utils.host_paths import extended_length_path

from .diagnostics import SkillLoadDiagnostic, yaml_load_diagnostic
from .frontmatter import _FRONTMATTER_RE, load_skill_frontmatter
from .types import SKILL_MD_FILE, SecretRequirement, Skill, SkillCategory, SkillToolPolicy

logger = logging.getLogger(__name__)

# Valid POSIX environment-variable name.
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PORTABLE_TOOL_ALIASES = {
    "Bash": "bash",
    "Edit": "str_replace",
    "Glob": "glob",
    "Grep": "grep",
    "Read": "read_file",
    "WebFetch": "web_fetch",
    "WebSearch": "web_search",
    "Write": "write_file",
}


def _normalize_unscoped_allowed_tool(tool_name: str) -> str:
    """Map known portable aliases while preserving unknown runtime names."""
    if "(" in tool_name or ")" in tool_name:
        return tool_name
    return _PORTABLE_TOOL_ALIASES.get(tool_name, tool_name)


def _split_portable_allowed_tools(raw: str, skill_file: Path) -> list[str]:
    """Split a portable scalar while preserving quoted parenthesized patterns."""
    tokens: list[str] = []
    current: list[str] = []
    depth = 0
    quote: str | None = None
    escaped = False

    for char in raw:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\":
            current.append(char)
            escaped = True
            continue
        if quote is not None:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
            current.append(char)
            continue
        if char.isspace() and depth == 0:
            if current:
                tokens.append("".join(current))
                current = []
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                raise ValueError(f"allowed-tools in {skill_file} contains an unmatched closing parenthesis")
            depth -= 1
        current.append(char)

    if quote is not None:
        raise ValueError(f"allowed-tools in {skill_file} contains an unclosed quote")
    if depth:
        raise ValueError(f"allowed-tools in {skill_file} contains an unclosed parenthesized pattern")
    if current:
        tokens.append("".join(current))
    return tokens


def _format_yaml_error(skill_file: Path, exc: yaml.YAMLError, source: str) -> str:
    """Render a developer-friendly explanation of a YAML front-matter error."""

    lines = [f"Invalid YAML front-matter in {skill_file}: {exc}"]

    mark = getattr(exc, "problem_mark", None)
    source_lines = source.splitlines()
    if mark is not None and 0 <= mark.line < len(source_lines):
        offending = source_lines[mark.line]

        # mark.line is 0-based within the front-matter body; +1 makes it
        # 1-based, +1 more accounts for the leading `---` fence that the
        # front-matter regex strips before yaml.safe_load sees it.
        file_line_number = mark.line + 2
        lines.append(f"  line {file_line_number}: {offending}")

        if getattr(exc, "problem", "") == "mapping values are not allowed here" and ":" in offending:
            key, _, value = offending.partition(":")
            value = value.strip()
            if value and value[0] not in {'"', "'", "|", ">", "[", "{"}:
                escaped = value.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(f'  hint: values containing ":" must be quoted, e.g. {key}: "{escaped}"')

    return "\n".join(lines)


def parse_allowed_tools(raw: object, skill_file: Path) -> tuple[str, ...] | None:
    """Parse the optional allowed-tools frontmatter field.

    Returns None when the field is omitted. Accepts the Agent Skills standard
    space-separated string or a YAML sequence of strings. Known portable client
    aliases normalize to DeerFlow runtime names. Unknown names and
    command-scoped patterns remain literal because DeerFlow does not inspect
    tool arguments. Returns an empty tuple for an explicit empty value. Raises
    ValueError for malformed values.
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = _split_portable_allowed_tools(raw, skill_file)
        normalize_tools = True
    elif not isinstance(raw, list):
        raise ValueError(f"allowed-tools in {skill_file} must be a space-separated string or list of strings")
    else:
        normalize_tools = False

    allowed_tools: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"allowed-tools in {skill_file} must contain only strings")
        tool_name = item.strip()
        if not tool_name:
            raise ValueError(f"allowed-tools in {skill_file} cannot contain empty tool names")
        allowed_tools.append(_normalize_unscoped_allowed_tool(tool_name) if normalize_tools else tool_name)
    return tuple(allowed_tools)


def parse_tool_policy(raw: object, allowed_tools: tuple[str, ...] | None, skill_file: Path) -> SkillToolPolicy:
    """Parse the optional ``tool-policy`` frontmatter field (issue #9127).

    Omitted means ``advisory``. ``strict`` turns ``allowed-tools`` into an
    enforced allowlist, so a declaration that could not be enforced as written
    raises ValueError instead of degrading to a weaker or a broken policy: a
    missing list, or a command-scoped entry such as ``Bash(git *)``, whose
    arguments DeerFlow does not inspect.
    """
    if raw is None:
        return SkillToolPolicy.ADVISORY
    if not isinstance(raw, str) or raw not in tuple(SkillToolPolicy):
        raise ValueError(f"tool-policy in {skill_file} must be 'advisory' or 'strict'")
    policy = SkillToolPolicy(raw)
    if policy is SkillToolPolicy.STRICT:
        if allowed_tools is None:
            raise ValueError(f"tool-policy: strict in {skill_file} requires allowed-tools")
        if any(re.search(r"[\s()]", tool_name) for tool_name in allowed_tools):
            raise ValueError(f"tool-policy: strict in {skill_file} requires plain tool names in allowed-tools; scoped patterns cannot be enforced")
    return policy


def parse_required_secrets(raw: object, skill_file: Path) -> tuple[SecretRequirement, ...]:
    """Parse the optional required-secrets frontmatter field (issue #3861).

    Accepts a YAML sequence whose items are either a string (the secret / env
    variable name) or a mapping (``{name, optional}``). Returns an empty tuple
    when the field is omitted. Entries whose name is missing or is not a valid
    environment-variable name are dropped with a warning, so one malformed
    declaration does not invalidate the whole skill. Raises ValueError only when
    the field is present but is not a list.

    Duplicate names collapse into the first entry of that name, but a name is
    required when *any* declaration of it is required: without that merge an
    earlier ``optional: true`` entry hides a later required one and the skill
    silently runs without the secret. This is the same fail-closed direction as
    the malformed-``optional`` handling below (issue #5738).
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"required-secrets in {skill_file} must be a list")

    secrets: list[SecretRequirement] = []
    positions: dict[str, int] = {}
    for item in raw:
        if isinstance(item, str):
            name, optional = item.strip(), False
        elif isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            raw_optional = item.get("optional", False)
            if isinstance(raw_optional, bool):
                optional = raw_optional
            else:
                logger.warning(
                    "Treating non-boolean optional value of type %s for required-secrets entry %r as required in %s",
                    type(raw_optional).__name__,
                    name,
                    skill_file,
                )
                optional = False
        else:
            logger.warning("Ignoring malformed required-secrets entry in %s: %r", skill_file, item)
            continue

        if not _ENV_VAR_NAME_RE.match(name):
            logger.warning("Ignoring required-secrets entry with invalid env var name in %s: %r", skill_file, name)
            continue
        position = positions.get(name)
        if position is not None:
            if not optional and secrets[position].optional:
                secrets[position] = SecretRequirement(name=name, optional=False)
            continue
        positions[name] = len(secrets)
        secrets.append(SecretRequirement(name=name, optional=optional))
    return tuple(secrets)


def parse_secrets_autonomous(raw: object, skill_file: Path) -> bool:
    """Parse the optional ``secrets-autonomous`` frontmatter field (issue #3914).

    ``True`` (the default) lets declared secrets bind while the skill is
    in-context via an autonomous model load; ``False`` restricts binding to
    explicit ``/slash`` activation. A malformed (non-boolean) value fails
    closed to ``False`` — the safer, less-injection direction.
    """
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    logger.warning("Ignoring malformed secrets-autonomous value in %s: %r (autonomous binding disabled)", skill_file, raw)
    return False


def parse_skill_file(skill_file: Path, category: SkillCategory, relative_path: Path | None = None, *, diagnostics: list[SkillLoadDiagnostic] | None = None) -> Skill | None:
    """Parse a SKILL.md file and extract metadata.

    Args:
        skill_file: Path to the SKILL.md file.
        category: Category of the skill.
        relative_path: Relative path from the category root to the skill
            directory.  Defaults to the skill directory name when omitted.
        diagnostics: Optional management-only sink for YAML failures. The caller
            must authorize the file path before requesting diagnostics.

    Returns:
        Skill object if parsing succeeds, None otherwise.
    """
    io_skill_file = extended_length_path(skill_file)
    if not io_skill_file.exists() or skill_file.name != SKILL_MD_FILE:
        return None

    try:
        content = io_skill_file.read_text(encoding="utf-8")

        # Keep parser diagnostics richer than the pure helper's host-path-free
        # error string; tests and authoring UX depend on the line-specific hint.
        front_matter_match = _FRONTMATTER_RE.match(content)
        if not front_matter_match:
            return None
        front_matter_text = front_matter_match.group(1)
        try:
            metadata = load_skill_frontmatter(front_matter_text)
        except yaml.YAMLError as exc:
            if diagnostics is not None:
                diagnostics.append(yaml_load_diagnostic((relative_path or Path(skill_file.parent.name)).as_posix(), exc, front_matter_text, content.count("\n", 0, front_matter_match.start(1))))
            logger.error("%s", _format_yaml_error(skill_file, exc, front_matter_text))
            return None
        if not isinstance(metadata, dict):
            logger.error("Invalid SKILL.md front-matter in %s: Frontmatter must be a YAML dictionary", skill_file)
            return None

        # Extract required fields.  Both must be non-empty strings.
        name = metadata.get("name")
        description = metadata.get("description")

        if not name or not isinstance(name, str):
            return None
        if not description or not isinstance(description, str):
            return None

        # Normalise: strip surrounding whitespace that YAML may preserve.
        name = name.strip()
        description = description.strip()

        if not name or not description:
            return None

        license_text = metadata.get("license")
        if license_text is not None:
            license_text = str(license_text).strip() or None

        try:
            allowed_tools = parse_allowed_tools(metadata.get("allowed-tools"), skill_file)
        except ValueError as exc:
            logger.error("Invalid allowed-tools in %s: %s", skill_file, exc)
            return None

        try:
            tool_policy = parse_tool_policy(metadata.get("tool-policy"), allowed_tools, skill_file)
        except ValueError as exc:
            logger.error("Invalid tool-policy in %s: %s", skill_file, exc)
            return None

        try:
            required_secrets = parse_required_secrets(metadata.get("required-secrets"), skill_file)
        except ValueError as exc:
            logger.error("Invalid required-secrets in %s: %s", skill_file, exc)
            return None

        secrets_autonomous = parse_secrets_autonomous(metadata.get("secrets-autonomous"), skill_file)

        return Skill(
            name=name,
            description=description,
            license=license_text,
            skill_dir=skill_file.parent,
            skill_file=skill_file,
            relative_path=relative_path or Path(skill_file.parent.name),
            category=category,
            allowed_tools=allowed_tools,
            enabled=True,  # Actual state comes from the extensions config file.
            required_secrets=required_secrets,
            secrets_autonomous=secrets_autonomous,
            tool_policy=tool_policy,
        )

    except Exception:
        logger.exception("Unexpected error parsing skill file %s", skill_file)
        return None
