"""OpenAI-compatible application service handlers."""

from __future__ import annotations

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from aistudio_api.api.responses import (
    chat_completion_response,
    new_chat_id,
    sse_chunk,
    sse_error,
    sse_usage_chunk,
    to_openai_tool_calls,
)
from aistudio_api.api.schemas import ChatRequest, ImageRequest
from aistudio_api.api.state import runtime_state
from aistudio_api.application.api_service_common import (
    MAX_RETRIES,
    build_inline_image_parts,
    ensure_active_account,
    image_response,
    logger,
    record_rotator_event,
    require_busy_lock,
    try_switch_account,
    validate_image_request_options,
)
from aistudio_api.application.request_log import annotate, record_error
from aistudio_api.application.chat_service import (
    cleanup_files,
    normalize_chat_request,
    normalize_openai_tools,
    validate_openai_search_contract,
)
from aistudio_api.domain.errors import AistudioError, AuthError, RequestError, UsageLimitExceeded
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_routing import resolve_model_route
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent, AistudioPart


async def handle_chat(req: ChatRequest, client: AIStudioClient):
    try:
        route = resolve_model_route(req.model)
        explicit_search_flags = {
            "google_search",
            "image_search",
        } & req.model_fields_set
        if route.search_enabled and explicit_search_flags:
            raise ValueError(
                f"Explicit search flags conflict with search model '{route.public_id}'"
            )
        if req.google_search is True or req.image_search is True:
            raise ValueError(
                "Search is selected by using a model ID ending in '-search'"
            )
        validate_openai_search_contract(req.tools, req.tool_choice, route)
        tools = normalize_openai_tools(req.tools, req.tool_choice, route=route)
        if req.tools is not None and tools is None:
            tools = []
    except ValueError as exc:
        raise HTTPException(400, detail={"message": str(exc), "type": "invalid_request_error"}) from exc

    busy_lock = require_busy_lock()
    last_error = None

    for attempt in range(MAX_RETRIES):
        async with busy_lock:
            await ensure_active_account(attempt)
            normalized = normalize_chat_request(req.messages, req.model)
            model = normalized["model"]
            public_model = normalized["public_model"]
            tmp_files = list(normalized["cleanup_paths"])

            try:
                annotate(
                    model=public_model,
                    upstream_model=resolve_model_route(public_model).upstream_id,
                    stream=bool(req.stream),
                )
                logger.info(
                    "Chat: model=%s, contents=%s, prompt_chars=%s, images=%s, stream=%s, attempt=%d",
                    model,
                    len(normalized["contents"]),
                    len(normalized["capture_prompt"]),
                    len(normalized["capture_images"]),
                    req.stream,
                    attempt + 1,
                )
                if req.stream:
                    include_usage = True
                    if req.stream_options is not None:
                        include_usage = req.stream_options.include_usage
                    return _build_streaming_response(
                        client=client,
                        capture_prompt=normalized["capture_prompt"],
                        model=normalized["client_model"],
                        public_model=public_model,
                        capture_images=normalized["capture_images"] if normalized["capture_images"] else None,
                        contents=normalized["contents"],
                        system_instruction=normalized["system_instruction"],
                        cleanup_paths=tmp_files,
                        include_usage=include_usage,
                        temperature=req.temperature,
                        top_p=req.top_p,
                        top_k=req.top_k,
                        max_tokens=req.max_tokens,
                        tools=tools,
                    )

                output = await client.generate_content(
                    model=normalized["client_model"],
                    capture_prompt=normalized["capture_prompt"],
                    capture_images=normalized["capture_images"] if normalized["capture_images"] else None,
                    contents=normalized["contents"],
                    system_instruction_content=(
                        AistudioContent(role="user", parts=[AistudioPart(text=normalized["system_instruction"])])
                        if normalized["system_instruction"]
                        else None
                    ),
                    temperature=req.temperature,
                    top_p=req.top_p,
                    top_k=req.top_k,
                    max_tokens=req.max_tokens,
                    tools=tools,
                    sanitize_plain_text=True,
                )

                record_rotator_event("success")
                runtime_state.record(public_model, "success", output.usage)
                return chat_completion_response(
                    model=public_model,
                    content=output.text,
                    thinking=output.thinking,
                    usage=output.usage,
                    function_calls=output.function_calls,
                )
            except UsageLimitExceeded as exc:
                runtime_state.record(public_model, "rate_limited")
                last_error = exc

                record_rotator_event("rate_limited")
                if await try_switch_account():
                    logger.info("429 限流，已切换账号，重试 %d/%d", attempt + 1, MAX_RETRIES)
                    continue
                logger.warning("429 限流，无法切换账号")
                raise HTTPException(429, detail={"message": str(exc), "type": "rate_limit_exceeded"}) from exc
            except RequestError as exc:
                runtime_state.record(public_model, "errors")
                record_rotator_event("error")
                status_code = 400 if exc.status == 400 else 500
                error_type = "invalid_request_error" if status_code == 400 else "server_error"
                raise HTTPException(
                    status_code,
                    detail={"message": str(exc), "type": error_type},
                ) from exc
            except AistudioError as exc:
                runtime_state.record(public_model, "errors")
                record_rotator_event("error")
                raise HTTPException(500, detail={"message": str(exc), "type": "server_error"}) from exc
            except Exception as exc:
                runtime_state.record(public_model, "errors")
                record_rotator_event("error")
                logger.error("Chat error: %s", exc, exc_info=True)
                raise HTTPException(500, detail={"message": str(exc), "type": "server_error"}) from exc
            finally:
                if not req.stream:
                    cleanup_files(tmp_files)

    raise HTTPException(429, detail={"message": str(last_error), "type": "rate_limit_exceeded"}) from last_error


async def handle_image_generation(req: ImageRequest, client: AIStudioClient):
    try:
        route = resolve_model_route(req.model)
        explicit_flags = {"google_search", "image_search"} & req.model_fields_set
        if route.search_enabled and explicit_flags:
            raise ValueError(f"Explicit search flags conflict with search model '{route.public_id}'")
        google_search = req.google_search
        image_search = req.image_search
        validate_image_request_options(
            model=route.public_id,
            size=req.size,
            n=req.n,
            google_search=bool(google_search),
            image_search=bool(image_search),
        )
    except ValueError as exc:
        raise HTTPException(400, detail={"message": str(exc), "type": "invalid_request_error"}) from exc

    busy_lock = require_busy_lock()
    last_error = None

    for attempt in range(MAX_RETRIES):
        async with busy_lock:
            await ensure_active_account(attempt)
            try:
                logger.info("Image: model=%s, prompt=%s..., attempt=%d", route.public_id, req.prompt[:50], attempt + 1)
                output = await client.generate_image(
                    prompt=req.prompt,
                    model=route.public_id,
                    size=req.size,
                    google_search=google_search,
                    image_search=image_search,
                    use_default_tools=True,
                )
                record_rotator_event("success")
                runtime_state.record(route.public_id, "success", output.usage)
                return image_response(output)
            except UsageLimitExceeded as exc:
                runtime_state.record(route.public_id, "rate_limited")
                last_error = exc

                record_rotator_event("rate_limited")
                if await try_switch_account():
                    logger.info("Image 429 限流，已切换账号，重试 %d/%d", attempt + 1, MAX_RETRIES)
                    continue
                logger.warning("Image 429 限流，无法切换账号")
                raise HTTPException(429, detail={"message": str(exc), "type": "rate_limit_exceeded"}) from exc
            except RequestError as exc:
                runtime_state.record(route.public_id, "errors")
                record_rotator_event("error")
                status_code = 400 if exc.status == 400 else 500
                error_type = "invalid_request_error" if status_code == 400 else "server_error"
                raise HTTPException(
                    status_code,
                    detail={"message": str(exc), "type": error_type},
                ) from exc
            except AistudioError as exc:
                runtime_state.record(route.public_id, "errors")
                record_rotator_event("error")
                raise HTTPException(500, detail={"message": str(exc), "type": "server_error"}) from exc
            except Exception as exc:
                runtime_state.record(route.public_id, "errors")
                record_rotator_event("error")
                logger.error("Image error: %s", exc, exc_info=True)
                raise HTTPException(500, detail={"message": str(exc), "type": "server_error"}) from exc

    raise HTTPException(429, detail={"message": str(last_error), "type": "rate_limit_exceeded"}) from last_error


async def handle_image_edit(
    prompt: str,
    image_files: list,
    mask_file,
    model: str,
    n: int,
    size: str,
    client: AIStudioClient,
):
    try:
        route = resolve_model_route(model)
        validate_image_request_options(
            model=route.public_id,
            size=size,
            n=n,
        )
    except ValueError as exc:
        raise HTTPException(400, detail={"message": str(exc), "type": "invalid_request_error"}) from exc

    busy_lock = require_busy_lock()
    image_parts = await build_inline_image_parts(image_files)
    request_contents = [AistudioContent(role="user", parts=[*image_parts, AistudioPart(text=prompt)])]

    last_error = None

    for attempt in range(MAX_RETRIES):
        async with busy_lock:
            await ensure_active_account(attempt)
            try:
                annotate(model=route.public_id, upstream_model=route.upstream_id, stream=False)
                logger.info(
                    "Image Edit: model=%s, prompt_chars=%d, images=%d, attempt=%d",
                    route.public_id,
                    len(prompt),
                    len(image_parts),
                    attempt + 1,
                )
                output = await client.generate_image(
                    prompt=prompt,
                    model=route.public_id,
                    size=size,
                    contents=request_contents,
                    use_default_tools=True,
                )
                record_rotator_event("success")
                runtime_state.record(route.public_id, "success", output.usage)
                return image_response(output)
            except UsageLimitExceeded as exc:
                runtime_state.record(route.public_id, "rate_limited")
                last_error = exc

                record_rotator_event("rate_limited")
                if await try_switch_account():
                    logger.info("Image Edit 429 限流，已切换账号，重试 %d/%d", attempt + 1, MAX_RETRIES)
                    continue
                logger.warning("Image Edit 429 限流，无法切换账号")
                raise HTTPException(429, detail={"message": str(exc), "type": "rate_limit_exceeded"}) from exc
            except RequestError as exc:
                runtime_state.record(route.public_id, "errors")
                record_rotator_event("error")
                status_code = 400 if exc.status == 400 else 500
                error_type = "invalid_request_error" if status_code == 400 else "server_error"
                raise HTTPException(
                    status_code,
                    detail={"message": str(exc), "type": error_type},
                ) from exc
            except AistudioError as exc:
                runtime_state.record(route.public_id, "errors")
                record_rotator_event("error")
                raise HTTPException(500, detail={"message": str(exc), "type": "server_error"}) from exc
            except Exception as exc:
                runtime_state.record(route.public_id, "errors")
                record_rotator_event("error")
                logger.error("Image Edit error: %s", exc, exc_info=True)
                raise HTTPException(500, detail={"message": str(exc), "type": "server_error"}) from exc

    raise HTTPException(429, detail={"message": str(last_error), "type": "rate_limit_exceeded"}) from last_error


def _build_streaming_response(
    *,
    client: AIStudioClient,
    capture_prompt: str,
    model: str,
    public_model: str,
    capture_images: list[str] | None,
    contents: list[AistudioContent],
    system_instruction: str | None,
    cleanup_paths: list[str],
    include_usage: bool = False,
    temperature: float | None = None,
    top_p: float | None = None,
    top_k: int | None = None,
    max_tokens: int | None = None,
    tools: list[list] | None = None,
) -> StreamingResponse:
    async def stream_response():
        busy_lock = runtime_state.busy_lock
        if busy_lock is None:
            yield sse_error("Server not ready")
            cleanup_files(cleanup_paths)
            return

        async with busy_lock:
            try:
                chat_id = new_chat_id()
                final_usage = None
                saw_tool_calls = False
                for stream_attempt in range(MAX_RETRIES):
                    try:
                        has_yielded_data = False
                        async for event_type, text in client.stream_generate_content(
                            model=public_model,
                            capture_prompt=capture_prompt,
                            capture_images=capture_images,
                            contents=contents,
                            system_instruction_content=(
                                AistudioContent(role="user", parts=[AistudioPart(text=system_instruction)])
                                if system_instruction
                                else None
                            ),
                            temperature=temperature,
                            top_p=top_p,
                            top_k=top_k,
                            max_tokens=max_tokens,
                            tools=tools,
                            force_refresh_capture=stream_attempt > 0,
                        ):
                            has_yielded_data = True
                            if event_type == "body" and text:
                                yield sse_chunk(chat_id, public_model, text, include_usage=include_usage)
                            elif event_type == "thinking" and text:
                                yield sse_chunk(chat_id, public_model, "", thinking=text, include_usage=include_usage)
                            elif event_type == "tool_calls" and text:
                                saw_tool_calls = True
                                yield sse_chunk(
                                    chat_id,
                                    public_model,
                                    "",
                                    tool_calls=to_openai_tool_calls(text if isinstance(text, list) else []),
                                    include_usage=include_usage,
                                )
                            elif event_type == "usage":
                                final_usage = text if isinstance(text, dict) else None
                        break
                    except UsageLimitExceeded:
                        runtime_state.record(public_model, "rate_limited")
                        record_rotator_event("rate_limited")
                        if not has_yielded_data and stream_attempt < MAX_RETRIES - 1 and await try_switch_account():
                            logger.warning("Stream 429 限流，已切换账号，重试 %d/%d", stream_attempt + 1, MAX_RETRIES)
                            continue
                        raise
                    except RequestError as exc:
                        if exc.status == 204 and stream_attempt == 0:
                            logger.warning("Stream 收到 204，清理 snapshot 缓存后重试一次")
                            client.clear_snapshot_cache()
                            continue
                        raise
                    except AuthError as exc:
                        if stream_attempt == 0:
                            logger.warning("Stream 鉴权异常，清理 snapshot 缓存后重试一次: %s", exc)
                            client.clear_snapshot_cache()
                            continue
                        raise

                record_rotator_event("success")
                runtime_state.record(public_model, "success", final_usage)
                yield sse_chunk(chat_id, public_model, "", finish="tool_calls" if saw_tool_calls else "stop", include_usage=include_usage)
                if include_usage:
                    yield sse_usage_chunk(chat_id, public_model, final_usage)
                yield "data: [DONE]\n\n"
            except Exception as exc:
                logger.error("Stream error: %s", exc, exc_info=True)
                if not isinstance(exc, UsageLimitExceeded):
                    record_rotator_event("error")
                runtime_state.record(public_model, "errors")
                yield sse_error(str(exc))
            finally:
                cleanup_files(cleanup_paths)

    return StreamingResponse(
        stream_response(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
