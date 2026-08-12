import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.identity import derive_managed_account_id
from aistudio_api.infrastructure.cache.snapshot_cache import SnapshotCache
from aistudio_api.infrastructure.gateway.capture import RequestCaptureService
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import (
    AI_STUDIO_URL,
    GOOGLE_ACCOUNT_LIST_URL,
    BrowserSession,
)


_TEMPLATE_BODY = (
    '["models/original",[[[[null,"old"]],"user"]],null,'
    '[null,null,null,128,0.5,0.8,16],"!old",null,null]'
)


def test_aistudio_url_keeps_the_upstream_bootstrap_route():
    assert AI_STUDIO_URL == (
        "https://aistudio.google.com/prompts/new_chat?model=gemma-4-31b-it"
    )


def test_clients_own_isolated_snapshot_caches():
    first = AIStudioClient()
    second = AIStudioClient()

    assert first._snapshot_cache is not second._snapshot_cache
    first._snapshot_cache.put(
        "prompt",
        "snapshot",
        "https://example.invalid/rpc",
        {},
        "[]",
    )
    assert first._snapshot_cache.get("prompt") is not None
    assert second._snapshot_cache.get("prompt") is None

    first.clear_snapshot_cache()
    assert first._snapshot_cache.get("prompt") is None


class _CaptureSession:
    def __init__(self):
        self.capture_calls = 0
        self.clear_calls = []

    async def capture_template(self, model):
        self.capture_calls += 1
        return {
            "url": "https://aistudio.google.com/GenerateContent",
            "headers": {"content-type": "application/json"},
            "body": _TEMPLATE_BODY,
        }

    async def generate_snapshot(self, contents):
        return "!fresh"

    async def clear_templates(self, model=None):
        self.clear_calls.append(model)


def test_force_refresh_keeps_the_upstream_capture_cache_behavior():
    session = _CaptureSession()
    service = RequestCaptureService(session, SnapshotCache())

    asyncio.run(service.capture("first", model="models/test"))
    asyncio.run(service.capture("cached", model="models/test"))
    asyncio.run(
        service.capture(
            "refreshed",
            model="models/test",
            force_refresh=True,
        )
    )

    assert session.capture_calls == 1
    assert session.clear_calls == []


def test_capture_service_canonicalizes_search_alias_before_template_cache():
    session = _CaptureSession()
    service = RequestCaptureService(session, SnapshotCache())

    captured = asyncio.run(
        service.capture(
            "hello",
            model="gemini-3.5-flash-search",
        )
    )

    assert session.capture_calls == 1
    assert set(service._templates) == {"gemini-3.5-flash"}
    assert captured is not None
    assert "-search" not in captured.body


def test_client_switch_auth_delegates_to_the_session_only():
    client = object.__new__(AIStudioClient)
    client._session = AsyncMock()
    client._capture_service = AsyncMock()

    asyncio.run(client.switch_auth("/accounts/candidate/auth.json"))

    client._session.switch_auth.assert_awaited_once_with("/accounts/candidate/auth.json")
    client._capture_service.clear_templates.assert_not_awaited()


def test_client_close_delegates_to_session():
    client = object.__new__(AIStudioClient)
    client._session = AsyncMock()

    asyncio.run(client.close())

    client._session.close.assert_awaited_once_with()


def test_browser_session_close_is_idempotent():
    session = object.__new__(BrowserSession)
    session._executor_shutdown = False
    session._close_timeout = 0.1
    session._close_task = None
    session._close_sync = MagicMock()
    session._executor = MagicMock()

    async def scenario():
        close_future = asyncio.get_running_loop().create_future()
        close_future.set_result(None)
        session._submit_sync = MagicMock(return_value=close_future)
        await session.close()
        await session.close()

        session._submit_sync.assert_called_once_with(session._close_sync)

    asyncio.run(scenario())

    session._executor.shutdown.assert_called_once_with(
        wait=False,
        cancel_futures=False,
    )


def test_browser_session_close_timeout_never_blocks_event_loop():
    async def scenario():
        session = object.__new__(BrowserSession)
        session._executor_shutdown = False
        session._close_timeout = 0.02
        session._close_task = None
        session._executor = ThreadPoolExecutor(max_workers=1)
        close_ran = threading.Event()
        session._close_sync = MagicMock(side_effect=close_ran.set)
        session._ensure_browser_sync = MagicMock()
        session._generate_snapshot_sync = MagicMock()
        worker_started = threading.Event()
        release_worker = threading.Event()

        def block_worker():
            worker_started.set()
            release_worker.wait(timeout=1.0)

        loop = asyncio.get_running_loop()
        worker = loop.run_in_executor(session._executor, block_worker)
        assert await asyncio.to_thread(worker_started.wait, 0.5)
        release_timer = threading.Timer(0.5, release_worker.set)
        release_timer.start()
        started = time.monotonic()
        try:
            with pytest.raises(RuntimeError, match="browser session close timed out"):
                await session.close()
            assert time.monotonic() - started < 0.2
            with pytest.raises(RuntimeError, match="browser session is closing"):
                await session.ensure_context()
            with pytest.raises(RuntimeError, match="browser session is closing"):
                await session.generate_snapshot([])
            stream = session.send_streaming_request(body="{}", timeout_ms=1)
            with pytest.raises(RuntimeError, match="browser session is closing"):
                await stream.__anext__()
        finally:
            release_worker.set()
            release_timer.cancel()
            await worker

        assert await asyncio.to_thread(close_ran.wait, 0.2)
        session._close_sync.assert_called_once_with()
        session._ensure_browser_sync.assert_not_called()
        session._generate_snapshot_sync.assert_not_called()

    asyncio.run(scenario())


def test_concurrent_close_survives_repeated_caller_cancellation_and_runs_once():
    async def scenario():
        session = object.__new__(BrowserSession)
        session._executor_shutdown = False
        session._close_timeout = 0.5
        session._close_task = None
        session._executor = MagicMock()
        session._close_sync = MagicMock()
        close_started = asyncio.Event()
        release_close = asyncio.Event()
        run_calls = 0

        def submit(func):
            nonlocal run_calls
            run_calls += 1
            result = asyncio.get_running_loop().create_future()

            async def finish_close():
                close_started.set()
                await release_close.wait()
                func()
                result.set_result(None)

            asyncio.create_task(finish_close())
            return result

        session._submit_sync = submit
        cancelled_waiter = asyncio.create_task(session.close())
        await asyncio.wait_for(close_started.wait(), timeout=0.2)
        concurrent_waiter = asyncio.create_task(session.close())

        cancelled_waiter.cancel()
        await asyncio.sleep(0)
        cancelled_waiter.cancel()
        await asyncio.sleep(0)
        assert not cancelled_waiter.done()

        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_waiter
        await concurrent_waiter

        assert run_calls == 1
        session._close_sync.assert_called_once_with()
        session._executor.shutdown.assert_called_once_with(
            wait=False,
            cancel_futures=False,
        )

    asyncio.run(scenario())


def test_cancelled_inner_close_task_does_not_spin():
    async def scenario():
        session = object.__new__(BrowserSession)
        session._executor_shutdown = False
        session._close_timeout = 0.5
        session._close_task = None
        session._executor = MagicMock()
        session._close_sync = MagicMock()
        close_started = asyncio.Event()
        close_future = asyncio.get_running_loop().create_future()

        def submit(_func):
            close_started.set()
            return close_future

        session._submit_sync = submit
        waiter = asyncio.create_task(session.close())
        await asyncio.wait_for(close_started.wait(), timeout=0.2)
        assert session._close_task is not None
        session._close_task.cancel()

        with pytest.raises(
            RuntimeError,
            match="browser session close was cancelled",
        ):
            await asyncio.wait_for(waiter, timeout=0.2)
        session._executor.shutdown.assert_called_once_with(
            wait=False,
            cancel_futures=False,
        )
        close_future.cancel()

    asyncio.run(scenario())


def test_run_trigger_keeps_the_upstream_control_enter_shortcut():
    session = object.__new__(BrowserSession)
    textarea = MagicMock()
    page = MagicMock()
    page.query_selector.return_value = textarea

    assert session._click_run_button_sync(page) is True

    page.query_selector.assert_called_once_with("textarea")
    textarea.focus.assert_called_once_with()
    page.keyboard.press.assert_called_once_with("Control+Enter")


def test_run_trigger_falls_back_to_the_submit_button_when_shortcut_fails():
    session = object.__new__(BrowserSession)
    textarea = MagicMock()
    button = MagicMock()
    page = MagicMock()
    page.query_selector.side_effect = [textarea, button]
    page.keyboard.press.side_effect = RuntimeError("shortcut unavailable")

    assert session._click_run_button_sync(page) is True

    textarea.focus.assert_called_once_with()
    page.keyboard.press.assert_called_once_with("Control+Enter")
    button.click.assert_called_once_with()


def test_aistudio_navigation_keeps_the_upstream_fallback_contract():
    session = object.__new__(BrowserSession)
    session._verify_account_identity_sync = MagicMock()
    session._save_cookies_sync = MagicMock()

    class ReplacingPage:
        def __init__(self):
            self.url = "about:blank"
            self.goto_calls = []
            self.evaluate_calls = 0

        def goto(self, url, **kwargs):
            self.goto_calls.append(url)
            self.url = AI_STUDIO_URL
            raise RuntimeError("navigation interrupted by a replacement")

        def wait_for_timeout(self, _milliseconds):
            return None

        def evaluate(self, _script):
            self.evaluate_calls += 1
            if self.evaluate_calls == 1:
                raise RuntimeError("execution context destroyed")
            return True

        def query_selector(self, selector):
            assert selector == "textarea"
            return object()

    page = ReplacingPage()
    with pytest.raises(RuntimeError, match="navigation interrupted"):
        session._goto_aistudio_sync(page)

    assert page.goto_calls == [
        AI_STUDIO_URL,
        "https://aistudio.google.com/app/prompts/new_chat",
    ]
    session._verify_account_identity_sync.assert_not_called()
    session._save_cookies_sync.assert_not_called()


@pytest.mark.parametrize("textarea_ready", [True, False], ids=["ready", "partial"])
def test_aistudio_navigation_restores_hook_page_focus_after_identity_probe(
    textarea_ready,
):
    events = []

    class Context:
        def __init__(self):
            self.active_page = None
            self.identity_pages = []

        def new_page(self):
            probe_page = MagicMock()
            probe_page.closed = False
            self.identity_pages.append(probe_page)
            self.active_page = probe_page
            events.append("identity-page-open")
            return probe_page

    class Page:
        def __init__(self):
            self.context = Context()
            self.context.active_page = self
            self.url = "about:blank"
            self.bring_to_front_calls = 0

        def goto(self, url, **_kwargs):
            self.url = url

        def wait_for_timeout(self, _milliseconds):
            return None

        def evaluate(self, script):
            if script == "mw:!!window.default_MakerSuite":
                return True
            return None

        def query_selector(self, selector):
            assert selector == "textarea"
            return object() if textarea_ready else None

        def bring_to_front(self):
            self.bring_to_front_calls += 1
            events.append("bring-to-front")
            self.context.active_page = self

    session = object.__new__(BrowserSession)
    page = Page()

    def verify_identity(observed_page):
        assert observed_page is page
        events.append("verify")
        observed_page.context.new_page()

    session._verify_account_identity_sync = verify_identity
    session._save_cookies_sync = lambda: events.append("save")

    session._goto_aistudio_sync(page)

    assert events[-4:] == [
        "verify",
        "identity-page-open",
        "bring-to-front",
        "save",
    ]
    assert page.bring_to_front_calls == 1
    assert page.context.active_page is page
    assert len(page.context.identity_pages) == 1
    assert page.context.identity_pages[0].closed is False


def test_aistudio_navigation_focus_restore_failure_is_best_effort(caplog):
    secret = "SENSITIVE_FOCUS_FAILURE_SENTINEL"
    events = []

    class Page:
        url = "about:blank"

        def goto(self, url, **_kwargs):
            self.url = url

        def wait_for_timeout(self, _milliseconds):
            return None

        def evaluate(self, script):
            if script == "mw:!!window.default_MakerSuite":
                return True
            return None

        def query_selector(self, selector):
            assert selector == "textarea"
            return object()

        def bring_to_front(self):
            events.append("bring-to-front")
            raise RuntimeError(secret)

    session = object.__new__(BrowserSession)
    session._verify_account_identity_sync = lambda _page: events.append("verify")
    session._save_cookies_sync = lambda: events.append("save")
    caplog.set_level("DEBUG", logger="aistudio.session")

    session._goto_aistudio_sync(Page())

    assert events == ["verify", "bring-to-front", "save"]
    assert "[browser-focus] hook page focus restore failed" in caplog.text
    assert secret not in caplog.text


class _FakeResponse:
    def __init__(self, payload, *, ok=True):
        self._payload = payload
        self.ok = ok

    def text(self):
        raise AssertionError("identity verification must not call response.text()")


class _FakeIdentityLocator:
    def __init__(self, payload):
        self._payload = payload

    def inner_text(self, *, timeout):
        assert 0 < timeout <= 5_000
        return self._payload

    def inner_html(self, *, timeout):
        assert 0 < timeout <= 5_000
        return self._payload


class _FakeIdentityPage:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.closed = False

    def goto(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response

    def wait_for_load_state(self, state, *, timeout):
        assert state == "domcontentloaded"
        assert 0 < timeout <= 5_000

    def locator(self, selector):
        assert selector == "body"
        return _FakeIdentityLocator(self.response._payload)

    def close(self):
        raise AssertionError("identity verification must not call page.close()")


class _FakeBrowserContext:
    def __init__(self, response):
        self.identity_pages = []
        self._response = response

    def new_page(self):
        page = _FakeIdentityPage(self._response)
        self.identity_pages.append(page)
        return page


class _FakePage:
    def __init__(self, context):
        self.context = context


class _RoutingIdentityPage:
    def __init__(self, html: str, final_url: str):
        self.html = html
        self.final_url = final_url
        self.url = "about:blank"
        self.closed = False

    def goto(self, url, **kwargs):
        self.url = url
        if "ListAccounts" in url:
            return _FakeResponse("[]")
        self.url = self.final_url
        return _FakeResponse("", ok=True)

    def wait_for_timeout(self, _milliseconds):
        return None

    def wait_for_load_state(self, state, *, timeout):
        assert state == "domcontentloaded"
        assert 0 < timeout <= 5_000

    def locator(self, selector):
        assert selector in {"body", "html"}
        payload = "[]" if "ListAccounts" in self.url else self.html
        return _FakeIdentityLocator(payload)

    def content(self):
        raise AssertionError("identity verification must not call page.content()")

    def close(self):
        raise AssertionError("identity verification must not call page.close()")


class _RoutingIdentityContext:
    def __init__(
        self,
        html: str,
        *,
        final_url: str = "https://myaccount.google.com/",
    ):
        self.html = html
        self.final_url = final_url
        self.identity_pages = []

    def new_page(self):
        page = _RoutingIdentityPage(self.html, self.final_url)
        self.identity_pages.append(page)
        return page


def _identity_session(tmp_path: Path, expected_email: str) -> tuple[BrowserSession, Path]:
    account_dir = tmp_path / "account"
    profile_dir = account_dir / "profile"
    profile_dir.mkdir(parents=True)
    sentinel = profile_dir / "keep-me"
    sentinel.write_text("profile state", encoding="utf-8")
    auth_file = account_dir / "auth.json"
    auth_file.write_text('{"cookies": []}', encoding="utf-8")
    (account_dir / "meta.json").write_text(
        json.dumps({"email": expected_email}),
        encoding="utf-8",
    )

    session = object.__new__(BrowserSession)
    session._auth_file = str(auth_file)
    session._profile_dir = str(profile_dir)
    session._identity_verified_context = None
    return session, sentinel


def _account_list_payload(email: str) -> str:
    return json.dumps(
        ["gaia.l.a.r", [["gaia.l.a", 1, "display-name", email, None, 1]]],
        separators=(",", ":"),
    )


def test_account_list_parser_accepts_xssi_without_newline_and_trailing_metadata():
    payload = [
        "gaia.l.a.r",
        [["gaia.l.a", 1, "display-name", "User.Name+tag@gmail.com"]],
        {"metadata": "ignored"},
    ]

    observed = BrowserSession._parse_primary_google_account_email(
        ")]}'" + json.dumps(payload)
    )

    assert observed == "username@gmail.com"


@pytest.mark.parametrize(
    "payload",
    [
        {
            "accounts": [{"email": "first@example.test"}],
            "accountList": [{"email": "second@example.test"}],
        },
        {
            "accounts": [
                {
                    "email": "first@example.test",
                    "identifier": "second@example.test",
                }
            ]
        },
        {"accounts": [{"email": "not an email"}]},
        ["gaia.l.a.r", [["gaia.l.a", 1, "display-name", "not an email"]]],
    ],
)
def test_account_list_parser_rejects_ambiguous_or_noncanonical_primary(payload):
    assert BrowserSession._extract_primary_google_account_email(payload) is None


def test_identity_probe_uses_same_context_and_runs_once(tmp_path):
    session, _ = _identity_session(tmp_path, "Expected@Example.test")
    context = _FakeBrowserContext(_FakeResponse(_account_list_payload("expected@example.test")))
    page = _FakePage(context)

    session._verify_account_identity_sync(page)
    session._verify_account_identity_sync(page)

    assert len(context.identity_pages) == 1
    assert context.identity_pages[0].calls == [
        (
                GOOGLE_ACCOUNT_LIST_URL,
                {"wait_until": "commit", "timeout": 10000},
        )
    ]
    assert context.identity_pages[0].closed is False
    assert session._identity_verified_context is context


def test_anonymous_account_meta_uses_hmac_identity_contract(tmp_path):
    identity_key = b"i" * 32
    observed = "User.Name+pool@googlemail.com"
    account_id = derive_managed_account_id(observed, identity_key)
    store = AccountStore(tmp_path / "accounts")
    store.save_account(
        name="Managed account",
        email=None,
        storage_state={},
        account_id=account_id,
    )
    store.create_generation(
        account_id,
        "gen_identity",
        auth_state={"cookies": [], "origins": []},
    )
    auth_path = store.get_generation_auth_path(
        account_id,
        "gen_identity",
        require_exists=True,
    )
    assert auth_path is not None

    session = object.__new__(BrowserSession)
    session._auth_file = str(auth_path)
    session._identity_key = identity_key
    session._identity_verified_context = None
    context = _FakeBrowserContext(
        _FakeResponse(_account_list_payload("username@gmail.com"))
    )

    session._verify_account_identity_sync(_FakePage(context))

    assert session._identity_verified_context is context
    account = store.get_account(account_id)
    assert account is not None and account.email is None


def test_anonymous_account_identity_fails_closed_without_shared_key(tmp_path):
    identity_key = b"i" * 32
    account_id = derive_managed_account_id("person@gmail.com", identity_key)
    account_dir = tmp_path / "accounts" / account_id
    account_dir.mkdir(parents=True)
    auth_path = account_dir / "auth.json"
    auth_path.write_text('{"cookies": []}', encoding="utf-8")
    (account_dir / "meta.json").write_text(
        json.dumps({"id": account_id, "email": None}),
        encoding="utf-8",
    )
    session = object.__new__(BrowserSession)
    session._auth_file = str(auth_path)
    session._identity_key = None
    session._identity_verified_context = None
    context = _FakeBrowserContext(
        _FakeResponse(_account_list_payload("person@gmail.com"))
    )

    with pytest.raises(RuntimeError, match="account identity could not be verified"):
        session._verify_account_identity_sync(_FakePage(context))

    assert session._identity_verified_context is None


def test_identity_probe_falls_back_to_myaccount_and_canonicalizes_gmail(tmp_path):
    session, _ = _identity_session(tmp_path, "user.name+pool@gmail.com")
    context = _RoutingIdentityContext(
        '<div data-email="username@gmail.com">signed in</div>'
    )

    session._verify_account_identity_sync(_FakePage(context))

    assert session._identity_verified_context is context
    assert len(context.identity_pages) == 1
    assert all(not page.closed for page in context.identity_pages)


def test_myaccount_fallback_rejects_login_redirect_html(tmp_path):
    session, sentinel = _identity_session(tmp_path, "expected@example.test")
    context = _RoutingIdentityContext(
        '<div data-email="expected@example.test">signed in</div>',
        final_url="https://accounts.google.com/ServiceLogin",
    )

    with pytest.raises(RuntimeError, match="account identity could not be verified"):
        session._verify_account_identity_sync(_FakePage(context))

    assert sentinel.read_text(encoding="utf-8") == "profile state"
    assert session._identity_verified_context is None


def test_identity_mismatch_fails_closed_without_deleting_profile(tmp_path, caplog):
    expected = "expected@example.test"
    observed = "different@example.test"
    session, sentinel = _identity_session(tmp_path, expected)
    context = _FakeBrowserContext(_FakeResponse(_account_list_payload(observed)))

    with pytest.raises(RuntimeError, match="account identity mismatch") as raised:
        session._verify_account_identity_sync(_FakePage(context))

    assert sentinel.read_text(encoding="utf-8") == "profile state"
    assert session._identity_verified_context is None
    assert expected not in str(raised.value)
    assert observed not in str(raised.value)
    assert expected not in caplog.text
    assert observed not in caplog.text


@pytest.mark.parametrize(
    "response",
    [
        _FakeResponse(")]}'\n[]"),
        _FakeResponse("not-json"),
        _FakeResponse("[]", ok=False),
    ],
)
def test_unobservable_identity_fails_closed(tmp_path, response):
    session, sentinel = _identity_session(tmp_path, "expected@example.test")
    context = _FakeBrowserContext(response)

    with pytest.raises(RuntimeError, match="account identity could not be verified"):
        session._verify_account_identity_sync(_FakePage(context))

    assert sentinel.exists()
    assert session._identity_verified_context is None


def test_close_resets_per_context_identity_and_template_state():
    session = object.__new__(BrowserSession)
    session._identity_verified_context = object()
    session._ctx = None
    session._browser = None
    session._cf = None
    session._playwright = None
    session._hook_page = object()
    session._snap_key = "snapshot-key"
    session._templates = {"models/test": {"body": "cached"}}
    session._bootstrap_template = {"body": "cached"}

    session._close_sync()

    assert session._identity_verified_context is None
    assert session._templates == {}
    assert session._bootstrap_template is None


def test_generation_auth_resolves_account_meta_and_fingerprint(tmp_path):
    account_dir = tmp_path / "accounts" / "acc_test"
    generation_dir = account_dir / "generations" / "gen_test"
    generation_dir.mkdir(parents=True)
    meta_path = account_dir / "meta.json"
    meta_path.write_text("{}", encoding="utf-8")
    auth_path = generation_dir / "auth.json"
    (generation_dir / "manifest.json").write_text(
        json.dumps({"fingerprint_key": "stable-account-key"}),
        encoding="utf-8",
    )

    assert BrowserSession._resolve_account_meta_path(str(auth_path)) == meta_path
    assert (
        BrowserSession._discover_generation_fingerprint_key(str(auth_path))
        == "stable-account-key"
    )
