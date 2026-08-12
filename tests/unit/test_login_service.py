import asyncio
import sys
import types

import pytest

sys.modules.setdefault("dotenv", types.SimpleNamespace(load_dotenv=lambda: None))
playwright_module = sys.modules.setdefault("playwright", types.ModuleType("playwright"))
async_api_module = sys.modules.setdefault("playwright.async_api", types.ModuleType("playwright.async_api"))
setattr(playwright_module, "async_api", async_api_module)
setattr(async_api_module, "async_playwright", lambda: None)

from aistudio_api.infrastructure.account import login_service as login_module
from aistudio_api.infrastructure.account.login_service import LoginService, LoginSession, LoginStatus


class FakePage:
    def __init__(self, *, close_on_goto: bool = False) -> None:
        self.url = ""
        self._handlers: dict[str, list] = {}
        self._close_on_goto = close_on_goto

    def on(self, event: str, callback) -> None:
        self._handlers.setdefault(event, []).append(callback)

    async def goto(self, url: str, wait_until: str | None = None) -> None:
        self.url = url
        if self._close_on_goto:
            await self.emit("close")

    async def evaluate(self, script: str):
        return None

    async def emit(self, event: str, *args) -> None:
        for callback in self._handlers.get(event, []):
            result = callback(*args)
            if asyncio.iscoroutine(result):
                await result


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self._page = page
        self._handlers: dict[str, list] = {}

    def on(self, event: str, callback) -> None:
        self._handlers.setdefault(event, []).append(callback)

    async def new_page(self) -> FakePage:
        return self._page

    async def storage_state(self) -> dict:
        return {"cookies": [], "origins": []}


class FakeBrowser:
    def __init__(self, context: FakeContext) -> None:
        self._context = context
        self._handlers: dict[str, list] = {}

    def on(self, event: str, callback) -> None:
        self._handlers.setdefault(event, []).append(callback)

    async def new_context(self, **kwargs) -> FakeContext:
        return self._context

    async def close(self) -> None:
        await self.emit("disconnected")

    async def emit(self, event: str, *args) -> None:
        for callback in self._handlers.get(event, []):
            result = callback(*args)
            if asyncio.iscoroutine(result):
                await result


class FakeManager:
    def __init__(self, browser: FakeBrowser) -> None:
        self._browser = browser

    async def start(self) -> None:
        return None

    async def launch_browser(self, playwright) -> FakeBrowser:
        return self._browser

    async def stop(self) -> None:
        return None


class FakePlaywright:
    async def stop(self) -> None:
        return None


class FakeAsyncPlaywrightStarter:
    async def start(self) -> FakePlaywright:
        return FakePlaywright()


class FakeAccountStore:
    def __init__(self) -> None:
        self.saved = False

    def save_account(self, **kwargs):
        self.saved = True
        raise AssertionError("closed login flow should not save account")


def test_login_session_fails_immediately_when_browser_window_is_closed(monkeypatch):
    page = FakePage(close_on_goto=True)
    context = FakeContext(page)
    browser = FakeBrowser(context)
    manager = FakeManager(browser)
    store = FakeAccountStore()

    monkeypatch.setattr(login_module, "CamoufoxManager", lambda port, headless: manager)
    monkeypatch.setattr(login_module, "describe_browser_backend", lambda: "camoufox")
    monkeypatch.setattr(login_module, "build_browser_context_options", lambda headless=None: {})

    async def fake_maximize_page_window(page, *, headless):
        return None

    async def fake_terminal_login_loop(self, session_id, page, login_done, *, headless):
        await asyncio.sleep(3600)

    monkeypatch.setattr(login_module, "async_maximize_page_window", fake_maximize_page_window)
    monkeypatch.setattr(LoginService, "_terminal_login_loop", fake_terminal_login_loop)
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: FakeAsyncPlaywrightStarter())

    service = LoginService()
    session = LoginSession(session_id="login_test")
    service._sessions[session.session_id] = session

    asyncio.run(
        asyncio.wait_for(
            service._login_worker(
                session.session_id,
                store,
                None,
                headless=False,
                ui_locale=None,
            ),
            timeout=1,
        )
    )

    assert session.status == LoginStatus.FAILED
    assert session.error == "登录窗口已关闭"
    assert store.saved is False


def test_identifier_phase_prefers_visible_dom_successor_over_stale_url():
    class DetectionPage:
        url = "https://accounts.google.com/v3/signin/identifier"

        def __init__(self, payload) -> None:
            self.payload = payload

        async def evaluate(self, _script: str, phase: str):
            assert phase == "identifier"
            return self.payload

    async def scenario() -> None:
        service = LoginService()
        successors = [
            {"kind": "password", "prompt": "password", "sensitive": True},
            {"kind": "recovery_email", "prompt": "recovery"},
            {"kind": "otp", "prompt": "otp"},
            {"kind": "phone", "prompt": "phone"},
            {"kind": "manual", "prompt": "manual"},
            {
                "kind": "choose_account",
                "prompt": "chooser",
                "options": ["account"],
            },
        ]

        for payload in successors:
            step = await service._detect_terminal_step(DetectionPage(payload))
            assert step is not None
            assert step.kind == payload["kind"]
            assert step.phase == "identifier"
            assert step.signature() != "identifier|email|"

        fallback = await service._detect_terminal_step(DetectionPage(None))
        assert fallback is not None
        assert fallback.kind == "email"
        assert fallback.phase == "identifier"

    asyncio.run(scenario())


class _VisibilityLocator:
    def __init__(self, page, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    async def is_visible(self) -> bool:
        self.page.visibility_checks.append(self.selector)
        return self.selector == self.page.visible_selector

    async def click(self) -> None:
        self.page.clicked.append(self.selector)


class _SelectorPage:
    def __init__(self, visible_selector: str | None) -> None:
        self.visible_selector = visible_selector
        self.requested = []
        self.visibility_checks = []
        self.clicked = []
        self.evaluated = []

    def locator(self, selector: str) -> _VisibilityLocator:
        self.requested.append(selector)
        return _VisibilityLocator(self, selector)

    async def evaluate(self, script: str) -> bool:
        self.evaluated.append(script)
        return False


@pytest.mark.parametrize(
    "visible_selector",
    [
        "button:has-text('Tentar de outra forma')",
        "div[role='button']:has-text('Tentar de outra forma')",
        "a:has-text('Tentar de outra forma')",
    ],
)
def test_switch_login_method_skips_hidden_english_and_clicks_portuguese_control(
    visible_selector: str,
) -> None:
    async def scenario() -> None:
        page = _SelectorPage(visible_selector)
        switched = await LoginService()._switch_login_method(page)

        assert switched is True
        assert page.clicked == [visible_selector]
        assert page.visibility_checks[-1] == visible_selector
        assert "button:has-text('Try another way')" in page.visibility_checks
        assert all(", " not in selector for selector in page.requested)
        assert page.evaluated == []

    asyncio.run(scenario())


def test_switch_login_method_without_any_visible_alternative_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        page = _SelectorPage(None)
        switched = await LoginService()._switch_login_method(page)

        assert switched is False
        assert len(page.evaluated) == 1
        assert "tentar de outra forma" in page.evaluated[0].casefold()
        assert page.clicked == []

    # The production lookup remains bounded at three seconds.  This case only
    # verifies the terminal no-match branch, so avoid spending that wall time.
    monkeypatch.setattr(login_module, "_VISIBLE_LOCATOR_TOTAL_TIMEOUT", 0.0)
    asyncio.run(scenario())
