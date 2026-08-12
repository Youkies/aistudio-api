"""Parse pasted multi-account dumps into structured credential rows.

Canonical layout is ``email<SEP>password<SEP>recovery_email<SEP>totp_secret``
with one account per line.  Separators are auto-detected per line, longest
first, because dumps copied from messaging apps replace ``----`` with em-dash
runs.  Fields after the password are classified by content instead of by
position, so recovery address and TOTP secret may appear in either order and
unknown extras (OAuth tokens and similar) are ignored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

SEPARATORS: tuple[str, ...] = ("----", "———", "——", "—", "\t", "|||", "||", "|")
PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h"})

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_TOTP_RE = re.compile(r"^[A-Z2-7]{16,}=*$", re.IGNORECASE)
_HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_LINES = 5000
_MAX_LINE_LENGTH = 2048


@dataclass(frozen=True, slots=True)
class ParsedAccount:
    """One syntactically valid account row."""

    line_number: int
    email: str
    password: str
    recovery_email: str | None = None
    totp_secret: str | None = None
    proxy_url: str | None = None


@dataclass(frozen=True, slots=True)
class ParseIssue:
    """One rejected line and the reason it was rejected."""

    line_number: int
    reason: str
    email: str | None = None


@dataclass(frozen=True, slots=True)
class ParseReport:
    accounts: list[ParsedAccount] = field(default_factory=list)
    issues: list[ParseIssue] = field(default_factory=list)


def normalize_totp_secret(value: object) -> str | None:
    """Return a base32 TOTP secret without separators, or None."""

    if not isinstance(value, str):
        return None
    compact = re.sub(r"[\s-]", "", value)
    if not compact or _TOTP_RE.fullmatch(compact) is None:
        return None
    return compact.upper()


def normalize_proxy_url(value: object) -> str | None:
    """Accept the proxy spellings account dumps actually use.

    Supported inputs are ``scheme://[user:pass@]host:port``, ``host:port`` and
    the ``host:port:user:pass`` form used by most residential proxy vendors.
    Everything is normalized to a URL the browser layer already understands.
    """

    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None

    if "://" in candidate:
        try:
            parsed = urlsplit(candidate)
            port = parsed.port
        except (TypeError, ValueError, UnicodeError):
            return None
        scheme = parsed.scheme.lower()
        if scheme not in PROXY_SCHEMES or parsed.hostname is None or port is None:
            return None
        credentials = ""
        if parsed.username:
            credentials = quote(parsed.username, safe="")
            if parsed.password:
                credentials += f":{quote(parsed.password, safe='')}"
            credentials += "@"
        return f"{scheme}://{credentials}{parsed.hostname}:{port}"

    parts = candidate.split(":")
    if len(parts) not in (2, 4):
        return None
    host, raw_port = parts[0], parts[1]
    if _HOST_RE.fullmatch(host) is None or not raw_port.isdigit():
        return None
    port = int(raw_port)
    if not 1 <= port <= 65535:
        return None
    if len(parts) == 2:
        return f"http://{host}:{port}"
    username, password = parts[2], parts[3]
    if not username:
        return None
    return (
        f"http://{quote(username, safe='')}:{quote(password, safe='')}"
        f"@{host}:{port}"
    )


def _split_line(line: str) -> list[str]:
    """Pick the separator that yields >= 2 fields led by a valid email."""

    for separator in SEPARATORS:
        if separator not in line:
            continue
        parts = [part.strip() for part in line.split(separator)]
        if len(parts) >= 2 and _EMAIL_RE.fullmatch(parts[0]):
            return parts
    return [line.strip()]


def parse_line(line: str, line_number: int = 1) -> ParsedAccount | ParseIssue | None:
    """Parse one line, returning None only for blank or comment lines."""

    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if len(stripped) > _MAX_LINE_LENGTH:
        return ParseIssue(line_number=line_number, reason="line_too_long")

    parts = _split_line(stripped)
    if len(parts) < 2:
        return ParseIssue(line_number=line_number, reason="separator_not_found")

    email = parts[0]
    password = parts[1]
    if _EMAIL_RE.fullmatch(email) is None:
        return ParseIssue(line_number=line_number, reason="invalid_email")
    if not password:
        return ParseIssue(
            line_number=line_number,
            reason="missing_password",
            email=email,
        )

    recovery_email: str | None = None
    totp_secret: str | None = None
    proxy_url: str | None = None
    for extra in parts[2:]:
        if not extra:
            continue
        if recovery_email is None and _EMAIL_RE.fullmatch(extra):
            recovery_email = extra
            continue
        if totp_secret is None:
            secret = normalize_totp_secret(extra)
            if secret is not None:
                totp_secret = secret
                continue
        if proxy_url is None:
            proxy = normalize_proxy_url(extra)
            if proxy is not None:
                proxy_url = proxy

    return ParsedAccount(
        line_number=line_number,
        email=email,
        password=password,
        recovery_email=recovery_email,
        totp_secret=totp_secret,
        proxy_url=proxy_url,
    )


def parse_accounts(text: object) -> ParseReport:
    """Parse a pasted block, reporting each line outcome without reordering."""

    if not isinstance(text, str):
        return ParseReport(issues=[ParseIssue(line_number=0, reason="invalid_input")])

    accounts: list[ParsedAccount] = []
    issues: list[ParseIssue] = []
    seen: dict[str, int] = {}
    for index, line in enumerate(text.splitlines(), start=1):
        if index > _MAX_LINES:
            issues.append(ParseIssue(line_number=index, reason="too_many_lines"))
            break
        parsed = parse_line(line, index)
        if parsed is None:
            continue
        if isinstance(parsed, ParseIssue):
            issues.append(parsed)
            continue
        key = parsed.email.strip().casefold()
        first_seen = seen.get(key)
        if first_seen is not None:
            issues.append(
                ParseIssue(
                    line_number=index,
                    reason="duplicate_email",
                    email=parsed.email,
                )
            )
            continue
        seen[key] = index
        accounts.append(parsed)
    return ParseReport(accounts=accounts, issues=issues)


__all__ = [
    "PROXY_SCHEMES",
    "SEPARATORS",
    "ParseIssue",
    "ParseReport",
    "ParsedAccount",
    "normalize_proxy_url",
    "normalize_totp_secret",
    "parse_accounts",
    "parse_line",
]
