import asyncio
import json
import os
import stat
import sys
from enum import Enum
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from aistudio_api.infrastructure.browser import browser_engine


def _install_fake_cloakbrowser(monkeypatch, *, sync_launcher=None, async_launcher=None):
    module = SimpleNamespace()
    if sync_launcher is not None:
        module.launch_persistent_context = sync_launcher
    if async_launcher is not None:
        module.launch_persistent_context_async = async_launcher
    monkeypatch.setitem(sys.modules, "cloakbrowser", module)


class _FakeDefaultAddons(Enum):
    UBO = "ubo"


class _FakeScreen:
    def __init__(self, *, min_width=None, min_height=None, **_kwargs):
        self.min_width = min_width
        self.min_height = min_height


class _FakeCamoufoxLaunchOptions:
    calls = []

    @classmethod
    def build(cls, **options):
        cls.calls.append(options)
        config = options["config"]
        viewport = options["viewport"]
        outer_width, outer_height = options["window"]
        screen = options["screen"]
        config.setdefault("navigator.userAgent", "stable-firefox")
        config.setdefault("screen.width", max(screen.min_width, outer_width + 100))
        config.setdefault("screen.height", max(screen.min_height, outer_height + 100))
        config.setdefault("window.outerWidth", outer_width)
        config.setdefault("window.outerHeight", outer_height)
        config.setdefault("canvas:aaOffset", 17 + len(cls.calls))
        config.setdefault("allowMainWorld", bool(options["main_world_eval"]))

        prefs = options["firefox_user_prefs"]
        if options["block_webgl"]:
            prefs["webgl.disabled"] = True
        else:
            config.setdefault("webGl:parameters", {"7938": "WebGL 1.0"})
            generated_webgl2 = len(cls.calls) % 2 == 1
            if generated_webgl2:
                config.setdefault("webGl2:parameters", {"7938": "WebGL 2.0"})
            prefs.setdefault("webgl.enable-webgl2", generated_webgl2)
            prefs.setdefault("webgl.force-enabled", True)
        return {
            "env": {
                **options["env"],
                "CAMOU_CONFIG_1": json.dumps(config, sort_keys=True),
                "FONTCONFIG_PATH": "/fake/fontconfig",
            },
            "firefox_user_prefs": prefs,
            "headless": options["headless"],
            "proxy": options["proxy"],
            "user_data_dir": options["user_data_dir"],
            "viewport": viewport,
        }


def _install_fake_camoufox(
    monkeypatch,
    *,
    sync_manager=None,
    async_manager=None,
):
    _FakeCamoufoxLaunchOptions.calls = []
    package = ModuleType("camoufox")
    package.__path__ = []
    package.DefaultAddons = _FakeDefaultAddons
    package.launch_options = _FakeCamoufoxLaunchOptions.build
    monkeypatch.setitem(sys.modules, "camoufox", package)
    utils = ModuleType("camoufox.utils")
    utils.get_env_vars = lambda config, _target_os: {
        "CAMOU_CONFIG_1": json.dumps(config, sort_keys=True),
        "FONTCONFIG_PATH": "/fake/fontconfig",
    }
    utils.get_target_os = lambda _config: "win"
    monkeypatch.setitem(sys.modules, "camoufox.utils", utils)
    browserforge_package = ModuleType("browserforge")
    browserforge_package.__path__ = []
    fingerprints = ModuleType("browserforge.fingerprints")
    fingerprints.Screen = _FakeScreen
    monkeypatch.setitem(sys.modules, "browserforge", browserforge_package)
    monkeypatch.setitem(sys.modules, "browserforge.fingerprints", fingerprints)
    if sync_manager is not None:
        sync_api = ModuleType("camoufox.sync_api")
        sync_api.Camoufox = sync_manager
        monkeypatch.setitem(sys.modules, "camoufox.sync_api", sync_api)
    if async_manager is not None:
        async_api = ModuleType("camoufox.async_api")
        async_api.AsyncCamoufox = async_manager
        monkeypatch.setitem(sys.modules, "camoufox.async_api", async_api)


class _FakeSyncContext:
    def __init__(self):
        self.close_calls = 0
        self.close_kwargs = []

    def close(self, *args, **kwargs):
        self.close_calls += 1
        self.close_kwargs.append((args, kwargs))


class _FakeSyncCamoufox:
    instances = []

    def __init__(self, **options):
        self.options = options
        self.context = _FakeSyncContext()
        self.enter_calls = 0
        self.exit_calls = 0
        self.driver_stop_calls = 0
        type(self).instances.append(self)

    def __enter__(self):
        self.enter_calls += 1
        profile_dir = Path(self.options["from_options"]["user_data_dir"])
        self.state_existed_at_enter = (
            profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME
        ).is_file()
        return self.context

    def __exit__(self, *_args):
        self.exit_calls += 1
        self.context.close()
        self.driver_stop_calls += 1


class _FakeAsyncContext:
    def __init__(self):
        self.close_calls = 0
        self.close_kwargs = []

    async def close(self, *args, **kwargs):
        self.close_calls += 1
        self.close_kwargs.append((args, kwargs))


class _FakeAsyncCamoufox:
    instances = []

    def __init__(self, **options):
        self.options = options
        self.context = _FakeAsyncContext()
        self.enter_calls = 0
        self.exit_calls = 0
        self.driver_stop_calls = 0
        type(self).instances.append(self)

    async def __aenter__(self):
        self.enter_calls += 1
        profile_dir = Path(self.options["from_options"]["user_data_dir"])
        self.state_existed_at_enter = (
            profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME
        ).is_file()
        return self.context

    async def __aexit__(self, *_args):
        self.exit_calls += 1
        await self.context.close()
        self.driver_stop_calls += 1


def test_sync_persistent_launcher_forwards_explicit_identity_and_proxy(monkeypatch):
    captured = {}

    def fake_launch(**kwargs):
        captured.update(kwargs)
        return "context"

    _install_fake_cloakbrowser(monkeypatch, sync_launcher=fake_launch)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "chromium")
    monkeypatch.setattr(browser_engine.settings, "proxy_url", "http://default.invalid:8080")
    monkeypatch.setattr(
        browser_engine,
        "build_camoufox_proxy",
        lambda value: {"server": value} if value else None,
    )

    result = browser_engine.sync_launch_persistent_context(
        "/profiles/candidate",
        headless=False,
        stable_fingerprint_key="stable-account-ref",
        proxy_url="socks5://account-proxy.invalid:1080",
        no_viewport=True,
        locale="en-US",
    )

    assert result == "context"
    assert captured["user_data_dir"] == "/profiles/candidate"
    assert captured["proxy"] == {"server": "socks5://account-proxy.invalid:1080"}
    assert captured["viewport"] is None
    assert captured["locale"] == "en-US"
    expected_seed = browser_engine._derive_stable_fingerprint_seed("stable-account-ref")
    assert f"--fingerprint={expected_seed}" in captured["args"]


def test_sync_persistent_launcher_keeps_path_and_settings_defaults(monkeypatch):
    captured = {}

    def fake_launch(**kwargs):
        captured.update(kwargs)
        return "context"

    _install_fake_cloakbrowser(monkeypatch, sync_launcher=fake_launch)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "chromium")
    monkeypatch.setattr(browser_engine.settings, "proxy_url", "http://default.invalid:8080")
    monkeypatch.setattr(
        browser_engine,
        "build_camoufox_proxy",
        lambda value: {"server": value} if value else None,
    )

    browser_engine.sync_launch_persistent_context("/profiles/legacy")

    assert captured["proxy"] == {"server": "http://default.invalid:8080"}
    expected_seed = browser_engine._derive_stable_fingerprint_seed("/profiles/legacy")
    assert f"--fingerprint={expected_seed}" in captured["args"]


def test_sync_persistent_launcher_supports_explicit_direct_connection(monkeypatch):
    captured = {}

    def fake_launch(**kwargs):
        captured.update(kwargs)
        return "context"

    _install_fake_cloakbrowser(monkeypatch, sync_launcher=fake_launch)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "chromium")
    monkeypatch.setattr(
        browser_engine.settings,
        "proxy_url",
        "http://must-not-leak.invalid:8080",
    )

    browser_engine.sync_launch_persistent_context(
        "/profiles/direct-account",
        proxy_url=None,
    )

    assert captured["proxy"] is None


def test_async_persistent_launcher_forwards_explicit_identity_and_proxy(monkeypatch):
    captured = {}

    async def fake_launch(**kwargs):
        captured.update(kwargs)
        return "async-context"

    _install_fake_cloakbrowser(monkeypatch, async_launcher=fake_launch)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "chromium")
    monkeypatch.setattr(browser_engine.settings, "proxy_url", "http://default.invalid:8080")
    monkeypatch.setattr(
        browser_engine,
        "build_camoufox_proxy",
        lambda value: {"server": value} if value else None,
    )

    result = asyncio.run(
        browser_engine.async_launch_persistent_context(
            "/profiles/candidate",
            stable_fingerprint_key="stable-account-ref",
            proxy_url="http://account-proxy.invalid:8080",
            no_viewport=True,
        )
    )

    assert result == "async-context"
    assert captured["proxy"] == {"server": "http://account-proxy.invalid:8080"}
    assert captured["viewport"] is None
    expected_seed = browser_engine._derive_stable_fingerprint_seed("stable-account-ref")
    assert f"--fingerprint={expected_seed}" in captured["args"]


def test_async_persistent_launcher_supports_explicit_direct_connection(monkeypatch):
    captured = {}

    async def fake_launch(**kwargs):
        captured.update(kwargs)
        return "async-context"

    _install_fake_cloakbrowser(monkeypatch, async_launcher=fake_launch)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "chromium")
    monkeypatch.setattr(
        browser_engine.settings,
        "proxy_url",
        "http://must-not-leak.invalid:8080",
    )

    result = asyncio.run(
        browser_engine.async_launch_persistent_context(
            "/profiles/direct-account",
            proxy_url=None,
        )
    )

    assert result == "async-context"
    assert captured["proxy"] is None


def test_cloakbrowser_args_honor_enabled_sandbox_policy(monkeypatch):
    monkeypatch.setattr(browser_engine.settings, "browser_chromium_sandbox", True)

    args = browser_engine._build_cloakbrowser_args(
        headless=True,
        stable_fingerprint_key="stable-account-ref",
    )

    assert "--no-sandbox" not in args


def test_cloakbrowser_args_use_explicit_container_fallback(monkeypatch):
    monkeypatch.setattr(browser_engine.settings, "browser_chromium_sandbox", False)

    args = browser_engine._build_cloakbrowser_args(
        headless=True,
        stable_fingerprint_key="stable-account-ref",
    )

    assert args.count("--no-sandbox") == 1


def test_sync_camoufox_persistent_launcher_persists_stable_config_and_closes_once(
    monkeypatch,
    tmp_path,
):
    _FakeSyncCamoufox.instances = []
    _install_fake_camoufox(monkeypatch, sync_manager=_FakeSyncCamoufox)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    monkeypatch.setattr(browser_engine.settings, "browser_headless", True)
    monkeypatch.setattr(browser_engine.settings, "browser_executable_path", None)
    profile_dir = tmp_path / "profile"
    fingerprint_key = "stable-account-ref"

    context = browser_engine.sync_launch_persistent_context(
        str(profile_dir),
        headless=False,
        stable_fingerprint_key=fingerprint_key,
        proxy_url="http://proxy-user:proxy-pass@proxy.invalid:8080",
        env={"PRIVATE_TOKEN": "must-not-be-persisted"},
        locale="en-US",
        viewport={"width": 1, "height": 1},
    )

    manager = _FakeSyncCamoufox.instances[0]
    launch_call = _FakeCamoufoxLaunchOptions.calls[0]
    from_options = manager.options["from_options"]
    expected_viewport = browser_engine._derive_camoufox_viewport(fingerprint_key)
    assert context is manager.context
    assert manager.options["persistent_context"] is True
    assert set(manager.options) == {"from_options", "persistent_context"}
    assert from_options["user_data_dir"] == str(profile_dir.resolve())
    assert launch_call["main_world_eval"] is True
    assert from_options["headless"] is False
    assert from_options["viewport"] == expected_viewport
    assert launch_call["window"] == (
        expected_viewport["width"],
        expected_viewport["height"]
        + browser_engine._CAMOUFOX_WINDOW_CHROME_HEIGHT,
    )
    assert launch_call["locale"] == "en-US"
    assert from_options["proxy"] == {
        "server": "http://proxy.invalid:8080",
        "username": "proxy-user",
        "password": "proxy-pass",
    }
    assert _FakeDefaultAddons.UBO in launch_call["exclude_addons"]
    assert launch_call["block_webgl"] is True
    assert manager.state_existed_at_enter is True

    state_path = (
        profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME
    )
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    raw_state = state_path.read_text(encoding="utf-8")
    payload = json.loads(raw_state)
    assert payload["schema_version"] == 1
    assert payload["viewport"] == expected_viewport
    assert payload["config"] == launch_call["config"]
    assert payload["firefox_user_prefs"] == {}
    assert not any(key.startswith("webGl") for key in payload["config"])
    assert payload["fingerprint_key_sha256"] == (
        browser_engine._camoufox_fingerprint_key_digest(fingerprint_key)
    )
    assert fingerprint_key not in raw_state
    assert "proxy-user" not in raw_state
    assert "proxy-pass" not in raw_state
    assert "PRIVATE_TOKEN" not in raw_state
    assert "must-not-be-persisted" not in raw_state

    context.close(reason="finished")
    context.close()

    assert manager.context.close_calls == 1
    assert manager.context.close_kwargs == [((), {"reason": "finished"})]
    assert manager.exit_calls == 1
    assert manager.driver_stop_calls == 1


def test_sync_camoufox_persistent_launcher_reuses_config_and_rejects_key_change(
    monkeypatch,
    tmp_path,
):
    _FakeSyncCamoufox.instances = []
    _install_fake_camoufox(monkeypatch, sync_manager=_FakeSyncCamoufox)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    monkeypatch.setattr(browser_engine.settings, "browser_executable_path", None)
    profile_dir = tmp_path / "profile"

    first = browser_engine.sync_launch_persistent_context(
        str(profile_dir),
        stable_fingerprint_key="stable-account-ref",
        proxy_url=None,
    )
    first_config = dict(_FakeCamoufoxLaunchOptions.calls[0]["config"])
    first_prefs = dict(
        _FakeSyncCamoufox.instances[0].options["from_options"][
            "firefox_user_prefs"
        ]
    )
    first.close()
    second = browser_engine.sync_launch_persistent_context(
        str(profile_dir),
        stable_fingerprint_key="stable-account-ref",
        proxy_url=None,
    )

    second_manager = _FakeSyncCamoufox.instances[1]
    assert _FakeCamoufoxLaunchOptions.calls[1]["config"] == first_config
    assert second_manager.options["from_options"]["proxy"] is None
    assert second_manager.options["from_options"]["firefox_user_prefs"] == first_prefs
    assert first_prefs["webgl.disabled"] is True
    second.close()

    with pytest.raises(ValueError, match="fingerprint key"):
        browser_engine.sync_launch_persistent_context(
            str(profile_dir),
            stable_fingerprint_key="different-account-ref",
            proxy_url=None,
        )
    assert len(_FakeSyncCamoufox.instances) == 2


def test_sync_camoufox_rejects_symlinked_fingerprint_state(
    monkeypatch,
    tmp_path,
):
    _FakeSyncCamoufox.instances = []
    _install_fake_camoufox(monkeypatch, sync_manager=_FakeSyncCamoufox)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    state_path = (
        profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME
    )
    os.symlink(outside, state_path)

    with pytest.raises(ValueError, match="symlink"):
        browser_engine.sync_launch_persistent_context(
            str(profile_dir),
            stable_fingerprint_key="stable-account-ref",
            proxy_url=None,
        )
    assert _FakeSyncCamoufox.instances == []


def test_sync_camoufox_rejects_oversized_fingerprint_state(
    monkeypatch,
    tmp_path,
):
    _FakeSyncCamoufox.instances = []
    _install_fake_camoufox(monkeypatch, sync_manager=_FakeSyncCamoufox)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    state_path = (
        profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME
    )
    state_path.write_bytes(
        b"x" * (browser_engine._CAMOUFOX_FINGERPRINT_STATE_MAX_BYTES + 1)
    )

    with pytest.raises(ValueError, match="too large"):
        browser_engine.sync_launch_persistent_context(
            str(profile_dir),
            stable_fingerprint_key="stable-account-ref",
            proxy_url=None,
        )
    assert _FakeSyncCamoufox.instances == []


def test_sync_camoufox_rejects_nonempty_profile_without_fingerprint_state(
    monkeypatch,
    tmp_path,
):
    _FakeSyncCamoufox.instances = []
    _install_fake_camoufox(monkeypatch, sync_manager=_FakeSyncCamoufox)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir(mode=0o755)
    (profile_dir / "preexisting-profile-data").write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match="Non-empty Camoufox profile"):
        browser_engine.sync_launch_persistent_context(
            str(profile_dir),
            stable_fingerprint_key="stable-account-ref",
            proxy_url=None,
        )

    assert stat.S_IMODE(profile_dir.stat().st_mode) == 0o700
    assert _FakeSyncCamoufox.instances == []


def test_sync_camoufox_rejects_webgl_preference_mismatch(
    monkeypatch,
    tmp_path,
):
    _FakeSyncCamoufox.instances = []
    _install_fake_camoufox(monkeypatch, sync_manager=_FakeSyncCamoufox)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    monkeypatch.setattr(browser_engine.settings, "browser_executable_path", None)
    profile_dir = tmp_path / "profile"
    context = browser_engine.sync_launch_persistent_context(
        str(profile_dir),
        stable_fingerprint_key="stable-account-ref",
        proxy_url=None,
    )
    context.close()
    state_path = (
        profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME
    )
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    payload["firefox_user_prefs"] = {"webgl.enable-webgl2": False}
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(state_path, 0o600)

    with pytest.raises(ValueError, match="preferences are inconsistent"):
        browser_engine.sync_launch_persistent_context(
            str(profile_dir),
            stable_fingerprint_key="stable-account-ref",
            proxy_url=None,
        )
    assert len(_FakeSyncCamoufox.instances) == 1


def test_sync_camoufox_keeps_webgl_blocked_with_empty_stable_prefs_on_restart(
    monkeypatch,
    tmp_path,
):
    _FakeSyncCamoufox.instances = []
    _install_fake_camoufox(monkeypatch, sync_manager=_FakeSyncCamoufox)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    monkeypatch.setattr(browser_engine.settings, "browser_executable_path", None)
    profile_dir = tmp_path / "profile"
    context = browser_engine.sync_launch_persistent_context(
        str(profile_dir),
        stable_fingerprint_key="stable-account-ref",
        proxy_url=None,
        allow_webgl=True,
        block_webgl=False,
    )
    context.close()
    state_path = (
        profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME
    )
    first_state = state_path.read_bytes()
    first_payload = json.loads(first_state)
    assert first_payload["firefox_user_prefs"] == {}
    assert not any(key.startswith("webGl") for key in first_payload["config"])
    restarted = browser_engine.sync_launch_persistent_context(
        str(profile_dir),
        stable_fingerprint_key="stable-account-ref",
        proxy_url=None,
        allow_webgl=True,
        block_webgl=False,
    )
    restarted.close()

    rewritten = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_path.read_bytes() == first_state
    assert not any(key.startswith("webGl") for key in rewritten["config"])
    assert rewritten["firefox_user_prefs"] == {}
    assert all(call["block_webgl"] is True for call in _FakeCamoufoxLaunchOptions.calls)
    from_options = _FakeSyncCamoufox.instances[1].options["from_options"]
    exact_env_config = json.loads(from_options["env"]["CAMOU_CONFIG_1"])
    assert exact_env_config == rewritten["config"]
    assert from_options["firefox_user_prefs"]["webgl.disabled"] is True


def test_async_camoufox_persistent_launcher_closes_context_and_driver_once(
    monkeypatch,
    tmp_path,
):
    _FakeAsyncCamoufox.instances = []
    _install_fake_camoufox(monkeypatch, async_manager=_FakeAsyncCamoufox)
    monkeypatch.setattr(browser_engine.settings, "browser_engine", "camoufox")
    monkeypatch.setattr(browser_engine.settings, "browser_headless", True)
    monkeypatch.setattr(browser_engine.settings, "browser_executable_path", None)
    profile_dir = tmp_path / "profile"

    async def scenario():
        context = await browser_engine.async_launch_persistent_context(
            str(profile_dir),
            stable_fingerprint_key="stable-account-ref",
            proxy_url=None,
        )
        manager = _FakeAsyncCamoufox.instances[0]
        assert context is manager.context
        assert manager.options["persistent_context"] is True
        assert _FakeCamoufoxLaunchOptions.calls[0]["main_world_eval"] is True
        assert manager.options["from_options"]["proxy"] is None
        assert manager.state_existed_at_enter is True
        await context.close(reason="finished")
        await context.close()
        return manager

    manager = asyncio.run(scenario())

    assert manager.context.close_calls == 1
    assert manager.context.close_kwargs == [((), {"reason": "finished"})]
    assert manager.exit_calls == 1
    assert manager.driver_stop_calls == 1
    state_path = (
        profile_dir / browser_engine._CAMOUFOX_FINGERPRINT_STATE_FILENAME
    )
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
