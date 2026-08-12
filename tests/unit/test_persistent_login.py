import asyncio
import json
from pathlib import Path

import pytest

from aistudio_api.infrastructure.account import login_service as login_service_module
from aistudio_api.infrastructure.account.login_service import (
    LoginService,
    TerminalLoginStep,
)
from aistudio_api.infrastructure.account import persistent_login as persistent_module
from aistudio_api.infrastructure.account.persistent_login import (
    LoginCredentials,
    PersistentLoginResult,
    PersistentProfileLoginService,
)


def _account_list_payload(email: str) -> str:
    return json.dumps(
        ["gaia.l.a.r", [["gaia.l.a", 1, "display-name", email, None, 1]]],
        separators=(",", ":"),
    )


_SEED_COOKIE = {
    "name": "seed",
    "value": "seed-value",
    "domain": ".google.com",
    "path": "/",
    "secure": True,
}


class _FakeResponse:
    def __init__(self, email: str, *, ok: bool = True) -> None:
        self.ok = ok
        self._payload = _account_list_payload(email)

    async def text(self) -> str:
        return self._payload


class _FakeRequest:
    def __init__(self, email: str) -> None:
        self._response = _FakeResponse(email)
        self.calls = []

    async def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return self._response


class _FakeIdentityPage:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.closed = False

    async def goto(self, url: str, **kwargs):
        return self._response

    async def close(self) -> None:
        self.closed = True


class _RoutingAsyncIdentityPage:
    def __init__(self, html: str, final_url: str) -> None:
        self.html = html
        self.final_url = final_url
        self.url = "about:blank"
        self.closed = False

    async def goto(self, url: str, **kwargs):
        self.url = url
        if "ListAccounts" in url:
            return _FakeResponse("[]")
        self.url = self.final_url
        return _FakeResponse("")

    async def wait_for_timeout(self, _milliseconds: int) -> None:
        return None

    async def content(self) -> str:
        return self.html

    async def close(self) -> None:
        self.closed = True


class _RoutingAsyncIdentityContext:
    def __init__(
        self,
        html: str,
        *,
        final_url: str = "https://myaccount.google.com/",
    ) -> None:
        self.html = html
        self.final_url = final_url
        self.pages = []

    async def new_page(self):
        page = _RoutingAsyncIdentityPage(self.html, self.final_url)
        self.pages.append(page)
        return page


class _FakeLocator:
    def __init__(self, page, selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    async def wait_for(self, **kwargs) -> None:
        if not any(token in self._selector for token in self._page.visible_tokens):
            raise RuntimeError("not visible")

    async def is_visible(self) -> bool:
        return any(token in self._selector for token in self._page.visible_tokens)

    async def click(self) -> None:
        self._page.clicks.append(self._selector)
        self._page.on_locator_action(self._selector)

    async def fill(self, value: str) -> None:
        self._page.fills.append((self._selector, value))

    async def press_sequentially(self, value: str, *, delay: int) -> None:
        self._page.typed.append((self._selector, value, delay, "sequential"))

    async def type(self, value: str, *, delay: int) -> None:
        self._page.typed.append((self._selector, value, delay, "type"))

    async def press(self, key: str) -> None:
        self._page.presses.append((self._selector, key))

    async def check(self) -> None:
        self._page.checks.append(self._selector)
        self._page.on_locator_action(self._selector)


class _FakePage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.visible_tokens: set[str] = {
            "input[type='email']",
            "input[type='password']",
            "input[autocomplete='one-time-code']",
            "#identifierNext button",
            "#passwordNext button",
            "button:has-text('Next')",
        }
        self.clicks: list[str] = []
        self.fills: list[tuple[str, str]] = []
        self.typed: list[tuple[str, str, int, str]] = []
        self.presses: list[tuple[str, str]] = []
        self.checks: list[str] = []
        self.goto_calls: list[tuple[str, dict]] = []
        self.load_state_calls: list[tuple[str, dict]] = []
        self.page_waits: list[int] = []
        self.gate_state = {
            "unsupported": False,
            "captcha": False,
            "terms": False,
            "ready": True,
            "projectApiKeyRequired": False,
        }
        self.login_blocker = None
        self.email_stall_diagnostic = None
        self.choose_account_result = True

    async def goto(self, url: str, **kwargs) -> None:
        self.goto_calls.append((url, kwargs))
        self.url = url

    async def wait_for_load_state(self, state: str, **kwargs) -> None:
        self.load_state_calls.append((state, kwargs))

    async def wait_for_timeout(self, milliseconds: int) -> None:
        self.page_waits.append(milliseconds)

    async def evaluate(self, script: str, *args):
        if "__persistent_login_gate__" in script:
            return dict(self.gate_state)
        if "__persistent_login_blocker__" in script:
            return self.login_blocker
        if "__persistent_login_email_stall_diagnostic__" in script:
            return self.email_stall_diagnostic
        if "__persistent_login_choose_account__" in script:
            return self.choose_account_result
        return None

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def on_locator_action(self, selector: str) -> None:
        if "checkbox" in selector or "I agree" in selector or "Continue" in selector:
            self.gate_state["terms"] = False
            self.gate_state["ready"] = True


class _OrderedTerminalLocator:
    def __init__(self, page, role: str) -> None:
        self._page = page
        self._role = role

    @property
    def first(self):
        return self

    async def wait_for(self, **_kwargs) -> None:
        return None

    async def is_visible(self) -> bool:
        return True

    async def click(self) -> None:
        self._page.events.append(f"{self._role}-click")

    async def fill(self, value: str) -> None:
        self._page.events.append(("fill", value))

    async def press_sequentially(self, value: str, *, delay: int) -> None:
        self._page.events.append(("press_sequentially", value, delay))

    async def type(self, value: str, *, delay: int) -> None:
        self._page.events.append(("type", value, delay))

    async def press(self, key: str) -> None:
        self._page.events.append(("press", key))


class _OrderedTerminalKeyboard:
    def __init__(self, page) -> None:
        self._page = page

    async def press(self, key: str) -> None:
        self._page.events.append(("page-press", key))


class _OrderedTerminalPage:
    def __init__(self, settle_wait: asyncio.Event | None = None) -> None:
        self.url = "about:blank"
        self.events = []
        self.settle_wait = settle_wait
        self.settle_started = asyncio.Event()
        self.settle_cancelled = False
        self.input = _OrderedTerminalLocator(self, "input")
        self.submit = _OrderedTerminalLocator(self, "submit")
        self.keyboard = _OrderedTerminalKeyboard(self)

    def locator(self, selector: str) -> _OrderedTerminalLocator:
        if selector == "#identifierId" or selector.startswith("input"):
            return self.input
        return self.submit

    async def goto(self, url: str, **_kwargs) -> None:
        self.url = url

    async def wait_for_timeout(self, milliseconds: int) -> None:
        if milliseconds == 2_500:
            self.events.append(("hydrate", milliseconds))
            return
        self.events.append(("settle", milliseconds))
        self.settle_started.set()
        if self.settle_wait is not None:
            try:
                await self.settle_wait.wait()
            except asyncio.CancelledError:
                self.settle_cancelled = True
                raise


class _FakeContext:
    def __init__(
        self,
        page: _FakePage,
        observed_email: str,
        *,
        fail_storage_state: bool = False,
    ) -> None:
        self.pages = [page]
        self.request = _FakeRequest(observed_email)
        self.identity_page = _FakeIdentityPage(self.request._response)
        self.closed = False
        self.added_cookies = []
        self.clear_cookies_calls = 0
        self.storage_state_calls = 0
        self._fail_storage_state = fail_storage_state

    async def new_page(self) -> _FakePage:
        return self.identity_page

    async def storage_state(self) -> dict:
        self.storage_state_calls += 1
        if self._fail_storage_state:
            raise RuntimeError("secret-bearing browser error")
        return {"cookies": [{"name": "secret-cookie"}], "origins": []}

    async def add_cookies(self, cookies) -> None:
        self.added_cookies.extend(cookies)

    async def cookies(self, _urls=None):
        return list(self.added_cookies)

    async def clear_cookies(self) -> None:
        self.clear_cookies_calls += 1
        self.added_cookies.clear()

    async def close(self) -> None:
        self.closed = True


class _HangingStagePage(_FakePage):
    def __init__(
        self,
        stage: str,
        stage_entered: asyncio.Event,
        never_released: asyncio.Event,
    ) -> None:
        super().__init__()
        self._stage = stage
        self._stage_entered = stage_entered
        self._never_released = never_released

    async def goto(self, url: str, **kwargs) -> None:
        should_hang = (
            self._stage == "google_login" and "accounts.google.com" in url
        ) or (
            self._stage == "aistudio_entry" and "aistudio.google.com" in url
        )
        if should_hang:
            self._stage_entered.set()
            await self._never_released.wait()
        await super().goto(url, **kwargs)


class _HangingStageContext(_FakeContext):
    def __init__(
        self,
        page: _FakePage,
        stage: str,
        stage_entered: asyncio.Event,
        never_released: asyncio.Event,
    ) -> None:
        super().__init__(page, "expected@example.test")
        self._stage = stage
        self._stage_entered = stage_entered
        self._never_released = never_released
        self.close_calls = 0
        self._seed_identity_hung = False

    async def _hang(self) -> None:
        self._stage_entered.set()
        await self._never_released.wait()

    async def add_cookies(self, cookies) -> None:
        if self._stage == "auth_seed":
            await self._hang()
        await super().add_cookies(cookies)

    async def new_page(self) -> _FakePage:
        if (
            self._stage == "auth_seed_identity_probe"
            and not self._seed_identity_hung
        ):
            self._seed_identity_hung = True
            await self._hang()
        elif self._stage == "identity_probe":
            await self._hang()
        return await super().new_page()

    async def storage_state(self) -> dict:
        if self._stage == "storage_export":
            await self._hang()
        return await super().storage_state()

    async def close(self) -> None:
        self.close_calls += 1
        await super().close()


class _FakeLoginHelper:
    def __init__(self, steps: list[TerminalLoginStep] | None = None) -> None:
        self.steps = list(steps or [])
        self.submissions: list[tuple[str, str]] = []
        self.selections: list[str] = []
        self.switches = 0

    def _build_login_url(self, *, ui_locale=None) -> str:
        return "https://accounts.google.com/ServiceLogin"

    async def _detect_terminal_step(self, page):
        if self.steps:
            return self.steps.pop(0)
        page.url = "https://myaccount.google.com/"
        return None

    async def _submit_terminal_value(self, page, step, value: str) -> bool:
        self.submissions.append((step.kind, value))
        return True

    async def _wait_for_step_transition(self, page, signature, *, timeout) -> bool:
        return True

    async def _choose_selection_from_terminal(self, page, value: str) -> bool:
        self.selections.append(value)
        return True

    async def _switch_login_method(self, page) -> bool:
        self.switches += 1
        return True


class _CountingLoginHelper(_FakeLoginHelper):
    def __init__(self) -> None:
        super().__init__()
        self.detection_calls = 0

    async def _detect_terminal_step(self, page):
        self.detection_calls += 1
        return await super()._detect_terminal_step(page)


def _run_login(
    monkeypatch,
    tmp_path: Path,
    *,
    helper: _FakeLoginHelper,
    page: _FakePage | None = None,
    expected_email: str = "expected@example.test",
    observed_email: str | None = None,
    credentials: LoginCredentials | None = None,
    fail_storage_state: bool = False,
    bootstrap_cookies=None,
):
    page = page or _FakePage()
    context = _FakeContext(
        page,
        observed_email or expected_email,
        fail_storage_state=fail_storage_state,
    )

    async def fake_launch(*args, **kwargs):
        return context

    async def fake_maximize(*args, **kwargs):
        return None

    monkeypatch.setattr(persistent_module, "async_launch_persistent_context", fake_launch)
    monkeypatch.setattr(persistent_module, "async_maximize_page_window", fake_maximize)
    service = PersistentProfileLoginService(
        login_helper=helper,
        login_timeout=0.5,
        transition_timeout=0.01,
        poll_interval=0,
    )
    result = asyncio.run(
        service.login(
            tmp_path / "candidate-profile",
            credentials
            or LoginCredentials(
                email=expected_email,
                password="password-value",
            ),
            "stable-fingerprint-key",
            None,
            bootstrap_cookies=bootstrap_cookies,
        )
    )
    return result, context, page


def test_sensitive_dataclass_fields_are_hidden_from_repr():
    credentials = LoginCredentials(
        email="private@example.test",
        password="password-value",
        totp_secret="totp-value",
        recovery_email="recovery@example.test",
    )
    result = PersistentLoginResult(
        "completed",
        storage_state={"cookies": [{"value": "cookie-value"}]},
    )

    combined = repr(credentials) + repr(result)
    assert "private@example.test" not in combined
    assert "password-value" not in combined
    assert "totp-value" not in combined
    assert "recovery@example.test" not in combined
    assert "cookie-value" not in combined


def test_default_overall_and_cleanup_budget_is_well_under_fifteen_minutes():
    service = PersistentProfileLoginService()

    assert service._overall_timeout == 600.0
    assert service._transition_timeout == 45.0
    assert service._auth_seed_identity_timeout == 120.0
    assert service._overall_timeout + service._close_timeout == 630.0
    assert service._overall_timeout + service._close_timeout < 900.0


@pytest.mark.parametrize(
    ("stage", "timeout_option", "bootstrap_cookies", "expected_reason"),
    [
        (
            "browser_launch",
            "browser_launch_timeout",
            None,
            "browser_launch_timeout",
        ),
        (
            "auth_seed",
            "auth_seed_timeout",
            [{"name": "seed"}],
            "auth_seed_timeout",
        ),
        ("google_login", "google_login_timeout", None, "google_login_timeout"),
        (
            "aistudio_entry",
            "aistudio_entry_timeout",
            None,
            "aistudio_entry_timeout",
        ),
        ("identity_probe", "identity_timeout", None, "identity_probe_timeout"),
        ("storage_export", "storage_timeout", None, "storage_export_timeout"),
    ],
)
def test_each_major_stage_has_a_wall_clock_timeout_and_closes_once(
    monkeypatch,
    tmp_path,
    stage,
    timeout_option,
    bootstrap_cookies,
    expected_reason,
):
    async def scenario():
        stage_entered = asyncio.Event()
        never_released = asyncio.Event()
        page = _HangingStagePage(stage, stage_entered, never_released)
        context = _HangingStageContext(
            page,
            stage,
            stage_entered,
            never_released,
        )

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            if stage == "browser_launch":
                stage_entered.set()
                await never_released.wait()

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        timeout_options = {
            "browser_launch_timeout": 0.2,
            "auth_seed_timeout": 0.2,
            "auth_seed_identity_timeout": 0.2,
            "google_login_timeout": 0.2,
            "aistudio_entry_timeout": 0.2,
            "identity_timeout": 0.2,
            "storage_timeout": 0.2,
        }
        timeout_options[timeout_option] = 0.01
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            login_timeout=0.2,
            transition_timeout=0.01,
            poll_interval=0,
            close_timeout=0.1,
            overall_timeout=0.5,
            **timeout_options,
        )

        loop = asyncio.get_running_loop()
        started = loop.time()
        result = await asyncio.wait_for(
            service.login(
                tmp_path / stage,
                LoginCredentials(
                    email="expected@example.test",
                    password="password-value",
                ),
                "stable-fingerprint-key",
                None,
                bootstrap_cookies=bootstrap_cookies,
            ),
            timeout=0.5,
        )
        elapsed = loop.time() - started

        assert stage_entered.is_set()
        assert result == PersistentLoginResult("retryable", expected_reason)
        assert elapsed < 0.25
        assert context.closed is True
        assert context.close_calls == 1

    asyncio.run(scenario())


def test_overall_wall_clock_timeout_preempts_longer_stage_and_closes_once(
    monkeypatch,
    tmp_path,
):
    async def scenario():
        stage_entered = asyncio.Event()
        never_released = asyncio.Event()
        page = _HangingStagePage("google_login", stage_entered, never_released)
        context = _HangingStageContext(
            page,
            "google_login",
            stage_entered,
            never_released,
        )

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            login_timeout=1,
            poll_interval=0,
            close_timeout=0.1,
            overall_timeout=0.01,
            browser_launch_timeout=1,
            auth_seed_timeout=1,
            auth_seed_identity_timeout=1,
            google_login_timeout=1,
            aistudio_entry_timeout=1,
            identity_timeout=1,
            storage_timeout=1,
        )

        loop = asyncio.get_running_loop()
        started = loop.time()
        result = await asyncio.wait_for(
            service.login(
                tmp_path / "overall-timeout",
                LoginCredentials(
                    email="expected@example.test",
                    password="password-value",
                ),
                "stable-fingerprint-key",
                None,
            ),
            timeout=0.5,
        )
        elapsed = loop.time() - started

        assert stage_entered.is_set()
        assert result == PersistentLoginResult("retryable", "google_login_timeout")
        assert elapsed < 0.25
        assert context.closed is True
        assert context.close_calls == 1

    asyncio.run(scenario())


def test_hard_watchdog_closes_context_when_identity_await_swallows_cancellation(
    monkeypatch,
    tmp_path,
    caplog,
):
    async def scenario():
        started = asyncio.Event()
        never = asyncio.Event()
        release = asyncio.Event()
        swallowed_cancellations = 0

        class ClosingContext(_FakeContext):
            def __init__(self) -> None:
                super().__init__(_FakePage(), "expected@example.test")
                self.close_calls = 0

            async def close(self) -> None:
                self.close_calls += 1
                self.closed = True
                release.set()

        context = ClosingContext()

        async def fake_launch(*_args, **_kwargs):
            return context

        async def fake_maximize(*_args, **_kwargs):
            return None

        async def swallowing_identity(*_args, **_kwargs):
            nonlocal swallowed_cancellations
            started.set()
            while not release.is_set():
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    swallowed_cancellations += 1
            return PersistentLoginResult("completed")

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            poll_interval=0,
            close_timeout=0.05,
            overall_timeout=0.01,
            browser_launch_timeout=1,
            google_login_timeout=1,
            aistudio_entry_timeout=1,
            identity_timeout=1,
            storage_timeout=1,
        )
        service._verify_identity = swallowing_identity

        loop = asyncio.get_running_loop()
        before = loop.time()
        result = await service.login(
            tmp_path / "watchdog-identity",
            LoginCredentials(
                email="expected@example.test",
                password="SENSITIVE_WATCHDOG_PASSWORD",
            ),
            "stable-fingerprint-key",
            None,
        )
        elapsed = loop.time() - before
        await asyncio.sleep(0)

        assert started.is_set()
        assert result == PersistentLoginResult("retryable", "identity_probe_timeout")
        assert elapsed < 0.15
        assert swallowed_cancellations >= 1
        assert context.close_calls == 1
        assert context.closed is True
        assert "SENSITIVE_WATCHDOG_PASSWORD" not in caplog.text
        current = asyncio.current_task()
        assert all(task is current for task in asyncio.all_tasks())

    asyncio.run(scenario())


def test_hard_watchdog_boundedly_collects_launch_that_swallows_first_cancel(
    monkeypatch,
    tmp_path,
):
    async def scenario():
        started = asyncio.Event()
        never = asyncio.Event()
        cancellations = 0

        async def swallowing_launch(*_args, **_kwargs):
            nonlocal cancellations
            started.set()
            while True:
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    cancellations += 1
                    if cancellations >= 2:
                        raise

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            swallowing_launch,
        )
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            close_timeout=0.05,
            overall_timeout=0.01,
            browser_launch_timeout=1,
        )

        loop = asyncio.get_running_loop()
        before = loop.time()
        result = await service.login(
            tmp_path / "watchdog-launch",
            LoginCredentials(
                email="expected@example.test",
                password="SENSITIVE_WATCHDOG_PASSWORD",
            ),
            "stable-fingerprint-key",
            None,
        )
        elapsed = loop.time() - before
        await asyncio.sleep(0)

        assert started.is_set()
        assert result == PersistentLoginResult("retryable", "browser_launch_timeout")
        assert elapsed < 0.15
        assert cancellations >= 2
        current = asyncio.current_task()
        assert all(task is current for task in asyncio.all_tasks())

    asyncio.run(scenario())


def test_caller_cancellation_uses_watchdog_close_once_and_still_propagates(
    monkeypatch,
    tmp_path,
):
    async def scenario():
        started = asyncio.Event()
        never = asyncio.Event()
        release = asyncio.Event()

        class ClosingContext(_FakeContext):
            def __init__(self) -> None:
                super().__init__(_FakePage(), "expected@example.test")
                self.close_calls = 0

            async def close(self) -> None:
                self.close_calls += 1
                self.closed = True
                release.set()

        context = ClosingContext()

        async def fake_launch(*_args, **_kwargs):
            return context

        async def fake_maximize(*_args, **_kwargs):
            return None

        async def swallowing_identity(*_args, **_kwargs):
            started.set()
            while not release.is_set():
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    continue
            return PersistentLoginResult("completed")

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            poll_interval=0,
            close_timeout=0.05,
            overall_timeout=60,
        )
        service._verify_identity = swallowing_identity
        login_task = asyncio.create_task(
            service.login(
                tmp_path / "caller-cancel-watchdog",
                LoginCredentials(
                    email="expected@example.test",
                    password="SENSITIVE_WATCHDOG_PASSWORD",
                ),
                "stable-fingerprint-key",
                None,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        login_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(login_task, timeout=1)

        assert context.close_calls == 1
        assert context.closed is True
        await asyncio.sleep(0)
        current = asyncio.current_task()
        assert all(task is current for task in asyncio.all_tasks())

    asyncio.run(scenario())


def test_bootstrap_cookies_are_seeded_before_login_navigation(monkeypatch, tmp_path):
    cookie = {
        "name": "SID",
        "value": "SENSITIVE_BOOTSTRAP_COOKIE",
        "domain": ".google.com",
        "path": "/",
        "secure": True,
        "httpOnly": True,
        "sameSite": "None",
    }
    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        bootstrap_cookies=(cookie,),
    )

    assert result.status == "completed"
    assert context.added_cookies == [cookie]
    assert context.closed is True


def test_host_cookie_url_roundtrip_matches_browser_domain_path_projection():
    secret = "SENSITIVE_HOST_COOKIE_VALUE"

    class Context:
        async def cookies(self, urls):
            assert urls == ["https://accounts.google.com/"]
            return [
                {
                    "name": "__Host-seed",
                    "value": secret,
                    "domain": "accounts.google.com",
                    "path": "/",
                    "secure": True,
                }
            ]

    counts = asyncio.run(
        PersistentProfileLoginService._verify_seed_cookie_roundtrip(
            Context(),
            [
                {
                    "name": "__Host-seed",
                    "value": secret,
                    "url": "https://accounts.google.com/",
                    "secure": True,
                }
            ],
        )
    )

    assert counts == (1, 1, 0)


@pytest.mark.parametrize("readback_mode", ["partial", "unavailable"])
def test_seed_cookie_roundtrip_is_diagnostic_when_seed_identity_succeeds(
    monkeypatch,
    tmp_path,
    caplog,
    readback_mode,
):
    name = "SENSITIVE_COOKIE_NAME"
    value = "SENSITIVE_COOKIE_VALUE"

    class PartialSeedContext(_FakeContext):
        async def cookies(self, _urls=None):
            if readback_mode == "unavailable":
                raise RuntimeError("SENSITIVE_READBACK_ERROR")
            return [
                {
                    "name": "__Host-seed",
                    "value": value,
                    "domain": "accounts.google.com",
                    "path": "/signin/",
                    "secure": True,
                }
            ]

    async def scenario():
        page = _FakePage()
        context = PartialSeedContext(page, "expected@example.test")
        helper = _CountingLoginHelper()

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        caplog.set_level("INFO", logger="aistudio.persistent_login")
        service = PersistentProfileLoginService(login_helper=helper)

        result = await service.login(
            tmp_path / "seed-roundtrip-diagnostic",
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
            ),
            "stable-fingerprint-key",
            None,
            bootstrap_cookies=[
                {
                    "name": "__Host-seed",
                    "value": value,
                    "url": "https://accounts.google.com/signin/path",
                    "secure": True,
                },
                {
                    "name": name,
                    "value": value,
                    "domain": ".google.com",
                    "path": "/",
                    "partitionKey": "https://google.com",
                }
            ],
        )

        assert result.status == "completed"
        assert helper.detection_calls == 0
        assert context.storage_state_calls == 1
        assert context.clear_cookies_calls == 0
        assert len(context.added_cookies) == 2
        assert context.closed is True

    asyncio.run(scenario())
    expected_counts = (
        "submitted=2 visible=1 missing=1"
        if readback_mode == "partial"
        else "submitted=2 visible=0 missing=2"
    )
    assert expected_counts in caplog.text
    assert name not in caplog.text
    assert value not in caplog.text
    assert "SENSITIVE_READBACK_ERROR" not in caplog.text


def test_seed_cookie_cleanup_failure_is_static_and_stops_login(
    monkeypatch,
    tmp_path,
    caplog,
):
    class CleanupFailureContext(_FakeContext):
        async def cookies(self, _urls=None):
            return []

        async def clear_cookies(self) -> None:
            self.clear_cookies_calls += 1
            raise RuntimeError("SENSITIVE_COOKIE_CLEANUP_ERROR")

    async def scenario():
        context = CleanupFailureContext(_FakePage(), "expected@example.test")
        helper = _CountingLoginHelper()

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(login_helper=helper)

        async def retryable_seed_identity(
            context,
            email,
            *,
            allow_html_fallback=True,
        ):
            assert allow_html_fallback is True
            return PersistentLoginResult("retryable", "identity_unverified")

        service._verify_identity = retryable_seed_identity
        result = await service.login(
            tmp_path / "seed-cleanup-failed",
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
            ),
            "stable-fingerprint-key",
            None,
            bootstrap_cookies=[_SEED_COOKIE],
        )

        assert result == PersistentLoginResult(
            "retryable",
            "auth_seed_cleanup_failed",
        )
        assert helper.detection_calls == 0
        assert context.storage_state_calls == 0
        assert context.clear_cookies_calls == 1
        assert context.closed is True

    asyncio.run(scenario())
    assert "SENSITIVE_COOKIE_CLEANUP_ERROR" not in caplog.text


def test_seed_identity_timeout_falls_back_to_complete_direct_login(
    monkeypatch,
    tmp_path,
):
    class PartialTimeoutContext(_HangingStageContext):
        async def cookies(self, _urls=None):
            return [dict(self.added_cookies[0])]

    async def scenario():
        stage_entered = asyncio.Event()
        never_released = asyncio.Event()
        page = _HangingStagePage(
            "auth_seed_identity_probe",
            stage_entered,
            never_released,
        )
        context = PartialTimeoutContext(
            page,
            "auth_seed_identity_probe",
            stage_entered,
            never_released,
        )
        helper = _CountingLoginHelper()

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=helper,
            poll_interval=0,
            close_timeout=0.1,
            overall_timeout=0.5,
            auth_seed_identity_timeout=0.01,
            google_login_timeout=0.2,
            aistudio_entry_timeout=0.2,
            identity_timeout=0.2,
            storage_timeout=0.2,
        )

        result = await asyncio.wait_for(
            service.login(
                tmp_path / "seed-timeout-fallback",
                LoginCredentials(
                    email="expected@example.test",
                    password="password-value",
                ),
                "stable-fingerprint-key",
                None,
                bootstrap_cookies=[
                    _SEED_COOKIE,
                    {
                        "name": "noncritical",
                        "value": "SENSITIVE_NONCRITICAL_COOKIE",
                        "domain": ".google.com",
                        "path": "/non-root",
                    },
                ],
            ),
            timeout=0.5,
        )

        assert stage_entered.is_set()
        assert result.status == "completed"
        assert helper.detection_calls == 1
        assert context.storage_state_calls == 1
        assert context.clear_cookies_calls == 1
        assert context.added_cookies == []
        assert context.close_calls == 1
        assert context.closed is True

    asyncio.run(scenario())


def test_seed_identity_retryable_outcome_falls_back_to_direct_login(
    monkeypatch,
    tmp_path,
):
    async def scenario():
        context = _HangingStageContext(
            _FakePage(),
            "none",
            asyncio.Event(),
            asyncio.Event(),
        )
        helper = _CountingLoginHelper()

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=helper,
            poll_interval=0,
        )
        identity_calls = 0

        async def fake_verify_identity(context, email, *, allow_html_fallback=True):
            nonlocal identity_calls
            identity_calls += 1
            if identity_calls == 1:
                assert allow_html_fallback is True
                return PersistentLoginResult("retryable", "identity_unverified")
            assert allow_html_fallback is True
            return PersistentLoginResult("completed")

        service._verify_identity = fake_verify_identity
        result = await service.login(
            tmp_path / "seed-retryable-fallback",
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
            ),
            "stable-fingerprint-key",
            None,
            bootstrap_cookies=[_SEED_COOKIE],
        )

        assert result.status == "completed"
        assert identity_calls == 2
        assert helper.detection_calls == 1
        assert context.storage_state_calls == 1
        assert context.clear_cookies_calls == 1
        assert context.added_cookies == []
        assert context.close_calls == 1

    asyncio.run(scenario())


def test_seed_identity_mismatch_is_hard_failure_without_direct_login(
    monkeypatch,
    tmp_path,
):
    async def scenario():
        context = _HangingStageContext(
            _FakePage(),
            "none",
            asyncio.Event(),
            asyncio.Event(),
        )
        helper = _CountingLoginHelper()

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=helper,
            poll_interval=0,
        )
        identity_calls = 0

        async def fake_verify_identity(context, email, *, allow_html_fallback=True):
            nonlocal identity_calls
            identity_calls += 1
            assert allow_html_fallback is True
            return PersistentLoginResult("failed", "identity_mismatch")

        service._verify_identity = fake_verify_identity
        result = await service.login(
            tmp_path / "seed-hard-mismatch",
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
            ),
            "stable-fingerprint-key",
            None,
            bootstrap_cookies=[_SEED_COOKIE],
        )

        assert result == PersistentLoginResult("failed", "identity_mismatch")
        assert identity_calls == 1
        assert helper.detection_calls == 0
        assert context.storage_state_calls == 0
        assert context.clear_cookies_calls == 0
        assert context.added_cookies == [_SEED_COOKIE]
        assert context.close_calls == 1

    asyncio.run(scenario())


def test_bootstrap_cookie_injection_failure_still_terminates_retryably(
    monkeypatch,
    tmp_path,
):
    class FailingSeedContext(_HangingStageContext):
        async def add_cookies(self, cookies) -> None:
            raise RuntimeError("secret-bearing-cookie-error")

    async def scenario():
        context = FailingSeedContext(
            _FakePage(),
            "none",
            asyncio.Event(),
            asyncio.Event(),
        )
        helper = _CountingLoginHelper()

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=helper,
            poll_interval=0,
        )
        result = await service.login(
            tmp_path / "seed-injection-failed",
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
            ),
            "stable-fingerprint-key",
            None,
            bootstrap_cookies=[_SEED_COOKIE],
        )

        assert result == PersistentLoginResult("retryable", "auth_seed_failed")
        assert helper.detection_calls == 0
        assert context.storage_state_calls == 0
        assert context.close_calls == 1

    asyncio.run(scenario())


def test_automates_authenticator_selection_and_totp(monkeypatch, tmp_path):
    helper = _FakeLoginHelper(
        [
            TerminalLoginStep(
                kind="selection",
                prompt="choose",
                options=["Google Authenticator", "Confirm recovery email"],
                phase="selection",
            ),
            TerminalLoginStep(kind="otp", prompt="code", phase="totp"),
        ]
    )

    class _FakeTotp:
        def __init__(self, secret: str) -> None:
            assert secret == "ABCDEF"

        def now(self) -> str:
            return "123456"

    monkeypatch.setattr(persistent_module.pyotp, "TOTP", _FakeTotp)
    result, context, page = _run_login(
        monkeypatch,
        tmp_path,
        helper=helper,
        credentials=LoginCredentials(
            email="expected@example.test",
            password="password-value",
            totp_secret="ABC DEF",
            recovery_email="recovery@example.test",
        ),
    )

    assert result.status == "completed"
    assert helper.selections == ["1"]
    assert page.fills == [("input[autocomplete='one-time-code']", "")]
    assert page.typed == [
        (
            "input[autocomplete='one-time-code']",
            "123456",
            70,
            "sequential",
        )
    ]
    assert context.closed is True


@pytest.mark.parametrize("method", ["recovery", "totp"])
def test_portuguese_device_prompt_switches_to_authorized_method(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    class PortugueseChallengeHelper(LoginService):
        def __init__(self) -> None:
            super().__init__()
            if method == "recovery":
                option = "Confirmar e-mail de recuperação"
                terminal = TerminalLoginStep(
                    kind="recovery_email",
                    prompt="recovery",
                    phase="kpe",
                )
            else:
                option = "Google Authenticator"
                terminal = TerminalLoginStep(
                    kind="otp",
                    prompt="code",
                    phase="totp",
                )
            self.steps = [
                TerminalLoginStep(
                    kind="manual",
                    prompt="Confirme no seu dispositivo",
                    phase="dp",
                ),
                TerminalLoginStep(
                    kind="selection",
                    prompt="Escolha uma opção",
                    options=["Usar uma chave de acesso", option],
                    phase="selection",
                ),
                terminal,
            ]
            self.selections = []

        async def _detect_terminal_step(self, page):
            if self.steps:
                return self.steps.pop(0)
            page.url = "https://myaccount.google.com/"
            return None

        async def _wait_for_step_transition(
            self,
            page,
            previous_signature,
            *,
            timeout=6.0,
        ) -> bool:
            return True

        async def _choose_selection_from_terminal(
            self,
            page,
            raw_value: str,
        ) -> bool:
            self.selections.append(raw_value)
            return True

    class FakeTotp:
        def __init__(self, secret: str) -> None:
            assert secret == "ABCDEF"

        def now(self) -> str:
            return "654321"

    monkeypatch.setattr(persistent_module.pyotp, "TOTP", FakeTotp)
    helper = PortugueseChallengeHelper()
    page = _FakePage()
    page.visible_tokens.add("Tentar de outra forma")
    credentials = LoginCredentials(
        email="expected@example.test",
        password="password-value",
        recovery_email=("recovery@example.test" if method == "recovery" else None),
        totp_secret=("ABC DEF" if method == "totp" else None),
        ui_locale="pt-BR",
    )

    result = asyncio.run(
        PersistentProfileLoginService(
            login_helper=helper,
            poll_interval=0,
        )._drive_google_login(page, credentials)
    )

    assert result == PersistentLoginResult("completed")
    assert helper.selections == ["2"]
    assert any("Tentar de outra forma" in selector for selector in page.clicks)
    if method == "recovery":
        assert any(
            value == "recovery@example.test"
            for _selector, value, _delay, _api in page.typed
        )
    else:
        assert any(
            value == "654321"
            for _selector, value, _delay, _api in page.typed
        )


def test_portuguese_recovery_fallback_selector_is_authorized() -> None:
    async def scenario() -> None:
        helper = _FakeLoginHelper()
        page = _FakePage()
        page.visible_tokens = {"e-mail de recuperação"}
        selected = await PersistentProfileLoginService(
            login_helper=helper,
        )._choose_verification_method(
            page,
            TerminalLoginStep(
                kind="selection",
                prompt="choose",
                options=["Usar uma chave de acesso"],
                phase="selection",
            ),
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
                recovery_email="recovery@example.test",
            ),
        )

        assert selected is True
        assert any("e-mail de recuperação" in selector for selector in page.clicks)

    asyncio.run(scenario())


def test_real_no_alternative_device_prompt_remains_manual_attention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        page = _FakePage()
        result = await PersistentProfileLoginService(
            login_helper=LoginService(),
        )._apply_login_step(
            page,
            TerminalLoginStep(
                kind="manual",
                prompt="Confirme no seu dispositivo",
                phase="dp",
            ),
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
                recovery_email="recovery@example.test",
                totp_secret="ABCDEF",
            ),
        )

        assert result == PersistentLoginResult(
            "manual_attention",
            "manual_challenge",
        )

    monkeypatch.setattr(
        login_service_module,
        "_VISIBLE_LOCATOR_TOTAL_TIMEOUT",
        0.0,
    )
    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        (
            TerminalLoginStep(kind="otp", prompt="sms code", phase="ootp"),
            PersistentLoginResult("manual_attention", "one_time_code_required"),
        ),
        (
            TerminalLoginStep(kind="phone", prompt="phone code", phase="sms"),
            PersistentLoginResult("manual_attention", "phone_verification"),
        ),
    ],
)
def test_ootp_and_phone_challenges_never_receive_totp(
    step: TerminalLoginStep,
    expected: PersistentLoginResult,
) -> None:
    async def scenario() -> None:
        service = PersistentProfileLoginService(login_helper=_FakeLoginHelper())

        def forbidden_totp(_secret):
            raise AssertionError("OOTP/SMS must never receive a TOTP value")

        async def forbidden_submit(_page, _step, _value):
            raise AssertionError("OOTP/SMS must remain a manual hard stop")

        service._generate_totp = forbidden_totp
        service._submit_terminal_value = forbidden_submit
        result = await service._apply_login_step(
            _FakePage(),
            step,
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
                totp_secret="ABCDEF",
            ),
        )

        assert result == expected

    asyncio.run(scenario())


def test_authenticator_fallback_supports_google_role_link_rows(monkeypatch, tmp_path):
    helper = _FakeLoginHelper(
        [
            TerminalLoginStep(
                kind="selection",
                prompt="choose",
                options=["A long unrelated challenge option"],
                phase="selection",
            )
        ]
    )
    page = _FakePage()
    page.visible_tokens = {"role='link']:has-text('Authenticator"}

    result, context, page = _run_login(
        monkeypatch,
        tmp_path,
        helper=helper,
        page=page,
        credentials=LoginCredentials(
            email="expected@example.test",
            password="password-value",
            totp_secret="ABCDEF",
        ),
    )

    assert result.status == "completed"
    assert any("role='link'" in selector for selector in page.clicks)
    assert context.closed is True


def test_find_visible_locator_skips_hidden_first_and_returns_visible_second():
    class Locator:
        def __init__(self, selector: str, visible: bool) -> None:
            self.selector = selector
            self.visible = visible
            self.wait_calls = 0
            self.visibility_calls = 0

        @property
        def first(self):
            return self

        async def wait_for(self, **kwargs) -> None:
            assert kwargs == {"state": "visible", "timeout": 1_000}
            self.wait_calls += 1

        async def is_visible(self) -> bool:
            self.visibility_calls += 1
            return self.visible

    class Page:
        def __init__(self) -> None:
            self.requested = []
            self.locators = {
                "input[type='hidden']": Locator("input[type='hidden']", False),
                "input[type='text']": Locator("input[type='text']", True),
                "input.fallback": Locator("input.fallback", True),
            }

        def locator(self, selector: str) -> Locator:
            self.requested.append(selector)
            return self.locators[selector]

    async def scenario() -> None:
        page = Page()
        service = PersistentProfileLoginService()
        locator = await service._find_visible_locator(
            page,
            [
                "input[type='hidden']",
                "input[type='text']",
                "input.fallback",
            ],
        )

        assert locator is page.locators["input[type='text']"]
        assert page.requested == ["input[type='hidden']", "input[type='text']"]
        assert page.locators["input[type='hidden']"].visibility_calls == 1
        assert page.locators["input[type='text']"].visibility_calls == 1
        assert page.locators["input.fallback"].wait_calls == 0

    asyncio.run(scenario())


def test_find_visible_locator_returns_none_after_every_selector_is_hidden():
    class HiddenLocator:
        def __init__(self) -> None:
            self.wait_calls = 0
            self.visibility_calls = 0

        @property
        def first(self):
            return self

        async def wait_for(self, **_kwargs) -> None:
            self.wait_calls += 1

        async def is_visible(self) -> bool:
            self.visibility_calls += 1
            return False

    class Page:
        def __init__(self) -> None:
            self.requested = []
            self.locators = {
                "first": HiddenLocator(),
                "second": HiddenLocator(),
                "third": HiddenLocator(),
            }

        def locator(self, selector: str) -> HiddenLocator:
            self.requested.append(selector)
            return self.locators[selector]

    async def scenario() -> None:
        page = Page()
        service = PersistentProfileLoginService()
        locator = await service._find_visible_locator(
            page,
            ["first", "second", "third"],
        )

        assert locator is None
        assert page.requested == ["first", "second", "third"]
        assert all(item.wait_calls == 1 for item in page.locators.values())
        assert all(item.visibility_calls == 1 for item in page.locators.values())

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kind", "phase", "expected_code"),
    [
        ("email", "identifier", "login_email_form_unavailable"),
        ("password", "pwd", "login_password_form_unavailable"),
        ("otp", "totp", "login_otp_form_unavailable"),
    ],
)
def test_submit_false_emits_only_fixed_kind_form_unavailable_code(
    kind: str,
    phase: str,
    expected_code: str,
) -> None:
    async def scenario() -> None:
        service = PersistentProfileLoginService()
        service._generate_totp = lambda _secret: "SENSITIVE_TOTP_VALUE"

        async def unavailable_form(_page, _step, value: str) -> bool:
            assert value
            return False

        service._submit_terminal_value = unavailable_form
        result = await service._apply_login_step(
            _FakePage(),
            TerminalLoginStep(
                kind=kind,
                prompt="SENSITIVE_DOM_PROMPT",
                phase=phase,
            ),
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD_VALUE",
                totp_secret="SENSITIVE_TOTP_SECRET",
            ),
        )

        assert result == PersistentLoginResult("retryable", expected_code)
        rendered = repr(result)
        for secret in (
            "SENSITIVE_DOM_PROMPT",
            "SENSITIVE_ACCOUNT",
            "SENSITIVE_PASSWORD_VALUE",
            "SENSITIVE_TOTP_VALUE",
            "SENSITIVE_TOTP_SECRET",
        ):
            assert secret not in rendered

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("ui_locale", "expected_url"),
    [
        (None, "https://accounts.google.com/signin"),
        ("pt-BR", "https://accounts.google.com/signin?hl=pt-BR"),
    ],
)
def test_direct_login_uses_plain_signin_then_bounded_hydration(
    ui_locale: str | None,
    expected_url: str,
) -> None:
    class OrderedNavigationPage(_FakePage):
        def __init__(self) -> None:
            super().__init__()
            self.navigation_events = []

        async def goto(self, url: str, **kwargs) -> None:
            self.navigation_events.append(("goto", url, kwargs))
            await super().goto(url, **kwargs)

        async def wait_for_load_state(self, state: str, **kwargs) -> None:
            self.navigation_events.append(("load", state, kwargs))
            await super().wait_for_load_state(state, **kwargs)

        async def wait_for_timeout(self, milliseconds: int) -> None:
            self.navigation_events.append(("wait", milliseconds))
            await super().wait_for_timeout(milliseconds)

    async def scenario() -> None:
        page = OrderedNavigationPage()
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            poll_interval=0,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
                ui_locale=ui_locale,
            ),
        )

        assert result == PersistentLoginResult("completed")
        assert page.navigation_events[:3] == [
            (
                "goto",
                expected_url,
                {"wait_until": "commit", "timeout": 60_000},
            ),
            (
                "load",
                "domcontentloaded",
                {"timeout": 30_000},
            ),
            ("wait", 2_500),
        ]
        assert "ServiceLogin" not in expected_url
        assert "continue=" not in expected_url

    asyncio.run(scenario())


def test_login_hydration_supports_positional_only_load_state_fake() -> None:
    class PositionalLoadPage(_FakePage):
        async def wait_for_load_state(self, state: str) -> None:
            self.load_state_calls.append((state, {}))

    async def scenario() -> None:
        page = PositionalLoadPage()
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            poll_interval=0,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult("completed")
        assert page.load_state_calls == [("domcontentloaded", {})]
        assert page.page_waits[0] == 2_500

    asyncio.run(scenario())


def test_login_domcontentloaded_timeout_is_static_and_cancels_wait(
    monkeypatch,
) -> None:
    class HangingLoadPage(_FakePage):
        def __init__(self) -> None:
            super().__init__()
            self.load_started = asyncio.Event()
            self.load_cancelled = False
            self.never = asyncio.Event()

        async def wait_for_load_state(self, _state: str, **_kwargs) -> None:
            self.load_started.set()
            try:
                await self.never.wait()
            except asyncio.CancelledError:
                self.load_cancelled = True
                raise

    async def scenario() -> None:
        page = HangingLoadPage()
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            poll_interval=0,
        )
        monkeypatch.setattr(
            persistent_module,
            "_LOGIN_DOMCONTENTLOADED_WALL_TIMEOUT",
            0.01,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult(
            "retryable",
            "login_navigation_timeout",
        )
        assert page.load_started.is_set()
        assert page.load_cancelled is True
        assert page.page_waits == []
        rendered = repr(result)
        assert "SENSITIVE_ACCOUNT" not in rendered
        assert "SENSITIVE_PASSWORD" not in rendered

    asyncio.run(scenario())


def test_caller_cancellation_during_login_hydration_propagates() -> None:
    class HangingLoadPage(_FakePage):
        def __init__(self) -> None:
            super().__init__()
            self.load_started = asyncio.Event()
            self.load_cancelled = False
            self.never = asyncio.Event()

        async def wait_for_load_state(self, _state: str, **_kwargs) -> None:
            self.load_started.set()
            try:
                await self.never.wait()
            except asyncio.CancelledError:
                self.load_cancelled = True
                raise

    async def scenario() -> None:
        page = HangingLoadPage()
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            poll_interval=0,
        )
        task = asyncio.create_task(
            service._drive_google_login(
                page,
                LoginCredentials(
                    email="SENSITIVE_ACCOUNT@example.test",
                    password="SENSITIVE_PASSWORD",
                ),
            )
        )
        await asyncio.wait_for(page.load_started.wait(), timeout=1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert page.load_cancelled is True
        assert page.page_waits == []

    asyncio.run(scenario())


def test_terminal_submit_clears_types_enters_then_settles() -> None:
    async def scenario() -> None:
        page = _OrderedTerminalPage()
        service = PersistentProfileLoginService()

        applied = await service._submit_terminal_value(
            page,
            TerminalLoginStep(
                kind="email",
                prompt="SENSITIVE_DOM_PROMPT",
                phase="identifier",
            ),
            "SENSITIVE_EMAIL_VALUE",
        )

        assert applied is True
        assert page.events == [
            "input-click",
            ("fill", ""),
            ("press_sequentially", "SENSITIVE_EMAIL_VALUE", 70),
            ("page-press", "Enter"),
            ("settle", 4_500),
        ]

    asyncio.run(scenario())


def test_terminal_submit_supports_identifier_id_only_email_form() -> None:
    async def scenario() -> None:
        page = _FakePage()
        page.visible_tokens = {"#identifierId"}
        service = PersistentProfileLoginService()

        applied = await service._submit_terminal_value(
            page,
            TerminalLoginStep(kind="email", prompt="email", phase="identifier"),
            "SENSITIVE_EMAIL_VALUE",
        )

        assert applied is True
        assert page.clicks == ["#identifierId"]
        assert page.fills == [("#identifierId", "")]
        assert page.typed == [
            ("#identifierId", "SENSITIVE_EMAIL_VALUE", 70, "sequential")
        ]
        # This compatibility fake has no page keyboard API, so the locator
        # fallback remains supported.
        assert page.presses == [("#identifierId", "Enter")]

    asyncio.run(scenario())


def test_terminal_submit_uses_page_keyboard_to_advance_email_form() -> None:
    class TransitionKeyboard:
        def __init__(self, page) -> None:
            self.page = page

        async def press(self, key: str) -> None:
            self.page.page_presses.append(key)
            self.page.email_advanced = True

    class TransitionPage(_FakePage):
        def __init__(self) -> None:
            super().__init__()
            self.visible_tokens = {"#identifierId"}
            self.email_advanced = False
            self.page_presses: list[str] = []
            self.keyboard = TransitionKeyboard(self)

    class TransitionHelper(_FakeLoginHelper):
        async def _detect_terminal_step(self, page):
            if page.email_advanced:
                page.url = "https://myaccount.google.com/"
                return None
            return TerminalLoginStep(
                kind="email",
                prompt="email",
                phase="identifier",
            )

        async def _wait_for_step_transition(self, page, signature, *, timeout) -> bool:
            return page.email_advanced

    async def scenario() -> None:
        page = TransitionPage()
        service = PersistentProfileLoginService(
            login_helper=TransitionHelper(),
            login_timeout=0.5,
            poll_interval=0,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult("completed")
        assert page.page_presses == ["Enter"]
        assert page.presses == []
        assert page.email_advanced is True

    asyncio.run(scenario())


def test_terminal_submit_falls_back_to_next_when_page_keyboard_press_fails() -> None:
    class FailingKeyboard:
        def __init__(self, page) -> None:
            self.page = page

        async def press(self, key: str) -> None:
            self.page.events.append(("page-press", key))
            raise RuntimeError("keyboard unavailable")

    async def scenario() -> None:
        page = _OrderedTerminalPage()
        page.keyboard = FailingKeyboard(page)
        service = PersistentProfileLoginService()

        applied = await service._submit_terminal_value(
            page,
            TerminalLoginStep(kind="email", prompt="email", phase="identifier"),
            "SENSITIVE_EMAIL_VALUE",
        )

        assert applied is True
        assert page.events == [
            "input-click",
            ("fill", ""),
            ("press_sequentially", "SENSITIVE_EMAIL_VALUE", 70),
            ("page-press", "Enter"),
            "submit-click",
            ("settle", 4_500),
        ]
        assert ("press", "Enter") not in page.events

    asyncio.run(scenario())


def test_email_transition_timeout_clicks_identifier_next_once_then_rechecks() -> None:
    class RetryHelper(_FakeLoginHelper):
        def __init__(self) -> None:
            super().__init__(
                [TerminalLoginStep(kind="email", prompt="email", phase="identifier")]
            )
            self.transition_calls: list[tuple[str, float]] = []

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            self.transition_calls.append((signature, timeout))
            return len(self.transition_calls) == 2

    async def scenario() -> None:
        page = _OrderedTerminalPage()
        helper = RetryHelper()
        service = PersistentProfileLoginService(
            login_helper=helper,
            login_timeout=1,
            transition_timeout=0.02,
            poll_interval=0,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult("completed")
        assert helper.transition_calls == [
            ("identifier|email|", 0.02),
            ("identifier|email|", 0.02),
        ]
        assert page.events.count("submit-click") == 1
        assert page.events.count(("page-press", "Enter")) == 1
        assert page.events.index(("page-press", "Enter")) < page.events.index(
            "submit-click"
        )

    asyncio.run(scenario())


def test_email_transition_retry_stalls_after_one_explicit_click() -> None:
    class StalledRetryHelper(_FakeLoginHelper):
        def __init__(self) -> None:
            super().__init__(
                [TerminalLoginStep(kind="email", prompt="email", phase="identifier")]
            )
            self.transition_calls = 0

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            self.transition_calls += 1
            return False

    async def scenario() -> None:
        page = _OrderedTerminalPage()
        helper = StalledRetryHelper()
        service = PersistentProfileLoginService(
            login_helper=helper,
            login_timeout=1,
            transition_timeout=0.02,
            poll_interval=0,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult("retryable", "login_email_stalled")
        assert helper.transition_calls == 2
        assert page.events.count("submit-click") == 1
        assert page.events.count(("page-press", "Enter")) == 1

    asyncio.run(scenario())


def test_transition_retry_does_not_click_next_for_non_email_step() -> None:
    class PasswordStalledHelper(_FakeLoginHelper):
        def __init__(self) -> None:
            super().__init__(
                [TerminalLoginStep(kind="password", prompt="password", phase="pwd")]
            )
            self.transition_calls = 0

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            self.transition_calls += 1
            return False

    async def scenario() -> None:
        page = _OrderedTerminalPage()
        helper = PasswordStalledHelper()
        service = PersistentProfileLoginService(
            login_helper=helper,
            login_timeout=1,
            transition_timeout=0.02,
            poll_interval=0,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult(
            "retryable",
            "login_password_stalled",
        )
        assert helper.transition_calls == 1
        assert "submit-click" not in page.events

    asyncio.run(scenario())


def test_email_transition_blocker_prevents_explicit_next_retry() -> None:
    class EmailStalledHelper(_FakeLoginHelper):
        def __init__(self) -> None:
            super().__init__(
                [TerminalLoginStep(kind="email", prompt="email", phase="identifier")]
            )

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            return False

    async def scenario() -> None:
        page = _FakePage()
        page.login_blocker = "credentials_rejected"
        service = PersistentProfileLoginService(
            login_helper=EmailStalledHelper(),
            login_timeout=1,
            transition_timeout=0.02,
            poll_interval=0,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult("failed", "credentials_rejected")
        assert not any("identifierNext" in selector for selector in page.clicks)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        (
            "password_successor_visible",
            PersistentLoginResult("retryable", "login_password_successor_visible"),
        ),
        (
            "account_not_found",
            PersistentLoginResult("failed", "account_not_found"),
        ),
        ("signin_failed", PersistentLoginResult("failed", "signin_failed")),
        ("captcha", PersistentLoginResult("manual_attention", "captcha")),
        (
            "next_disabled",
            PersistentLoginResult("retryable", "login_email_next_disabled"),
        ),
        (
            "email_value_missing",
            PersistentLoginResult("retryable", "login_email_value_missing"),
        ),
    ],
)
def test_email_stall_diagnostic_maps_only_boolean_flags(
    flag: str,
    expected: PersistentLoginResult,
) -> None:
    async def scenario() -> None:
        payload = {
            key: key == flag
            for key in persistent_module._EMAIL_STALL_DIAGNOSTIC_KEYS
        }

        class DiagnosticPage:
            async def evaluate(self, script: str):
                assert "__persistent_login_email_stall_diagnostic__" in script
                return payload

        result = await PersistentProfileLoginService()._diagnose_email_stall(
            DiagnosticPage()
        )

        assert result == expected
        assert payload == {}

    asyncio.run(scenario())


def test_email_stall_diagnostic_unknown_or_malformed_payload_stays_generic() -> None:
    async def scenario() -> None:
        payload = {
            "password_successor_visible": "SENSITIVE_NOT_A_BOOLEAN",
            "raw_dom_text": "SENSITIVE_DOM_TEXT",
            "url": "https://accounts.google.com/SENSITIVE_URL",
            "value": "SENSITIVE_ACCOUNT_VALUE",
        }

        class DiagnosticPage:
            async def evaluate(self, _script: str):
                return payload

        result = await PersistentProfileLoginService()._diagnose_email_stall(
            DiagnosticPage()
        )

        assert result == PersistentLoginResult("retryable", "login_email_stalled")
        assert payload == {}
        rendered = repr(result)
        assert "SENSITIVE" not in rendered
        assert "accounts.google.com" not in rendered

    asyncio.run(scenario())


def test_second_email_transition_timeout_uses_static_diagnostic_result() -> None:
    class DiagnosticPage(_OrderedTerminalPage):
        async def evaluate(self, script: str):
            if "__persistent_login_blocker__" in script:
                return None
            if "__persistent_login_email_stall_diagnostic__" in script:
                return {
                    key: key == "next_disabled"
                    for key in persistent_module._EMAIL_STALL_DIAGNOSTIC_KEYS
                }
            return None

    class StalledHelper(_FakeLoginHelper):
        def __init__(self) -> None:
            super().__init__(
                [TerminalLoginStep(kind="email", prompt="email", phase="identifier")]
            )
            self.transition_calls = 0

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            self.transition_calls += 1
            return False

    async def scenario() -> None:
        page = DiagnosticPage()
        helper = StalledHelper()
        result = await PersistentProfileLoginService(
            login_helper=helper,
            login_timeout=1,
            transition_timeout=0.02,
            poll_interval=0,
        )._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult(
            "retryable",
            "login_email_next_disabled",
        )
        assert helper.transition_calls == 2
        assert page.events.count("submit-click") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "phrase",
    [
        "couldn't find your google account",
        "找不到您的 google 账号",
        "não foi possível encontrar sua conta do google",
        "no se ha podido encontrar tu cuenta de google",
        "couldn't sign you in",
    ],
)
def test_email_failure_phrases_are_classified_inside_page_only(phrase: str) -> None:
    assert phrase in persistent_module._LOGIN_BLOCKER_JS.casefold()
    assert phrase in persistent_module._EMAIL_STALL_DIAGNOSTIC_JS.casefold()


@pytest.mark.parametrize(
    ("kind", "phase", "expected_settle_ms"),
    [
        ("email", "identifier", 4_500),
        ("password", "pwd", 6_500),
        ("recovery_email", "kpe", 5_000),
        ("otp", "totp", 5_000),
    ],
)
def test_terminal_submit_uses_stage_specific_post_enter_settle(
    kind: str,
    phase: str,
    expected_settle_ms: int,
) -> None:
    async def scenario() -> None:
        page = _OrderedTerminalPage()
        service = PersistentProfileLoginService()

        applied = await service._submit_terminal_value(
            page,
            TerminalLoginStep(kind=kind, prompt="prompt", phase=phase),
            "SENSITIVE_VALUE",
        )

        assert applied is True
        assert page.events[-2:] == [
            ("page-press", "Enter"),
            ("settle", expected_settle_ms),
        ]
        assert "submit-click" not in page.events

    asyncio.run(scenario())


def test_terminal_typing_falls_back_to_legacy_type_api() -> None:
    class LegacyLocator:
        def __init__(self, page) -> None:
            self.page = page

        @property
        def first(self):
            return self

        async def wait_for(self, **_kwargs) -> None:
            return None

        async def is_visible(self) -> bool:
            return True

        async def click(self) -> None:
            self.page.events.append("input-click")

        async def fill(self, value: str) -> None:
            self.page.events.append(("fill", value))

        async def type(self, value: str, *, delay: int) -> None:
            self.page.events.append(("type", value, delay))

        async def press(self, key: str) -> None:
            self.page.events.append(("press", key))

    class LegacyPage:
        def __init__(self) -> None:
            self.events = []
            self.input = LegacyLocator(self)

        def locator(self, _selector: str) -> LegacyLocator:
            return self.input

        async def wait_for_timeout(self, milliseconds: int) -> None:
            self.events.append(("settle", milliseconds))

    async def scenario() -> None:
        page = LegacyPage()
        service = PersistentProfileLoginService()

        applied = await service._submit_terminal_value(
            page,
            TerminalLoginStep(kind="email", prompt="prompt", phase="identifier"),
            "SENSITIVE_VALUE",
        )

        assert applied is True
        assert page.events == [
            "input-click",
            ("fill", ""),
            ("type", "SENSITIVE_VALUE", 70),
            ("press", "Enter"),
            ("settle", 4_500),
        ]

    asyncio.run(scenario())


def test_terminal_submit_safely_falls_back_when_page_wait_api_is_missing(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        page = _OrderedTerminalPage()
        page.wait_for_timeout = None
        service = PersistentProfileLoginService()
        monkeypatch.setattr(
            persistent_module,
            "_TERMINAL_POST_SUBMIT_SETTLE_MS",
            {"password": 0},
        )

        applied = await service._submit_terminal_value(
            page,
            TerminalLoginStep(kind="password", prompt="password", phase="pwd"),
            "SENSITIVE_PASSWORD_VALUE",
        )

        assert applied is True
        assert page.events == [
            "input-click",
            ("fill", ""),
            ("press_sequentially", "SENSITIVE_PASSWORD_VALUE", 70),
            ("page-press", "Enter"),
        ]

    asyncio.run(scenario())


def test_terminal_settle_timeout_maps_to_static_submission_timeout(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        never = asyncio.Event()
        page = _OrderedTerminalPage(settle_wait=never)
        helper = _FakeLoginHelper(
            [TerminalLoginStep(kind="email", prompt="email", phase="identifier")]
        )
        service = PersistentProfileLoginService(
            login_helper=helper,
            poll_interval=0,
        )
        monkeypatch.setattr(
            persistent_module,
            "_TERMINAL_POST_SUBMIT_SETTLE_WALL_TIMEOUT",
            0.01,
        )

        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD_VALUE",
            ),
        )

        assert result == PersistentLoginResult(
            "retryable",
            "login_email_submission_timeout",
        )
        assert page.settle_started.is_set()
        assert page.settle_cancelled is True
        assert "submit-click" not in page.events
        assert ("page-press", "Enter") in page.events
        assert "SENSITIVE_ACCOUNT" not in repr(result)
        assert "SENSITIVE_PASSWORD_VALUE" not in repr(result)

    asyncio.run(scenario())


def test_caller_cancellation_during_terminal_settle_propagates() -> None:
    async def scenario() -> None:
        never = asyncio.Event()
        page = _OrderedTerminalPage(settle_wait=never)
        service = PersistentProfileLoginService()
        task = asyncio.create_task(
            service._submit_terminal_value(
                page,
                TerminalLoginStep(
                    kind="email",
                    prompt="email",
                    phase="identifier",
                ),
                "SENSITIVE_EMAIL_VALUE",
            )
        )
        await asyncio.wait_for(page.settle_started.wait(), timeout=1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert page.settle_cancelled is True
        assert "submit-click" not in page.events
        assert ("page-press", "Enter") in page.events

    asyncio.run(scenario())


def test_navigation_context_replacement_after_submit_is_progress(monkeypatch, tmp_path):
    class NavigatingHelper(_FakeLoginHelper):
        def __init__(self):
            super().__init__(
                [TerminalLoginStep(kind="email", prompt="email", phase="identifier")]
            )
            self.transition_calls = 0

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            self.transition_calls += 1
            if self.transition_calls == 1:
                raise RuntimeError("execution context was destroyed")
            return True

    helper = NavigatingHelper()
    result, context, page = _run_login(
        monkeypatch,
        tmp_path,
        helper=helper,
    )

    assert result.status == "completed"
    assert page.fills == [("input[type='email']", "")]
    assert page.typed == [
        ("input[type='email']", "expected@example.test", 70, "sequential")
    ]
    assert context.closed is True


def test_non_navigation_transition_error_is_retryable(monkeypatch, tmp_path):
    class TimeoutTransitionHelper(_FakeLoginHelper):
        def __init__(self):
            super().__init__(
                [TerminalLoginStep(kind="email", prompt="email", phase="identifier")]
            )

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            raise TimeoutError("secret-bearing transition timeout")

    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=TimeoutTransitionHelper(),
    )

    assert result == PersistentLoginResult(
        "retryable",
        "login_step_transition_timeout",
    )
    assert context.closed is True


def test_browser_and_navigation_infrastructure_failures_are_retryable(
    monkeypatch,
    tmp_path,
    caplog,
):
    secret = "browser-or-proxy-secret-that-must-not-escape"

    async def failed_launch(*_args, **_kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(
        persistent_module,
        "async_launch_persistent_context",
        failed_launch,
    )
    service = PersistentProfileLoginService(poll_interval=0)
    launch_result = asyncio.run(
        service.login(
            tmp_path / "failed-launch",
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
            ),
            "stable-fingerprint-key",
            "http://proxy.invalid:8080",
        )
    )

    class NavigationTimeoutPage(_FakePage):
        async def goto(self, url: str, **kwargs) -> None:
            raise TimeoutError(secret)

    navigation_result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        page=NavigationTimeoutPage(),
    )

    assert launch_result == PersistentLoginResult(
        "retryable",
        "browser_launch_failed",
    )
    assert navigation_result == PersistentLoginResult(
        "retryable",
        "login_navigation_timeout",
    )
    assert context.closed is True
    assert secret not in caplog.text


def test_step_detection_submission_and_stall_failures_are_retryable(
    monkeypatch,
    tmp_path,
):
    class DetectionFailureHelper(_FakeLoginHelper):
        async def _detect_terminal_step(self, page):
            raise RuntimeError("secret detection detail")

    detected, detection_context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=DetectionFailureHelper(),
    )

    class SubmissionFailureHelper(_FakeLoginHelper):
        def __init__(self):
            super().__init__(
                [TerminalLoginStep(kind="password", prompt="password", phase="pwd")]
            )

    class SubmissionFailureLocator(_FakeLocator):
        async def fill(self, value: str) -> None:
            raise RuntimeError("secret submission detail")

    class SubmissionFailurePage(_FakePage):
        def locator(self, selector: str) -> _FakeLocator:
            if selector == "input[type='password']":
                return SubmissionFailureLocator(self, selector)
            return super().locator(selector)

    submitted, submission_context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=SubmissionFailureHelper(),
        page=SubmissionFailurePage(),
    )

    class StalledHelper(_FakeLoginHelper):
        def __init__(self):
            super().__init__(
                [TerminalLoginStep(kind="email", prompt="email", phase="identifier")]
            )

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            return False

    stalled, stalled_context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=StalledHelper(),
    )

    assert detected == PersistentLoginResult(
        "retryable",
        "login_step_detection_failed",
    )
    assert submitted == PersistentLoginResult(
        "retryable",
        "login_password_submission_failed",
    )
    assert stalled == PersistentLoginResult("retryable", "login_email_stalled")
    assert detection_context.closed is True
    assert submission_context.closed is True
    assert stalled_context.closed is True


@pytest.mark.parametrize(
    ("step_kind", "safe_kind"),
    [
        ("email", "email"),
        ("password", "password"),
        ("recovery_email", "recovery_email"),
        ("otp", "otp"),
        ("choose_account", "choose_account"),
        ("selection", "selection"),
        ("manual", "manual"),
        ("phone", "phone"),
        ("SENSITIVE_DOM_STEP_KIND", "unknown"),
    ],
)
def test_stalled_steps_emit_only_fixed_kind_codes(
    step_kind: str,
    safe_kind: str,
) -> None:
    class StalledKindHelper(_FakeLoginHelper):
        def __init__(self) -> None:
            super().__init__(
                [
                    TerminalLoginStep(
                        kind=step_kind,
                        prompt="SENSITIVE_DOM_PROMPT",
                        options=["SENSITIVE_DOM_OPTION"],
                        phase="SENSITIVE_DOM_PHASE",
                    )
                ]
            )
            self.observed_timeout = None

        async def _wait_for_step_transition(self, page, signature, *, timeout):
            self.observed_timeout = timeout
            return False

    async def scenario() -> None:
        helper = StalledKindHelper()
        service = PersistentProfileLoginService(
            login_helper=helper,
            poll_interval=0,
        )

        async def applied_without_progress(*_args, **_kwargs):
            return None

        service._apply_login_step = applied_without_progress
        page = _FakePage()
        page.url = "https://accounts.google.com/signin/challenge"
        result = await service._drive_google_login(
            page,
            LoginCredentials(
                email="SENSITIVE_ACCOUNT@example.test",
                password="SENSITIVE_PASSWORD",
            ),
        )

        assert result == PersistentLoginResult(
            "retryable",
            f"login_{safe_kind}_stalled",
        )
        assert helper.observed_timeout == 45.0
        rendered = repr(result)
        for secret in (
            step_kind if safe_kind == "unknown" else "SENSITIVE_DOM_STEP_KIND",
            "SENSITIVE_DOM_PROMPT",
            "SENSITIVE_DOM_OPTION",
            "SENSITIVE_DOM_PHASE",
            "SENSITIVE_ACCOUNT",
            "SENSITIVE_PASSWORD",
        ):
            assert secret not in rendered

    asyncio.run(scenario())


def test_bad_credentials_remain_non_retryable(monkeypatch, tmp_path):
    launch_called = False

    async def forbidden_launch(*_args, **_kwargs):
        nonlocal launch_called
        launch_called = True
        raise AssertionError("invalid credentials must fail before launch")

    monkeypatch.setattr(
        persistent_module,
        "async_launch_persistent_context",
        forbidden_launch,
    )
    service = PersistentProfileLoginService()
    invalid = asyncio.run(
        service.login(
            tmp_path / "invalid-credentials",
            LoginCredentials(email="not-an-email", password=""),
            "stable-fingerprint-key",
            None,
        )
    )

    class RejectedHelper(_FakeLoginHelper):
        async def _detect_terminal_step(self, page):
            return None

    page = _FakePage()
    page.login_blocker = "credentials_rejected"
    rejected, rejected_context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=RejectedHelper(),
        page=page,
    )

    assert invalid == PersistentLoginResult("failed", "credentials_invalid")
    assert rejected == PersistentLoginResult("failed", "credentials_rejected")
    assert launch_called is False
    assert rejected_context.closed is True


def test_automates_identifier_and_password_without_exposing_them(monkeypatch, tmp_path, caplog):
    helper = _FakeLoginHelper(
        [
            TerminalLoginStep(kind="email", prompt="email", phase="identifier"),
            TerminalLoginStep(kind="password", prompt="password", phase="pwd"),
        ]
    )
    email = "private@example.test"
    password = "private-password"
    result, context, page = _run_login(
        monkeypatch,
        tmp_path,
        helper=helper,
        expected_email=email,
        credentials=LoginCredentials(email=email, password=password),
    )

    assert result.status == "completed"
    assert page.fills == [
        ("input[type='email']", ""),
        ("input[type='password']", ""),
    ]
    assert page.typed == [
        ("input[type='email']", email, 70, "sequential"),
        ("input[type='password']", password, 70, "sequential"),
    ]
    assert context.closed is True
    assert email not in caplog.text
    assert password not in caplog.text


def test_automates_recovery_method_and_value(monkeypatch, tmp_path):
    helper = _FakeLoginHelper(
        [
            TerminalLoginStep(
                kind="selection",
                prompt="choose",
                options=["Use a security key", "Confirm your recovery email"],
                phase="selection",
            ),
            TerminalLoginStep(kind="recovery_email", prompt="recovery"),
        ]
    )
    result, context, page = _run_login(
        monkeypatch,
        tmp_path,
        helper=helper,
        credentials=LoginCredentials(
            email="expected@example.test",
            password="password-value",
            recovery_email="recovery@example.test",
        ),
    )

    assert result.status == "completed"
    assert helper.selections == ["2"]
    assert page.fills == [("input[type='email']", "")]
    assert page.typed == [
        (
            "input[type='email']",
            "recovery@example.test",
            70,
            "sequential",
        )
    ]
    assert context.closed is True


def test_accepts_cookie_banner_and_aistudio_terms(monkeypatch, tmp_path):
    helper = _FakeLoginHelper()
    page = _FakePage()
    page.gate_state.update({"terms": True, "ready": False})
    page.visible_tokens = {"Accept all", "input[type='checkbox']", "I agree"}

    result, context, page = _run_login(
        monkeypatch,
        tmp_path,
        helper=helper,
        page=page,
    )

    assert result.status == "completed"
    assert any("Accept all" in selector for selector in page.clicks)
    assert any("I agree" in selector for selector in page.clicks)
    assert page.checks
    assert context.closed is True


def test_detects_unsupported_aistudio_region(monkeypatch, tmp_path):
    page = _FakePage()
    page.gate_state.update(
        {
            "unsupported": True,
            "projectApiKeyRequired": True,
            "ready": True,
        }
    )
    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        page=page,
    )

    assert result == PersistentLoginResult("failed", "unsupported_region")
    assert context.storage_state_calls == 0
    assert context.closed is True


def test_ready_playground_ignores_project_api_key_text_until_native_probe(
    monkeypatch,
    tmp_path,
):
    page = _FakePage()
    page.gate_state.update(
        {
            "projectApiKeyRequired": True,
            "ready": True,
        }
    )

    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        page=page,
    )

    assert result.status == "completed"
    assert context.storage_state_calls == 1
    assert context.closed is True


def test_project_api_key_blocker_without_ready_requires_manual_attention(
    monkeypatch,
    tmp_path,
):
    page = _FakePage()
    page.gate_state.update(
        {
            "projectApiKeyRequired": True,
            "ready": False,
        }
    )

    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        page=page,
    )

    assert result == PersistentLoginResult(
        "manual_attention",
        "project_api_key_required",
    )
    assert context.storage_state_calls == 0
    assert context.closed is True


def test_terms_are_handled_before_project_api_key_blocker(
    monkeypatch,
    tmp_path,
):
    page = _FakePage()
    page.gate_state.update(
        {
            "terms": True,
            "projectApiKeyRequired": True,
            "ready": False,
        }
    )
    page.visible_tokens = {"input[type='checkbox']", "I agree"}

    result, context, page = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        page=page,
    )

    assert result.status == "completed"
    assert page.checks
    assert any("I agree" in selector for selector in page.clicks)
    assert context.storage_state_calls == 1
    assert context.closed is True


def test_unresolved_terms_keep_priority_over_project_api_key_blocker(
    monkeypatch,
    tmp_path,
):
    page = _FakePage()
    page.gate_state.update(
        {
            "terms": True,
            "projectApiKeyRequired": True,
            "ready": False,
        }
    )
    page.visible_tokens = set()

    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        page=page,
    )

    assert result == PersistentLoginResult(
        "manual_attention",
        "terms_confirmation_required",
    )
    assert context.storage_state_calls == 0
    assert context.closed is True


def test_captcha_category_keeps_priority_over_project_readiness_blocker(
    monkeypatch,
    tmp_path,
):
    page = _FakePage()
    page.gate_state.update(
        {
            "captcha": True,
            "projectApiKeyRequired": True,
            "ready": True,
        }
    )

    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        page=page,
    )

    assert result == PersistentLoginResult("manual_attention", "captcha")
    assert context.storage_state_calls == 0
    assert context.closed is True


def test_normal_ready_page_does_not_treat_get_api_key_navigation_as_blocker(
    monkeypatch,
    tmp_path,
):
    # "Get API key" is common navigation text, not evidence that generation is
    # blocked.  Keep the browser predicate limited to explicit missing/selection
    # instructions and verify the ordinary ready path still completes.
    assert 'text.includes("get api key")' not in persistent_module._AISTUDIO_GATE_JS
    page = _FakePage()

    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        page=page,
    )

    assert result.status == "completed"
    assert context.storage_state_calls == 1
    assert context.closed is True


def test_identity_mismatch_fails_closed_without_export(monkeypatch, tmp_path, caplog):
    expected = "expected@example.test"
    observed = "different@example.test"
    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        expected_email=expected,
        observed_email=observed,
    )

    assert result == PersistentLoginResult("failed", "identity_mismatch")
    assert context.storage_state_calls == 0
    assert context.closed is True
    assert expected not in caplog.text
    assert observed not in caplog.text


def test_identity_falls_back_to_myaccount_gmail_canonicalization():
    async def scenario():
        context = _RoutingAsyncIdentityContext(
            '<span aria-label="Google Account: username@gmail.com"></span>'
        )
        service = PersistentProfileLoginService()

        result = await service._verify_identity(
            context,
            "user.name+pool@gmail.com",
        )

        assert result.status == "completed"
        assert len(context.pages) == 3
        assert all(page.closed for page in context.pages)

    asyncio.run(scenario())


def test_identity_myaccount_fallback_rejects_login_redirect_html():
    async def scenario():
        context = _RoutingAsyncIdentityContext(
            '<span>expected@example.test</span>',
            final_url="https://accounts.google.com/ServiceLogin",
        )
        service = PersistentProfileLoginService()

        result = await service._verify_identity(
            context,
            "expected@example.test",
        )

        assert result == PersistentLoginResult(
            "retryable",
            "identity_unverified",
        )
        assert all(page.closed for page in context.pages)

    asyncio.run(scenario())


def test_listaccounts_prefers_bounded_browser_body_and_skips_response_text():
    async def scenario():
        response_text_calls = 0
        events = []

        class Response:
            ok = True

            async def text(self) -> str:
                nonlocal response_text_calls
                response_text_calls += 1
                raise AssertionError("response text fallback must not run")

        class Page:
            def __init__(self) -> None:
                self.close_calls = 0

            async def goto(self, _url: str, **_kwargs):
                events.append("commit")
                return Response()

            async def wait_for_load_state(self, state: str) -> None:
                assert state == "domcontentloaded"
                events.append("domcontentloaded")

            async def evaluate(self, script: str) -> str:
                assert "document.body" in script
                events.append("body")
                return _account_list_payload("expected@example.test")

            async def close(self) -> None:
                self.close_calls += 1
                events.append("close")

        class Context:
            def __init__(self) -> None:
                self.pages = []

            async def new_page(self):
                page = Page()
                self.pages.append(page)
                return page

        context = Context()
        service = PersistentProfileLoginService(
            identity_read_timeout=0.01,
            identity_page_close_timeout=0.01,
        )

        result = await service._verify_identity(
            context,
            "expected@example.test",
        )

        assert result == PersistentLoginResult("completed")
        assert response_text_calls == 0
        assert len(context.pages) == 1
        assert context.pages[0].close_calls == 1
        assert events == ["commit", "domcontentloaded", "body", "close"]

    asyncio.run(scenario())


def test_hanging_listaccounts_response_text_is_bounded_and_falls_back():
    async def scenario():
        never = asyncio.Event()
        response_text_calls = 0
        response_text_cancelled = 0

        class Response:
            ok = True

            async def text(self) -> str:
                nonlocal response_text_calls, response_text_cancelled
                response_text_calls += 1
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    response_text_cancelled += 1
                    raise
                raise AssertionError("unreachable")

        class Page:
            def __init__(self) -> None:
                self.close_calls = 0

            async def goto(self, _url: str, **_kwargs):
                return Response()

            async def evaluate(self, _script: str) -> str:
                return "[]"

            async def close(self) -> None:
                self.close_calls += 1

        class Context:
            def __init__(self) -> None:
                self.pages = []

            async def new_page(self):
                page = Page()
                self.pages.append(page)
                return page

        context = Context()
        service = PersistentProfileLoginService(
            identity_read_timeout=0.01,
            identity_page_close_timeout=0.01,
        )

        result = await service._verify_identity(
            context,
            "expected@example.test",
            allow_html_fallback=False,
        )

        assert result == PersistentLoginResult("retryable", "identity_unverified")
        assert response_text_calls == 2
        assert response_text_cancelled == 2
        assert len(context.pages) == 2
        assert all(page.close_calls == 1 for page in context.pages)

    asyncio.run(scenario())


def test_hanging_myaccount_content_is_bounded_and_identity_stays_unverified():
    async def scenario():
        never = asyncio.Event()
        content_calls = 0
        content_cancelled = 0

        class Response:
            def __init__(self, ok: bool) -> None:
                self.ok = ok

        class Page:
            def __init__(self) -> None:
                self.url = "about:blank"
                self.close_calls = 0

            async def goto(self, url: str, **_kwargs):
                if "ListAccounts" in url:
                    return Response(False)
                self.url = "https://myaccount.google.com/"
                return Response(True)

            async def wait_for_timeout(self, _milliseconds: int) -> None:
                return None

            async def content(self) -> str:
                nonlocal content_calls, content_cancelled
                content_calls += 1
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    content_cancelled += 1
                    raise
                raise AssertionError("unreachable")

            async def close(self) -> None:
                self.close_calls += 1

        class Context:
            def __init__(self) -> None:
                self.pages = []

            async def new_page(self):
                page = Page()
                self.pages.append(page)
                return page

        context = Context()
        service = PersistentProfileLoginService(
            identity_read_timeout=0.01,
            identity_page_close_timeout=0.01,
        )

        result = await service._verify_identity(
            context,
            "expected@example.test",
        )

        assert result == PersistentLoginResult("retryable", "identity_unverified")
        assert content_calls == 2
        assert content_cancelled == 2
        assert len(context.pages) == 4
        assert all(page.close_calls == 1 for page in context.pages)

    asyncio.run(scenario())


def test_hanging_identity_page_close_is_bounded_and_discards_matches():
    async def scenario():
        never = asyncio.Event()

        class Response:
            ok = True

            async def text(self) -> str:
                raise AssertionError("browser body must win")

        class Page:
            def __init__(self) -> None:
                self.url = "about:blank"
                self.close_calls = 0
                self.close_cancelled = 0

            async def goto(self, url: str, **_kwargs):
                if "ListAccounts" not in url:
                    self.url = "https://myaccount.google.com/"
                return Response()

            async def evaluate(self, _script: str) -> str:
                return _account_list_payload("expected@example.test")

            async def wait_for_timeout(self, _milliseconds: int) -> None:
                return None

            async def content(self) -> str:
                return "<span>expected@example.test</span>"

            async def close(self) -> None:
                self.close_calls += 1
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    self.close_cancelled += 1
                    raise

        class Context:
            def __init__(self) -> None:
                self.pages = []

            async def new_page(self):
                page = Page()
                self.pages.append(page)
                return page

        context = Context()
        service = PersistentProfileLoginService(
            identity_read_timeout=0.01,
            identity_page_close_timeout=0.01,
        )

        result = await service._verify_identity(
            context,
            "expected@example.test",
        )
        mismatch_context = Context()
        mismatch = await service._verify_identity(
            mismatch_context,
            "different@example.test",
        )

        assert result == PersistentLoginResult("retryable", "identity_unverified")
        assert len(context.pages) == 4
        assert all(page.close_calls == 1 for page in context.pages)
        assert all(page.close_cancelled == 1 for page in context.pages)
        assert mismatch == PersistentLoginResult("failed", "identity_mismatch")
        assert len(mismatch_context.pages) == 1
        assert mismatch_context.pages[0].close_calls == 1
        assert mismatch_context.pages[0].close_cancelled == 1

    asyncio.run(scenario())


def test_caller_cancellation_during_identity_read_closes_page_once_and_propagates():
    async def scenario():
        started = asyncio.Event()
        never = asyncio.Event()

        class Response:
            ok = True

            async def text(self) -> str:
                started.set()
                await never.wait()
                raise AssertionError("unreachable")

        class Page:
            def __init__(self) -> None:
                self.close_calls = 0

            async def goto(self, _url: str, **_kwargs):
                return Response()

            async def evaluate(self, _script: str) -> str:
                return "[]"

            async def close(self) -> None:
                self.close_calls += 1

        class Context:
            def __init__(self) -> None:
                self.pages = []

            async def new_page(self):
                page = Page()
                self.pages.append(page)
                return page

        context = Context()
        service = PersistentProfileLoginService(
            identity_read_timeout=60.0,
            identity_page_close_timeout=0.1,
        )
        task = asyncio.create_task(
            service._verify_identity(
                context,
                "expected@example.test",
                allow_html_fallback=False,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=1.0)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(context.pages) == 1
        assert context.pages[0].close_calls == 1

    asyncio.run(scenario())


def test_seed_identity_probe_uses_listaccounts_without_html_fallback():
    class UnavailableResponse:
        ok = False

    class TrackingPage:
        def __init__(self, visited_urls: list[str]) -> None:
            self._visited_urls = visited_urls
            self.closed = False

        async def goto(self, url: str, **kwargs):
            self._visited_urls.append(url)
            return UnavailableResponse()

        async def close(self) -> None:
            self.closed = True

    class TrackingContext:
        def __init__(self) -> None:
            self.pages = []
            self.visited_urls: list[str] = []

        async def new_page(self):
            page = TrackingPage(self.visited_urls)
            self.pages.append(page)
            return page

    async def scenario():
        context = TrackingContext()
        service = PersistentProfileLoginService()
        result = await service._verify_identity(
            context,
            "expected@example.test",
            allow_html_fallback=False,
        )

        assert result == PersistentLoginResult("retryable", "identity_unverified")
        assert len(context.pages) == 2
        assert all("ListAccounts" in url for url in context.visited_urls)
        assert all(page.closed for page in context.pages)

    asyncio.run(scenario())


def test_manual_challenge_returns_manual_attention_and_cleans_up(monkeypatch, tmp_path):
    helper = _FakeLoginHelper(
        [TerminalLoginStep(kind="manual", prompt="confirm", phase="dp")]
    )
    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=helper,
    )

    assert result == PersistentLoginResult("manual_attention", "manual_challenge")
    assert context.storage_state_calls == 0
    assert context.closed is True


def test_context_is_closed_when_storage_export_fails(monkeypatch, tmp_path, caplog):
    result, context, _ = _run_login(
        monkeypatch,
        tmp_path,
        helper=_FakeLoginHelper(),
        fail_storage_state=True,
    )

    assert result == PersistentLoginResult("retryable", "storage_export_failed")
    assert context.closed is True
    assert "secret-bearing browser error" not in caplog.text


def test_repeated_cancellation_waits_for_exactly_one_context_close(
    monkeypatch,
    tmp_path,
):
    class BlockingCloseContext(_FakeContext):
        def __init__(self, page: _FakePage) -> None:
            super().__init__(page, "expected@example.test")
            self.close_calls = 0
            self.close_started = asyncio.Event()
            self.allow_close = asyncio.Event()

        async def close(self) -> None:
            self.close_calls += 1
            self.close_started.set()
            await self.allow_close.wait()
            self.closed = True

    async def scenario() -> None:
        context = BlockingCloseContext(_FakePage())
        login_started = asyncio.Event()

        async def fake_launch(*args, **kwargs):
            return context

        async def blocking_maximize(*args, **kwargs):
            login_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            blocking_maximize,
        )
        service = PersistentProfileLoginService(login_helper=_FakeLoginHelper())
        login_task = asyncio.create_task(
            service.login(
                tmp_path / "candidate-profile",
                LoginCredentials(
                    email="expected@example.test",
                    password="password-value",
                ),
                "stable-fingerprint-key",
                None,
            )
        )

        await asyncio.wait_for(login_started.wait(), timeout=1)
        login_task.cancel()
        await asyncio.wait_for(context.close_started.wait(), timeout=1)

        login_task.cancel()
        await asyncio.sleep(0)
        login_task.cancel()
        await asyncio.sleep(0)

        assert context.close_calls == 1
        assert not login_task.done()

        context.allow_close.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(login_task, timeout=1)
        assert context.closed is True
        assert context.close_calls == 1

    asyncio.run(scenario())


def test_context_close_failure_is_logged_without_exception_details(
    monkeypatch,
    tmp_path,
    caplog,
):
    secret_marker = "secret-bearing-close-error"

    class FailingCloseContext(_FakeContext):
        def __init__(self, page: _FakePage) -> None:
            super().__init__(page, "expected@example.test")
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError(secret_marker)

    async def scenario() -> tuple[PersistentLoginResult, FailingCloseContext]:
        context = FailingCloseContext(_FakePage())

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            poll_interval=0,
        )
        result = await service.login(
            tmp_path / "candidate-profile",
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
            ),
            "stable-fingerprint-key",
            None,
        )
        return result, context

    result, context = asyncio.run(scenario())
    assert result == PersistentLoginResult("retryable", "profile_cleanup_failed")
    assert context.close_calls == 1
    assert "persistent profile cleanup failed" in caplog.text
    assert secret_marker not in caplog.text


def test_context_close_timeout_is_bounded_and_rejects_the_profile(
    monkeypatch,
    tmp_path,
    caplog,
):
    class BlockingCloseContext(_FakeContext):
        def __init__(self, page: _FakePage) -> None:
            super().__init__(page, "expected@example.test")
            self.close_calls = 0
            self.close_cancelled = False

        async def close(self) -> None:
            self.close_calls += 1
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.close_cancelled = True
                raise

    async def scenario() -> tuple[PersistentLoginResult, BlockingCloseContext]:
        context = BlockingCloseContext(_FakePage())

        async def fake_launch(*args, **kwargs):
            return context

        async def fake_maximize(*args, **kwargs):
            return None

        monkeypatch.setattr(
            persistent_module,
            "async_launch_persistent_context",
            fake_launch,
        )
        monkeypatch.setattr(
            persistent_module,
            "async_maximize_page_window",
            fake_maximize,
        )
        service = PersistentProfileLoginService(
            login_helper=_FakeLoginHelper(),
            poll_interval=0,
            close_timeout=0.01,
        )
        result = await service.login(
            tmp_path / "candidate-profile",
            LoginCredentials(
                email="expected@example.test",
                password="password-value",
            ),
            "stable-fingerprint-key",
            None,
        )
        return result, context

    result, context = asyncio.run(scenario())
    assert result == PersistentLoginResult("retryable", "profile_cleanup_failed")
    assert context.close_calls == 1
    assert context.close_cancelled is True
    assert "persistent profile cleanup failed" in caplog.text


def test_identity_unverified_is_retryable_but_mismatch_is_not():
    class UnavailableResponse:
        ok = False

    class UnavailablePage:
        def __init__(self) -> None:
            self.closed = False

        async def goto(self, url: str, **kwargs):
            return UnavailableResponse()

        async def close(self) -> None:
            self.closed = True

    class UnavailableContext:
        def __init__(self) -> None:
            self.pages = []

        async def new_page(self):
            page = UnavailablePage()
            self.pages.append(page)
            return page

    async def scenario():
        context = UnavailableContext()
        service = PersistentProfileLoginService()
        result = await service._verify_identity(context, "expected@example.test")

        assert result == PersistentLoginResult("retryable", "identity_unverified")
        assert len(context.pages) == 4
        assert all(page.closed for page in context.pages)

    asyncio.run(scenario())
