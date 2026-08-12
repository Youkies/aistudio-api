from __future__ import annotations

import pytest

from aistudio_api.application.account_parser import (
    normalize_proxy_url,
    normalize_totp_secret,
    parse_accounts,
    parse_line,
)


def test_dashed_dump_maps_canonical_field_order():
    report = parse_accounts(
        "user@gmail.com----Passw0rd!----backup@outlook.com----JBSWY3DPEHPK3PXP"
    )

    assert report.issues == []
    (account,) = report.accounts
    assert account.email == "user@gmail.com"
    assert account.password == "Passw0rd!"
    assert account.recovery_email == "backup@outlook.com"
    assert account.totp_secret == "JBSWY3DPEHPK3PXP"


@pytest.mark.parametrize(
    "separator",
    ["----", "———", "——", "—", "\t", "|||", "||", "|"],
)
def test_every_supported_separator_is_detected(separator):
    line = separator.join(["a@gmail.com", "pw", "r@gmail.com", "JBSWY3DPEHPK3PXP"])
    report = parse_accounts(line)

    (account,) = report.accounts
    assert account.email == "a@gmail.com"
    assert account.password == "pw"
    assert account.recovery_email == "r@gmail.com"
    assert account.totp_secret == "JBSWY3DPEHPK3PXP"


def test_trailing_fields_are_classified_by_content_not_position():
    report = parse_accounts(
        "a@gmail.com----pw----jbswy3dpehpk3pxp----r@gmail.com----ya29.oauth-token"
    )

    (account,) = report.accounts
    assert account.recovery_email == "r@gmail.com"
    assert account.totp_secret == "JBSWY3DPEHPK3PXP"


def test_spaced_totp_secret_is_compacted_and_uppercased():
    assert normalize_totp_secret("jbsw y3dp ehpk 3pxp") == "JBSWY3DPEHPK3PXP"
    assert normalize_totp_secret("jbsw-y3dp-ehpk-3pxp") == "JBSWY3DPEHPK3PXP"
    assert normalize_totp_secret("short") is None
    assert normalize_totp_secret("1189998819991197253") is None


def test_inline_proxy_field_is_normalized():
    report = parse_accounts(
        "a@gmail.com----pw----r@gmail.com----JBSWY3DPEHPK3PXP"
        "----proxy.example.com:8080:user:secret"
    )

    (account,) = report.accounts
    assert account.proxy_url == "http://user:secret@proxy.example.com:8080"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("proxy.example.com:8080", "http://proxy.example.com:8080"),
        (
            "proxy.example.com:8080:user:secret",
            "http://user:secret@proxy.example.com:8080",
        ),
        (
            "socks5://user:secret@1.2.3.4:1080",
            "socks5://user:secret@1.2.3.4:1080",
        ),
        ("ftp://proxy.example.com:21", None),
        ("proxy.example.com", None),
        ("proxy.example.com:notaport", None),
    ],
)
def test_proxy_normalization_accepts_only_supported_shapes(raw, expected):
    assert normalize_proxy_url(raw) == expected


def test_blank_and_comment_lines_are_skipped_without_issues():
    report = parse_accounts("\n# comment\n\na@gmail.com----pw\n")

    assert [account.email for account in report.accounts] == ["a@gmail.com"]
    assert report.issues == []


def test_invalid_rows_are_reported_with_line_numbers():
    report = parse_accounts(
        "\n".join(
            [
                "a@gmail.com----pw",
                "not-an-email----pw",
                "b@gmail.com",
                "c@gmail.com----",
                "A@gmail.com----other",
            ]
        )
    )

    assert [account.email for account in report.accounts] == ["a@gmail.com"]
    assert [(issue.line_number, issue.reason) for issue in report.issues] == [
        (2, "separator_not_found"),
        (3, "separator_not_found"),
        (4, "missing_password"),
        (5, "duplicate_email"),
    ]


def test_line_numbers_survive_blank_lines():
    report = parse_accounts("\n\na@gmail.com----pw")

    assert report.accounts[0].line_number == 3


def test_parse_line_returns_none_only_for_ignorable_lines():
    assert parse_line("   ") is None
    assert parse_line("# note") is None


def test_non_string_input_is_reported_instead_of_raising():
    report = parse_accounts(None)

    assert report.accounts == []
    assert report.issues[0].reason == "invalid_input"
