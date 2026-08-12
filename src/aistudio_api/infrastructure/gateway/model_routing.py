"""Public model aliases and their exact upstream routing policy.

``-search`` model IDs are local, public aliases.  They must never be sent to
AI Studio: each alias resolves to one allowlisted upstream model and enables
the fixed Web Search policy below.  Unknown suffixes deliberately fail closed
instead of being guessed with ``removesuffix``.
"""

from __future__ import annotations

from dataclasses import dataclass


SEARCH_MODEL_SUFFIX = "-search"
NETWORK_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "google_search",
        "image_search",
        "google_search_and_image_search",
        "image_google_search_and_image_search",
        "google_image_search",
        "image_google_search",
        "google_maps",
        "url_context",
        "web_search",
    }
)

# Only ordinary GenerateContent and the two stable image models are exposed as
# search variants.  Live and TTS models are intentionally absent because their
# specialised transports do not share this tool contract.
SEARCH_CAPABLE_MODEL_IDS: tuple[str, ...] = (
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
    "gemini-3-flash-preview",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.1-pro-preview",
    "gemini-3.1-flash-lite",
    "gemini-3.1-flash-image",
    "gemini-3-pro-image",
    "gemini-2.5-pro",
    "gemini-pro-latest",
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
)

SEARCH_ALIAS_TO_UPSTREAM: dict[str, str] = {
    f"{model}{SEARCH_MODEL_SUFFIX}": model
    for model in SEARCH_CAPABLE_MODEL_IDS
}
SEARCH_MODEL_IDS: tuple[str, ...] = tuple(SEARCH_ALIAS_TO_UPSTREAM)


@dataclass(frozen=True, slots=True)
class ModelRoute:
    """Resolved public identity and the model/tool contract sent upstream."""

    public_id: str
    upstream_id: str
    search_enabled: bool = False
    search_tools: tuple[str, ...] = ()

    @property
    def public_wire_id(self) -> str:
        return f"models/{self.public_id}"

    @property
    def upstream_wire_id(self) -> str:
        return f"models/{self.upstream_id}"


def normalize_model_id(model: str) -> str:
    if not isinstance(model, str):
        raise ValueError("model must be a string")
    normalized = model.strip()
    if normalized.startswith("models/"):
        normalized = normalized[len("models/") :]
    normalized = normalized.lower()
    if not normalized or "/" in normalized:
        raise ValueError("model must be a non-empty model ID")
    return normalized


def resolve_model_route(model: str) -> ModelRoute:
    """Resolve one public model ID without guessing unknown search aliases."""

    public_id = normalize_model_id(model)
    upstream_id = SEARCH_ALIAS_TO_UPSTREAM.get(public_id)
    if upstream_id is not None:
        # All public ``-search`` variants mean Web Search only.  In particular,
        # Flash Image does not silently enable Image Search because the current
        # compatibility responses do not yet expose its required attribution.
        return ModelRoute(
            public_id=public_id,
            upstream_id=upstream_id,
            search_enabled=True,
            search_tools=("google_search",),
        )
    if public_id.endswith(SEARCH_MODEL_SUFFIX):
        raise ValueError(f"Unsupported search model '{public_id}'")
    return ModelRoute(public_id=public_id, upstream_id=public_id)


def search_model_id(model: str) -> str:
    """Return the allowlisted public search alias for one base model."""

    route = resolve_model_route(model)
    if route.search_enabled:
        return route.public_id
    if route.upstream_id not in SEARCH_CAPABLE_MODEL_IDS:
        raise ValueError(f"Model '{route.public_id}' does not support a search variant")
    return f"{route.upstream_id}{SEARCH_MODEL_SUFFIX}"


__all__ = [
    "ModelRoute",
    "NETWORK_TOOL_NAMES",
    "SEARCH_ALIAS_TO_UPSTREAM",
    "SEARCH_CAPABLE_MODEL_IDS",
    "SEARCH_MODEL_IDS",
    "SEARCH_MODEL_SUFFIX",
    "normalize_model_id",
    "resolve_model_route",
    "search_model_id",
]
