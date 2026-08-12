"""OpenAI-compatible API routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from aistudio_api.config import DEFAULT_IMAGE_MODEL
from aistudio_api.application.api_service import handle_chat, handle_image_edit, handle_image_generation
from aistudio_api.api.response_models import (
    ImageGenerationResponse,
    ModelCardResponse,
    ModelListResponse,
    OpenAIChatCompletionResponse,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_routing import (
    SEARCH_CAPABLE_MODEL_IDS,
    search_model_id,
)

from .dependencies import get_client
from .schemas import ChatRequest, ImageRequest

router = APIRouter()

_BASE_MODELS = [
    # Gemma 4 系列
    {"id": "gemma-4-31b-it", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemma-4-26b-a4b-it", "object": "model", "created": 1700000000, "owned_by": "google"},
    # Gemini 3 系列
    {"id": "gemini-3-flash-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-3.6-flash", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-3.5-flash", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-3.1-pro-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-3.1-flash-lite", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-3.1-flash-image", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-3-pro-image", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-3.1-flash-live-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-3.1-flash-tts-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    # Gemini 2.5 系列
    {"id": "gemini-2.5-pro", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "gemini-2.5-flash", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "gemini-2.5-flash-lite", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "gemini-2.5-flash-image", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "gemini-2.5-pro-preview-tts", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "gemini-2.5-flash-preview-tts", "object": "model", "created": 1700000000, "owned_by": "google"},
    # # Gemini 2.0 系列
    # {"id": "gemini-2.0-flash-lite", "object": "model", "created": 1700000000, "owned_by": "google"},
    # # Latest 别名
    {"id": "gemini-pro-latest", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-flash-latest", "object": "model", "created": 1700000000, "owned_by": "google"},
    {"id": "gemini-flash-lite-latest", "object": "model", "created": 1700000000, "owned_by": "google"},
    # # Deep Research
    # {"id": "deep-research-preview-04-2026", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "deep-research-max-preview-04-2026", "object": "model", "created": 1700000000, "owned_by": "google"},
    # # 图片生成 (Imagen)
    # {"id": "imagen-4.0-generate-001", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "imagen-4.0-ultra-generate-001", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "imagen-4.0-fast-generate-001", "object": "model", "created": 1700000000, "owned_by": "google"},
    # # 视频生成 (Veo)
    # {"id": "veo-3.1-generate-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "veo-3.1-fast-generate-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "veo-3.1-lite-generate-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "veo-2.0-generate-001", "object": "model", "created": 1700000000, "owned_by": "google"},
    # # 音乐生成 (Lyria)
    # {"id": "lyria-3-pro-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    # {"id": "lyria-3-clip-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
    # # Robotics
    # {"id": "gemini-robotics-er-1.6-preview", "object": "model", "created": 1700000000, "owned_by": "google"},
]


def _with_search_variants(models: list[dict]) -> list[dict]:
    base_ids = {model["id"] for model in models}
    missing = set(SEARCH_CAPABLE_MODEL_IDS) - base_ids
    if missing:
        raise RuntimeError(
            "Search-capable models missing from the public catalog: "
            + ", ".join(sorted(missing))
        )

    expanded: list[dict] = []
    searchable = set(SEARCH_CAPABLE_MODEL_IDS)
    for model in models:
        expanded.append(model)
        if model["id"] in searchable:
            expanded.append({**model, "id": search_model_id(model["id"])})
    return expanded


MODELS = [ModelCardResponse(**model) for model in _with_search_variants(_BASE_MODELS)]

MODEL_IDS = {m.id for m in MODELS}


@router.get("/v1/models", response_model=ModelListResponse)
async def list_models():
    return ModelListResponse(data=MODELS)


@router.get("/v1/models/{model_id:path}", response_model=ModelCardResponse)
async def get_model(model_id: str):
    for m in MODELS:
        if m.id == model_id:
            return m
    raise HTTPException(status_code=404, detail={"message": f"Model '{model_id}' not found", "type": "invalid_request_error"})


@router.post("/v1/chat/completions", response_model=OpenAIChatCompletionResponse)
async def chat_completions(req: ChatRequest, client: AIStudioClient = Depends(get_client)):
    return await handle_chat(req, client)


@router.post("/v1/images/generations", response_model=ImageGenerationResponse)
async def image_generations(req: ImageRequest, client: AIStudioClient = Depends(get_client)):
    return await handle_image_generation(req, client)


@router.post("/v1/images/edits", response_model=ImageGenerationResponse)
async def image_edits(
    prompt: str = Form(...),
    image: list[UploadFile] | None = File(None),
    mask: UploadFile | None = File(None),
    model: str = Form(DEFAULT_IMAGE_MODEL),
    n: int = Form(1),
    size: str = Form("1024x1024"),
    client: AIStudioClient = Depends(get_client),
):
    return await handle_image_edit(
        prompt=prompt,
        image_files=image or [],
        mask_file=mask,
        model=model,
        n=n,
        size=size,
        client=client,
    )
