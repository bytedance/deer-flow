from __future__ import annotations

from typing import Any

import pytest

from deerflow_extension_skills_sh import SkillsShProvider, install


class Registry:
    def __init__(self, accepted: bool = True) -> None:
        self.accepted = accepted
        self.providers: list[Any] = []

    def skill_source(self, provider: Any) -> bool:
        self.providers.append(provider)
        return self.accepted


class DisabledRegistry:
    def skill_source(self, provider: Any) -> bool:
        raise AssertionError("disabled extension must not register a provider")


def test_registration_enabled_by_default() -> None:
    registry = Registry()

    install(registry, {})

    assert len(registry.providers) == 1
    assert isinstance(registry.providers[0], SkillsShProvider)
    assert install.__deerflow_api__ == "0.2.14"
    assert install.__deerflow_name__ == "skills-sh"


def test_registration_explicitly_enabled() -> None:
    registry = Registry()

    install(registry, {"enabled": True})

    assert len(registry.providers) == 1


def test_registration_disabled() -> None:
    install(DisabledRegistry(), {"enabled": False})


@pytest.mark.parametrize("enabled", [0, 1, None, "false", [], {}])
def test_registration_rejects_non_boolean_enabled(enabled: Any) -> None:
    with pytest.raises(ValueError, match="config.enabled must be a boolean"):
        install(DisabledRegistry(), {"enabled": enabled})


def test_registration_rejects_unsupported_host() -> None:
    registry = Registry(accepted=False)

    with pytest.raises(RuntimeError, match="does not support skill source providers"):
        install(registry, {})

    assert len(registry.providers) == 1
