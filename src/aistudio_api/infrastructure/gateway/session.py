"""Shared browser session management for gateway operations."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aistudio_api.config import settings
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.identity import (
    InvalidAccountIdentity,
    canonicalize_google_email,
    derive_managed_account_id,
)
from aistudio_api.infrastructure.browser.browser_engine import (
    USE_CONFIGURED_PROXY,
    build_browser_context_options,
    describe_browser_backend,
    is_camoufox_engine,
    sync_launch_browser,
    sync_launch_persistent_context,
    sync_maximize_page_window,
)
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent

log = logging.getLogger("aistudio.session")

AI_STUDIO_URL = "https://aistudio.google.com/prompts/new_chat?model=gemma-4-31b-it"
AI_STUDIO_URL_FALLBACK = "https://aistudio.google.com/app/prompts/new_chat"
GOOGLE_LOGIN_BOOTSTRAP_URL = (
    "https://accounts.google.com/ServiceLogin?continue=https://aistudio.google.com"
)
GOOGLE_ACCOUNT_LIST_URL = (
    "https://accounts.google.com/ListAccounts"
    "?gpsia=1&source=ChromiumBrowser&json=standard"
)
GOOGLE_MY_ACCOUNT_URL = "https://myaccount.google.com/?hl=en"
_EMAIL_TOKEN_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    re.IGNORECASE,
)
INSTALL_HOOKS_JS = r"""
mw:((() => {
    // Verify hooks are actually present on XHR prototype, not just a stale flag
    const xhrHookAlive = XMLHttpRequest.prototype.open.__api_hooked === true;
    const fetchHookAlive = window.fetch.__api_hooked === true;
    if (window.__bg_hooked && xhrHookAlive && fetchHookAlive) return 'already_hooked';
    // Reset stale flag if hooks are missing
    if (window.__bg_hooked && (!xhrHookAlive || !fetchHookAlive)) window.__bg_hooked = false;

    const dms = window.default_MakerSuite;
    if (!dms) return 'no_default_MakerSuite';

    // Auto-detect snapshot function via feature matching
    let snapKey = null;
    for (const k of Object.keys(dms)) {
        try {
            if (typeof dms[k] !== 'function') continue;
            const src = dms[k].toString();
            if (src.includes('.snapshot({') && src.includes('content') && src.includes('yield')) {
                snapKey = k;
                break;
            }
        } catch(e) {}
    }
    if (!snapKey) return 'no_snapshot_fn';

    // Hook snapshot function to capture service (only if not already hooked)
    if (!dms[snapKey].__api_hooked) {
        const origSnap = dms[snapKey];
        dms[snapKey] = function(...args) {
            window.__bg_service = args[0];
            const result = origSnap.apply(this, args);
            if (result instanceof Promise) return result.then(s => { window.__bg_snapshot = s; return s; });
            window.__bg_snapshot = result;
            return result;
        };
        dms[snapKey].__api_hooked = true;
    }

    // XHR hook for body replacement (always re-install if missing)
    const origOpen = XMLHttpRequest.prototype.open;
    const origSend = XMLHttpRequest.prototype.send;
    const hookedOpen = function(method, url, ...args) {
        this.__url = url;
        this.__is_gen = url.includes('GenerateContent') && !url.includes('CountTokens');
        window.__last_hook_url = url;
        return origOpen.call(this, method, url, ...args);
    };
    hookedOpen.__api_hooked = true;
    XMLHttpRequest.prototype.open = hookedOpen;
    XMLHttpRequest.prototype.send = function(body) {
        if (this.__is_gen && window.__pending_body) {
            const captured = window.__pending_body;
            window.__pending_body = null;
            window.__hooked = true;
            window.__last_hook_url = this.__url || '';
            return origSend.call(this, captured);
        }
        return origSend.call(this, body);
    };

    // fetch hook for body replacement (streaming uses fetch)
    const origFetch = window.fetch;
    const hookedFetch = function(input, init) {
        let url = typeof input === 'string' ? input : (input instanceof Request ? input.url : String(input));
        if (url.includes('GenerateContent') && !url.includes('CountTokens') && window.__pending_body) {
            const captured = window.__pending_body;
            window.__pending_body = null;
            window.__hooked = true;
            window.__last_hook_url = url;
            if (init) {
                init.body = captured;
            } else {
                init = { body: captured };
            }
            return origFetch.call(this, input, init);
        }
        return origFetch.call(this, input, init);
    };
    hookedFetch.__api_hooked = true;
    window.fetch = hookedFetch;

    window.__bg_hooked = true;
    window.__snap_key = snapKey;
    return 'hooked:' + snapKey;
})())
"""

DIALOG_CLEANUP_JS = """(() => {
    document.querySelectorAll('button').forEach((button) => {
        const text = (button.textContent || '').trim().toLowerCase();
        if (['dismiss', 'close', 'accept', 'ok', 'agree', 'got it'].includes(text)) {
            button.click();
        }
    });
    document.querySelectorAll('.cdk-overlay-backdrop').forEach((node) => node.remove());
    document.querySelectorAll('.cdk-overlay-container').forEach((node) => node.remove());
})()"""

BOTGUARD_BOOTSTRAP_PROMPT = "say '1'"
TEMPLATE_CAPTURE_PROMPT = "say 't'"

_IDENTITY_PROBE_TIMEOUT_SECONDS = 75.0
_IDENTITY_DOCUMENT_TIMEOUT_MS = 5_000
_IDENTITY_LIST_NAVIGATION_TIMEOUT_MS = 10_000
_IDENTITY_MYACCOUNT_NAVIGATION_TIMEOUT_MS = 20_000
_BROWSER_SESSION_CLOSE_TIMEOUT = 10.0




def _clear_worker_event_loop() -> None:
    try:
        asyncio.set_event_loop(None)
    except Exception:
        pass


class BrowserSession:
    def __init__(
        self,
        port: int,
        *,
        auth_file: str | None = None,
        stable_fingerprint_key: str | None = None,
        proxy_url: str | None | object = USE_CONFIGURED_PROXY,
    ):
        self.port = port
        self._auth_file = (
            auth_file
            if auth_file is not None
            else settings.auth_file or self._discover_active_auth_file()
        )
        self._profile_dir = self._derive_profile_dir(self._auth_file)
        self._stable_fingerprint_key = (
            stable_fingerprint_key
            if stable_fingerprint_key is not None
            else self._discover_generation_fingerprint_key(self._auth_file)
        )
        self._proxy_url = proxy_url
        self._identity_key = settings.identity_key
        self._hook_page = None
        self._ctx = None
        self._browser = None
        self._cf = None
        self._playwright = None
        self._snap_key: str | None = None
        self._identity_verified_context = None
        self._templates: dict[str, dict[str, Any]] = {}
        self._bootstrap_template: dict[str, Any] | None = None
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="aistudio-browser",
            initializer=_clear_worker_event_loop,
        )
        self._executor_shutdown = False
        self._close_timeout = _BROWSER_SESSION_CLOSE_TIMEOUT
        self._close_task: asyncio.Task[None] | None = None

    async def ensure_context(self):
        return await self._run_sync(self._ensure_browser_sync)

    async def switch_auth(self, auth_file: str | None) -> None:
        await self._run_sync(self._switch_auth_sync, auth_file)

    async def ensure_hook_page(self):
        await self._run_sync(self._ensure_hook_page_sync)
        return True

    async def ensure_botguard_service(self):
        await self._run_sync(self._ensure_botguard_service_sync)
        return True

    async def import_cookies(self, cookie_string: str, auth_file: str | None = None) -> int:
        """注入 cookie 字符串到浏览器，访问页面获取完整 cookie，再导出保存。"""
        def _sync():
            from aistudio_api.infrastructure.account.cookie_refresher import load_cookies_from_string

            pw_cookies = load_cookies_from_string(cookie_string)
            target_auth_file = auth_file or self._auth_file
            original_auth_file = self._auth_file
            original_profile_dir = self._profile_dir
            had_live_context = (
                self._ctx is not None
                and self._hook_page is not None
                and not self._hook_page.is_closed()
            )

            if not target_auth_file:
                return len(pw_cookies)

            # Seed target auth first so a fresh persistent profile can bootstrap
            # from the refreshed cookie jar on first launch.
            self._save_cookies_sync(auth_file=target_auth_file, cookies=pw_cookies)

            switched_target = False
            target_ctx = self._ctx
            if (
                self._ctx is None
                or not original_auth_file
                or Path(target_auth_file).resolve() != Path(original_auth_file).resolve()
            ):
                self._switch_auth_sync(target_auth_file)
                switched_target = True
                target_ctx = self._ensure_browser_sync()
            elif self._ctx is None:
                target_ctx = self._ensure_browser_sync()

            if not target_ctx:
                return len(pw_cookies)

            target_ctx.add_cookies(pw_cookies)

            # 先走 Google 登录页，让浏览器补全 host-only / session cookies
            try:
                page = target_ctx.pages[0] if target_ctx.pages else target_ctx.new_page()
                self._bootstrap_google_session_sync(page)
            except Exception as e:
                log.warning("[import_cookies] browser visit failed: %s", e)

            # 从浏览器导出全部 cookies
            try:
                browser_cookies = target_ctx.cookies()
                if browser_cookies:
                    self._save_cookies_sync(auth_file=target_auth_file, cookies=browser_cookies)
                    log.info("[import_cookies] exported %d cookies from browser", len(browser_cookies))
                else:
                    # fallback: 用 curl_cffi 的结果
                    self._save_cookies_sync(auth_file=target_auth_file, cookies=pw_cookies)
                return len(browser_cookies or pw_cookies)
            finally:
                if switched_target and original_auth_file:
                    self._switch_auth_sync(original_auth_file)
                    self._profile_dir = original_profile_dir
                    if had_live_context:
                        try:
                            self._ensure_browser_sync()
                        except Exception as restore_exc:
                            log.warning("[import_cookies] failed to restore original browser context: %s", restore_exc)

        return await self._run_sync(_sync)

    async def capture_template(self, model: str) -> dict[str, Any]:
        return await self._run_sync(self._capture_template_sync, model)

    async def clear_templates(self, model: str | None = None) -> None:
        await self._run_sync(self._clear_templates_sync, model)

    async def upload_images(self, image_paths: list[str]) -> list[str]:
        return await self._run_sync(self._upload_images_sync, image_paths)

    async def generate_snapshot(self, contents: list[AistudioContent]) -> str:
        return await self._run_sync(self._generate_snapshot_sync, contents)

    async def close(self) -> None:
        if self._close_task is None:
            # Claim shutdown before yielding so concurrent callers share exactly
            # one close task and cannot enqueue behind a wedged Playwright RPC.
            close_future = self._submit_sync(self._close_sync)
            self._executor_shutdown = True

            # The close future intentionally survives the public close deadline:
            # if another sync RPC owns the sole worker, teardown must remain next
            # in the queue and run after that RPC eventually releases it.
            def consume_close_result(completed: asyncio.Future[Any]) -> None:
                try:
                    completed.exception()
                except BaseException:
                    pass

            close_future.add_done_callback(consume_close_result)

            async def close_once() -> None:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(close_future),
                        timeout=self._close_timeout,
                    )
                except asyncio.TimeoutError:
                    raise RuntimeError("browser session close timed out") from None

            self._close_task = asyncio.create_task(close_once())

            def finish_close_task(_completed: asyncio.Task[None]) -> None:
                # This callback also runs when close_once is cancelled before its
                # first scheduling turn, so executor shutdown cannot be skipped.
                # Never wait on the event-loop thread, and keep the already-
                # queued close future intact.
                self._executor.shutdown(wait=False, cancel_futures=False)

            self._close_task.add_done_callback(finish_close_task)

        close_task = self._close_task
        caller_cancelled = False
        while True:
            try:
                await asyncio.shield(close_task)
                break
            except asyncio.CancelledError:
                if close_task.done() and close_task.cancelled():
                    current = asyncio.current_task()
                    if caller_cancelled or (
                        current is not None and current.cancelling()
                    ):
                        raise
                    raise RuntimeError("browser session close was cancelled") from None
                # Shield keeps the single close running.  Repeated caller
                # cancellation is remembered but cannot skip its bounded budget.
                caller_cancelled = True
                continue
            except Exception:
                if not caller_cancelled:
                    raise
                break
        if caller_cancelled:
            raise asyncio.CancelledError

    async def send_hooked_request(self, *, body: str, timeout_ms: int) -> tuple[int, bytes]:
        return await self._run_sync(self._send_hooked_request_sync, body, timeout_ms)

    async def send_streaming_request(self, *, body: str, timeout_ms: int):
        """Send a streaming request, yielding ("status", int) and ("chunk", bytes) events."""
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        cancel_event = threading.Event()

        def _stream_worker():
            try:
                log.debug("[stream] worker started")
                self._send_streaming_request_sync(body, timeout_ms, queue, loop, cancel_event)
                log.debug("[stream] worker finished")
            except Exception as e:
                log.debug(f"[stream] worker exception: {e}")
                loop.call_soon_threadsafe(queue.put_nowait, ("error", e))
                loop.call_soon_threadsafe(queue.put_nowait, None)

        executor_task = self._submit_sync(_stream_worker)
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                tag, data = item
                if tag == "error":
                    raise data
                yield tag, data
        finally:
            cancel_event.set()
            await executor_task

    async def _run_sync(self, func, *args):
        return await self._submit_sync(func, *args)

    def _submit_sync(self, func, *args) -> asyncio.Future[Any]:
        if self._executor_shutdown:
            raise RuntimeError("browser session is closing")
        loop = asyncio.get_running_loop()
        return loop.run_in_executor(self._executor, lambda: func(*args))

    @staticmethod
    def _discover_active_auth_file() -> str | None:
        try:
            store = AccountStore()
            path = store.get_active_auth_path()
            return str(path) if path is not None else None
        except Exception:
            return None

    @staticmethod
    def _discover_generation_fingerprint_key(auth_file: str | None) -> str | None:
        if not auth_file:
            return None
        manifest_path = Path(auth_file).resolve().parent / "manifest.json"
        if not manifest_path.is_file():
            return None
        try:
            value = json.loads(manifest_path.read_text(encoding="utf-8")).get(
                "fingerprint_key"
            )
        except Exception:
            return None
        return str(value) if value else None

    @staticmethod
    def _resolve_account_meta_path(auth_file: str) -> Path | None:
        auth_parent = Path(auth_file).resolve().parent
        candidates = [auth_parent / "meta.json"]
        if auth_parent.parent.name == "generations":
            candidates.append(auth_parent.parent.parent / "meta.json")
        return next((path for path in candidates if path.is_file()), None)

    @staticmethod
    def _derive_profile_dir(auth_file: str | None) -> str | None:
        if not auth_file:
            fallback_auth_file = BrowserSession._discover_active_auth_file()
            if not fallback_auth_file:
                return None
            auth_file = fallback_auth_file
        return str(Path(auth_file).resolve().parent / "profile")

    def _bootstrap_google_session_sync(self, page) -> None:
        """Visit Google surfaces so Chromium can materialize a stable profile."""
        page.goto(GOOGLE_LOGIN_BOOTSTRAP_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)
        for url in (AI_STUDIO_URL, AI_STUDIO_URL_FALLBACK):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1500)
                if "accounts.google.com" not in (page.url or ""):
                    return
            except Exception:
                continue
        raise RuntimeError(f"bootstrap stayed on login flow: url={page.url}")

    def _get_captured_info(self) -> tuple[str, dict[str, str]]:
        """Get captured URL and headers from template."""
        for tpl in self._templates.values():
            if tpl.get("url"):
                url = tpl["url"]
                headers = {k: v for k, v in tpl.get("headers", {}).items() if k.lower() not in ("host", "content-length")}
                return url, headers
        raise RuntimeError("no captured URL available for replay")

    def _send_streaming_request_sync(
        self,
        body: str,
        timeout_ms: int,
        queue: asyncio.Queue,
        loop: asyncio.AbstractEventLoop,
        cancel_event: threading.Event,
    ):
        """Sync method: sends XHR request and consumes page-side stream events."""
        import time as _t
        _t0 = _t.time()

        page, captured_url, captured_headers = self._prepare_streaming_sync()
        if is_camoufox_engine():
            captured_headers = {"content-type": "application/json"}
        log.debug(f"[stream] prep done in {_t.time()-_t0:.1f}s, url={captured_url}")

        timeout_s = timeout_ms / 1000
        rid = uuid.uuid4().hex[:8]

        # Start XHR in page context. Each request gets an isolated state object
        # keyed by rid, allowing multiple concurrent XHRs on the same page.
        page.evaluate("""(args) => {
            const rid = args.rid;
            if (!window.__streams) window.__streams = {};

            const existing = window.__streams[rid];
            if (existing && existing.xhr && existing.xhr.readyState !== 4) {
                try { existing.xhr.abort(); } catch (e) {}
            }

            const state = {
                xhr: null,
                events: [],
                waiter: null,
                recvPos: 0,
                statusSent: false,
            };
            window.__streams[rid] = state;

            function push(event) {
                if (state.waiter) {
                    const waiter = state.waiter;
                    state.waiter = null;
                    waiter(event);
                    return;
                }
                state.events.push(event);
            }

            function pushStatus(xhr) {
                if (state.statusSent || xhr.readyState < 2) return;
                state.statusSent = true;
                push({type: 'status', status: xhr.status || 0});
            }

            function pushChunk(xhr) {
                if (xhr.readyState < 3) return;
                const chunk = xhr.responseText.substring(state.recvPos);
                if (!chunk) return;
                state.recvPos = xhr.responseText.length;
                push({type: 'chunk', text: chunk});
            }

            if (!window.__stream_next) window.__stream_next = {};
            window.__stream_next[rid] = function(timeoutMs) {
                if (state.events.length) return Promise.resolve(state.events.shift());
                return new Promise((resolve) => {
                    let done = false;
                    const timer = setTimeout(() => {
                        if (done) return;
                        done = true;
                        if (state.waiter === finish) state.waiter = null;
                        resolve({type: 'idle'});
                    }, timeoutMs);
                    const finish = (event) => {
                        if (done) return;
                        done = true;
                        clearTimeout(timer);
                        resolve(event);
                    };
                    state.waiter = finish;
                });
            };

            if (!window.__stream_abort) window.__stream_abort = {};
            window.__stream_abort[rid] = function() {
                if (state.xhr && state.xhr.readyState !== 4) {
                    try { state.xhr.abort(); } catch (e) {}
                }
            };

            var xhr = new XMLHttpRequest();
            xhr.open('POST', args.url);
            var h = args.headers;
            for (var k in h) {
                xhr.setRequestHeader(k, h[k]);
            }
            xhr.withCredentials = true;
            xhr.timeout = args.timeout * 1000;

            xhr.onreadystatechange = function() {
                pushStatus(xhr);
                pushChunk(xhr);
            };
            xhr.onprogress = function() {
                pushStatus(xhr);
                pushChunk(xhr);
            };
            xhr.onload = function() {
                pushStatus(xhr);
                pushChunk(xhr);
                push({type: 'done'});
            };
            xhr.onerror = function() {
                push({type: 'error', message: 'network error'});
            };
            xhr.ontimeout = function() {
                push({type: 'error', message: 'timeout'});
            };
            xhr.onabort = function() {
                push({type: 'aborted'});
            };

            state.xhr = xhr;
            xhr.send(args.body);
        }""", {
            "url": captured_url,
            "headers": captured_headers,
            "body": body,
            "timeout": timeout_s,
            "rid": rid,
        })

        deadline = _t.time() + timeout_s
        status_sent = False
        while _t.time() < deadline:
            if cancel_event.is_set():
                log.debug("[stream] cancellation requested for %s", rid)
                page.evaluate("rid => { if (window.__stream_abort && window.__stream_abort[rid]) window.__stream_abort[rid](); }", rid)
                break

            event = page.evaluate("rid => window.__stream_next[rid](250)", rid)
            event_type = event.get("type")

            if event_type == "idle":
                continue
            if event_type == "status":
                status = event.get("status", 0)
                log.debug(f"[stream] got status={status} after {_t.time()-_t0:.1f}s")
                loop.call_soon_threadsafe(queue.put_nowait, ("status", status))
                status_sent = True
                continue
            if event_type == "chunk":
                text = event.get("text") or ""
                if text:
                    loop.call_soon_threadsafe(queue.put_nowait, ("chunk", text.encode("utf-8")))
                continue
            if event_type == "error":
                message = event.get("message", "unknown error")
                log.debug(f"[stream] error after {_t.time()-_t0:.1f}s: {message}")
                loop.call_soon_threadsafe(queue.put_nowait, ("error", RuntimeError(f"streaming request failed: {message}")))
                loop.call_soon_threadsafe(queue.put_nowait, None)
                return
            if event_type in ("done", "aborted"):
                break

        if not status_sent:
            log.debug(f"[stream] timeout after {_t.time()-_t0:.1f}s before response status")
            loop.call_soon_threadsafe(queue.put_nowait, ("error", RuntimeError("streaming request timeout: no response status")))
            loop.call_soon_threadsafe(queue.put_nowait, None)
            return

        # Signal completion
        loop.call_soon_threadsafe(queue.put_nowait, None)

    def _prepare_streaming_sync(self):
        """Prepare page for streaming request. Returns (page, url, headers)."""
        page = self._ensure_botguard_service_sync()
        if not self._templates:
            # Template not yet captured — capture one so we have a URL
            from aistudio_api.config import DEFAULT_TEXT_MODEL
            try:
                self._capture_template_sync(DEFAULT_TEXT_MODEL)
            except Exception as e:
                log.warning("auto template capture failed: %s", e)
        url, headers = self._get_captured_info()
        return page, url, headers

    def _switch_auth_sync(self, auth_file: str | None) -> None:
        self._auth_file = auth_file
        self._profile_dir = self._derive_profile_dir(auth_file)
        self._clear_templates_sync()
        self._identity_verified_context = None
        self._close_sync()

    def _clear_templates_sync(self, model: str | None = None) -> None:
        if model is None:
            self._templates.clear()
        else:
            self._templates.pop(model, None)
        # The bootstrap request is also a template. Keeping it would silently
        # repopulate a supposedly invalidated model on the next capture.
        self._bootstrap_template = None

    def _ensure_browser_sync(self):
        if self._ctx is not None and self._hook_page is not None and not self._hook_page.is_closed():
            return self._ctx

        import time as _t
        _t0 = _t.time()

        self._close_sync()

        # A managed account profile is the authentication source of truth for
        # every backend.  The browser-engine adapter owns the backend-specific
        # persistent launch details (including Camoufox main-world support).
        if self._profile_dir or not is_camoufox_engine():
            return self._ensure_browser_chromium_sync(_t0)

        # Legacy mode: Camoufox + auth.json
        from camoufox.sync_api import Camoufox
        from aistudio_api.config import build_camoufox_proxy

        self._cf = Camoufox(
            headless=settings.browser_headless,
            main_world_eval=True,
            proxy=build_camoufox_proxy(settings.proxy_url),
        )
        self._browser = self._cf.__enter__()
        self._ctx = self._browser.new_context(**build_browser_context_options())
        self._apply_auth_file_sync()
        self._hook_page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        sync_maximize_page_window(self._hook_page)
        log.debug(f"[timing] browser launched in {_t.time()-_t0:.1f}s")
        self._goto_aistudio_sync(self._hook_page)
        log.debug(f"[timing] page loaded in {_t.time()-_t0:.1f}s")
        self._install_hooks_sync(self._hook_page)
        log.debug(f"[timing] hooks installed in {_t.time()-_t0:.1f}s")
        return self._ctx

    def _ensure_browser_chromium_sync(self, _t0: float):
        """Prefer a backend-neutral persistent profile, then legacy auth.json."""
        import time as _t

        profile_dir = self._profile_dir
        should_seed_from_auth = True
        if profile_dir:
            profile_path = Path(profile_dir)
            # If a profile already existed before launch, trust it as the source of
            # truth and do not re-inject auth.json on failures. Mixing the two was
            # causing Google to flag the profile's cookie state as inconsistent.
            should_seed_from_auth = not (profile_path.exists() and any(profile_path.iterdir()))
            profile_path.mkdir(parents=True, exist_ok=True)
            self._ctx = sync_launch_persistent_context(
                profile_dir,
                stable_fingerprint_key=self._stable_fingerprint_key,
                proxy_url=self._proxy_url,
                **build_browser_context_options(),
            )
            self._browser = None
            self._cf = None
            self._playwright = None
        else:
            self._browser, self._cf, self._playwright = sync_launch_browser()
            self._ctx = self._browser.new_context(**build_browser_context_options())

        self._hook_page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        sync_maximize_page_window(self._hook_page)

        # First, see whether the persistent profile / current context is already alive.
        try:
            self._hook_page.goto("https://aistudio.google.com/", wait_until="domcontentloaded", timeout=15000)
            if "accounts.google.com" not in (self._hook_page.url or ""):
                profile_label = "profile" if profile_dir else "auth.json cache"
                log.info("[browser-auth] %s hit", profile_label)
                self._goto_aistudio_sync(self._hook_page)
                self._install_hooks_sync(self._hook_page)
                log.debug(f"[timing] page loaded (cached) in {_t.time()-_t0:.1f}s")
                return self._ctx
        except Exception as e:
            log.debug(
                "[browser-auth] initial profile check failed (%s)",
                type(e).__name__,
            )

        # Only seed a fresh profile from auth.json once. After a profile exists,
        # auth.json must not be re-injected or it can corrupt the browser state.
        if should_seed_from_auth and self._auth_file and Path(self._auth_file).exists():
            try:
                data = json.loads(Path(self._auth_file).read_text())
                cached = data.get("cookies") or []
                if cached:
                    self._ctx.add_cookies(cached)
                    self._bootstrap_google_session_sync(self._hook_page)
                    if "accounts.google.com" not in (self._hook_page.url or ""):
                        log.info(
                            "[browser-auth] auth.json seeded context (%d cookies)",
                            len(cached),
                        )
                        self._save_cookies_sync()
                        self._goto_aistudio_sync(self._hook_page)
                        self._install_hooks_sync(self._hook_page)
                        log.debug(f"[timing] page loaded (cached) in {_t.time()-_t0:.1f}s")
                        return self._ctx
                    log.info("[browser-auth] auth.json appears expired")
            except Exception as e:
                log.debug(
                    "[browser-auth] auth.json load failed (%s)",
                    type(e).__name__,
                )
        elif profile_dir:
            log.info(
                "[browser-auth] existing profile present; skipped auth.json "
                "seeding to avoid cookie pollution"
            )

        log.debug(f"[timing] browser launched in {_t.time()-_t0:.1f}s")
        self._goto_aistudio_sync(self._hook_page)
        log.debug(f"[timing] page loaded in {_t.time()-_t0:.1f}s")
        self._install_hooks_sync(self._hook_page)
        log.debug(f"[timing] hooks installed in {_t.time()-_t0:.1f}s")
        return self._ctx

    def _apply_auth_file_sync(self):
        """Legacy mode: load cookies from auth.json."""
        if self._auth_file and Path(self._auth_file).exists():
            log.info("Loading auth cache")
            data = json.loads(Path(self._auth_file).read_text())
            cookies = data.get("cookies") or []
            if cookies:
                self._ctx.add_cookies(cookies)
                log.info(f"Added {len(cookies)} cookies to context")
        else:
            log.warning("No auth cache configured")


    def _save_cookies_sync(
        self,
        *,
        auth_file: str | None = None,
        cookies: list[dict[str, Any]] | None = None,
    ) -> None:
        """将 cookie 保存回 auth.json。"""
        target_auth_file = auth_file or self._auth_file
        if not target_auth_file:
            return
        try:
            current_cookies = cookies
            if current_cookies is None:
                if self._ctx is None:
                    return
                current_cookies = self._ctx.cookies()
            if not current_cookies:
                return
            auth_path = Path(target_auth_file)
            # 读取现有的 origins 数据（如果有）
            origins = []
            if auth_path.exists():
                try:
                    existing = json.loads(auth_path.read_text())
                    origins = existing.get("origins", [])
                except Exception:
                    pass
            auth_path.parent.mkdir(parents=True, exist_ok=True)
            auth_path.write_text(json.dumps({"cookies": current_cookies, "origins": origins}, indent=2))
            log.info("Saved %d cookies to auth cache", len(current_cookies))
        except Exception as e:
            log.debug("Failed to save cookies (%s)", type(e).__name__)

    def _ensure_hook_page_sync(self):
        self._ensure_browser_sync()
        if "aistudio.google.com" not in (self._hook_page.url or ""):
            self._goto_aistudio_sync(self._hook_page)
        self._install_hooks_sync(self._hook_page)
        return self._hook_page

    def _ensure_botguard_service_sync(self):
        import time as _t
        _t0 = _t.time()
        page = self._ensure_hook_page_sync()
        if page.evaluate("mw:!!window.__bg_service"):
            log.debug(f"[timing] botguard cached, took {_t.time()-_t0:.1f}s")
            return page

        captured: dict[str, Any] = {}

        def on_request(request):
            if "GenerateContent" not in request.url or "Count" in request.url or captured:
                return
            body = request.post_data
            if not body:
                return
            captured["url"] = request.url
            captured["headers"] = dict(request.headers)
            captured["body"] = body

        page.evaluate(DIALOG_CLEANUP_JS)
        textarea = page.query_selector("textarea")
        if textarea is None:
            # Debug: show page state
            try:
                dbg_url = page.url
                dbg_title = page.title()
                dbg_body = page.evaluate("() => document.body?.innerText?.substring(0, 300) || ''")
            except Exception:
                dbg_url = dbg_title = dbg_body = '<error>'
            raise RuntimeError(f"textarea not found while capturing BotGuardService; url={dbg_url}, title={dbg_title}, body={dbg_body[:200]}")
        original_text = self._read_textarea_value_sync(textarea)
        page.on("request", on_request)
        try:
            textarea.fill(BOTGUARD_BOOTSTRAP_PROMPT)
            page.wait_for_timeout(800)
            page.evaluate(DIALOG_CLEANUP_JS)
            if not self._click_run_button_sync(page):
                raise RuntimeError("failed to trigger send while capturing BotGuardService")

            for i in range(45):
                page.wait_for_timeout(1000)
                if page.evaluate("mw:!!window.__bg_service"):
                    self._wait_until_idle_sync(page)
                    if captured and self._bootstrap_template is None:
                        self._bootstrap_template = dict(captured)
                    self._restore_textarea_value_sync(textarea, original_text)
                    log.debug(f"[timing] botguard captured after {i+1}s, total {_t.time()-_t0:.1f}s")
                    return page

            raise RuntimeError("BotGuardService capture timeout")
        finally:
            page.remove_listener("request", on_request)
            self._restore_textarea_value_sync(textarea, original_text)

    def _capture_template_sync(self, model: str) -> dict[str, Any]:
        import time as _t
        _t0 = _t.time()
        if model in self._templates:
            log.debug(f"[timing] template cached for {model}")
            return self._templates[model]

        page = self._ensure_botguard_service_sync()
        if self._bootstrap_template:
            captured = dict(self._bootstrap_template)
            self._templates[model] = captured
            log.debug(f"[timing] reused bootstrap template for {model} in {_t.time()-_t0:.1f}s")
            return captured
        log.debug(f"[timing] botguard done in {_t.time()-_t0:.1f}s, starting template capture")
        captured: dict[str, Any] = {}
        last_generate_response: dict[str, Any] | None = None

        def on_request(request):
            if "GenerateContent" not in request.url or "Count" in request.url or captured:
                return
            body = request.post_data
            if not body or len(body) <= 100:
                return
            captured["url"] = request.url
            captured["headers"] = dict(request.headers)
            captured["body"] = body

        def on_response(response):
            nonlocal last_generate_response
            if "GenerateContent" not in response.url or "Count" in response.url:
                return
            try:
                text = response.text()
            except Exception as exc:
                text = f"<response.text() failed: {exc}>"
            last_generate_response = {
                "status": response.status,
                "url": response.url,
                "body": text[:500],
            }

        page.on("request", on_request)
        page.on("response", on_response)
        try:
            textarea = page.query_selector("textarea")
            if textarea is None:
                raise RuntimeError("textarea not found during template capture")
            original_text = self._read_textarea_value_sync(textarea)
            textarea.fill(TEMPLATE_CAPTURE_PROMPT)
            page.wait_for_timeout(500)
            if not self._click_run_button_sync(page):
                raise RuntimeError("failed to trigger send during template capture")

            for _ in range(30):
                page.wait_for_timeout(1000)
                if captured:
                    break
            if not captured:
                if last_generate_response is not None:
                    raise RuntimeError(
                        "template capture failed after request: "
                        f"status={last_generate_response['status']} "
                        f"url={last_generate_response['url']} "
                        f"body={last_generate_response['body']}"
                    )
                raise RuntimeError(f"template capture timeout for model={model}")

            self._wait_until_idle_sync(page)
            self._restore_textarea_value_sync(textarea, original_text)
            self._templates[model] = captured
            log.debug(f"[timing] template captured for {model} in {_t.time()-_t0:.1f}s")
            return captured
        finally:
            page.remove_listener("request", on_request)
            page.remove_listener("response", on_response)
            if 'textarea' in locals() and textarea is not None and 'original_text' in locals():
                self._restore_textarea_value_sync(textarea, original_text)

    def _generate_snapshot_sync(self, contents: list[AistudioContent]) -> str:
        page = self._ensure_botguard_service_sync()
        if not self._snap_key:
            raise RuntimeError("Snapshot function not detected")

        # 计算 content hash（包含图片数据，与 camoufox-api 一致）
        hash_parts: list[str] = []
        for content in contents:
            for part in content.parts:
                if part.inline_data:
                    hash_parts.append(part.inline_data[1])  # base64 data
                if part.text:
                    hash_parts.append(str(part.text))
        content_hash = sha256(" ".join(hash_parts).encode("utf-8")).hexdigest()

        page.evaluate(
            """
mw:((hash) => {
    const dms = window.default_MakerSuite;
    const service = window.__bg_service;
    const snapKey = window.__snap_key;
    if (!dms || !service || !snapKey || typeof dms[snapKey] !== 'function') {
        window.__sr = '';
        window.__sl = 0;
        window.__snap_error = 'service_unavailable';
        return;
    }
    window.__sr = '';
    window.__sl = 0;
    window.__snap_error = '';
    const result = dms[snapKey](service, hash);
    if (result instanceof Promise) {
        result.then((snapshot) => {
            window.__sr = snapshot || '';
            window.__sl = snapshot ? snapshot.length : 0;
        }).catch((error) => {
            window.__snap_error = String(error);
        });
        return;
    }
    window.__sr = result || '';
    window.__sl = result ? result.length : 0;
})(%s)
"""
            % json.dumps(content_hash)
        )
        for _ in range(20):
            if page.evaluate("mw:(window.__sl || 0)") > 0:
                break
            page.wait_for_timeout(500)

        snapshot = page.evaluate("mw:window.__sr")
        if snapshot:
            return snapshot
        error = page.evaluate("mw:window.__snap_error || ''")
        raise RuntimeError(f"Snapshot generation failed: {error or 'unknown'}")

    def _upload_images_sync(self, image_paths: list[str]) -> list[str]:
        if not image_paths:
            return []

        # 尝试非 UI 方式上传（更快、更可靠）
        # 需要在主线程中获取 cookies，因为 Playwright 的同步 API 有 greenlet 限制
        try:
            if self._ctx is not None:
                cookies = self._ctx.cookies()
                return self._upload_images_via_api_sync(image_paths, cookies)
        except Exception as e:
            # 如果非 UI 方式失败，回退到 UI 方式
            log.debug("Non-UI upload failed, falling back to UI: %s", e)

        # UI 方式上传（原有逻辑）
        page = self._ensure_botguard_service_sync()
        self._wait_until_idle_sync(page)
        uploaded_ids: list[str] = []

        def on_response(response):
            if "content.googleapis.com/upload/drive/v3/files" not in response.url:
                return
            try:
                payload = json.loads(response.text())
            except Exception:
                return
            file_id = payload.get("id")
            if file_id:
                uploaded_ids.append(file_id)

        page.on("response", on_response)
        try:
            for image_path in image_paths:
                target_count = len(uploaded_ids) + 1
                page.evaluate(DIALOG_CLEANUP_JS)
                upload_btn = page.locator('[aria-label="Insert images, videos, audio, or files"]').first
                if not upload_btn.is_visible(timeout=3000):
                    raise RuntimeError("upload button not visible")
                upload_btn.click()
                page.wait_for_timeout(1500)
                page.evaluate(DIALOG_CLEANUP_JS)
                upload_files_btn = page.locator("text=Upload files").first
                if not upload_files_btn.is_visible(timeout=3000):
                    upload_btn.click()
                    page.wait_for_timeout(1000)
                    upload_files_btn = page.locator("text=Upload files").first
                if not upload_files_btn.is_visible(timeout=3000):
                    raise RuntimeError("upload files button not visible")
                with page.expect_file_chooser(timeout=10000) as chooser_info:
                    upload_files_btn.click()
                chooser_info.value.set_files(image_path)

                deadline = time.time() + 30
                while time.time() < deadline:
                    if len(uploaded_ids) >= target_count:
                        break
                    page.wait_for_timeout(500)
                page.wait_for_timeout(1500)
        finally:
            page.remove_listener("response", on_response)

        if len(uploaded_ids) != len(image_paths):
            raise RuntimeError(f"image upload incomplete: expected={len(image_paths)} uploaded={len(uploaded_ids)}")
        return uploaded_ids

    def _upload_images_via_api_sync(self, image_paths: list[str], cookies: list[dict]) -> list[str]:
        """通过 Playwright 的 setInputFiles 方法上传图片（非 UI 点击方式）"""
        page = self._hook_page
        if page is None:
            raise RuntimeError("Hook page not initialized")

        uploaded_ids: list[str] = []

        def on_response(response):
            if "content.googleapis.com/upload/drive/v3/files" not in response.url:
                return
            try:
                payload = json.loads(response.text())
            except Exception:
                return
            file_id = payload.get("id")
            if file_id:
                uploaded_ids.append(file_id)

        page.on("response", on_response)
        try:
            # 找到文件输入元素（如果有的话）
            file_input = page.query_selector('input[type="file"]')

            if file_input:
                # 直接使用 setInputFiles 方法上传
                for image_path in image_paths:
                    target_count = len(uploaded_ids) + 1
                    file_input.set_input_files(image_path)

                    # 等待上传完成
                    deadline = time.time() + 30
                    while time.time() < deadline:
                        if len(uploaded_ids) >= target_count:
                            break
                        page.wait_for_timeout(500)
                    page.wait_for_timeout(1000)
            else:
                # 如果没有 file input，尝试创建一个
                page.evaluate("""
                    () => {
                        const input = document.createElement('input');
                        input.type = 'file';
                        input.id = '__api_file_input__';
                        input.style.display = 'none';
                        input.accept = 'image/*';
                        document.body.appendChild(input);

                        // 监听文件选择事件
                        input.addEventListener('change', (e) => {
                            const file = e.target.files[0];
                            if (file) {
                                // 触发上传逻辑
                                window.__api_upload_file = file;
                            }
                        });
                    }
                """)

                file_input = page.query_selector('#__api_file_input__')
                if not file_input:
                    raise RuntimeError("Failed to create file input")

                for image_path in image_paths:
                    target_count = len(uploaded_ids) + 1
                    file_input.set_input_files(image_path)
                    page.wait_for_timeout(1000)

                    # 触发上传
                    page.evaluate("""
                        () => {
                            if (window.__api_upload_file) {
                                // 模拟拖放或触发上传按钮
                                const event = new Event('change', { bubbles: true });
                                const input = document.querySelector('#__api_file_input__');
                                if (input) input.dispatchEvent(event);
                            }
                        }
                    """)

                    # 等待上传完成
                    deadline = time.time() + 30
                    while time.time() < deadline:
                        if len(uploaded_ids) >= target_count:
                            break
                        page.wait_for_timeout(500)
                    page.wait_for_timeout(1000)

        finally:
            page.remove_listener("response", on_response)

        if len(uploaded_ids) != len(image_paths):
            raise RuntimeError(f"image upload incomplete: expected={len(image_paths)} uploaded={len(uploaded_ids)}")
        return uploaded_ids

    def _send_hooked_request_sync(self, body: str, timeout_ms: int) -> tuple[int, bytes]:
        import time as _t
        _t0 = _t.time()
        page = self._ensure_botguard_service_sync()
        log.debug(f"[timing] botguard ready in {_t.time()-_t0:.1f}s")
        captured_url, captured_headers = self._get_captured_info()
        if is_camoufox_engine():
            captured_headers = {"content-type": "application/json"}

        # Replay via XHR in browser context (same approach as non-streaming replay_v2)
        timeout_s = timeout_ms / 1000
        result = page.evaluate("""(args) => {
            return new Promise((resolve) => {
                var xhr = new XMLHttpRequest();
                xhr.open('POST', args.url);
                var h = args.headers;
                for (var k in h) {
                    xhr.setRequestHeader(k, h[k]);
                }
                xhr.withCredentials = true;
                xhr.timeout = args.timeout * 1000;
                xhr.onload = function() {
                    resolve({status: xhr.status, body: xhr.responseText});
                };
                xhr.onerror = function() {
                    resolve({status: 0, body: 'network error'});
                };
                xhr.ontimeout = function() {
                    resolve({status: 0, body: 'timeout'});
                };
                xhr.send(args.body);
            });
        }""", {
            "url": captured_url,
            "headers": captured_headers,
            "body": body,
            "timeout": timeout_s,
        })

        status = result.get("status", 0)
        raw_text = result.get("body", "")
        log.debug(f"[timing] replay done in {_t.time()-_t0:.1f}s, status={status}")
        if status == 0:
            raise RuntimeError(f"replay failed: {raw_text}")
        return status, raw_text.encode("utf-8")

    @staticmethod
    def _extract_primary_google_account_email(payload: Any) -> str | None:
        """Return the primary email from Google's structured account list."""
        if isinstance(payload, dict):
            account_lists: list[list[Any]] = []
            for key in ("accounts", "accountList"):
                if key not in payload or payload[key] is None:
                    continue
                if not isinstance(payload[key], list):
                    return None
                if payload[key]:
                    account_lists.append(payload[key])
            if not account_lists or any(
                candidate != account_lists[0]
                for candidate in account_lists[1:]
            ):
                return None
            accounts = account_lists[0]
        elif (
            isinstance(payload, list)
            and len(payload) >= 2
            and payload[0] == "gaia.l.a.r"
            and isinstance(payload[1], list)
        ):
            accounts = payload[1]
        else:
            return None

        if not isinstance(accounts, list) or not accounts:
            return None
        account = accounts[0]
        if isinstance(account, dict):
            canonical_candidates: set[str] = set()
            for key in ("email", "emailAddress", "accountName", "identifier"):
                if key not in account or account[key] is None:
                    continue
                if not isinstance(account[key], str):
                    return None
                try:
                    canonical_candidates.add(
                        canonicalize_google_email(account[key])
                    )
                except InvalidAccountIdentity:
                    return None
            if len(canonical_candidates) != 1:
                return None
            return canonical_candidates.pop()
        elif (
            isinstance(account, list)
            and len(account) > 3
            and account[0] == "gaia.l.a"
            and isinstance(account[3], str)
        ):
            try:
                return canonicalize_google_email(account[3])
            except InvalidAccountIdentity:
                return None
        return None

    @classmethod
    def _parse_primary_google_account_email(cls, raw_payload: str) -> str | None:
        payload_text = raw_payload.lstrip()
        if payload_text.startswith(")]}'"):
            payload_text = payload_text[4:].lstrip()
        payload = json.loads(payload_text)
        return cls._extract_primary_google_account_email(payload)

    @staticmethod
    def _is_authenticated_my_account_url(value: object) -> bool:
        if not isinstance(value, str):
            return False
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError:
            return False
        return (
            parsed.scheme == "https"
            and parsed.hostname == "myaccount.google.com"
            and parsed.username is None
            and parsed.password is None
            and port is None
        )

    @staticmethod
    def _canonical_google_email(value: str) -> str:
        """Normalize Gmail aliases Google canonicalizes across its surfaces."""
        try:
            return canonicalize_google_email(value)
        except InvalidAccountIdentity:
            return ""

    @classmethod
    def _canonical_emails_in_html(cls, html: str) -> set[str]:
        return {
            cls._canonical_google_email(match.group(0))
            for match in _EMAIL_TOKEN_RE.finditer(html or "")
        }

    @staticmethod
    def _remaining_identity_timeout_ms(
        deadline: float,
        *,
        cap_ms: int,
    ) -> int | None:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return None
        return max(1, min(cap_ms, remaining_ms))

    @classmethod
    def _read_identity_document_sync(
        cls,
        page,
        *,
        html: bool,
        deadline: float,
    ) -> str | None:
        """Read a committed identity page only through timeout-aware locators.

        Playwright's synchronous ``Response.text()``, ``Page.content()`` and
        ``Page.close()`` helpers have no per-call timeout and can strand the
        session's sole executor worker after Chromium or its proxy stalls.
        """

        load_timeout = cls._remaining_identity_timeout_ms(
            deadline,
            cap_ms=_IDENTITY_DOCUMENT_TIMEOUT_MS,
        )
        if load_timeout is None:
            return None
        try:
            page.wait_for_load_state(
                "domcontentloaded",
                timeout=load_timeout,
            )
        except Exception:
            # A body can already be readable after the main-document commit even
            # when DOMContentLoaded never arrives through a slow proxy.
            pass
        read_timeout = cls._remaining_identity_timeout_ms(
            deadline,
            cap_ms=_IDENTITY_DOCUMENT_TIMEOUT_MS,
        )
        if read_timeout is None:
            return None
        try:
            locator = page.locator("html" if html else "body")
            value = (
                locator.inner_html(timeout=read_timeout)
                if html
                else locator.inner_text(timeout=read_timeout)
            )
        except Exception:
            return None
        return value if isinstance(value, str) else None

    def _verify_account_identity_sync(self, page) -> None:
        """Fail closed when a configured account cannot be verified structurally."""
        auth_file = self._auth_file
        if not auth_file:
            return
        meta_path = self._resolve_account_meta_path(auth_file)
        if meta_path is None:
            # Legacy standalone auth files have no expected identity contract.
            return
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            log.warning("[account-guard] expected identity metadata is unreadable")
            raise RuntimeError("account identity could not be verified") from None
        expected_email = str(meta.get("email") or "").strip().casefold()
        expected_account_id = str(meta.get("id") or "")
        identity_key = getattr(self, "_identity_key", settings.identity_key)
        use_opaque_identity = not expected_email
        if use_opaque_identity:
            if (
                not re.fullmatch(r"acc_[0-9a-f]{64}", expected_account_id)
                or identity_key is None
            ):
                log.warning("[account-guard] expected identity metadata is invalid")
                raise RuntimeError("account identity could not be verified")
        elif self._canonical_google_email(expected_email) == "":
            log.warning("[account-guard] expected identity metadata is invalid")
            raise RuntimeError("account identity could not be verified")

        context = page.context
        if self._identity_verified_context is context:
            return

        deadline = time.monotonic() + _IDENTITY_PROBE_TIMEOUT_SECONDS
        probe_page = None
        observed_email = None
        try:
            # Reuse one disposable page for every route.  Page.close is
            # intentionally deferred to the bounded context teardown because the
            # synchronous helper itself has no timeout.
            probe_page = context.new_page()
        except Exception:
            probe_page = None

        for _attempt in range(2):
            if probe_page is None:
                break
            try:
                # Use a real page in the same persistent context.  The separate
                # APIRequestContext does not reliably inherit Chromium's
                # partitioned profile cookies.
                navigation_timeout = self._remaining_identity_timeout_ms(
                    deadline,
                    cap_ms=_IDENTITY_LIST_NAVIGATION_TIMEOUT_MS,
                )
                if navigation_timeout is None:
                    break
                response = probe_page.goto(
                    GOOGLE_ACCOUNT_LIST_URL,
                    wait_until="commit",
                    timeout=navigation_timeout,
                )
                if response is None or not response.ok:
                    continue
                payload = self._read_identity_document_sync(
                    probe_page,
                    html=False,
                    deadline=deadline,
                )
                if payload is None:
                    continue
                observed_email = self._parse_primary_google_account_email(payload)
                if observed_email is not None:
                    break
            except Exception:
                observed_email = None

        canonical_expected = self._canonical_google_email(expected_email)
        if observed_email is not None:
            identity_matches = False
            if use_opaque_identity:
                try:
                    observed_account_id = derive_managed_account_id(
                        observed_email,
                        identity_key,
                    )
                    identity_matches = hmac.compare_digest(
                        observed_account_id,
                        expected_account_id,
                    )
                except InvalidAccountIdentity:
                    identity_matches = False
            else:
                identity_matches = (
                    self._canonical_google_email(observed_email)
                    == canonical_expected
                )
            if identity_matches:
                self._identity_verified_context = context
                return
        if observed_email is not None:
            log.warning("[account-guard] structured identity mismatch; profile was preserved")
            raise RuntimeError("account identity mismatch")

        # ListAccounts can be unavailable in patched Chromium even though the
        # browser Profile is authenticated.  My Account embeds the signed-in
        # identity in its rendered HTML; inspect it in a disposable page using
        # the same browser network stack and canonicalize Gmail aliases.
        myaccount_match = False
        for _attempt in range(2):
            if probe_page is None:
                break
            try:
                navigation_timeout = self._remaining_identity_timeout_ms(
                    deadline,
                    cap_ms=_IDENTITY_MYACCOUNT_NAVIGATION_TIMEOUT_MS,
                )
                if navigation_timeout is None:
                    break
                response = probe_page.goto(
                    GOOGLE_MY_ACCOUNT_URL,
                    wait_until="commit",
                    timeout=navigation_timeout,
                )
                if response is None or not response.ok:
                    continue
                settle_timeout = self._remaining_identity_timeout_ms(
                    deadline,
                    cap_ms=2_000,
                )
                if settle_timeout is None:
                    break
                probe_page.wait_for_timeout(settle_timeout)
                if not self._is_authenticated_my_account_url(
                    getattr(probe_page, "url", "")
                ):
                    continue
                html = self._read_identity_document_sync(
                    probe_page,
                    html=True,
                    deadline=deadline,
                )
                if html is None:
                    continue
                candidates = self._canonical_emails_in_html(html)
                if use_opaque_identity:
                    candidate_ids = {
                        derive_managed_account_id(candidate, identity_key)
                        for candidate in candidates
                    }
                    matches = any(
                        hmac.compare_digest(candidate_id, expected_account_id)
                        for candidate_id in candidate_ids
                    )
                else:
                    matches = canonical_expected in candidates
                if matches:
                    myaccount_match = True
                    break
            except Exception:
                pass

        if myaccount_match:
            self._identity_verified_context = context
            return

        log.warning("[account-guard] structured identity probe was unavailable")
        raise RuntimeError("account identity could not be verified") from None

    @staticmethod
    def _restore_hook_page_focus_sync(page) -> None:
        """Best-effort restore after a disposable identity page took focus."""

        try:
            page.bring_to_front()
        except Exception:
            log.debug("[browser-focus] hook page focus restore failed")

    def _goto_aistudio_sync(self, page) -> None:
        import time as _t
        last_exc = None
        for url in (AI_STUDIO_URL, AI_STUDIO_URL_FALLBACK):
            try:
                _t0 = _t.time()
                page.goto(url, wait_until="networkidle", timeout=30000)
                log.debug(f"[timing] goto {url} took {_t.time()-_t0:.1f}s")
                # 检查是否被重定向到登录页
                current_url = page.url or ""
                if "accounts.google.com" in current_url and "signin" in current_url:
                    raise RuntimeError(
                        f"Cookie 认证失败，已被重定向到 Google 登录页。"
                        f" (url={current_url})"
                    )
                # Wait for SPA framework and chat UI to render
                for _ in range(60):
                    page.wait_for_timeout(1000)
                    has_dms = page.evaluate("mw:!!window.default_MakerSuite")
                    has_textarea = page.query_selector("textarea") is not None
                    if has_dms and has_textarea:
                        log.debug(f"[timing] UI ready (dms+textarea) after {_t.time()-_t0:.1f}s")
                        self._verify_account_identity_sync(page)
                        self._restore_hook_page_focus_sync(page)
                        self._save_cookies_sync()
                        return
                    if has_dms and _ > 20:
                        page.evaluate(DIALOG_CLEANUP_JS)
                log.debug(f"[timing] UI partially ready after {_t.time()-_t0:.1f}s (dms={has_dms}, textarea={has_textarea})")
                self._verify_account_identity_sync(page)
                self._restore_hook_page_focus_sync(page)
                self._save_cookies_sync()
                return
            except Exception as exc:
                log.debug(f"[timing] goto {url} failed after {_t.time()-_t0:.1f}s: {exc}")
                last_exc = exc
        if last_exc is not None:
            raise last_exc

    def _install_hooks_sync(self, page) -> None:
        result = page.evaluate(INSTALL_HOOKS_JS)
        if result == "already_hooked":
            return
        if isinstance(result, str) and result.startswith("hooked:"):
            self._snap_key = result.split(":", 1)[1]
            return
        for _ in range(3):
            page.wait_for_timeout(2000)
            result = page.evaluate(INSTALL_HOOKS_JS)
            if result == "already_hooked":
                return
            if isinstance(result, str) and result.startswith("hooked:"):
                self._snap_key = result.split(":", 1)[1]
                return
        page_url = page.url if page else "(no page)"
        page_title = ""
        try:
            page_title = page.title()
        except Exception:
            pass
        raise RuntimeError(f"Hook install failed: {result} (url={page_url}, title={page_title!r})")

    def _click_run_button_sync(self, page) -> bool:
        # Ctrl+Enter is the most reliable trigger on the new AI Studio layout.
        # The visible "Run" button is a ctrl-enter-submit control and clicking it
        # via ElementHandle can be flaky.  Ensure the textarea is focused first so
        # the shortcut reaches the right target.
        try:
            textarea = page.query_selector("textarea")
            if textarea is not None:
                textarea.focus()
            page.keyboard.press("Control+Enter")
            return True
        except Exception:
            pass

        # 2. Fallback: locate the real submit button by its CSS class, avoiding
        #    false matches from category cards that happen to contain "Run".
        try:
            button = page.query_selector("button.ctrl-enter-submits")
            if button is None:
                button = page.locator("button", has_text="Run").filter(
                    has=page.locator("keyboard_return")
                ).first
                button = button.element_handle(timeout=2000)
        except Exception:
            button = None
        if button is None:
            return False
        try:
            button.click()
            return True
        except Exception:
            return False

    def _has_run_button_sync(self, page) -> bool:
        # Idle = no Stop button visible AND submit button present.
        # During generation AI Studio shows a "Stop" button; checking for its
        # absence is more reliable than the submit button's disabled state.
        try:
            if page.query_selector("button:has-text('Stop')") is not None:
                return False
            return page.query_selector("button.ctrl-enter-submits") is not None
        except Exception:
            return False

    def _wait_until_idle_sync(self, page) -> None:
        for _ in range(60):
            if self._has_run_button_sync(page):
                return
            page.wait_for_timeout(1000)
        raise RuntimeError("page never became idle")

    def _read_textarea_value_sync(self, textarea) -> str:
        try:
            return textarea.input_value()
        except Exception:
            return ""

    def _restore_textarea_value_sync(self, textarea, value: str) -> None:
        try:
            current = textarea.input_value()
        except Exception:
            current = None
        if current == value:
            return
        try:
            textarea.fill(value)
        except Exception:
            pass

    def _close_sync(self) -> None:
        self._identity_verified_context = None
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
        if self._browser is not None and self._cf is None:
            try:
                self._browser.close()
            except Exception:
                pass
        if self._cf is not None:
            try:
                self._cf.__exit__(None, None, None)
            except Exception:
                pass
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._hook_page = None
        self._ctx = None
        self._browser = None
        self._cf = None
        self._playwright = None
        self._snap_key = None
        self._templates.clear()
        self._bootstrap_template = None
