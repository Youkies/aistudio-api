"""Runtime configuration helpers."""

from __future__ import annotations

import base64
import binascii
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from dotenv import load_dotenv

# 加载 .env 文件（如果存在）
load_dotenv()

DEFAULT_TEXT_MODEL = os.getenv("AISTUDIO_DEFAULT_TEXT_MODEL", "gemma-4-31b-it")
DEFAULT_IMAGE_MODEL = os.getenv("AISTUDIO_DEFAULT_IMAGE_MODEL", "gemini-3.1-flash-image")
DEFAULT_PLAYGROUND_BOOTSTRAP_MODEL = DEFAULT_TEXT_MODEL
PLAYGROUND_BOOTSTRAP_MODEL = (
    os.getenv(
        "AISTUDIO_PLAYGROUND_BOOTSTRAP_MODEL",
        DEFAULT_PLAYGROUND_BOOTSTRAP_MODEL,
    ).strip()
    or DEFAULT_PLAYGROUND_BOOTSTRAP_MODEL
)
DEFAULT_BROWSER_PORT = 9222
# Serving runtimes are full persistent browsers: budget roughly 0.5 GB of node
# memory each, plus a browser session seat if a CloakBrowser Pro license is
# configured. This ceiling only keeps a typo from exhausting the node; the real
# limit is the host's memory and the number of activated accounts.
MAX_RUNTIME_TARGET = 32
DEFAULT_PROXY_VAULT_PATH = str(
    Path(__file__).resolve().parents[2] / "data" / "proxy-vault.json"
)
DEFAULT_IDENTITY_KEY_MARKER_PATH = str(
    Path(__file__).resolve().parents[2] / "data" / "identity-key.marker"
)


def _load_browser_engine() -> str:
    """Load browser engine name.

    Supported values:
    - chromium: stealth Chromium via cloakbrowser (default)
    - camoufox: Camoufox Firefox-based backend
    """
    value = (os.getenv("AISTUDIO_BROWSER", "chromium") or "chromium").strip().lower()
    if value not in {"camoufox", "chromium"}:
        return "chromium"
    return value


def _load_camoufox_launch_mode() -> str:
    """Select the persistent Camoufox launch contract.

    ``wrapper`` keeps the BrowserForge-backed Camoufox Python integration.
    ``plain`` is an explicit A/B mode that launches the pinned Camoufox Firefox
    binary through Playwright with only the minimum main-world compatibility
    config.  Unknown values fail back to the established wrapper contract.
    """

    raw = os.getenv("AISTUDIO_CAMOUFOX_LAUNCH_MODE")
    value = "wrapper" if raw is None or not raw.strip() else raw.strip().lower()
    if value not in {"plain", "wrapper"}:
        raise ValueError(
            "AISTUDIO_CAMOUFOX_LAUNCH_MODE must be plain or wrapper"
        )
    return value


def _load_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value not in (None, ""):
            return value
    return None


def _load_bool_env(*names: str, default: bool) -> bool:
    value = _load_env(*names)
    if value is None:
        return default
    return value not in ("0", "false", "False")


def _load_int_env(*names: str, default: int) -> int:
    value = _load_env(*names)
    if value is None:
        return default
    return int(value)


def _load_bounded_int_env(
    *names: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    value = _load_env(*names)
    try:
        result = default if value is None else int(value)
    except ValueError:
        raise ValueError(f"{names[0]} must be an integer") from None
    if not minimum <= result <= maximum:
        raise ValueError(
            f"{names[0]} must be between {minimum} and {maximum}"
        )
    return result


def _load_non_negative_float_env(*names: str, default: float) -> float:
    value = _load_env(*names)
    try:
        result = default if value is None else float(value)
    except ValueError:
        raise ValueError(f"{names[0]} must be a number") from None
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{names[0]} must be a finite non-negative number")
    return result


def _load_proxy_vault_key() -> bytes | None:
    """Load a base64-encoded AES-256 key without exposing its value.

    A missing key is a supported degraded configuration: the process can expose
    liveness while managed generations that reference proxies remain unavailable.
    A present but malformed key is a configuration error and fails at import.
    """

    raw = os.getenv("AISTUDIO_PROXY_VAULT_KEY")
    if raw in (None, ""):
        return None
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(
            "AISTUDIO_PROXY_VAULT_KEY must be valid base64 for exactly 32 bytes"
        ) from None
    if len(decoded) != 32:
        raise ValueError(
            "AISTUDIO_PROXY_VAULT_KEY must be valid base64 for exactly 32 bytes"
        )
    return decoded


def _load_identity_key() -> bytes | None:
    """Load the HMAC key used to verify anonymous managed accounts."""

    raw = os.getenv("AISTUDIO_IDENTITY_KEY")
    if raw in (None, ""):
        return None
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(
            "AISTUDIO_IDENTITY_KEY must be valid base64 for exactly 32 bytes"
        ) from None
    if len(decoded) != 32:
        raise ValueError(
            "AISTUDIO_IDENTITY_KEY must be valid base64 for exactly 32 bytes"
        )
    return decoded


def _load_profile_bundle_key() -> bytes | None:
    """Load the separate AES-256 key used for encrypted Profile transfer."""

    raw = os.getenv("AISTUDIO_PROFILE_BUNDLE_KEY")
    if raw in (None, ""):
        return None
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(
            "AISTUDIO_PROFILE_BUNDLE_KEY must be valid base64 for exactly 32 bytes"
        ) from None
    if len(decoded) != 32:
        raise ValueError(
            "AISTUDIO_PROFILE_BUNDLE_KEY must be valid base64 for exactly 32 bytes"
        )
    return decoded


def _load_management_key() -> str | None:
    """Load a dedicated management-plane secret without normalizing it."""

    raw = os.getenv("AISTUDIO_MANAGEMENT_KEY")
    if raw in (None, ""):
        return None
    if (
        not 32 <= len(raw) <= 256
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in raw)
    ):
        raise ValueError(
            "AISTUDIO_MANAGEMENT_KEY must be 32-256 visible ASCII characters"
        )
    return raw


def _parse_api_keys(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return ()

    keys: list[str] = []
    for line in raw.splitlines():
        for part in line.split(","):
            key = part.strip()
            if key and key not in keys:
                keys.append(key)
    return tuple(keys)


def _load_api_keys() -> frozenset[str]:
    values: list[str] = []
    for name in ("AISTUDIO_API_KEY", "AISTUDIO_API_KEYS"):
        for key in _parse_api_keys(os.getenv(name)):
            if key not in values:
                values.append(key)
    return frozenset(values)


def _default_chromium_sandbox() -> bool:
    # On many recent Linux distros (including Ubuntu with AppArmor userns
    # restrictions), Chromium sandboxing is unavailable unless the host has been
    # explicitly configured for it. Default to disabled there so the browser can
    # actually start; keep enabled elsewhere.
    return os.name != "posix" or os.uname().sysname != "Linux"

_AUTH_SEARCH_ROOTS = [
    Path(__file__).resolve().parents[2] / "data",  # 项目内 data/ 目录
]


def discover_auth_file() -> str | None:
    override = os.getenv("AISTUDIO_AUTH_FILE")
    if override:
        return override

    for root in _AUTH_SEARCH_ROOTS:
        if not root.is_dir():
            continue
        # 优先从 registry.json 读取活跃账号
        registry_path = root / "accounts" / "registry.json"
        if registry_path.exists():
            try:
                import json
                registry = json.loads(registry_path.read_text())
                active_id = registry.get("active_account_id")
                if active_id:
                    auth_path = root / "accounts" / active_id / "auth.json"
                    if auth_path.exists():
                        return str(auth_path)
            except (json.JSONDecodeError, KeyError):
                pass
        # 回退：扫描 data/ 目录下的 .json 文件
        for file in root.iterdir():
            if file.suffix == ".json":
                return str(file)
    return None


def discover_proxy_url() -> str | None:
    return (
        os.getenv("AISTUDIO_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("HTTP_PROXY")
        or os.getenv("http_proxy")
    )


def build_browser_proxy(proxy_url: str | None) -> dict[str, str] | None:
    if not proxy_url:
        return None

    parsed = urlparse(proxy_url)
    if not parsed.scheme or not parsed.hostname:
        return None

    proxy: dict[str, str] = {
        "server": f"{parsed.scheme}://{parsed.hostname}",
    }
    if parsed.port:
        proxy["server"] += f":{parsed.port}"
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
    if parsed.password:
        proxy["password"] = unquote(parsed.password)
    return proxy


def build_camoufox_proxy(proxy_url: str | None) -> dict[str, str] | None:
    """Backward-compatible alias for old imports."""
    return build_browser_proxy(proxy_url)


@dataclass(slots=True)
class Settings:
    port: int = int(os.getenv("AISTUDIO_PORT", "8080"))
    browser_engine: str = _load_browser_engine()
    camoufox_launch_mode: str = _load_camoufox_launch_mode()
    browser_port: int = _load_int_env("AISTUDIO_BROWSER_PORT", "AISTUDIO_CAMOUFOX_PORT", default=DEFAULT_BROWSER_PORT)
    browser_headless: bool = _load_bool_env("AISTUDIO_BROWSER_HEADLESS", "AISTUDIO_CAMOUFOX_HEADLESS", default=True)
    browser_channel: str | None = os.getenv("AISTUDIO_BROWSER_CHANNEL")
    browser_executable_path: str | None = os.getenv("AISTUDIO_BROWSER_EXECUTABLE")
    browser_chromium_sandbox: bool = _load_bool_env(
        "AISTUDIO_CHROMIUM_SANDBOX",
        default=_default_chromium_sandbox(),
    )
    browser_python: str | None = _load_env("AISTUDIO_BROWSER_PYTHON", "AISTUDIO_CAMOUFOX_PYTHON")
    login_browser_port: int = _load_int_env("AISTUDIO_LOGIN_BROWSER_PORT", "AISTUDIO_LOGIN_CAMOUFOX_PORT", default=9223)
    auth_file: str | None = discover_auth_file()
    tmp_dir: str = os.getenv("AISTUDIO_TMP_DIR", "/tmp")
    proxy_url: str | None = discover_proxy_url()
    api_keys: frozenset[str] = _load_api_keys()
    timeout_replay: int = int(os.getenv("AISTUDIO_TIMEOUT_REPLAY", "120"))
    timeout_stream: int = int(os.getenv("AISTUDIO_TIMEOUT_STREAM", "120"))
    timeout_capture: int = int(os.getenv("AISTUDIO_TIMEOUT_CAPTURE", "30"))
    snapshot_cache_ttl: int = int(os.getenv("AISTUDIO_SNAPSHOT_CACHE_TTL", "3600"))
    snapshot_cache_max: int = int(os.getenv("AISTUDIO_SNAPSHOT_CACHE_MAX", "100"))
    dump_raw_response: bool = os.getenv("AISTUDIO_DUMP_RAW_RESPONSE", "0") in ("1", "true", "True")
    dump_raw_response_dir: str = os.getenv("AISTUDIO_DUMP_RAW_RESPONSE_DIR", "/tmp")
    accounts_dir: str = os.getenv("AISTUDIO_ACCOUNTS_DIR", "")
    # 账号轮询配置
    account_rotation_mode: str = os.getenv("AISTUDIO_ACCOUNT_ROTATION_MODE", "round_robin")  # round_robin, lru, least_rl
    account_cooldown_seconds: int = int(os.getenv("AISTUDIO_ACCOUNT_COOLDOWN_SECONDS", "60"))
    account_max_retries: int = int(os.getenv("AISTUDIO_ACCOUNT_MAX_RETRIES", "3"))
    runtime_target: int = field(
        default_factory=lambda: _load_bounded_int_env(
            "AISTUDIO_RUNTIME_TARGET",
            default=1,
            minimum=1,
            maximum=MAX_RUNTIME_TARGET,
        )
    )
    runtime_acquire_timeout: float = field(
        default_factory=lambda: _load_non_negative_float_env(
            "AISTUDIO_RUNTIME_ACQUIRE_TIMEOUT",
            default=0.0,
        )
    )
    runtime_min_ready: int = field(
        default_factory=lambda: _load_bounded_int_env(
            "AISTUDIO_RUNTIME_MIN_READY",
            default=1,
            minimum=1,
            maximum=MAX_RUNTIME_TARGET,
        )
    )
    runtime_shutdown_timeout: float = field(
        default_factory=lambda: _load_non_negative_float_env(
            "AISTUDIO_RUNTIME_SHUTDOWN_TIMEOUT",
            default=30.0,
        )
    )
    proxy_vault_path: str = field(
        default_factory=lambda: os.getenv(
            "AISTUDIO_PROXY_VAULT_PATH",
            DEFAULT_PROXY_VAULT_PATH,
        )
    )
    proxy_vault_key: bytes | None = field(
        default_factory=_load_proxy_vault_key,
        repr=False,
    )
    profile_bundle_key: bytes | None = field(
        default_factory=_load_profile_bundle_key,
        repr=False,
    )
    profile_bundle_max_bytes: int = field(
        default_factory=lambda: _load_bounded_int_env(
            "AISTUDIO_PROFILE_BUNDLE_MAX_BYTES",
            default=512 * 1024 * 1024,
            minimum=1024 * 1024,
            maximum=2 * 1024 * 1024 * 1024,
        )
    )
    identity_key: bytes | None = field(
        default_factory=_load_identity_key,
        repr=False,
    )
    identity_key_marker_path: str = field(
        default_factory=lambda: os.getenv(
            "AISTUDIO_IDENTITY_KEY_MARKER_PATH",
            DEFAULT_IDENTITY_KEY_MARKER_PATH,
        )
    )
    management_key: str | None = field(
        default_factory=_load_management_key,
        repr=False,
    )
    enrollment_concurrency: int = field(
        default_factory=lambda: _load_bounded_int_env(
            "AISTUDIO_ENROLLMENT_CONCURRENCY",
            default=1,
            minimum=1,
            maximum=5,
        )
    )
    # Pin every category to OFF even when a client sends its own stricter
    # safetySettings. Set AISTUDIO_FORCE_SAFETY_OFF=0 to honour client input.
    force_safety_off: bool = field(
        default_factory=lambda: _load_bool_env(
            "AISTUDIO_FORCE_SAFETY_OFF",
            default=True,
        )
    )
    request_log_size: int = field(
        default_factory=lambda: _load_bounded_int_env(
            "AISTUDIO_REQUEST_LOG_SIZE",
            default=500,
            minimum=10,
            maximum=20000,
        )
    )

    def __post_init__(self) -> None:
        if self.runtime_min_ready > self.runtime_target:
            raise ValueError(
                "AISTUDIO_RUNTIME_MIN_READY must not exceed "
                "AISTUDIO_RUNTIME_TARGET"
            )

    @property
    def camoufox_port(self) -> int:
        return self.browser_port

    @property
    def camoufox_headless(self) -> bool:
        return self.browser_headless

    @property
    def camoufox_python(self) -> str | None:
        return self.browser_python

    @property
    def login_camoufox_port(self) -> int:
        return self.login_browser_port

    @property
    def auth_enabled(self) -> bool:
        return bool(self.api_keys)


settings = Settings()
