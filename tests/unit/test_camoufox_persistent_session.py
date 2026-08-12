import json
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

from aistudio_api.infrastructure.gateway import session as session_module
from aistudio_api.infrastructure.gateway.session import BrowserSession, INSTALL_HOOKS_JS


class _Page:
    def __init__(self, *, authenticated: bool = True) -> None:
        self.url = (
            "https://aistudio.google.com/"
            if authenticated
            else "https://accounts.google.com/signin"
        )
        self.goto_calls: list[str] = []

    def is_closed(self) -> bool:
        return False

    def goto(self, url: str, **_kwargs) -> None:
        self.goto_calls.append(url)


class _Context:
    def __init__(self, page: _Page) -> None:
        self.pages = [page]
        self.added_cookies: list[dict[str, object]] = []
        self.close_calls = 0

    def new_page(self) -> _Page:
        page = _Page()
        self.pages.append(page)
        return page

    def add_cookies(self, cookies) -> None:
        self.added_cookies.extend(cookies)

    def close(self) -> None:
        self.close_calls += 1


def _bare_session(*, profile_dir: Path | None, auth_file: Path | None) -> BrowserSession:
    session = object.__new__(BrowserSession)
    session._auth_file = str(auth_file) if auth_file is not None else None
    session._profile_dir = str(profile_dir) if profile_dir is not None else None
    session._stable_fingerprint_key = "anonymous-stable-key"
    session._proxy_url = "http://proxy-user:proxy-password@proxy.invalid:8080"
    session._identity_verified_context = None
    session._hook_page = None
    session._ctx = None
    session._browser = None
    session._cf = None
    session._playwright = None
    session._snap_key = None
    session._templates = {}
    session._bootstrap_template = None
    return session


def _stub_page_bootstrap(monkeypatch, session: BrowserSession) -> tuple[MagicMock, MagicMock]:
    goto = MagicMock()
    install = MagicMock()
    monkeypatch.setattr(session, "_goto_aistudio_sync", goto)
    monkeypatch.setattr(session, "_install_hooks_sync", install)
    monkeypatch.setattr(session_module, "sync_maximize_page_window", MagicMock())
    return goto, install


def test_camoufox_managed_profile_uses_shared_persistent_launcher_and_context_close(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    profile_dir = tmp_path / "SENSITIVE_PROFILE_PATH_SENTINEL"
    profile_dir.mkdir()
    (profile_dir / "existing-state").write_text("present", encoding="utf-8")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text('{"cookies": []}', encoding="utf-8")
    page = _Page(authenticated=True)
    context = _Context(page)
    launch_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def launch(*args, **kwargs):
        launch_calls.append((args, kwargs))
        return context

    session = _bare_session(profile_dir=profile_dir, auth_file=auth_file)
    goto, install = _stub_page_bootstrap(monkeypatch, session)
    monkeypatch.setattr(session_module, "is_camoufox_engine", lambda: True)
    monkeypatch.setattr(session_module, "sync_launch_persistent_context", launch)
    monkeypatch.setattr(
        session_module,
        "sync_launch_browser",
        MagicMock(side_effect=AssertionError("legacy launcher must not run")),
    )
    monkeypatch.setattr(
        session_module,
        "build_browser_context_options",
        lambda: {"locale": "en-US"},
    )
    caplog.set_level(logging.DEBUG, logger="aistudio.session")

    result = session._ensure_browser_sync()

    assert result is context
    assert launch_calls == [
        (
            (str(profile_dir),),
            {
                "stable_fingerprint_key": "anonymous-stable-key",
                "proxy_url": session._proxy_url,
                "locale": "en-US",
            },
        )
    ]
    assert session._browser is None
    assert session._cf is None
    assert session._playwright is None
    goto.assert_called_once_with(page)
    install.assert_called_once_with(page)
    assert INSTALL_HOOKS_JS.lstrip().startswith("mw:")

    session._close_sync()

    assert context.close_calls == 1
    assert session._ctx is None
    assert str(profile_dir) not in caplog.text
    assert session._proxy_url not in caplog.text
    assert "proxy-password" not in caplog.text


def test_camoufox_fresh_persistent_profile_keeps_one_time_auth_seed(
    monkeypatch,
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    auth_file = tmp_path / "auth.json"
    cookies = [{"name": "session", "value": "redacted", "domain": ".google.com"}]
    auth_file.write_text(json.dumps({"cookies": cookies}), encoding="utf-8")
    page = _Page(authenticated=False)
    context = _Context(page)
    session = _bare_session(profile_dir=profile_dir, auth_file=auth_file)
    goto, install = _stub_page_bootstrap(monkeypatch, session)
    bootstrap = MagicMock(
        side_effect=lambda target: setattr(
            target,
            "url",
            "https://aistudio.google.com/",
        )
    )
    save = MagicMock()
    monkeypatch.setattr(session, "_bootstrap_google_session_sync", bootstrap)
    monkeypatch.setattr(session, "_save_cookies_sync", save)
    monkeypatch.setattr(session_module, "is_camoufox_engine", lambda: True)
    monkeypatch.setattr(
        session_module,
        "sync_launch_persistent_context",
        lambda *_args, **_kwargs: context,
    )

    result = session._ensure_browser_sync()

    assert result is context
    assert profile_dir.is_dir()
    assert context.added_cookies == cookies
    bootstrap.assert_called_once_with(page)
    save.assert_called_once_with()
    goto.assert_called_once_with(page)
    install.assert_called_once_with(page)


def test_camoufox_without_profile_keeps_legacy_context_manager_path(monkeypatch) -> None:
    page = _Page(authenticated=True)
    context = _Context(page)
    browser = SimpleNamespace(new_context=MagicMock(return_value=context))
    captured: dict[str, object] = {}

    class _Camoufox:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

        def __enter__(self):
            captured["entered"] = True
            return browser

        def __exit__(self, *_args) -> None:
            captured["exited"] = True

    package = ModuleType("camoufox")
    package.__path__ = []
    sync_api = ModuleType("camoufox.sync_api")
    sync_api.Camoufox = _Camoufox
    monkeypatch.setitem(sys.modules, "camoufox", package)
    monkeypatch.setitem(sys.modules, "camoufox.sync_api", sync_api)
    monkeypatch.setattr(session_module, "is_camoufox_engine", lambda: True)
    monkeypatch.setattr(
        session_module,
        "sync_launch_persistent_context",
        MagicMock(side_effect=AssertionError("persistent launcher must not run")),
    )
    monkeypatch.setattr(
        session_module.settings,
        "proxy_url",
        "http://legacy-user:legacy-password@proxy.invalid:8080",
    )
    monkeypatch.setattr(
        sys.modules["aistudio_api.config"],
        "build_camoufox_proxy",
        lambda value: {"server": value},
    )
    session = _bare_session(profile_dir=None, auth_file=None)
    goto, install = _stub_page_bootstrap(monkeypatch, session)
    apply_auth = MagicMock()
    monkeypatch.setattr(session, "_apply_auth_file_sync", apply_auth)

    result = session._ensure_browser_sync()

    assert result is context
    assert captured == {
        "headless": session_module.settings.browser_headless,
        "main_world_eval": True,
        "proxy": {
            "server": "http://legacy-user:legacy-password@proxy.invalid:8080"
        },
        "entered": True,
    }
    browser.new_context.assert_called_once_with()
    apply_auth.assert_called_once_with()
    goto.assert_called_once_with(page)
    install.assert_called_once_with(page)
    assert session._cf is not None
