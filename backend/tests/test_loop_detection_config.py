"""Tests for loop detection configuration."""

import pytest

from deerflow.config.loop_detection_config import LoopDetectionConfig


class TestLoopDetectionConfig:
    def test_defaults_match_middleware_defaults(self):
        config = LoopDetectionConfig()

        assert config.enabled is True
        assert config.warn_threshold == 3
        assert config.hard_limit == 5
        assert config.window_size == 20
        assert config.max_tracked_threads == 100
        assert config.tool_freq_warn == 30
        assert config.tool_freq_hard_limit == 50
        assert config.cycle_min_len == 2
        assert config.cycle_max_len == 4
        assert config.cycle_warn_calls == 30
        assert config.cycle_hard_calls is None

    def test_accepts_custom_values(self):
        config = LoopDetectionConfig(
            enabled=False,
            warn_threshold=10,
            hard_limit=20,
            window_size=50,
            max_tracked_threads=200,
            tool_freq_warn=60,
            tool_freq_hard_limit=80,
            cycle_min_len=3,
            cycle_max_len=6,
            cycle_warn_calls=100,
            cycle_hard_calls=200,
        )

        assert config.enabled is False
        assert config.warn_threshold == 10
        assert config.hard_limit == 20
        assert config.window_size == 50
        assert config.max_tracked_threads == 200
        assert config.tool_freq_warn == 60
        assert config.tool_freq_hard_limit == 80
        assert config.cycle_min_len == 3
        assert config.cycle_max_len == 6
        assert config.cycle_warn_calls == 100
        assert config.cycle_hard_calls == 200

    def test_accepts_numeric_string_thresholds(self):
        config = LoopDetectionConfig.model_validate(
            {
                "warn_threshold": "10",
                "hard_limit": "20",
                "window_size": "50",
                "max_tracked_threads": "200",
                "tool_freq_warn": "60",
                "tool_freq_hard_limit": "80",
                "tool_freq_overrides": {"bash": {"warn": "150", "hard_limit": "300"}},
            },
        )

        assert config.warn_threshold == 10
        assert config.hard_limit == 20
        assert config.window_size == 50
        assert config.max_tracked_threads == 200
        assert config.tool_freq_warn == 60
        assert config.tool_freq_hard_limit == 80
        assert config.tool_freq_overrides["bash"].warn == 150
        assert config.tool_freq_overrides["bash"].hard_limit == 300

    def test_rejects_zero_thresholds(self):
        with pytest.raises(ValueError):
            LoopDetectionConfig(warn_threshold=0)

        with pytest.raises(ValueError):
            LoopDetectionConfig(hard_limit=0)

        with pytest.raises(ValueError):
            LoopDetectionConfig(tool_freq_warn=0)

        with pytest.raises(ValueError):
            LoopDetectionConfig(tool_freq_hard_limit=0)

    @pytest.mark.parametrize(
        ("payload", "field"),
        [
            ({"warn_threshold": True}, "warn_threshold"),
            ({"warn_threshold": 1, "hard_limit": True}, "hard_limit"),
            ({"window_size": True}, "window_size"),
            ({"max_tracked_threads": True}, "max_tracked_threads"),
            ({"tool_freq_warn": True}, "tool_freq_warn"),
            ({"tool_freq_warn": 1, "tool_freq_hard_limit": True}, "tool_freq_hard_limit"),
            ({"tool_freq_overrides": {"bash": {"warn": True, "hard_limit": 2}}}, "warn"),
            ({"tool_freq_overrides": {"bash": {"warn": 1, "hard_limit": True}}}, "hard_limit"),
            ({"cycle_min_len": True}, "cycle_min_len"),
            ({"cycle_max_len": True}, "cycle_max_len"),
            ({"cycle_warn_calls": True}, "cycle_warn_calls"),
            ({"cycle_hard_calls": True}, "cycle_hard_calls"),
        ],
    )
    def test_rejects_boolean_integer_thresholds(self, payload, field):
        with pytest.raises(ValueError, match=field):
            LoopDetectionConfig(**payload)

    def test_rejects_hard_limit_below_warn_threshold(self):
        with pytest.raises(ValueError, match="hard_limit"):
            LoopDetectionConfig(warn_threshold=5, hard_limit=4)

    def test_rejects_tool_freq_hard_limit_below_warn_threshold(self):
        with pytest.raises(ValueError, match="tool_freq_hard_limit"):
            LoopDetectionConfig(tool_freq_warn=5, tool_freq_hard_limit=4)

    @pytest.mark.parametrize(
        ("field", "value"),
        [("cycle_min_len", 1), ("cycle_max_len", 0), ("cycle_warn_calls", 0), ("cycle_hard_calls", 0)],
    )
    def test_rejects_cycle_fields_below_minimum(self, field, value):
        with pytest.raises(ValueError, match=field):
            LoopDetectionConfig(**{field: value})

    def test_rejects_cycle_max_len_below_min_len(self):
        with pytest.raises(ValueError, match="cycle_max_len must be greater than or equal to cycle_min_len"):
            LoopDetectionConfig(cycle_min_len=4, cycle_max_len=3)

    def test_cycle_hard_calls_defaults_to_none(self):
        assert LoopDetectionConfig().cycle_hard_calls is None

    def test_accepts_null_cycle_hard_calls(self):
        config = LoopDetectionConfig.model_validate({"cycle_warn_calls": 100, "cycle_hard_calls": None})
        assert config.cycle_warn_calls == 100
        assert config.cycle_hard_calls is None

    def test_rejects_cycle_hard_calls_below_warn_calls(self):
        with pytest.raises(ValueError, match="cycle_hard_calls must be greater than or equal to cycle_warn_calls"):
            LoopDetectionConfig(cycle_warn_calls=100, cycle_hard_calls=99)

    def test_tool_freq_override_valid(self):
        config = LoopDetectionConfig(tool_freq_overrides={"bash": {"warn": 150, "hard_limit": 300}})
        override = config.tool_freq_overrides["bash"]
        assert override.warn == 150
        assert override.hard_limit == 300

    def test_tool_freq_override_rejects_zero_warn(self):
        with pytest.raises(ValueError):
            LoopDetectionConfig(tool_freq_overrides={"bash": {"warn": 0, "hard_limit": 10}})

    def test_tool_freq_override_rejects_hard_limit_below_warn(self):
        with pytest.raises(ValueError, match="hard_limit"):
            LoopDetectionConfig(tool_freq_overrides={"bash": {"warn": 100, "hard_limit": 50}})
