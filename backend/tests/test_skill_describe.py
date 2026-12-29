"""Tests for describe_skill tool and skill index prompt rendering."""

from pathlib import Path

import pytest

from deerflow.skills.catalog import SkillCatalog
from deerflow.skills.describe import (
    _render_skill_metadata,
    build_describe_skill_tool,
    build_skill_search_setup,
    get_skill_index_prompt_section,
)
from deerflow.skills.types import Skill, SkillCategory

# ── Helpers ────────────────────────────────────────────────────────────────────


def _make_skill(
    name: str,
    description: str = "A skill",
    category: SkillCategory = SkillCategory.PUBLIC,
    allowed_tools: tuple[str, ...] | None = None,
) -> Skill:
    base = Path("/mnt/skills") / category.value / name
    return Skill(
        name=name,
        description=description,
        license=None,
        skill_dir=base,
        skill_file=base / "SKILL.md",
        relative_path=Path(name),
        category=category,
        allowed_tools=allowed_tools,
        enabled=True,
    )


@pytest.fixture
def sample_skills() -> list[Skill]:
    return [
        _make_skill("data-analysis", "Analyze data with Python", allowed_tools=("execute_code", "read_file")),
        _make_skill("deep-research", "Multi-source research"),
        _make_skill("custom-analyzer", "Custom analyzer", category=SkillCategory.CUSTOM),
    ]


@pytest.fixture
def catalog(sample_skills: list[Skill]) -> SkillCatalog:
    return SkillCatalog(tuple(sample_skills))


# ── _render_skill_metadata ────────────────────────────────────────────────────


def test_render_custom_skill_mutability(sample_skills: list[Skill]):
    custom = [s for s in sample_skills if s.category == SkillCategory.CUSTOM]
    rendered = _render_skill_metadata(custom, "/mnt/skills")
    assert "[custom, editable]" in rendered


# ── build_describe_skill_tool ─────────────────────────────────────────────────


# ── build_skill_search_setup ──────────────────────────────────────────────────


def test_setup_enabled_with_skills(sample_skills: list[Skill]):
    setup = build_skill_search_setup(sample_skills, enabled=True)
    assert setup.describe_skill_tool is not None
    assert setup.skill_names == frozenset(s.name for s in sample_skills)


def test_setup_disabled():
    setup = build_skill_search_setup([_make_skill("a", "A")], enabled=False)
    assert setup.describe_skill_tool is None
    assert setup.skill_names == frozenset()


def test_setup_empty_skills():
    setup = build_skill_search_setup([], enabled=True)
    assert setup.describe_skill_tool is None
    assert setup.skill_names == frozenset()


# ── get_skill_index_prompt_section ────────────────────────────────────────────


def test_skill_index_contains_names():
    section = get_skill_index_prompt_section(
        skill_names=frozenset({"data-analysis", "deep-research"}),
    )
    assert "<skill_index>" in section
    assert "data-analysis" in section
    assert "deep-research" in section


def test_skill_index_no_description():
    """Index should NOT contain descriptions (that's the whole point)."""
    section = get_skill_index_prompt_section(
        skill_names=frozenset({"data-analysis"}),
    )
    assert "Analyze data with Python" not in section


def test_skill_index_no_location():
    """Index should NOT contain file paths."""
    section = get_skill_index_prompt_section(
        skill_names=frozenset({"data-analysis"}),
    )
    assert "/mnt/skills/public/data-analysis/SKILL.md" not in section


def test_skill_index_empty_returns_empty():
    section = get_skill_index_prompt_section(skill_names=frozenset())
    assert section == ""


# ── Integration: describe_skill tool invocation ───────────────────────────────


def test_describe_tool_returns_command_with_tool_message(catalog: SkillCatalog):
    """describe_skill should return a Command with a ToolMessage."""
    tool = build_describe_skill_tool(catalog)

    # Tools with InjectedToolCallId must be invoked with a full ToolCall dict
    result = tool.invoke(
        {"args": {"name": "select:data-analysis"}, "name": "describe_skill", "type": "tool_call", "id": "test_call_123"},
    )

    # Result is a Command wrapping a ToolMessage
    messages = result.update["messages"]
    assert len(messages) == 1
    msg = messages[0]
    assert msg.name == "describe_skill"
    assert msg.tool_call_id == "test_call_123"
    assert "## Skill: data-analysis" in msg.content


def test_describe_tool_no_match(catalog: SkillCatalog):
    tool = build_describe_skill_tool(catalog)
    result = tool.invoke(
        {"args": {"name": "xyz_nonexistent"}, "name": "describe_skill", "type": "tool_call", "id": "test_call_456"},
    )
    messages = result.update["messages"]
    assert "No skills matched" in messages[0].content


def test_describe_tool_select_uncapped():
    """select: must return ALL requested skills, not capped at MAX_RESULTS."""
    from deerflow.skills.catalog import MAX_QUERY_CHARS, MAX_RESULTS

    # Build more skills than MAX_RESULTS so the cap would visibly truncate
    many_skills = [_make_skill(f"skill-number-{i:02d}-with-a-longish-name") for i in range(MAX_RESULTS + 10)]
    big_catalog = SkillCatalog(tuple(many_skills))
    tool = build_describe_skill_tool(big_catalog)

    names_csv = ",".join(s.name for s in many_skills)
    assert len(names_csv) > MAX_QUERY_CHARS
    result = tool.invoke(
        {"args": {"name": f"select:{names_csv}"}, "name": "describe_skill", "type": "tool_call", "id": "test_select_uncapped"},
    )
    content = result.update["messages"][0].content
    for s in many_skills:
        assert s.name in content, f"select: truncated — {s.name} missing from result"


# ── Explicitly empty allowed-tools ─────────────────────────────────────────────
