"""Automated Google login directly into a persistent candidate profile.

This module deliberately does not register or activate the resulting profile.  A
caller must still run the normal Playground readiness probe before promoting a
candidate generation.  Credentials and exported browser state are kept out of
dataclass representations so accidental logging cannot disclose them.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import secrets
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

import pyotp

from aistudio_api.infrastructure.account.login_service import (
    LoginService,
    TerminalLoginStep,
)
from aistudio_api.infrastructure.browser.browser_engine import (
    async_launch_persistent_context,
    async_maximize_page_window,
    build_browser_context_options,
)
from aistudio_api.infrastructure.gateway.session import (
    AI_STUDIO_URL,
    GOOGLE_ACCOUNT_LIST_URL,
    GOOGLE_MY_ACCOUNT_URL,
    BrowserSession,
)


log = logging.getLogger("aistudio.persistent_login")

_COOKIE_ROUNDTRIP_HMAC_DOMAIN = b"playground.cookie-roundtrip.v1\x00"
_SAFE_LOGIN_STEP_KINDS = frozenset(
    {
        "choose_account",
        "selection",
        "manual",
        "phone",
        "email",
        "password",
        "recovery_email",
        "otp",
    }
)
_GOOGLE_SIGNIN_URL = "https://accounts.google.com/signin"
_LOGIN_DOMCONTENTLOADED_TIMEOUT_MS = 30_000
_LOGIN_DOMCONTENTLOADED_WALL_TIMEOUT = 30.0
_LOGIN_HYDRATION_MS = 2_500
_LOGIN_HYDRATION_WALL_TIMEOUT = 4.0
_TERMINAL_TYPE_DELAY_MS = 70
_TERMINAL_POST_SUBMIT_SETTLE_MS = {
    "email": 4_500,
    "password": 6_500,
    "recovery_email": 5_000,
    "otp": 5_000,
}
_TERMINAL_POST_SUBMIT_SETTLE_WALL_TIMEOUT = 8.0
_TERMINAL_INPUT_SELECTORS = {
    "email": ("#identifierId", "input[type='email']", "input[name='identifier']"),
    "password": ("input[type='password']", "input[name='Passwd']"),
    "recovery_email": ("input[type='email']",),
    "otp": (
        "input[autocomplete='one-time-code']",
        "input[name='totpPin']",
        "input[inputmode='numeric']",
        "input[type='tel']",
    ),
}
_TERMINAL_SUBMIT_SELECTORS = {
    "email": (
        "#identifierNext button",
        "#identifierNext",
        "button:has-text('Next')",
        "button:has-text('下一步')",
        "div[role='button']:has-text('Next')",
        "div[role='button']:has-text('下一步')",
    ),
    "password": (
        "#passwordNext button",
        "#passwordNext",
        "button:has-text('Next')",
        "button:has-text('下一步')",
        "div[role='button']:has-text('Next')",
        "div[role='button']:has-text('下一步')",
    ),
    "recovery_email": (
        "button:has-text('Next')",
        "button:has-text('继续')",
        "button:has-text('下一步')",
        "div[role='button']:has-text('Next')",
        "div[role='button']:has-text('继续')",
        "div[role='button']:has-text('下一步')",
    ),
    "otp": (
        "button:has-text('Next')",
        "button:has-text('Verify')",
        "button:has-text('继续')",
        "button:has-text('下一步')",
        "div[role='button']:has-text('Next')",
        "div[role='button']:has-text('Verify')",
        "div[role='button']:has-text('继续')",
        "div[role='button']:has-text('下一步')",
    ),
}
_EMAIL_TRANSITION_RETRY_SELECTORS = (
    "#identifierNext",
    "button:has-text('Next')",
    "button:has-text('下一步')",
)
_LIST_ACCOUNTS_BODY_TEXT_JS = """
() => document.body?.innerText ?? document.body?.textContent ?? ""
"""

PersistentLoginStatus = Literal[
    "completed",
    "manual_attention",
    "retryable",
    "failed",
]


@dataclass(frozen=True, slots=True)
class LoginCredentials:
    """In-memory login material.

    Every identity or authentication field is excluded from ``repr``.  Callers
    should construct this object only after decrypting a one-time credential
    envelope and should discard it after ``login`` returns.
    """

    email: str = field(repr=False)
    password: str = field(repr=False)
    totp_secret: str | None = field(default=None, repr=False)
    recovery_email: str | None = field(default=None, repr=False)
    ui_locale: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class PersistentLoginResult:
    """Sanitized outcome from a persistent-profile login attempt."""

    status: PersistentLoginStatus
    reason: str | None = None
    storage_state: dict[str, Any] | None = field(default=None, repr=False)

    @property
    def completed(self) -> bool:
        return self.status == "completed"


@dataclass(slots=True, repr=False)
class _PersistentLoginRunState:
    stage: str = "browser_launch"
    context: Any = field(default=None, repr=False)
    deadline_stage: str | None = None
    body_finished: bool = False
    close_task: asyncio.Task[bool] | None = field(default=None, repr=False)
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


_LOGIN_BLOCKER_JS = r"""
() => {
    // __persistent_login_blocker__
    const text = (document.body?.innerText || "").replace(/\s+/g, " ").toLowerCase();
    const hasCaptcha = Boolean(
        document.querySelector("iframe[src*='recaptcha'], iframe[src*='captcha'], [data-sitekey]")
    ) || text.includes("verify you're not a robot")
      || text.includes("verify you are not a robot")
      || text.includes("验证您不是机器人")
      || text.includes("验证码");
    if (hasCaptcha) return "captcha";
    if (
        text.includes("couldn't find your google account")
        || text.includes("could not find your google account")
        || text.includes("找不到您的 google 账号")
        || text.includes("找不到您的 google 帳戶")
        || text.includes("não foi possível encontrar sua conta do google")
        || text.includes("no se ha podido encontrar tu cuenta de google")
    ) return "account_not_found";
    if (
        text.includes("couldn't sign you in")
        || text.includes("could not sign you in")
    ) return "signin_failed";
    if (
        text.includes("wrong password")
        || text.includes("incorrect password")
        || text.includes("密码错误")
    ) return "credentials_rejected";
    if (
        text.includes("check your phone")
        || text.includes("tap yes")
        || text.includes("security key")
        || text.includes("passkey")
        || text.includes("qr code")
        || text.includes("在手机上")
        || text.includes("安全密钥")
        || text.includes("通行密钥")
    ) return "manual_challenge";
    return null;
}
"""

_EMAIL_STALL_DIAGNOSTIC_KEYS = frozenset(
    {
        "password_successor_visible",
        "account_not_found",
        "signin_failed",
        "captcha",
        "next_disabled",
        "email_value_missing",
    }
)
_EMAIL_STALL_DIAGNOSTIC_JS = r"""
() => {
    // __persistent_login_email_stall_diagnostic__
    const visible = (element) => {
        if (!element) return false;
        const style = window.getComputedStyle(element);
        const rect = element.getBoundingClientRect();
        return style.visibility !== "hidden"
            && style.display !== "none"
            && rect.width > 0
            && rect.height > 0;
    };
    const text = (document.body?.innerText || "")
        .replace(/\s+/g, " ")
        .toLowerCase();
    const password = document.querySelector(
        "input[type='password'], input[name='Passwd']"
    );
    const email = document.querySelector(
        "#identifierId, input[name='identifier'], input[type='email']"
    );
    const next = document.querySelector("#identifierNext");
    const accountNotFound = [
        "couldn't find your google account",
        "could not find your google account",
        "找不到您的 google 账号",
        "找不到您的 google 帳戶",
        "não foi possível encontrar sua conta do google",
        "no se ha podido encontrar tu cuenta de google",
    ].some((phrase) => text.includes(phrase));
    const signinFailed = [
        "couldn't sign you in",
        "could not sign you in",
    ].some((phrase) => text.includes(phrase));
    const captcha = Boolean(
        document.querySelector(
            "iframe[src*='recaptcha'], iframe[src*='captcha'], [data-sitekey]"
        )
    ) || text.includes("verify you're not a robot")
      || text.includes("verify you are not a robot")
      || text.includes("验证您不是机器人")
      || text.includes("验证码");
    return {
        password_successor_visible: visible(password),
        account_not_found: accountNotFound,
        signin_failed: signinFailed,
        captcha,
        next_disabled: visible(next) && Boolean(
            next.disabled || next.getAttribute("aria-disabled") === "true"
        ),
        email_value_missing: visible(email) && !(email.value || "").trim(),
    };
}
"""


_AISTUDIO_GATE_JS = r"""
() => {
    // __persistent_login_gate__
    const text = (document.body?.innerText || "").replace(/\s+/g, " ").toLowerCase();
    const unsupported = [
        "not available in your country",
        "not available in your region",
        "isn't available in your country",
        "isn't available in your region",
        "is not currently available in your region",
        "当前国家/地区不可用",
        "您所在的国家或地区尚不可用",
        "您所在的地区无法使用",
    ].some((phrase) => text.includes(phrase));
    const captcha = Boolean(
        document.querySelector("iframe[src*='recaptcha'], iframe[src*='captcha'], [data-sitekey]")
    ) || text.includes("verify you're not a robot")
      || text.includes("verify you are not a robot")
      || text.includes("验证您不是机器人");
    const terms = Boolean(document.querySelector("input[type='checkbox']"))
        || ((text.includes("terms") || text.includes("条款"))
            && (text.includes("privacy") || text.includes("隐私")));
    const projectApiKeyRequired = [
        "no api key",
        "no project selected",
        "select a project to continue",
        "select or import a project to continue",
        "import a project to continue",
        "select a project before continuing",
        "select or import a project before continuing",
        "import a project before continuing",
        "没有 api 密钥",
        "未选择项目",
        "请选择项目以继续",
        "请导入项目以继续",
    ].some((phrase) => text.includes(phrase));
    const ready = Boolean(
        window.default_MakerSuite
        || document.querySelector("textarea")
        || document.querySelector("[contenteditable='true']")
    );
    return { unsupported, captcha, terms, ready, projectApiKeyRequired };
}
"""


async def _close_context_cancellation_safe(
    context: Any,
    *,
    timeout: float,
) -> bool:
    """Close one context exactly once, with cancellation safety and a deadline."""

    try:
        close_result = context.close()
    except Exception:
        log.warning("persistent profile cleanup failed")
        return False
    if not inspect.isawaitable(close_result):
        return True

    close_task = asyncio.ensure_future(close_result)
    current_task = asyncio.current_task()
    caller_cancelled = False
    deadline = asyncio.get_running_loop().time() + timeout
    while not close_task.done():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            close_task.cancel()
            await asyncio.gather(close_task, return_exceptions=True)
            log.warning("persistent profile cleanup failed")
            if caller_cancelled:
                raise asyncio.CancelledError
            return False
        try:
            await asyncio.wait_for(asyncio.shield(close_task), timeout=remaining)
        except asyncio.CancelledError:
            # Shield keeps Chromium cleanup alive.  A caller may issue several
            # cancellations while close is flushing its persistent profile.
            caller_cancelled = caller_cancelled or bool(
                current_task is not None and current_task.cancelling()
            )
        except asyncio.TimeoutError:
            close_task.cancel()
            await asyncio.gather(close_task, return_exceptions=True)
            log.warning("persistent profile cleanup failed")
            if caller_cancelled:
                raise asyncio.CancelledError
            return False
        except Exception:
            # Retrieve and classify the completed task below without exposing
            # its potentially secret-bearing exception text.
            break

    try:
        close_task.result()
    except asyncio.CancelledError:
        log.warning("persistent profile cleanup failed")
        closed = False
    except Exception:
        # Browser failures can embed URLs or credentials in their messages.
        log.warning("persistent profile cleanup failed")
        closed = False
    else:
        closed = True

    if caller_cancelled:
        raise asyncio.CancelledError
    return closed


class PersistentProfileLoginService:
    """Populate a candidate Chromium profile with a verified Google session."""

    def __init__(
        self,
        *,
        login_timeout: float = 180.0,
        transition_timeout: float = 45.0,
        poll_interval: float = 0.5,
        navigation_timeout_ms: int = 60_000,
        close_timeout: float = 30.0,
        overall_timeout: float = 600.0,
        browser_launch_timeout: float = 90.0,
        auth_seed_timeout: float = 30.0,
        auth_seed_identity_timeout: float = 120.0,
        google_login_timeout: float = 360.0,
        aistudio_entry_timeout: float = 210.0,
        identity_timeout: float = 120.0,
        identity_read_timeout: float = 5.0,
        identity_page_close_timeout: float = 5.0,
        storage_timeout: float = 30.0,
        login_helper: LoginService | None = None,
    ) -> None:
        self._login_timeout = login_timeout
        self._transition_timeout = transition_timeout
        self._poll_interval = poll_interval
        self._navigation_timeout_ms = navigation_timeout_ms
        self._close_timeout = close_timeout
        self._overall_timeout = overall_timeout
        self._browser_launch_timeout = browser_launch_timeout
        self._auth_seed_timeout = auth_seed_timeout
        self._auth_seed_identity_timeout = auth_seed_identity_timeout
        self._google_login_timeout = google_login_timeout
        self._aistudio_entry_timeout = aistudio_entry_timeout
        self._identity_timeout = identity_timeout
        self._identity_read_timeout = identity_read_timeout
        self._identity_page_close_timeout = identity_page_close_timeout
        self._storage_timeout = storage_timeout
        self._helper = login_helper or LoginService()

    async def login(
        self,
        profile_dir: str | Path,
        credentials: LoginCredentials,
        stable_fingerprint_key: str,
        proxy_url: str | None,
        headless: bool = True,
        bootstrap_cookies: Sequence[Mapping[str, Any]] | None = None,
    ) -> PersistentLoginResult:
        """Login inside ``profile_dir`` and return a sanitized outcome.

        The context is always closed before returning so Chromium can flush the
        persistent profile.  This method never activates the candidate or deletes
        it on failure.
        """

        if not self._credentials_are_valid(credentials) or not stable_fingerprint_key:
            return PersistentLoginResult("failed", "credentials_invalid")

        run = _PersistentLoginRunState()
        flow_task = asyncio.create_task(
            self._run_login_flow(
                run,
                profile_dir=profile_dir,
                credentials=credentials,
                stable_fingerprint_key=stable_fingerprint_key,
                proxy_url=proxy_url,
                headless=headless,
                bootstrap_cookies=bootstrap_cookies,
            )
        )
        watchdog_task = asyncio.create_task(
            self._watch_login_deadline(run, flow_task)
        )
        try:
            done, _pending = await asyncio.wait(
                {flow_task, watchdog_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if run.deadline_stage is not None:
                await asyncio.gather(watchdog_task, return_exceptions=True)
                if not flow_task.done():
                    await self._cancel_task_bounded(
                        flow_task,
                        timeout=0.0,
                    )
                return PersistentLoginResult(
                    "retryable",
                    f"{run.deadline_stage}_timeout",
                )
            if flow_task not in done:
                await asyncio.shield(flow_task)
            return flow_task.result()
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                cleanup_task = asyncio.create_task(
                    self._stop_login_flow(
                        run,
                        flow_task,
                        watchdog_task=watchdog_task,
                    )
                )
                while not cleanup_task.done():
                    try:
                        await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        continue
                await asyncio.gather(cleanup_task, return_exceptions=True)
            raise
        finally:
            if not watchdog_task.done():
                watchdog_task.cancel()
            await asyncio.gather(watchdog_task, return_exceptions=True)

    async def _run_login_flow(
        self,
        run: _PersistentLoginRunState,
        *,
        profile_dir: str | Path,
        credentials: LoginCredentials,
        stable_fingerprint_key: str,
        proxy_url: str | None,
        headless: bool,
        bootstrap_cookies: Sequence[Mapping[str, Any]] | None,
    ) -> PersistentLoginResult:
        context = None
        result: PersistentLoginResult | None = None
        close_succeeded = True
        try:
            # This in-task timeout preserves ordinary asyncio stage
            # classification.  The independent watchdog in ``login`` is the
            # actual hard wall: it closes the browser transport even when a
            # Playwright await delays or consumes task cancellation.
            async with asyncio.timeout(self._overall_timeout):
                async with asyncio.timeout(self._browser_launch_timeout):
                    candidate_dir = Path(profile_dir)
                    candidate_dir.mkdir(parents=True, exist_ok=True)
                    context_options = build_browser_context_options(headless=headless)
                    context = await async_launch_persistent_context(
                        str(candidate_dir),
                        headless=headless,
                        stable_fingerprint_key=stable_fingerprint_key,
                        proxy_url=proxy_url,
                        **context_options,
                    )
                    run.context = context
                    pages = list(getattr(context, "pages", []) or [])
                    page = pages[0] if pages else await context.new_page()
                    await async_maximize_page_window(page, headless=headless)

                if bootstrap_cookies:
                    run.stage = "auth_seed"
                    async with asyncio.timeout(self._auth_seed_timeout):
                        submitted_cookies = [
                            dict(cookie) for cookie in bootstrap_cookies
                        ]
                        await context.add_cookies(submitted_cookies)
                        try:
                            submitted, visible, missing = (
                                await self._verify_seed_cookie_roundtrip(
                                    context,
                                    submitted_cookies,
                                )
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            submitted = len(submitted_cookies)
                            visible = 0
                            missing = submitted
                            log.warning(
                                "bootstrap cookie roundtrip unavailable: "
                                "submitted=%d visible=%d missing=%d",
                                submitted,
                                visible,
                                missing,
                            )
                        else:
                            log.info(
                                "bootstrap cookie roundtrip counts: "
                                "submitted=%d visible=%d missing=%d",
                                submitted,
                                visible,
                                missing,
                            )

                login_result: PersistentLoginResult | None = None
                if bootstrap_cookies and result is None:
                    run.stage = "auth_seed_identity_probe"
                    seeded_identity: PersistentLoginResult | None = None
                    seed_requires_direct_login = False
                    try:
                        async with asyncio.timeout(
                            self._auth_seed_identity_timeout
                        ):
                            seeded_identity = await self._verify_identity(
                                context,
                                credentials.email,
                                allow_html_fallback=True,
                            )
                    except TimeoutError:
                        # A stale or exit-IP-bound Cookie seed is only an
                        # optimization failure.  Continue with the normal
                        # credential flow while the outer overall deadline
                        # still provides the hard wall-clock bound.
                        seed_requires_direct_login = True
                    if seeded_identity is not None and seeded_identity.completed:
                        login_result = PersistentLoginResult("completed")
                    elif (
                        seeded_identity is not None
                        and seeded_identity.status == "failed"
                    ):
                        result = seeded_identity
                    elif (
                        seeded_identity is not None
                        and seeded_identity.status != "retryable"
                    ):
                        result = seeded_identity
                    else:
                        seed_requires_direct_login = True

                    if seed_requires_direct_login and result is None:
                        run.stage = "auth_seed_cleanup"
                        try:
                            async with asyncio.timeout(self._auth_seed_timeout):
                                await context.clear_cookies()
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.warning("bootstrap cookie cleanup failed")
                            result = PersistentLoginResult(
                                "retryable",
                                "auth_seed_cleanup_failed",
                            )

                if result is None and login_result is None:
                    run.stage = "google_login"
                    async with asyncio.timeout(self._google_login_timeout):
                        login_result = await self._drive_google_login(
                            page,
                            credentials,
                        )
                if (
                    result is None
                    and login_result is not None
                    and not login_result.completed
                ):
                    result = login_result
                elif result is None:
                    run.stage = "aistudio_entry"
                    async with asyncio.timeout(self._aistudio_entry_timeout):
                        gate_result = await self._enter_aistudio(page)
                    if not gate_result.completed:
                        result = gate_result
                    else:
                        run.stage = "identity_probe"
                        async with asyncio.timeout(self._identity_timeout):
                            identity_result = await self._verify_identity(
                                context,
                                credentials.email,
                            )
                        if not identity_result.completed:
                            result = identity_result
                        else:
                            run.stage = "storage_export"
                            async with asyncio.timeout(self._storage_timeout):
                                storage_state = await context.storage_state()
                            result = PersistentLoginResult(
                                "completed",
                                storage_state=storage_state,
                            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Exception messages from browsers and proxies may contain URLs or
            # credentials.  Keep the log and returned result deliberately static.
            timeout = self._is_timeout_error(exc)
            reason = f"{run.stage}_{'timeout' if timeout else 'failed'}"
            log.warning("persistent profile login failed at stage %s", run.stage)
            result = PersistentLoginResult("retryable", reason)
        finally:
            run.body_finished = True
            if context is not None:
                close_succeeded = await self._close_login_context_once(
                    run,
                )
        if not close_succeeded:
            return PersistentLoginResult("retryable", "profile_cleanup_failed")
        return result or PersistentLoginResult("retryable", "login_failed")

    async def _watch_login_deadline(
        self,
        run: _PersistentLoginRunState,
        flow_task: asyncio.Task[PersistentLoginResult],
    ) -> None:
        await asyncio.sleep(self._overall_timeout)
        if run.body_finished:
            return
        run.deadline_stage = run.stage
        await self._stop_login_flow(run, flow_task)

    async def _close_login_context_once(
        self,
        run: _PersistentLoginRunState,
    ) -> bool:
        async with run.close_lock:
            context = run.context
            if context is None:
                return True
            if run.close_task is None:
                run.close_task = asyncio.create_task(
                    _close_context_cancellation_safe(
                        context,
                        timeout=self._close_timeout,
                    )
                )
                run.close_task.add_done_callback(self._consume_background_task)
            close_task = run.close_task
        try:
            return bool(await asyncio.shield(close_task))
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _stop_login_flow(
        self,
        run: _PersistentLoginRunState,
        flow_task: asyncio.Task[PersistentLoginResult],
        *,
        watchdog_task: asyncio.Task[None] | None = None,
    ) -> None:
        loop = asyncio.get_running_loop()
        cleanup_deadline = loop.time() + self._close_timeout
        if watchdog_task is not None and not watchdog_task.done():
            watchdog_task.cancel()

        close_waiter = asyncio.create_task(
            self._close_login_context_once(run)
        )
        # Give the independent close task the first opportunity to tear down the
        # browser transport before cancellation reaches a stuck Playwright await.
        await asyncio.sleep(0)
        if not flow_task.done():
            flow_task.cancel()

        remaining = max(0.0, cleanup_deadline - loop.time())
        if not close_waiter.done() and remaining > 0:
            await asyncio.wait({close_waiter}, timeout=remaining)
        if not close_waiter.done():
            close_waiter.cancel()
        await asyncio.gather(close_waiter, return_exceptions=True)

        remaining = max(0.0, cleanup_deadline - loop.time())
        await self._cancel_task_bounded(flow_task, timeout=remaining)

        # Browser launch may publish a context only after swallowing its first
        # cancellation.  Re-check once so that a late context still joins the
        # same exactly-once close coordinator.
        if run.context is not None and run.close_task is None:
            late_close = asyncio.create_task(
                self._close_login_context_once(run)
            )
            remaining = max(0.0, cleanup_deadline - loop.time())
            if remaining > 0:
                await asyncio.wait({late_close}, timeout=remaining)
            if not late_close.done():
                late_close.cancel()
            await asyncio.gather(late_close, return_exceptions=True)

        if watchdog_task is not None:
            await asyncio.gather(watchdog_task, return_exceptions=True)

    @staticmethod
    async def _cancel_task_bounded(
        task: asyncio.Task[Any],
        *,
        timeout: float,
    ) -> bool:
        if task.done():
            await asyncio.gather(task, return_exceptions=True)
            return True

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        # A Playwright coroutine may consume one cancellation while unwinding an
        # RPC.  Re-issue cancellation in bounded slices, but never wait past the
        # cleanup deadline.
        for _attempt in range(4):
            task.cancel()
            await asyncio.sleep(0)
            if task.done():
                await asyncio.gather(task, return_exceptions=True)
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            done, _pending = await asyncio.wait(
                {task},
                timeout=remaining / (4 - _attempt),
            )
            if done:
                await asyncio.gather(task, return_exceptions=True)
                return True

        task.cancel()
        await asyncio.sleep(0)
        if task.done():
            await asyncio.gather(task, return_exceptions=True)
            return True
        task.add_done_callback(
            PersistentProfileLoginService._consume_background_task
        )
        return False

    @staticmethod
    def _consume_background_task(task: asyncio.Task[Any]) -> None:
        try:
            task.result()
        except BaseException:
            pass

    @staticmethod
    async def _verify_seed_cookie_roundtrip(
        context: Any,
        submitted_cookies: Sequence[Mapping[str, Any]],
    ) -> tuple[int, int, int]:
        target_urls = [
            PersistentProfileLoginService._cookie_target_url(cookie)
            for cookie in submitted_cookies
        ]
        observed = context.cookies(target_urls)
        if inspect.isawaitable(observed):
            observed = await observed
        if not isinstance(observed, list):
            raise RuntimeError("cookie roundtrip unavailable")

        ephemeral_key = secrets.token_bytes(32)
        expected_digests = Counter(
            PersistentProfileLoginService._cookie_tuple_hmac(
                ephemeral_key,
                cookie,
            )
            for cookie in submitted_cookies
        )
        visible_digests = Counter(
            PersistentProfileLoginService._cookie_tuple_hmac(
                ephemeral_key,
                cookie,
            )
            for cookie in observed
            if isinstance(cookie, Mapping)
        )
        missing = sum((expected_digests - visible_digests).values())
        return len(submitted_cookies), len(observed), missing

    @staticmethod
    def _cookie_target_url(cookie: Mapping[str, Any]) -> str:
        raw_url = cookie.get("url")
        if isinstance(raw_url, str) and raw_url:
            return raw_url
        domain = cookie.get("domain")
        path = cookie.get("path")
        if (
            not isinstance(domain, str)
            or not domain.lstrip(".")
            or not isinstance(path, str)
            or not path.startswith("/")
        ):
            raise RuntimeError("cookie roundtrip unavailable")
        scheme = "https" if cookie.get("secure") is True else "http"
        return f"{scheme}://{domain.lstrip('.')}{path}"

    @staticmethod
    def _cookie_tuple_hmac(
        key: bytes,
        cookie: Mapping[str, Any],
    ) -> bytes:
        name = cookie.get("name")
        value = cookie.get("value")
        raw_url = cookie.get("url")
        if not isinstance(name, str) or not isinstance(value, str):
            raise RuntimeError("cookie roundtrip unavailable")
        if isinstance(raw_url, str) and raw_url:
            parsed = urlsplit(raw_url)
            if not parsed.hostname:
                raise RuntimeError("cookie roundtrip unavailable")
            domain = parsed.hostname.casefold()
            pathname = parsed.path or "/"
            path = pathname[: pathname.rfind("/") + 1] or "/"
        else:
            domain = cookie.get("domain")
            path = cookie.get("path")
            if not isinstance(domain, str) or not isinstance(path, str):
                raise RuntimeError("cookie roundtrip unavailable")
            domain = domain.casefold()
        partition_key = cookie.get("partitionKey", "")
        if not isinstance(partition_key, str):
            raise RuntimeError("cookie roundtrip unavailable")
        if partition_key:
            partition = urlsplit(partition_key)
            if not partition.hostname:
                raise RuntimeError("cookie roundtrip unavailable")
            partition_key = (
                f"{partition.scheme.casefold()}://{partition.hostname.casefold()}"
            )
        payload = json.dumps(
            (name, value, domain, path, partition_key),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hmac.digest(
            key,
            _COOKIE_ROUNDTRIP_HMAC_DOMAIN + payload,
            "sha256",
        )

    @staticmethod
    def _credentials_are_valid(credentials: LoginCredentials) -> bool:
        normalized_email = credentials.email.strip()
        return (
            normalized_email.count("@") == 1
            and not any(char.isspace() for char in normalized_email)
            and bool(credentials.password)
        )

    async def _drive_google_login(
        self,
        page: Any,
        credentials: LoginCredentials,
    ) -> PersistentLoginResult:
        navigation_error = await self._goto_with_retries(
            page,
            self._build_google_signin_url(credentials.ui_locale),
        )
        if navigation_error is not None:
            return self._stage_failure("login_navigation", navigation_error)
        try:
            await self._settle_google_signin_navigation(page)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return self._stage_failure("login_navigation", exc)
        deadline = time.monotonic() + self._login_timeout
        email_transition_retry_used = False

        while time.monotonic() < deadline:
            if not self._is_google_login_url(getattr(page, "url", "")):
                return PersistentLoginResult("completed")

            try:
                step = await self._helper._detect_terminal_step(page)
            except Exception as exc:
                return self._stage_failure("login_step_detection", exc)
            if step is None:
                # Navigation can complete while step detection is running.
                if not self._is_google_login_url(getattr(page, "url", "")):
                    return PersistentLoginResult("completed")
                try:
                    blocker = await self._detect_login_blocker(page)
                except Exception as exc:
                    return self._stage_failure("login_blocker_detection", exc)
                blocker_result = self._login_blocker_result(blocker)
                if blocker_result is not None:
                    return blocker_result
                await asyncio.sleep(self._poll_interval)
                continue

            try:
                action = await self._apply_login_step(page, step, credentials)
            except Exception as exc:
                safe_kind = self._safe_login_step_kind(step.kind)
                return self._stage_failure(
                    f"login_{safe_kind}_submission",
                    exc,
                )
            if action is not None:
                return action

            try:
                progressed = await self._helper._wait_for_step_transition(
                    page,
                    step.signature(),
                    timeout=self._transition_timeout,
                )
            except Exception as exc:
                # Google replaces the document immediately after a successful
                # submit.  Playwright then raises "execution context destroyed"
                # while the helper is polling the old page.  That is expected
                # navigation, so re-enter the main loop and detect the new step.
                if self._is_expected_navigation_replacement(exc):
                    await asyncio.sleep(self._poll_interval)
                    progressed = True
                else:
                    return self._stage_failure("login_step_transition", exc)
            if not progressed:
                blocker = await self._detect_login_blocker(page)
                blocker_result = self._login_blocker_result(blocker)
                if blocker_result is not None:
                    return blocker_result
                if step.kind == "email" and not email_transition_retry_used:
                    # The known Google identifier form can accept Enter at the
                    # Playwright API while ignoring the form action itself.  Do
                    # one bounded, identifier-only click retry after the first
                    # full transition window; never apply this to later login
                    # stages or repeat it within the same login attempt.
                    email_transition_retry_used = True
                    clicked = await self._click_first_visible(
                        page,
                        list(_EMAIL_TRANSITION_RETRY_SELECTORS),
                    )
                    if clicked:
                        try:
                            progressed = await self._helper._wait_for_step_transition(
                                page,
                                step.signature(),
                                timeout=self._transition_timeout,
                            )
                        except Exception as exc:
                            if self._is_expected_navigation_replacement(exc):
                                await asyncio.sleep(self._poll_interval)
                                progressed = True
                            else:
                                return self._stage_failure(
                                    "login_step_transition",
                                    exc,
                                )
                        if progressed:
                            continue
                        blocker = await self._detect_login_blocker(page)
                        blocker_result = self._login_blocker_result(blocker)
                        if blocker_result is not None:
                            return blocker_result
                if step.kind == "email":
                    return await self._diagnose_email_stall(page)
                return PersistentLoginResult(
                    "retryable",
                    f"login_{self._safe_login_step_kind(step.kind)}_stalled",
                )

        return PersistentLoginResult("retryable", "login_timeout")

    @staticmethod
    def _safe_login_step_kind(value: object) -> str:
        if isinstance(value, str) and value in _SAFE_LOGIN_STEP_KINDS:
            return value
        return "unknown"

    @staticmethod
    def _stage_failure(stage: str, exc: BaseException) -> PersistentLoginResult:
        """Return a diagnostic code without exposing an upstream exception."""
        timeout = PersistentProfileLoginService._is_timeout_error(exc)
        suffix = "timeout" if timeout else "failed"
        return PersistentLoginResult("retryable", f"{stage}_{suffix}")

    @staticmethod
    def _is_timeout_error(exc: BaseException) -> bool:
        """Recognize asyncio and Playwright timeouts without retaining details."""

        return isinstance(exc, TimeoutError) or type(exc).__name__ in {
            "TimeoutError",
            "PlaywrightTimeoutError",
        }

    @staticmethod
    def _is_expected_navigation_replacement(exc: BaseException) -> bool:
        """Separate a successful document swap from other Playwright failures."""

        if PersistentProfileLoginService._is_timeout_error(exc):
            return False
        try:
            message = str(exc).casefold()
        except Exception:
            return False
        return "execution context was destroyed" in message

    async def _apply_login_step(
        self,
        page: Any,
        step: TerminalLoginStep,
        credentials: LoginCredentials,
    ) -> PersistentLoginResult | None:
        if step.kind == "choose_account":
            if await self._choose_expected_account(page, credentials.email):
                return None
            if await self._click_first_visible(
                page,
                [
                    "div[role='link']:has-text('Use another account')",
                    "div[role='button']:has-text('Use another account')",
                    "div[role='link']:has-text('使用其他账号')",
                    "div[role='button']:has-text('使用其他账号')",
                ],
            ):
                return None
            return PersistentLoginResult("manual_attention", "account_chooser_unavailable")

        if step.kind == "selection":
            selected = await self._choose_verification_method(page, step, credentials)
            if selected:
                return None
            return PersistentLoginResult(
                "manual_attention",
                "verification_method_unavailable",
            )

        if step.kind == "manual":
            if (credentials.totp_secret or credentials.recovery_email) and (
                await self._helper._switch_login_method(page)
            ):
                return None
            return PersistentLoginResult("manual_attention", "manual_challenge")

        if step.kind == "phone":
            return PersistentLoginResult("manual_attention", "phone_verification")

        value: str | None
        if step.kind == "email":
            value = credentials.email.strip()
        elif step.kind == "password":
            value = credentials.password
        elif step.kind == "recovery_email":
            value = credentials.recovery_email
            if not value:
                return PersistentLoginResult("manual_attention", "recovery_email_required")
        elif step.kind == "otp":
            # OOTP/SMS fields can look identical to an Authenticator field.  Do
            # not risk submitting a TOTP unless Google's URL classified it as
            # the Authenticator challenge.
            if step.phase != "totp":
                return PersistentLoginResult("manual_attention", "one_time_code_required")
            value = self._generate_totp(credentials.totp_secret)
            if value is None:
                return PersistentLoginResult("manual_attention", "totp_required")
        else:
            return PersistentLoginResult("manual_attention", "unsupported_login_step")

        applied = await self._submit_terminal_value(page, step, value)
        if not applied:
            safe_kind = self._safe_login_step_kind(step.kind)
            return PersistentLoginResult(
                "retryable",
                f"login_{safe_kind}_form_unavailable",
            )
        return None

    async def _submit_terminal_value(
        self,
        page: Any,
        step: TerminalLoginStep,
        value: str,
    ) -> bool:
        locator = await self._find_visible_locator(
            page,
            list(_TERMINAL_INPUT_SELECTORS.get(step.kind, ())),
        )
        if locator is None:
            return False
        await locator.click()
        await locator.fill("")
        await self._type_terminal_value(locator, value)

        try:
            keyboard = getattr(page, "keyboard", None)
            press_enter = getattr(keyboard, "press", None)
            if not callable(press_enter):
                press_enter = locator.press
            result = press_enter("Enter")
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            submit = await self._find_visible_locator(
                page,
                list(_TERMINAL_SUBMIT_SELECTORS.get(step.kind, ())),
            )
            if submit is None:
                return False
            await submit.click()

        settle_ms = _TERMINAL_POST_SUBMIT_SETTLE_MS.get(step.kind)
        if settle_ms is not None:
            await self._wait_for_page_timeout(
                page,
                settle_ms,
                wall_timeout=_TERMINAL_POST_SUBMIT_SETTLE_WALL_TIMEOUT,
            )
        return True

    @staticmethod
    async def _type_terminal_value(locator: Any, value: str) -> None:
        """Type like the known-good login flow without retaining the value."""

        type_value = getattr(locator, "press_sequentially", None)
        if not callable(type_value):
            type_value = getattr(locator, "type", None)
        if not callable(type_value):
            raise RuntimeError("terminal input does not support sequential typing")
        try:
            result = type_value(value, delay=_TERMINAL_TYPE_DELAY_MS)
        except TypeError:
            # Older Playwright-compatible fakes may omit the optional delay
            # keyword.  A Python signature error occurs before their body runs.
            result = type_value(value)
        if inspect.isawaitable(result):
            await result

    @staticmethod
    async def _wait_for_page_timeout(
        page: Any,
        milliseconds: int,
        *,
        wall_timeout: float,
    ) -> None:
        wait_for_timeout = getattr(page, "wait_for_timeout", None)
        async with asyncio.timeout(wall_timeout):
            if callable(wait_for_timeout):
                result = wait_for_timeout(milliseconds)
                if inspect.isawaitable(result):
                    await result
            else:
                await asyncio.sleep(milliseconds / 1000)

    @staticmethod
    def _build_google_signin_url(ui_locale: str | None) -> str:
        if not isinstance(ui_locale, str) or not ui_locale.strip():
            return _GOOGLE_SIGNIN_URL
        return f"{_GOOGLE_SIGNIN_URL}?{urlencode({'hl': ui_locale.strip()})}"

    async def _settle_google_signin_navigation(self, page: Any) -> None:
        wait_for_load_state = getattr(page, "wait_for_load_state", None)
        if callable(wait_for_load_state):
            async with asyncio.timeout(_LOGIN_DOMCONTENTLOADED_WALL_TIMEOUT):
                try:
                    load_result = wait_for_load_state(
                        "domcontentloaded",
                        timeout=_LOGIN_DOMCONTENTLOADED_TIMEOUT_MS,
                    )
                except TypeError:
                    # Minimal fakes and older compatibility wrappers may expose
                    # only the positional state argument.  The outer wall clock
                    # remains authoritative in that case.
                    load_result = wait_for_load_state("domcontentloaded")
                if inspect.isawaitable(load_result):
                    await load_result
        await self._wait_for_page_timeout(
            page,
            _LOGIN_HYDRATION_MS,
            wall_timeout=_LOGIN_HYDRATION_WALL_TIMEOUT,
        )

    @staticmethod
    def _generate_totp(secret: str | None) -> str | None:
        if not secret:
            return None
        try:
            normalized = "".join(secret.split())
            return pyotp.TOTP(normalized).now()
        except Exception:
            return None

    async def _choose_expected_account(self, page: Any, email: str) -> bool:
        try:
            return bool(
                await page.evaluate(
                    """
                    (expected) => {
                        // __persistent_login_choose_account__
                        const normalized = expected.trim().toLowerCase();
                        const candidate = Array.from(document.querySelectorAll('[data-identifier]'))
                            .find((node) => (node.getAttribute('data-identifier') || '')
                                .trim().toLowerCase() === normalized);
                        if (!candidate) return false;
                        candidate.click();
                        return true;
                    }
                    """,
                    email,
                )
            )
        except Exception:
            return False

    async def _choose_verification_method(
        self,
        page: Any,
        step: TerminalLoginStep,
        credentials: LoginCredentials,
    ) -> bool:
        preferences: list[tuple[str, ...]] = []
        if credentials.totp_secret:
            preferences.append(
                (
                    "authenticator",
                    "身份验证器",
                    "动态验证码",
                )
            )
        if credentials.recovery_email:
            preferences.append(
                (
                    "recovery email",
                    "恢复邮箱",
                    "辅助邮箱",
                    "e-mail de recuperação",
                )
            )

        normalized_options = [option.casefold() for option in step.options]
        for keywords in preferences:
            for index, option in enumerate(normalized_options):
                if any(keyword in option for keyword in keywords):
                    return bool(
                        await self._helper._choose_selection_from_terminal(
                            page,
                            str(index + 1),
                        )
                    )

        fallback_selectors: list[str] = []
        if credentials.totp_secret:
            fallback_selectors.extend(
                [
                    "div[role='button']:has-text('Authenticator')",
                    "div[role='link']:has-text('Authenticator')",
                    "button:has-text('Authenticator')",
                    "a:has-text('Authenticator')",
                    "li:has-text('Authenticator')",
                    "[role='link']:has-text('Google Authenticator')",
                    "div[role='button']:has-text('身份验证器')",
                    "div[role='link']:has-text('身份验证器')",
                    "li:has-text('身份验证器')",
                ]
            )
        if credentials.recovery_email:
            fallback_selectors.extend(
                [
                    "div[role='button']:has-text('Recovery email')",
                    "div[role='link']:has-text('Recovery email')",
                    "button:has-text('Recovery email')",
                    "a:has-text('Recovery email')",
                    "li:has-text('Recovery email')",
                    "div[role='button']:has-text('恢复邮箱')",
                    "div[role='link']:has-text('恢复邮箱')",
                    "div[role='button']:has-text('辅助邮箱')",
                    "div[role='link']:has-text('辅助邮箱')",
                    "div[role='button']:has-text('e-mail de recuperação')",
                    "div[role='link']:has-text('e-mail de recuperação')",
                ]
            )
        return await self._click_first_visible(page, fallback_selectors)

    async def _detect_login_blocker(self, page: Any) -> str | None:
        try:
            result = await page.evaluate(_LOGIN_BLOCKER_JS)
        except Exception:
            return None
        return result if result in {
            "account_not_found",
            "captcha",
            "credentials_rejected",
            "manual_challenge",
            "signin_failed",
        } else None

    @staticmethod
    def _login_blocker_result(blocker: object) -> PersistentLoginResult | None:
        if blocker in {
            "account_not_found",
            "credentials_rejected",
            "signin_failed",
        }:
            return PersistentLoginResult("failed", blocker)
        if blocker in {"captcha", "manual_challenge"}:
            return PersistentLoginResult("manual_attention", blocker)
        return None

    async def _diagnose_email_stall(self, page: Any) -> PersistentLoginResult:
        fallback = PersistentLoginResult("retryable", "login_email_stalled")
        value: Any = None
        try:
            value = await page.evaluate(_EMAIL_STALL_DIAGNOSTIC_JS)
            if not isinstance(value, dict):
                return fallback
            flags = {
                key: value.get(key) is True
                for key in _EMAIL_STALL_DIAGNOSTIC_KEYS
            }
        except asyncio.CancelledError:
            raise
        except Exception:
            return fallback
        finally:
            if isinstance(value, dict):
                value.clear()

        if flags["captcha"]:
            return PersistentLoginResult("manual_attention", "captcha")
        if flags["account_not_found"]:
            return PersistentLoginResult("failed", "account_not_found")
        if flags["signin_failed"]:
            return PersistentLoginResult("failed", "signin_failed")
        if flags["password_successor_visible"]:
            return PersistentLoginResult(
                "retryable",
                "login_password_successor_visible",
            )
        if flags["email_value_missing"]:
            return PersistentLoginResult(
                "retryable",
                "login_email_value_missing",
            )
        if flags["next_disabled"]:
            return PersistentLoginResult(
                "retryable",
                "login_email_next_disabled",
            )
        return fallback

    async def _enter_aistudio(self, page: Any) -> PersistentLoginResult:
        navigation_error = await self._goto_with_retries(page, AI_STUDIO_URL)
        if navigation_error is not None:
            return self._stage_failure("aistudio_navigation", navigation_error)
        if self._is_google_login_url(getattr(page, "url", "")):
            return PersistentLoginResult("retryable", "session_not_authenticated")

        acted = False
        for _ in range(4):
            state = await self._read_aistudio_gate(page)
            if state.get("unsupported"):
                return PersistentLoginResult("failed", "unsupported_region")
            if state.get("captcha"):
                return PersistentLoginResult("manual_attention", "captcha")

            cookie_clicked = await self._click_first_visible(
                page,
                [
                    "button:has-text('Accept all')",
                    "button:has-text('Accept all cookies')",
                    "button:has-text('接受全部')",
                    "button:has-text('全部接受')",
                ],
            )
            checkbox = None
            terms_clicked = False
            if state.get("terms"):
                checkbox = await self._find_visible_locator(page, ["input[type='checkbox']"])
                if checkbox is not None:
                    try:
                        await checkbox.check()
                    except Exception:
                        await checkbox.click()
                    acted = True

                terms_clicked = await self._click_first_visible(
                    page,
                    [
                        "button:has-text('I agree')",
                        "button:has-text('Agree')",
                        "button:has-text('Continue')",
                        "button:has-text('Get started')",
                        "button:has-text('我同意')",
                        "button:has-text('继续')",
                        "button:has-text('开始使用')",
                    ],
                )
            acted = acted or cookie_clicked or terms_clicked
            if state.get("ready") and not state.get("terms"):
                return PersistentLoginResult("completed")
            if cookie_clicked or checkbox is not None or terms_clicked:
                await asyncio.sleep(self._poll_interval)
                continue
            if state.get("terms"):
                break
            if state.get("project_api_key_required") and not state.get("ready"):
                return PersistentLoginResult(
                    "manual_attention",
                    "project_api_key_required",
                )
            # The structured identity probe below remains the hard auth check;
            # AI Studio sometimes renders no textarea until a model is chosen.
            return PersistentLoginResult("completed")

        final_state = await self._read_aistudio_gate(page)
        if final_state.get("unsupported"):
            return PersistentLoginResult("failed", "unsupported_region")
        if final_state.get("captcha"):
            return PersistentLoginResult("manual_attention", "captcha")
        if final_state.get("terms") and not final_state.get("ready"):
            return PersistentLoginResult("manual_attention", "terms_confirmation_required")
        if final_state.get("ready"):
            return PersistentLoginResult("completed")
        if final_state.get("project_api_key_required"):
            return PersistentLoginResult(
                "manual_attention",
                "project_api_key_required",
            )
        if acted:
            return PersistentLoginResult("completed")
        return PersistentLoginResult("completed")

    async def _goto_with_retries(
        self,
        page: Any,
        url: str,
        *,
        attempts: int = 3,
    ) -> BaseException | None:
        """Navigate through a flaky residential proxy without leaking URLs."""
        last_error: BaseException | None = None
        for attempt in range(attempts):
            try:
                # The step/UI detector is the actual readiness gate.
                await page.goto(
                    url,
                    wait_until="commit",
                    timeout=self._navigation_timeout_ms,
                )
                return None
            except Exception as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(self._poll_interval)
        return last_error

    async def _read_aistudio_gate(self, page: Any) -> dict[str, bool]:
        try:
            value = await page.evaluate(_AISTUDIO_GATE_JS)
        except Exception:
            value = None
        if not isinstance(value, dict):
            return {}
        return {
            "unsupported": bool(value.get("unsupported")),
            "captcha": bool(value.get("captcha")),
            "terms": bool(value.get("terms")),
            "ready": bool(value.get("ready")),
            "project_api_key_required": bool(
                value.get("projectApiKeyRequired")
            ),
        }

    async def _verify_identity(
        self,
        context: Any,
        expected_email: str,
        *,
        allow_html_fallback: bool = True,
    ) -> PersistentLoginResult:
        list_accounts_result = await self._verify_identity_from_list_accounts(
            context,
            expected_email,
        )
        if list_accounts_result is not None:
            return list_accounts_result
        if not allow_html_fallback:
            return PersistentLoginResult("retryable", "identity_unverified")

        canonical_expected = BrowserSession._canonical_google_email(expected_email)
        for _attempt in range(2):
            probe_page = None
            identity_matches = False
            close_succeeded = False
            try:
                probe_page = await context.new_page()
                response = await probe_page.goto(
                    GOOGLE_MY_ACCOUNT_URL,
                    wait_until="commit",
                    timeout=30_000,
                )
                if response is None or not bool(response.ok):
                    continue
                await probe_page.wait_for_timeout(2_000)
                if not BrowserSession._is_authenticated_my_account_url(
                    getattr(probe_page, "url", "")
                ):
                    continue
                async with asyncio.timeout(self._identity_read_timeout):
                    html = probe_page.content()
                    if inspect.isawaitable(html):
                        html = await html
                identity_matches = canonical_expected in (
                    BrowserSession._canonical_emails_in_html(html)
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                identity_matches = False
            finally:
                if probe_page is not None:
                    close_succeeded = await self._close_identity_probe_page(
                        probe_page
                    )
            if identity_matches and close_succeeded:
                return PersistentLoginResult("completed")

        return PersistentLoginResult("retryable", "identity_unverified")

    async def _verify_identity_from_list_accounts(
        self,
        context: Any,
        expected_email: str,
    ) -> PersistentLoginResult | None:
        canonical_expected = BrowserSession._canonical_google_email(expected_email)
        for _attempt in range(2):
            probe_page = None
            observed_email = None
            close_succeeded = False
            try:
                # BrowserContext.request is a separate API request stack.  It
                # can miss partitioned/encrypted cookies held by the persistent
                # Chromium profile.  A disposable page uses the actual browser
                # network stack while leaving the AI Studio hook page intact.
                probe_page = await context.new_page()
                response = await probe_page.goto(
                    GOOGLE_ACCOUNT_LIST_URL,
                    wait_until="commit",
                    timeout=15_000,
                )
                if response is None or not bool(response.ok):
                    continue
                observed_email = await self._read_list_accounts_identity(
                    probe_page,
                    response,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                observed_email = None
            finally:
                if probe_page is not None:
                    close_succeeded = await self._close_identity_probe_page(
                        probe_page
                    )
            if observed_email is not None and (
                BrowserSession._canonical_google_email(observed_email)
                != canonical_expected
            ):
                # A structured mismatch remains a hard failure even if disposal
                # of the probe page itself was unhealthy.
                return PersistentLoginResult("failed", "identity_mismatch")
            if observed_email is not None and close_succeeded:
                return PersistentLoginResult("completed")
        return None

    async def _read_list_accounts_identity(
        self,
        probe_page: Any,
        response: Any,
    ) -> str | None:
        # Reading from the committed browser document keeps the identity probe on
        # Chromium's real persistent-cookie stack.  Some Playwright responses
        # never finish ``text()`` even though the document body is already ready.
        try:
            async with asyncio.timeout(self._identity_read_timeout):
                wait_for_load_state = getattr(
                    probe_page,
                    "wait_for_load_state",
                    None,
                )
                if callable(wait_for_load_state):
                    load_result = wait_for_load_state("domcontentloaded")
                    if inspect.isawaitable(load_result):
                        await load_result
                else:
                    wait_for_timeout = getattr(
                        probe_page,
                        "wait_for_timeout",
                        None,
                    )
                    if callable(wait_for_timeout):
                        wait_result = wait_for_timeout(250)
                        if inspect.isawaitable(wait_result):
                            await wait_result
                raw_payload = probe_page.evaluate(_LIST_ACCOUNTS_BODY_TEXT_JS)
                if inspect.isawaitable(raw_payload):
                    raw_payload = await raw_payload
            if isinstance(raw_payload, str):
                observed = BrowserSession._parse_primary_google_account_email(
                    raw_payload
                )
                if observed is not None:
                    return observed
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

        try:
            async with asyncio.timeout(self._identity_read_timeout):
                raw_payload = response.text()
                if inspect.isawaitable(raw_payload):
                    raw_payload = await raw_payload
            if not isinstance(raw_payload, str):
                return None
            return BrowserSession._parse_primary_google_account_email(raw_payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    async def _close_identity_probe_page(self, probe_page: Any) -> bool:
        try:
            async with asyncio.timeout(self._identity_page_close_timeout):
                close_result = probe_page.close()
                if inspect.isawaitable(close_result):
                    await close_result
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        return True

    async def _find_visible_locator(self, page: Any, selectors: list[str]) -> Any | None:
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                # Keep the outer wall-clock guard slightly wider than
                # Playwright's own timeout so its Future can finish with the
                # expected TimeoutError instead of being cancelled at the same
                # instant and reported as "Future exception was never retrieved".
                async with asyncio.timeout(1.25):
                    wait_result = locator.wait_for(
                        state="visible",
                        timeout=1_000,
                    )
                    if inspect.isawaitable(wait_result):
                        await wait_result
                async with asyncio.timeout(1.0):
                    visible = locator.is_visible()
                    if inspect.isawaitable(visible):
                        visible = await visible
                if visible is True:
                    return locator
            except asyncio.CancelledError:
                raise
            except Exception:
                continue
        return None

    async def _click_first_visible(self, page: Any, selectors: list[str]) -> bool:
        locator = await self._find_visible_locator(page, selectors)
        if locator is None:
            return False
        try:
            await locator.click()
        except Exception:
            return False
        return True

    @staticmethod
    def _is_google_login_url(url: str) -> bool:
        return "accounts.google.com" in (url or "")
