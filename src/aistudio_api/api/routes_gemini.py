"""Gemini-compatible API routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from aistudio_api.application.api_service import handle_gemini_generate_content
from aistudio_api.api.response_models import (
    GeminiGenerateContentResponse,
    GeminiModelCardResponse,
    GeminiModelListResponse,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_routing import normalize_model_id

from .dependencies import get_client
from .schemas import GeminiGenerateContentRequest

router = APIRouter()

# The proxy replays one AI Studio Playground request per call, so it serves the
# same context budget for every catalog entry rather than per-model limits.
_INPUT_TOKEN_LIMIT = 1_048_576
_OUTPUT_TOKEN_LIMIT = 65_536
_GENERATION_METHODS = ["generateContent", "streamGenerateContent"]


def _model_card(model_id: str) -> GeminiModelCardResponse:
    return GeminiModelCardResponse(
        name=f"models/{model_id}",
        baseModelId=model_id,
        displayName=model_id,
        inputTokenLimit=_INPUT_TOKEN_LIMIT,
        outputTokenLimit=_OUTPUT_TOKEN_LIMIT,
        supportedGenerationMethods=list(_GENERATION_METHODS),
    )


def _catalog_ids() -> list[str]:
    # Imported lazily so the Gemini plane keeps using one shared catalog without
    # creating an import cycle between the two protocol routers.
    from .routes_openai import MODELS

    return [model.id for model in MODELS]


@router.get("/v1beta/models", response_model=GeminiModelListResponse)
async def list_models() -> GeminiModelListResponse:
    """Serve the native model listing that Gemini clients discover models with."""

    return GeminiModelListResponse(
        models=[_model_card(model_id) for model_id in _catalog_ids()]
    )


@router.get("/v1beta/models/{model_id}", response_model=GeminiModelCardResponse)
async def get_model(model_id: str) -> GeminiModelCardResponse:
    try:
        normalized = normalize_model_id(model_id)
    except ValueError:
        raise HTTPException(
            404,
            detail={"message": f"Model '{model_id}' not found", "type": "not_found"},
        ) from None
    if normalized not in _catalog_ids():
        raise HTTPException(
            404,
            detail={"message": f"Model '{normalized}' not found", "type": "not_found"},
        )
    return _model_card(normalized)


@router.post("/v1beta/{model_path:path}:generateContent", response_model=GeminiGenerateContentResponse)
async def generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient = Depends(get_client),
):
    return await handle_gemini_generate_content(model_path, req, client, stream=False)


@router.post("/v1beta/{model_path:path}:streamGenerateContent")
async def stream_generate_content(
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient = Depends(get_client),
):
    return await handle_gemini_generate_content(model_path, req, client, stream=True)
