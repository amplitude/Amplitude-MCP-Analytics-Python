"""Port of the Node repo's test/core/privacy.test.ts."""

from __future__ import annotations

import logging

import pytest

from amplitude_mcp_analytics.core.privacy import (
    REDACTED_CONTENT_PLACEHOLDER,
    REDACTED_IMAGE_PLACEHOLDER,
    PrivacyConfig,
    create_content_hash,
    is_base64_data_url,
    is_raw_base64,
    is_valid_url,
    redact_base64_content,
    redact_pii_patterns,
)
from amplitude_mcp_analytics.exceptions import ConfigurationError

PNG_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8A"
    "AAAASUVORK5CYII="
)


class TestIsBase64DataUrl:
    def test_detects_base64_data_urls(self) -> None:
        assert is_base64_data_url("data:image/png;base64,iVBOR...") is True
        assert is_base64_data_url("https://example.com") is False


class TestIsValidUrl:
    def test_recognizes_absolute_and_relative_urls(self) -> None:
        assert is_valid_url("https://example.com/path") is True
        assert is_valid_url("./relative/path") is True
        assert is_valid_url("../up") is True
        assert is_valid_url("not a url") is False

    def test_treats_a_malformed_bracketed_url_as_not_a_url(self) -> None:
        # urlparse raises ValueError. That must not escape redaction.
        assert is_valid_url("http://[") is False
        assert is_valid_url("http://[::1") is False
        assert PrivacyConfig().redact_value("note http://[ for user@x.com") == (
            "note http://[ for [email]"
        )


class TestIsRawBase64:
    def test_detects_raw_base64_strings(self) -> None:
        assert is_raw_base64(PNG_BASE64) is True
        assert is_raw_base64("short") is False
        assert is_raw_base64("https://example.com") is False

    def test_does_not_flag_ulids_hex_tokens_or_uuids_without_dashes(self) -> None:
        assert is_raw_base64("01KRESR2V3E22E29C3JBB8FR8Z") is False
        assert is_raw_base64("01ARZ3NDEKTSV4RRFFQ69G5FAV") is False
        assert is_raw_base64("a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4") is False
        assert is_raw_base64("550e8400e29b41d4a716446655440000") is False


class TestCreateContentHash:
    def test_returns_a_stable_sha256_hash_and_an_empty_string_for_none(self) -> None:
        assert create_content_hash("hello") == create_content_hash("hello")
        assert len(create_content_hash("hello")) == 64
        assert create_content_hash("input-a") != create_content_hash("input-b")
        assert create_content_hash(None) == ""


class TestRedactBase64Content:
    def test_redacts_base64_data_urls_and_raw_base64_images(self) -> None:
        assert redact_base64_content("data:image/png;base64,iVBOR") == REDACTED_IMAGE_PLACEHOLDER
        assert redact_base64_content(PNG_BASE64) == REDACTED_IMAGE_PLACEHOLDER
        jpeg = f"/9j/{'A' * 18}=="
        assert redact_base64_content(jpeg) == REDACTED_IMAGE_PLACEHOLDER
        assert redact_base64_content("/images/photo.jpg") == "/images/photo.jpg"
        assert (
            redact_base64_content("data:image/png;charset=utf-8;base64,AAA=")
            == REDACTED_IMAGE_PLACEHOLDER
        )
        assert redact_base64_content("data:;base64,AAA=") == REDACTED_IMAGE_PLACEHOLDER

    def test_leaves_non_strings_unchanged(self) -> None:
        assert redact_base64_content(42) == 42
        assert redact_base64_content(None) is None


class TestRedactPiiPatterns:
    def test_redacts_emails_phones_ssns_credit_cards_and_ip_addresses(self) -> None:
        assert redact_pii_patterns("Contact user@example.com for info") == "Contact [email] for info"
        assert redact_pii_patterns("Call (555) 123-4567") == "Call [phone]"
        assert redact_pii_patterns("Call +14155552671 today") == "Call [phone] today"
        assert redact_pii_patterns("Call +44 20 7946 0958") == "Call [phone]"
        assert redact_pii_patterns("Call +1 (415) 555-2671") == "Call [phone]"
        assert redact_pii_patterns("SSN: 123-45-6789") == "SSN: [ssn]"
        assert redact_pii_patterns("SSN: 123 45 6789") == "SSN: [ssn]"
        assert redact_pii_patterns("Card: 4111 1111 1111 1111") == "Card: [credit_card]"
        assert redact_pii_patterns("Server at 192.168.1.1 is down") == "Server at [ip_address] is down"
        assert redact_pii_patterns("IPv6: 2001:0db8:85a3:0000:0000:8a2e:0370:7334") == (
            "IPv6: [ip_address]"
        )
        assert redact_pii_patterns("loopback ::1") == "loopback [ip_address]"
        assert redact_pii_patterns("see http://[::1]:8080/health") == (
            "see http://[ip_address]:8080/health"
        )
        assert redact_pii_patterns("addr 2001:db8:: is trailing") == "addr [ip_address] is trailing"
        assert redact_pii_patterns("addr 2001:db8::1:2 is compressed") == (
            "addr [ip_address] is compressed"
        )

    @pytest.mark.parametrize(
        "card",
        [
            "4222222222222",
            "4222 2222 2222 2",
            "4222-2222-2222-2",
            "378282246310005",
            "3782 822463 10005",
            "3782-822463-10005",
            "4111111111111111",
            "4111 1111 1111 1111",
            "4111-1111-1111-1111",
            "4111.1111.1111.1111",
            "411 111 1111 111111",
            "4000000000000000006",
            "4000 0000 0000 0000 006",
            "4000-0000-0000-0000-006",
        ],
    )
    def test_redacts_luhn_valid_cards(self, card: str) -> None:
        assert redact_pii_patterns(card) == "[credit_card]"

    def test_redacts_the_longest_luhn_valid_prefix_ending_at_a_separator(self) -> None:
        assert redact_pii_patterns("4111 1111 1111 1111 123") == "[credit_card] 123"
        assert redact_pii_patterns("4111-1111-1111-1111-3.23") == "[credit_card].23"

    @pytest.mark.parametrize(
        "number",
        [
            "4111 1111 1111 1112",
            "4111111111111112",
            "4111111111111111123",
            "40000000000000000060",
            "account4111111111111111",
            "4111111111111111_id",
            "４１１１ １１１１ １１１１ １１１１",
        ],
    )
    def test_leaves_non_card_numbers_intact(self, number: str) -> None:
        assert redact_pii_patterns(number) == number

    def test_redacts_cards_adjacent_to_non_ascii_letters(self) -> None:
        assert redact_pii_patterns("卡4111111111111111号") == "卡[credit_card]号"
        assert redact_pii_patterns("карта4111111111111111номер") == "карта[credit_card]номер"

    def test_does_not_treat_scope_resolution_operators_as_ipv6(self) -> None:
        assert redact_pii_patterns("std::vector and a[::2]") == "std::vector and a[::2]"

    def test_redacts_unicode_local_parts_without_swallowing_cjk(self) -> None:
        assert redact_pii_patterns("write josé@example.com") == "write [email]"
        assert redact_pii_patterns("write δοκιμή@example.com") == "write [email]"
        assert redact_pii_patterns("write почта@example.com") == "write [email]"
        assert redact_pii_patterns("联系alice@example.com") == "联系[email]"

    def test_bounded_email_matching_stays_linear_on_a_long_dotted_run(self) -> None:
        dotted = "a." * 4000
        assert redact_pii_patterns(dotted) == dotted

    def test_redacts_emails_immediately_followed_by_digits_or_underscores(self) -> None:
        assert redact_pii_patterns("alice@example.com1") == "[email]1"
        assert redact_pii_patterns("alice@example.com_id") == "[email]_id"
        assert redact_pii_patterns("alice@mail.example.com_1") == "[email]_1"
        assert redact_pii_patterns("alice@mail.example.com2") == "[email]2"
        assert redact_pii_patterns("alice@example.company") == "[email]"
        too_long_tld = f"alice@example.{'a' * 64}"
        assert redact_pii_patterns(too_long_tld) == too_long_tld

    def test_redacts_repeatedly(self) -> None:
        # Node's global RegExp lastIndex can skip a later call. Python `re.sub`
        # has no equivalent, and this locks that in.
        assert redact_pii_patterns("a@b.com") == "[email]"
        assert redact_pii_patterns("c@d.com") == "[email]"

    def test_returns_non_strings_unchanged(self) -> None:
        assert redact_pii_patterns(42) == 42


class TestPrivacyConfig:
    def test_masks_sensitive_fields_but_not_token_counts(self) -> None:
        payload = {
            "Authorization": "opaque",
            "apiKey": 123,
            "x-API-key": "opaque",
            "client_secret": {"opaque": True},
            "nested": [{"access_token": "opaque", "Set-Cookie": ["opaque"], "password": False}],
            "max_tokens": 5,
            "token_count": 6,
            "tokenizer": "test",
        }
        assert PrivacyConfig().redact_value(payload) == {
            "Authorization": "[REDACTED]",
            "apiKey": "[REDACTED]",
            "x-API-key": "[REDACTED]",
            "client_secret": "[REDACTED]",
            "nested": [{"access_token": "[REDACTED]", "Set-Cookie": "[REDACTED]", "password": "[REDACTED]"}],
            "max_tokens": 5,
            "token_count": 6,
            "tokenizer": "test",
        }
        assert PrivacyConfig(redact_pii=False).redact_value(payload) == payload

    @pytest.mark.parametrize(
        "credential",
        [
            "sk-" + "a" * 20, "pk-" + "a" * 20, "rk-" + "a" * 20,
            "ghp_" + "a" * 36, "github_pat_" + "a" * 22, "glpat-" + "a" * 20,
            "xoxb-fake-token-placeholder", "xapp-fake-token-placeholder", "npm_" + "a" * 36,
            "AIza" + "a" * 35, "AKIA" + "X" * 16, "ASIA" + "X" * 16,
            "eyJexample.example.signature", "Bearer fake.token", "Basic ZXhhbXBsZTpmYWtl",
            "-----BEGIN ENCRYPTED PRIVATE KEY-----\nnot-a-real-key\n-----END ENCRYPTED PRIVATE KEY-----",
        ],
    )
    def test_masks_credentials(self, credential: str) -> None:
        assert redact_pii_patterns(f"begin {credential} end") == "begin [REDACTED] end"

    def test_masks_url_userinfo_before_emails_and_incomplete_pem(self) -> None:
        assert redact_pii_patterns("postgres://user:pass@example.com/db user@example.com Basic setup") == (
            "postgres://[REDACTED]@example.com/db [email] Basic setup"
        )
        assert redact_pii_patterns("key: -----BEGIN PRIVATE KEY-----\nnot-a-real-key") == "key: [REDACTED]"
        assert redact_pii_patterns("") == ""

    def test_redacts_credential_like_emails_without_affecting_url_userinfo(self) -> None:
        assert redact_pii_patterns("sk_live_1234567890abcdef@example.com https://user:pass@host") == (
            "[email] https://[REDACTED]@host"
        )

    def test_caps_utf16_strings_after_redaction(self) -> None:
        privacy = PrivacyConfig(custom_redaction_patterns=["sensitive"])
        redacted = privacy.redact_value(
            ["", "sensitive", {"note": "sensitive and more", "emoji": "x😀" * 5}],
            max_string_length=12,
        )
        assert redacted == ["", "[REDACTED]", {"note": "[REDACTED] …", "emoji": "x😀" * 3 + "x…"}]
        assert privacy.redact_value(redacted, max_string_length=12) == redacted
        assert privacy.redact_value("abc😀def", max_string_length=6) == "abc😀…"
        assert privacy.redact_value("abc😀", max_string_length=5) == "abc😀"

    def test_detects_base64_after_custom_redaction(self) -> None:
        privacy = PrivacyConfig(custom_redaction_fn=lambda _text: PNG_BASE64)
        assert privacy.redact_value("new image") == REDACTED_IMAGE_PLACEHOLDER

    def test_walks_nested_objects_lists_and_tuples_and_leaves_keys_and_primitives(
        self,
    ) -> None:
        privacy = PrivacyConfig()
        assert privacy.redact_value(
            {
                "note": "reach user@x.com",
                "count": 3,
                "ok": True,
                "empty": None,
                "nested": {"email": "a@b.com"},
                "list": ["c@d.com", 1],
                "pair": ("e@f.com", 2),
            }
        ) == {
            "note": "reach [email]",
            "count": 3,
            "ok": True,
            "empty": None,
            "nested": {"email": "[email]"},
            "list": ["[email]", 1],
            "pair": ("[email]", 2),
        }

    def test_replaces_an_image_before_custom_patterns_can_split_it(self) -> None:
        privacy = PrivacyConfig(custom_redaction_patterns=["AAA"])
        assert privacy.redact_value(PNG_BASE64) == REDACTED_IMAGE_PLACEHOLDER

    def test_replaces_text_when_a_custom_replacement_is_an_unknown_group(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.ERROR, logger="amplitude_mcp_analytics")
        privacy = PrivacyConfig(
            redact_pii=False,
            custom_redaction_patterns=[
                {"pattern": "(secret@example.com)", "replacement": r"\g<missing>"}
            ],
        )
        assert privacy.redact_text("secret@example.com") == REDACTED_CONTENT_PLACEHOLDER
        message = caplog.records[0].getMessage()
        assert "IndexError" in message
        assert "secret@example.com" not in message

    def test_replaces_a_value_that_is_entirely_a_base64_image(self) -> None:
        privacy = PrivacyConfig(redact_pii=False)
        assert privacy.redact_value(PNG_BASE64) == REDACTED_IMAGE_PLACEHOLDER
        assert privacy.redact_value(f"data:image/png;base64,{PNG_BASE64}") == (
            REDACTED_IMAGE_PLACEHOLDER
        )

    def test_rejects_an_invalid_custom_regex_at_configuration_time(self) -> None:
        with pytest.raises(ConfigurationError, match="not a valid regular expression"):
            PrivacyConfig(redact_pii=False, custom_redaction_patterns=["(", r"secret-\d+"])

    def test_rejects_a_pattern_that_is_not_a_string_or_mapping(self) -> None:
        with pytest.raises(ConfigurationError, match=r"custom_redaction_patterns\[0\]"):
            PrivacyConfig(custom_redaction_patterns=[42])  # type: ignore[list-item]

    def test_applies_a_pattern_object_replacement_after_builtin_patterns(self) -> None:
        privacy = PrivacyConfig(
            custom_redaction_patterns=[{"pattern": r"\bACME-\d+\b", "replacement": "[ticket]"}]
        )
        assert privacy.redact_text("user@x.com filed ACME-12") == "[email] filed [ticket]"

    def test_replaces_text_when_custom_redaction_fn_throws_or_returns_a_non_string(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.ERROR, logger="amplitude_mcp_analytics")

        def throwing(_text: str) -> str:
            raise RuntimeError("redactor bug secret-value")

        throwing_privacy = PrivacyConfig(redact_pii=False, custom_redaction_fn=throwing)
        assert throwing_privacy.redact_text("keep me") == REDACTED_CONTENT_PLACEHOLDER
        assert throwing_privacy.redact_text("again") == REDACTED_CONTENT_PLACEHOLDER
        assert len(caplog.records) == 1
        message = caplog.records[0].getMessage()
        assert "RuntimeError" in message
        assert "secret-value" not in message
        assert REDACTED_CONTENT_PLACEHOLDER in message

        caplog.clear()

        def wrong_type(_text: str) -> str:
            return 42  # type: ignore[return-value]

        wrong = PrivacyConfig(redact_pii=False, custom_redaction_fn=wrong_type)
        assert wrong.redact_text("keep me") == REDACTED_CONTENT_PLACEHOLDER
        assert "int" in caplog.records[0].getMessage()
