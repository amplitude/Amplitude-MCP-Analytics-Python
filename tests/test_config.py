"""Port of the Node repo's test/config.test.ts."""

from __future__ import annotations

import pytest

from amplitude_mcp_analytics.config import MCPAnalyticsConfig, ResolvedAutocapture
from amplitude_mcp_analytics.exceptions import ConfigurationError

ALL_ON = ResolvedAutocapture(
    server_events=True, session_lifecycle=True, tools_listed=True, tool_calls=True
)


class TestAutocaptureNormalization:
    def test_defaults_every_family_on_when_unset(self) -> None:
        assert MCPAnalyticsConfig().autocapture == ALL_ON

    def test_treats_true_as_all_on_and_false_as_all_off(self) -> None:
        assert MCPAnalyticsConfig(autocapture=True).autocapture == ALL_ON
        assert MCPAnalyticsConfig(autocapture=False).autocapture == ResolvedAutocapture(
            server_events=False,
            session_lifecycle=False,
            tools_listed=False,
            tool_calls=False,
        )

    def test_toggles_families_independently_defaulting_the_omitted_ones_on(self) -> None:
        assert MCPAnalyticsConfig(
            autocapture={"server_events": False}
        ).autocapture == ResolvedAutocapture(
            server_events=False,
            session_lifecycle=False,
            tools_listed=False,
            tool_calls=True,
        )
        assert MCPAnalyticsConfig(
            autocapture={"tool_calls": False}
        ).autocapture == ResolvedAutocapture(
            server_events=True,
            session_lifecycle=True,
            tools_listed=True,
            tool_calls=False,
        )

    def test_sub_families_default_to_the_server_events_umbrella_and_override_it(self) -> None:
        # Umbrella off, one sub-family re-enabled — the per-request-server shape.
        assert MCPAnalyticsConfig(
            autocapture={"server_events": False, "tools_listed": True}
        ).autocapture == ResolvedAutocapture(
            server_events=False,
            session_lifecycle=False,
            tools_listed=True,
            tool_calls=True,
        )

        # Umbrella on (default), one sub-family opted out.
        assert MCPAnalyticsConfig(
            autocapture={"session_lifecycle": False}
        ).autocapture == ResolvedAutocapture(
            server_events=True,
            session_lifecycle=False,
            tools_listed=True,
            tool_calls=True,
        )


class TestParamCapture:
    def test_defaults_shape_on_and_excludes_injected_host_metadata_keys(self) -> None:
        from amplitude_mcp_analytics import DEFAULT_PARAM_NEVER_KEYS

        resolved = MCPAnalyticsConfig().param_capture
        assert resolved.shape is True
        assert resolved.never_keys == DEFAULT_PARAM_NEVER_KEYS

    def test_accepts_the_shape_off_switch_and_custom_exclusions(self) -> None:
        resolved = MCPAnalyticsConfig(
            param_capture={"shape": False, "never_keys": ["private"]}
        ).param_capture
        assert resolved.shape is False
        assert resolved.never_keys == ("private",)

    def test_warns_when_never_keys_is_not_a_list(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        from amplitude_mcp_analytics import DEFAULT_PARAM_NEVER_KEYS

        caplog.set_level(logging.WARNING, logger="amplitude_mcp_analytics")
        resolved = MCPAnalyticsConfig(
            param_capture={"never_keys": {"private"}}  # type: ignore[typeddict-item]
        ).param_capture
        assert resolved.never_keys == DEFAULT_PARAM_NEVER_KEYS
        assert "must be a list of strings" in caplog.records[0].getMessage()

    def test_allows_an_empty_exclusion_list_and_drops_invalid_entries(self) -> None:
        assert MCPAnalyticsConfig(param_capture={"never_keys": []}).param_capture.never_keys == ()
        assert MCPAnalyticsConfig(
            param_capture={"never_keys": ["safe", 42]}  # type: ignore[list-item]
        ).param_capture.never_keys == ("safe",)


class TestPrivacy:
    def test_redacts_builtin_pii_by_default_and_has_no_custom_rules(self) -> None:
        config = MCPAnalyticsConfig()
        assert config.redact_pii is True
        assert config.custom_redaction_patterns == ()
        assert config.custom_redaction_fn is None

    def test_honors_opt_out_patterns_and_a_custom_function(self) -> None:
        def fn(text: str) -> str:
            return text

        patterns: list[str | dict[str, str]] = [
            r"secret-\d+",
            {"pattern": r"\bACME-\d+\b", "replacement": "[ticket]"},
        ]
        config = MCPAnalyticsConfig(
            redact_pii=False,
            custom_redaction_patterns=patterns,
            custom_redaction_fn=fn,
        )
        assert config.redact_pii is False
        assert config.custom_redaction_patterns == tuple(patterns)
        assert config.custom_redaction_fn is fn
        assert config.to_privacy_config().redact_text("user@x.com secret-9 ACME-4") == (
            "user@x.com [REDACTED] [ticket]"
        )

    def test_rejects_a_non_function_callback_and_a_non_list_pattern_list(self) -> None:
        with pytest.raises(ConfigurationError, match="must be a function"):
            MCPAnalyticsConfig(custom_redaction_fn="nope")  # type: ignore[arg-type]
        with pytest.raises(ConfigurationError, match="must be a list"):
            MCPAnalyticsConfig(custom_redaction_patterns="nope")  # type: ignore[arg-type]

    def test_rejects_an_invalid_regex_when_the_config_is_constructed(self) -> None:
        with pytest.raises(ConfigurationError, match="not a valid regular expression"):
            MCPAnalyticsConfig(custom_redaction_patterns=["("])


class TestIncludeValidationMessage:
    def test_defaults_to_false_and_ignores_a_non_bool(self) -> None:
        assert MCPAnalyticsConfig().include_validation_message is False
        assert MCPAnalyticsConfig(include_validation_message=True).include_validation_message is True
        assert (
            MCPAnalyticsConfig(include_validation_message="yes").include_validation_message  # type: ignore[arg-type]
            is False
        )


class TestEmitAnonymousEvent:
    def test_defaults_to_false(self) -> None:
        # Node checks both `new MCPAnalyticsConfig()` and `({})`; Python has a
        # single no-args spelling.
        assert MCPAnalyticsConfig().emit_anonymous_event is False
        assert MCPAnalyticsConfig().emit_anonymous_event is False

    def test_honors_an_explicit_true(self) -> None:
        assert MCPAnalyticsConfig(emit_anonymous_event=True).emit_anonymous_event is True
