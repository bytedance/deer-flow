"""Formatting for terminal summaries."""


def plain(text: str) -> str:
    """Keep paths and config-derived labels on a single terminal line."""
    return "".join(char if char.isprintable() else "?" for char in text)


def fields(rows: list[tuple[str, str]]) -> str:
    width = max(len(label) for label, _ in rows)
    return "\n".join(f"  {label:<{width}}  {plain(value)}" for label, value in rows)


def next_command(command: str) -> str:
    return f"Next  uv run python -m scripts.benchmark.agent_tasks {plain(command)}"
