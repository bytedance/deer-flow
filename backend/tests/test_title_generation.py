"""Tests for automatic thread title generation."""

import pytest

from deerflow.config.title_config import TitleConfig, get_title_config, set_title_config


class TestTitleConfig:
    """Tests for TitleConfig."""

    def test_default_config(self):
        """Test default configuration values."""
        config = TitleConfig()
        assert config.enabled is True
        assert config.max_words == 6
        assert config.max_chars == 60
        assert config.model_name is None

    @pytest.mark.parametrize("field_name", ["max_words", "max_chars"])
    @pytest.mark.parametrize("bad_value", [True, False])
    def test_config_rejects_boolean_limits(self, field_name: str, bad_value: bool):
        """YAML booleans must fail loudly instead of coercing into integers."""
        with pytest.raises(ValueError, match="must be an integer, not a boolean"):
            TitleConfig(**{field_name: bad_value})

    def test_config_still_accepts_numeric_strings(self):
        """Numeric strings remain valid after the boolean guard."""
        config = TitleConfig(max_words="8", max_chars="80")
        assert config.max_words == 8
        assert config.max_chars == 80

    def test_get_set_config(self):
        """Test global config getter and setter."""
        original_config = get_title_config()

        # Set new config
        new_config = TitleConfig(enabled=False, max_words=10)
        set_title_config(new_config)

        # Verify it was set
        assert get_title_config().enabled is False
        assert get_title_config().max_words == 10

        # Restore original config
        set_title_config(original_config)

    # TODO: Add integration tests with mock Runtime
    # def test_should_generate_title(self):
    #     """Test title generation trigger logic."""
    #     pass

    # def test_generate_title(self):
    #     """Test title generation."""
    #     pass

    # def test_after_agent_hook(self):
    #     """Test after_agent hook."""
    #     pass


# TODO: Add integration tests
# - Test with real LangGraph runtime
# - Test title persistence with checkpointer
# - Test fallback behavior when LLM fails
# - Test concurrent title generation
