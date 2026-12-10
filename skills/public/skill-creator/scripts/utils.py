"""Shared utilities for skill-creator scripts."""

from pathlib import Path

import yaml

_YAML_MERGE_TAG = "tag:yaml.org,2002:merge"
_YAML_MERGE_KEY = object()


class UniqueKeySafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys, like the runtime loader.

    Same as UniqueKeySafeLoader in quick_validate.py; mirrors ``_UniqueKeySafeLoader`` in
    backend/packages/harness/deerflow/skills/frontmatter.py. Skill scripts run
    standalone without the harness installed, so they cannot import it.
    """

    def flatten_mapping(self, node):
        # PyYAML rewrites node.value while expanding merge keys (<<), so check
        # each mapping's own keys, and its merge sources, before that happens.
        state = getattr(node, "_unique_keys", None)
        if state == "checking":
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found recursive merge reference",
                node.start_mark,
            )
        if state is None:
            node._unique_keys = "checking"
            seen = set()
            # Check every explicit key first, then recurse into merge sources,
            # so the key named in the message matches the runtime loader.
            for key_node, value_node in node.value:
                if key_node.tag == _YAML_MERGE_TAG:
                    key = _YAML_MERGE_KEY
                else:
                    if key_node.tag == "tag:yaml.org,2002:value":
                        key_node.tag = "tag:yaml.org,2002:str"
                    key = self.construct_object(key_node)
                try:
                    duplicate = key in seen
                except TypeError:
                    continue  # unhashable key: SafeLoader reports it itself
                if duplicate:
                    shown = "<<" if key is _YAML_MERGE_KEY else key
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {shown!r}",
                        key_node.start_mark,
                    )
                seen.add(key)
            for key_node, value_node in node.value:
                if key_node.tag == _YAML_MERGE_TAG:
                    for source in (
                        value_node.value
                        if isinstance(value_node, yaml.SequenceNode)
                        else [value_node]
                    ):
                        if isinstance(source, yaml.MappingNode):
                            self.flatten_mapping(source)
            node._unique_keys = "checked"
        super().flatten_mapping(node)


def parse_skill_md(skill_path: Path) -> tuple[str, str, str]:
    """Parse a SKILL.md file, returning (name, description, full_content)."""
    # utf-8-sig strips the BOM that Windows editors prepend, matching the
    # runtime parser and quick_validate.py.
    content = (skill_path / "SKILL.md").read_text(encoding="utf-8-sig")
    lines = content.split("\n")

    if lines[0].strip() != "---":
        raise ValueError("SKILL.md missing frontmatter (no opening ---)")

    end_idx = None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end_idx = i
            break

    if end_idx is None:
        raise ValueError("SKILL.md missing frontmatter (no closing ---)")

    # Use the same YAML semantics as quick_validate.py and the runtime loader.
    # Stripping quotes manually changes escaped strings, comments and block scalars.
    try:
        frontmatter = yaml.load("\n".join(lines[1:end_idx]), Loader=UniqueKeySafeLoader)  # noqa: S506 - SafeLoader subclass
    except (yaml.YAMLError, ValueError, AttributeError) as exc:
        # PyYAML's timestamp constructor raises ValueError/AttributeError for
        # an explicit date-like value it cannot build, not a YAMLError.
        raise ValueError(f"Invalid YAML in SKILL.md frontmatter: {exc}") from exc
    if not isinstance(frontmatter, dict):
        raise ValueError("SKILL.md frontmatter must be a YAML dictionary")

    name = frontmatter.get("name", "")
    description = frontmatter.get("description", "")
    if not isinstance(name, str) or not isinstance(description, str):
        raise ValueError("SKILL.md name and description must be strings")
    return name.strip(), description.strip(), content
