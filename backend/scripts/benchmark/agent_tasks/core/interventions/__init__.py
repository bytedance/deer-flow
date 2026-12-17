"""Contracts shared by the built-in rules. Importing these never loads a planner."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..materials import FrozenMaterials
from ..spec import Comparison, ComparisonPolicy


@dataclass(frozen=True)
class Rules:
    policy: ComparisonPolicy
    validate: Callable[[dict[str, Any], Comparison, FrozenMaterials, list[str]], None]
