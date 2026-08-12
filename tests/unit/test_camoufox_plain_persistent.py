from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from aistudio_api import config as config_module
from aistudio_api.infrastructure.browser import browser_engine


class _SyncContext:
    def __init__(self) -> None:
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


class _SyncManager:
    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.calls = calls
        self.exit_calls = 0
        self.context = _SyncContext()

    def __enter__(self) -> Any:
        def launch_persistent_context(
            user_data_dir: str,
            **options: Any,
        ) -> _SyncContext:
            self.calls.append(
                {"options": options, "user_data_dir": user_data_dir}
            )
            return self.context

        return SimpleNamespace(
            firefox=SimpleNamespace(
                launch_persistent_context=launch_persistent_context
            )
        )

    def __exit__(self, *_args: Any) -> None:
        self.exit_calls += 1


class _AsyncContext:
    def __init__(self) -> None:
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class _AsyncManager:
    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.calls = calls
        self.exit_calls = 0
        self.context = _AsyncContext()

    async def __aenter__(self) -> Any:
        async def launch_persistent_context(
            user_data_dir: str,
            **options: Any,
        ) -> _AsyncContext:
            self.calls.append(
                {"options": options, "user_data_dir": user_data_dir}
            )
            return self.context

        return SimpleNamespace(
            firefox=SimpleNamespace(
                launch_persistent_context=launch_persistent_context
            )
        )

    async def __aexit__(self, *_args: Any) -> None:
        self.exit_calls += 1


def _install_camoufox_utils(monkeypatch: pytest.MonkeyPatch) -> None:
    package = ModuleType("camoufox")
    package.__path__ = []  # type: ignore[attr-defined]
    utils = ModuleType("camoufox.utils")
    utils.get_target_os = lambda _config: "lin"  # type: ignore[attr-defined]
    utils.get_env_vars = lambda _config, _target: {  # type: ignore[attr-defined]
        "CAMOU_CONFIG_1": "minimal-main-world",
        "FONTCONFIG_PATH": "/must-not-be-forwarded",
    }
    monkeypatch.setitem(sys.modules, "camoufox", package)
    monkeypatch.setitem(sys.modules, "camoufox.utils", utils)


def _configure_plain_mode(
    monkeypatch: pytest.MonkeyPatch,
    executable: Path,
) -> None:
    executable.write_bytes(b"pinned-test-binary")
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    monkeypatch.setattr(
        browser_engine.settings,
        "camoufox_launch_mode",
        "plain",
    )
    monkeypatch.setattr(browser_engine.settings, "browser_headless", True)
    monkeypatch.setattr(
        browser_engine.settings,
        "browser_executable_path",
        str(executable),
    )
    monkeypatch.setattr(browser_engine.settings, "proxy_url", None)


def test_plain_mode_loader_is_explicit_and_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AISTUDIO_CAMOUFOX_LAUNCH_MODE", "plain")
    assert config_module._load_camoufox_launch_mode() == "plain"
    monkeypatch.setenv("AISTUDIO_CAMOUFOX_LAUNCH_MODE", "unknown")
    with pytest.raises(ValueError, match="must be plain or wrapper"):
        config_module._load_camoufox_launch_mode()
    monkeypatch.setenv("AISTUDIO_CAMOUFOX_LAUNCH_MODE", "")
    assert config_module._load_camoufox_launch_mode() == "wrapper"


def test_sync_plain_camoufox_uses_minimal_playwright_contract_and_stable_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_plain_mode(monkeypatch, tmp_path / "camoufox-bin")
    _install_camoufox_utils(monkeypatch)
    monkeypatch.setenv("AISTUDIO_MANAGEMENT_KEY", "must-not-reach-browser")
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    calls: list[dict[str, Any]] = []
    managers: list[_SyncManager] = []
    sync_api = ModuleType("playwright.sync_api")

    def sync_playwright() -> _SyncManager:
        manager = _SyncManager(calls)
        managers.append(manager)
        return manager

    sync_api.sync_playwright = sync_playwright  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)

    profile_dir = tmp_path / "profile"
    context = browser_engine.sync_launch_persistent_context(
        str(profile_dir),
        stable_fingerprint_key="fp_stable",
        proxy_url="http://user:password@127.0.0.1:12345",
        viewport={"width": 1, "height": 1},
    )

    assert len(calls) == 1
    options = calls[0]["options"]
    assert options["args"] == []
    assert options["device_scale_factor"] == 1
    assert options["headless"] is True
    assert options["viewport"] == browser_engine._derive_camoufox_viewport(
        "fp_stable"
    )
    assert options["firefox_user_prefs"] == dict(
        browser_engine._CAMOUFOX_PLAIN_FIREFOX_PREFS
    )
    assert options["env"]["CAMOU_CONFIG_1"] == "minimal-main-world"
    assert "FONTCONFIG_PATH" not in options["env"]
    assert "AISTUDIO_MANAGEMENT_KEY" not in options["env"]
    assert options["env"]["SystemRoot"] == "C:\\Windows"
    assert options["proxy"] == {
        "server": "http://127.0.0.1:12345",
        "username": "user",
        "password": "password",
    }
    context.close()
    context.close()
    assert context.close_calls == 1
    assert managers[0].exit_calls == 1

    state_path = profile_dir / browser_engine._CAMOUFOX_PLAIN_STATE_FILENAME
    state = json.loads(state_path.read_text(encoding="ascii"))
    assert state["launch_mode"] == "plain-playwright"
    assert state["viewport"] == options["viewport"]
    assert state_path.stat().st_mode & 0o777 == 0o600
    assert profile_dir.stat().st_mode & 0o777 == 0o700

    restarted = browser_engine.sync_launch_persistent_context(
        str(profile_dir),
        stable_fingerprint_key="fp_stable",
        proxy_url=None,
    )
    assert calls[1]["options"]["viewport"] == options["viewport"]
    restarted.close()

    with pytest.raises(ValueError, match="fingerprint key"):
        browser_engine.sync_launch_persistent_context(
            str(profile_dir),
            stable_fingerprint_key="fp_changed",
            proxy_url=None,
        )


def test_plain_and_wrapper_profiles_cannot_be_mixed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_plain_mode(monkeypatch, tmp_path / "camoufox-bin")
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    (profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME).write_text(
        "{}",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="cannot be mixed"):
        browser_engine._prepare_camoufox_plain_state(
            profile_dir,
            "fp_stable",
        )

    (profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME).unlink()
    browser_engine._prepare_camoufox_plain_state(profile_dir, "fp_stable")
    (profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME).write_text(
        "{}",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot be mixed"):
        browser_engine._prepare_camoufox_plain_state(
            profile_dir,
            "fp_stable",
        )

    (profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME).unlink()
    with pytest.raises(ValueError, match="cannot be mixed"):
        browser_engine._load_camoufox_fingerprint_state(
            profile_dir,
            "fp_stable",
        )


def test_plain_camoufox_resolves_macos_bundle_without_fetching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_root = tmp_path / "cache"
    executable = (
        install_root
        / "Camoufox.app"
        / "Contents"
        / "MacOS"
        / "camoufox"
    )
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"mac-test-binary")
    package = ModuleType("camoufox")
    package.__path__ = []  # type: ignore[attr-defined]
    pkgman = ModuleType("camoufox.pkgman")
    pkgman.OS_NAME = "mac"  # type: ignore[attr-defined]
    pkgman.LAUNCH_FILE = {"mac": "../MacOS/camoufox"}  # type: ignore[attr-defined]
    pkgman.camoufox_path = lambda download_if_missing=False: install_root  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "camoufox", package)
    monkeypatch.setitem(sys.modules, "camoufox.pkgman", pkgman)
    monkeypatch.setattr(browser_engine.settings, "browser_executable_path", None)

    assert browser_engine._camoufox_plain_executable_path() == str(
        executable.resolve()
    )


def test_async_plain_camoufox_closes_context_and_driver_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_plain_mode(monkeypatch, tmp_path / "camoufox-bin")
    _install_camoufox_utils(monkeypatch)
    calls: list[dict[str, Any]] = []
    managers: list[_AsyncManager] = []
    async_api = ModuleType("playwright.async_api")

    def async_playwright() -> _AsyncManager:
        manager = _AsyncManager(calls)
        managers.append(manager)
        return manager

    async_api.async_playwright = async_playwright  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", async_api)

    async def exercise() -> None:
        context = await browser_engine.async_launch_persistent_context(
            str(tmp_path / "profile"),
            stable_fingerprint_key="fp_async",
            proxy_url=None,
        )
        await asyncio.gather(context.close(), context.close())
        assert context.close_calls == 1

    asyncio.run(exercise())
    assert len(calls) == 1
    assert managers[0].exit_calls == 1
