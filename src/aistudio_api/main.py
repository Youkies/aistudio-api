"""Unified CLI entrypoint for local development and installed usage."""

from __future__ import annotations

import argparse
import asyncio


def build_parser() -> argparse.ArgumentParser:
    from aistudio_api.config import settings

    parser = argparse.ArgumentParser(description="AI Studio unified entrypoint")
    subparsers = parser.add_subparsers(dest="command", required=True)

    server_parser = subparsers.add_parser("server", help="启动 OpenAI 兼容 API 服务")
    server_parser.add_argument("--port", type=int, default=settings.port)
    server_parser.add_argument("--browser-port", type=int, default=settings.browser_port)
    server_parser.add_argument("--camoufox-port", type=int, dest="browser_port", help=argparse.SUPPRESS)

    client_parser = subparsers.add_parser("client", help="发送一次客户端请求")
    client_parser.add_argument("prompt", nargs="?", default="你好", help="用户消息")
    client_parser.add_argument("--model", "-m", help="模型名称")
    client_parser.add_argument("--system", "-s", help="系统指令")
    client_parser.add_argument(
        "--search",
        action="store_true",
        help="兼容选项：将模型映射到同名 -search 变体",
    )
    client_parser.add_argument("--code", action="store_true", help="启用 Code Execution")
    client_parser.add_argument("--image", action="store_true", help="生图模式")
    client_parser.add_argument("--save", help="图片保存路径")
    client_parser.add_argument("--attach", "-a", nargs="+", help="附加图片（文件路径）")
    client_parser.add_argument("--port", type=int, default=settings.browser_port, help="浏览器调试端口（仅 Camoufox 后端使用）")

    snapshot_parser = subparsers.add_parser("snapshot", help="抓取 snapshot")
    snapshot_parser.add_argument("prompt", nargs="?", default="你好，测试snapshot提取", help="触发用 prompt")

    login_parser = subparsers.add_parser("login", help="通过终端完成 Google 账号登录")
    login_parser.add_argument("--name", help="保存账号时使用的名称")
    login_parser.add_argument("--headed", action="store_true", help="显示浏览器窗口")
    login_parser.add_argument("--hl", default="en-US", help="Google 登录页语言，默认 en-US")
    login_parser.add_argument("--browser-port", type=int, default=settings.login_browser_port, help="登录浏览器调试端口")
    login_parser.add_argument("--camoufox-port", type=int, dest="browser_port", help=argparse.SUPPRESS)

    profile_export_parser = subparsers.add_parser(
        "profile-bundle-export",
        help="从已完全关闭的 Linux CloakBrowser generation 导出加密 Profile bundle",
    )
    profile_export_parser.add_argument("--account-id", required=True, help="opaque managed account ID")
    profile_export_parser.add_argument("--generation-id", required=True, help="opaque generation ID")
    profile_export_parser.add_argument("--output", required=True, help="encrypted bundle output path")

    profile_build_parser = subparsers.add_parser(
        "profile-build",
        help="从 stdin 一次性凭据构建并加密 Linux CloakBrowser Profile",
    )
    profile_build_parser.add_argument(
        "--stdin",
        action="store_true",
        required=True,
        help="从标准输入读取严格的单次 JSON 请求",
    )
    profile_build_parser.add_argument(
        "--output",
        required=True,
        help="encrypted bundle output path",
    )

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "server":
        from aistudio_api.api.app import main as server_main
        import sys

        sys.argv = ["aistudio-api-server", "--port", str(args.port), "--browser-port", str(args.browser_port)]
        server_main()
        return

    if args.command == "client":
        from aistudio_api.config import DEFAULT_TEXT_MODEL
        from aistudio_api.infrastructure.gateway.cli import _run_cli

        if not args.model:
            args.model = DEFAULT_TEXT_MODEL
        asyncio.run(_run_cli(args))
        return

    if args.command == "snapshot":
        from aistudio_api.infrastructure.browser.snapshot_extractor import SnapshotExtractor

        async def _run_snapshot():
            extractor = SnapshotExtractor()
            snap = await extractor.extract(args.prompt)
            cookies = extractor.get_cookies()
            print(f"snapshot: {len(snap)} 字符")
            print(f"cookies: {len(cookies or {})} 个")

        asyncio.run(_run_snapshot())
        return

    if args.command == "login":
        from aistudio_api.application.account_service import AccountService
        from aistudio_api.infrastructure.account.account_store import AccountStore
        from aistudio_api.infrastructure.account.login_service import LoginService, LoginStatus

        async def _run_login():
            store = AccountStore()
            service = AccountService(
                account_store=store,
                login_service=LoginService(port=args.browser_port),
            )
            session_id = await service.start_login(
                args.name,
                headless=not args.headed,
                ui_locale=args.hl,
            )
            print(f"session_id: {session_id}")
            print(f"mode: {'headed' if args.headed else 'headless'}")

            last_status = None
            while True:
                session = service.get_login_status(session_id)
                if session is None:
                    raise RuntimeError("登录会话丢失")
                if session.status != last_status:
                    print(f"status: {session.status.value}")
                    last_status = session.status
                if session.status == LoginStatus.COMPLETED:
                    print(f"account_id: {session.account_id}")
                    if session.email:
                        print(f"email: {session.email}")
                    return
                if session.status == LoginStatus.FAILED:
                    raise RuntimeError(session.error or "登录失败")
                await asyncio.sleep(1)

        asyncio.run(_run_login())
        return

    if args.command == "profile-bundle-export":
        import json
        from pathlib import Path

        from aistudio_api.config import settings
        from aistudio_api.infrastructure.account.account_store import AccountStore
        from aistudio_api.infrastructure.account.profile_bundle import (
            PROFILE_BUNDLE_BUILD_READINESS_PASSED,
            ProfileBundleCodec,
            ProfileBundleError,
            current_cloak_runtime_descriptor,
        )
        from aistudio_api.infrastructure.account.proxy_vault import ProxyVault

        try:
            if settings.profile_bundle_key is None:
                raise ProfileBundleError("profile bundle export is disabled")
            store = AccountStore()
            generation = store.get_generation(args.account_id, args.generation_id)
            profile_dir = store.get_generation_profile_path(
                args.account_id,
                args.generation_id,
            )
            if generation is None or profile_dir is None:
                raise ProfileBundleError("profile generation was not found")

            proxy_url = None
            if generation.proxy_ref is not None:
                if settings.proxy_vault_key is None:
                    raise ProfileBundleError("profile proxy vault is unavailable")
                proxy_url = ProxyVault(
                    settings.proxy_vault_path,
                    master_key=settings.proxy_vault_key,
                ).resolve(generation.proxy_ref)

            runtime = current_cloak_runtime_descriptor()
            build_readiness = generation.source_readiness
            if build_readiness is None:
                state = store.get_generation_state(args.account_id)
                if (
                    state is None
                    or state.active_generation_id != args.generation_id
                ):
                    raise ProfileBundleError(
                        "profile generation readiness is unavailable"
                    )
                # Legacy manifests predate source readiness.  Only an already
                # active generation has enough store-level evidence to inherit
                # the historical `passed` interpretation.
                build_readiness = PROFILE_BUNDLE_BUILD_READINESS_PASSED
            summary = ProfileBundleCodec(settings.profile_bundle_key).export(
                Path(args.output),
                account_id=args.account_id,
                profile_dir=profile_dir,
                fingerprint_key=generation.fingerprint_key or "",
                proxy_url=proxy_url,
                runtime=runtime,
                build_readiness=build_readiness,
            )
        except ProfileBundleError as exc:
            parser.error(str(exc))
        except Exception:
            parser.error("profile bundle export failed")
        print(
            json.dumps(
                {
                    "status": "exported",
                    "readiness": build_readiness,
                    "file_count": summary.file_count,
                    "unpacked_bytes": summary.unpacked_bytes,
                    "browser_platform": summary.runtime.platform,
                    "browser_version": summary.runtime.browser_version,
                    "wrapper_version": summary.runtime.wrapper_version,
                },
                sort_keys=True,
            )
        )
        return

    if args.command == "profile-build":
        import json
        import os
        import sys
        from pathlib import Path

        from aistudio_api.application.profile_bundle_builder import (
            ProfileBundleBuildError,
            ProfileBundleBuilder,
            parse_profile_build_request,
            read_profile_build_stdin,
        )

        payload = None
        request = None
        previous_umask = os.umask(0o077)
        try:
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            payload = read_profile_build_stdin(stream)
            request = parse_profile_build_request(payload)
            result = asyncio.run(
                ProfileBundleBuilder().build(request, Path(args.output))
            )
        except ProfileBundleBuildError as exc:
            print(
                json.dumps(
                    {"status": "failed", "error_code": exc.code},
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        except Exception:
            parser.error("profile build failed")
        finally:
            request = None
            payload = None
            os.umask(previous_umask)
        print(
            json.dumps(
                {
                    "status": result.status,
                    "readiness": result.readiness,
                    "sha256": result.sha256,
                    "bundle_bytes": result.bundle_bytes,
                    "file_count": result.file_count,
                    "unpacked_bytes": result.unpacked_bytes,
                    "browser_platform": result.runtime.platform,
                    "browser_version": result.runtime.browser_version,
                    "wrapper_version": result.runtime.wrapper_version,
                },
                sort_keys=True,
            )
        )
        return
