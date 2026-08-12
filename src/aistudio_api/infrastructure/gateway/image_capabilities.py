"""Model-specific image output capabilities and request normalization.

The OpenAI image API expresses output shape as an exact pixel size while the
AI Studio wire uses ``[aspect_ratio, resolution_tier]``.  Keep that conversion
table-driven: the published dimensions are not simple mathematical rounding,
and the two supported image models do not expose the same capability set.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from aistudio_api.infrastructure.gateway.model_routing import resolve_model_route


Resolution = tuple[str, str]


@dataclass(frozen=True, slots=True)
class ImageModelCapabilities:
    model: str
    pixels: Mapping[Resolution, str]
    supports_google_search: bool
    supports_image_search: bool

    @property
    def aspect_ratios(self) -> frozenset[str]:
        return frozenset(ratio for ratio, _tier in self.pixels)

    @property
    def resolution_tiers(self) -> frozenset[str]:
        return frozenset(tier for _ratio, tier in self.pixels)


def _resolution_rows(
    tiers: tuple[str, ...],
    rows: Mapping[str, tuple[str, ...]],
) -> dict[Resolution, str]:
    return {
        (aspect_ratio, tier): pixels
        for aspect_ratio, dimensions in rows.items()
        for tier, pixels in zip(tiers, dimensions, strict=True)
    }


_FLASH_PIXELS = _resolution_rows(
    ("512", "1K", "2K", "4K"),
    {
        "1:1": ("512x512", "1024x1024", "2048x2048", "4096x4096"),
        "1:4": ("256x1024", "512x2048", "1024x4096", "2048x8192"),
        "1:8": ("192x1536", "384x3072", "768x6144", "1536x12288"),
        "2:3": ("424x632", "848x1264", "1696x2528", "3392x5056"),
        "3:2": ("632x424", "1264x848", "2528x1696", "5056x3392"),
        "3:4": ("448x600", "896x1200", "1792x2400", "3584x4800"),
        "4:1": ("1024x256", "2048x512", "4096x1024", "8192x2048"),
        "4:3": ("600x448", "1200x896", "2400x1792", "4800x3584"),
        "4:5": ("464x576", "928x1152", "1856x2304", "3712x4608"),
        "5:4": ("576x464", "1152x928", "2304x1856", "4608x3712"),
        "8:1": ("1536x192", "3072x384", "6144x768", "12288x1536"),
        "9:16": ("384x688", "768x1376", "1536x2752", "3072x5504"),
        "16:9": ("688x384", "1376x768", "2752x1536", "5504x3072"),
        # Google currently documents 792x168 for this one selector, but the
        # AI Studio GenerateContent path repeatedly returns 784x336 (the
        # geometrically correct 21:9 frame). Keep the runtime result canonical
        # and accept the documented spelling below as an input alias.
        "21:9": ("784x336", "1584x672", "3168x1344", "6336x2688"),
    },
)

_PRO_PIXELS = _resolution_rows(
    ("1K", "2K", "4K"),
    {
        "1:1": ("1024x1024", "2048x2048", "4096x4096"),
        "2:3": ("848x1264", "1696x2528", "3392x5056"),
        "3:2": ("1264x848", "2528x1696", "5056x3392"),
        "3:4": ("896x1200", "1792x2400", "3584x4800"),
        "4:3": ("1200x896", "2400x1792", "4800x3584"),
        "4:5": ("928x1152", "1856x2304", "3712x4608"),
        "5:4": ("1152x928", "2304x1856", "4608x3712"),
        "9:16": ("768x1376", "1536x2752", "3072x5504"),
        "16:9": ("1376x768", "2752x1536", "5504x3072"),
        "21:9": ("1584x672", "3168x1344", "6336x2688"),
    },
)


IMAGE_MODEL_CAPABILITIES: Mapping[str, ImageModelCapabilities] = {
    "gemini-3.1-flash-image": ImageModelCapabilities(
        model="gemini-3.1-flash-image",
        pixels=_FLASH_PIXELS,
        supports_google_search=True,
        supports_image_search=True,
    ),
    "gemini-3-pro-image": ImageModelCapabilities(
        model="gemini-3-pro-image",
        pixels=_PRO_PIXELS,
        supports_google_search=True,
        supports_image_search=False,
    ),
}


# Compatibility spellings accepted by the existing OpenAI endpoint.  These
# are exact aliases only; arbitrary dimensions are never rounded to a nearby
# aspect ratio.  An alias is exposed only when the target model supports its
# ratio and tier (notably, Pro does not inherit the 512 alias).
_LEGACY_OPENAI_SIZE_ALIASES: Mapping[str, Resolution] = {
    # Current Google documentation spelling; production AI Studio returns
    # 784x336 for the same 21:9/512 selector.
    "792x168": ("21:9", "512"),
    "512x512": ("1:1", "512"),
    "1024x1024": ("1:1", "1K"),
    "2048x2048": ("1:1", "2K"),
    "4096x4096": ("1:1", "4K"),
    "1792x1024": ("16:9", "1K"),
    "1024x1792": ("9:16", "1K"),
    "1365x1024": ("4:3", "1K"),
    "1024x1365": ("3:4", "1K"),
    "1536x1024": ("3:2", "1K"),
    "1024x1536": ("2:3", "1K"),
}


def canonical_image_model(model: str) -> str:
    """Return the real upstream image model used for capability checks."""

    return resolve_model_route(model).upstream_id


def get_image_capabilities(model: str) -> ImageModelCapabilities | None:
    try:
        upstream_id = canonical_image_model(model)
    except ValueError:
        return None
    return IMAGE_MODEL_CAPABILITIES.get(upstream_id)


def require_image_capabilities(model: str) -> ImageModelCapabilities:
    capabilities = get_image_capabilities(model)
    if capabilities is None:
        raise ValueError(f"Unsupported image model '{canonical_image_model(model)}'")
    return capabilities


def resolve_openai_image_size(model: str, size: str) -> list[str] | None:
    """Resolve one exact OpenAI pixel size to the AI Studio wire pair."""

    capabilities = get_image_capabilities(model)
    if capabilities is None or not isinstance(size, str):
        return None

    official_sizes = {pixels: resolution for resolution, pixels in capabilities.pixels.items()}
    resolution = official_sizes.get(size)
    if resolution is None:
        alias = _LEGACY_OPENAI_SIZE_ALIASES.get(size)
        if alias in capabilities.pixels:
            resolution = alias
    return list(resolution) if resolution is not None else None


def _normalize_resolution_tier(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.lower() in {"1k", "2k", "4k"}:
        return normalized.upper()
    if normalized == "512":
        return normalized
    raise ValueError(f"Unsupported {field_name} value '{normalized}'")


def normalize_image_config(
    model: str,
    image_config: Any,
    *,
    field_name: str = "generationConfig.imageConfig",
    allow_person_generation: bool = True,
) -> list[str | None] | None:
    """Validate a Gemini image config and return its wire resolution pair.

    Either aspect ratio or tier may be omitted so Gemini can retain its native
    default for that dimension.  Every supplied value is still checked against
    the selected model's exact whitelist.
    """

    if not isinstance(image_config, dict):
        raise ValueError(f"{field_name} must be an object")

    allowed_fields = {"aspectRatio", "imageSize"}
    if allow_person_generation:
        allowed_fields.add("personGeneration")
    unknown_fields = set(image_config) - allowed_fields
    if unknown_fields:
        fields = ", ".join(sorted(str(field) for field in unknown_fields))
        raise ValueError(f"Unsupported {field_name} field(s): {fields}")

    person_generation = image_config.get("personGeneration")
    if allow_person_generation and person_generation not in (None, ""):
        raise ValueError(f"{field_name}.personGeneration is not supported yet")

    capabilities = require_image_capabilities(model)
    raw_aspect_ratio = image_config.get("aspectRatio")
    if raw_aspect_ratio is not None and not isinstance(raw_aspect_ratio, str):
        raise ValueError(f"{field_name}.aspectRatio must be a string")
    aspect_ratio = raw_aspect_ratio.strip() if isinstance(raw_aspect_ratio, str) else None
    if not aspect_ratio:
        aspect_ratio = None

    image_size = _normalize_resolution_tier(
        image_config.get("imageSize"),
        field_name=f"{field_name}.imageSize",
    )

    if aspect_ratio is not None and aspect_ratio not in capabilities.aspect_ratios:
        raise ValueError(
            f"Unsupported image aspect ratio '{aspect_ratio}' for model '{capabilities.model}'"
        )
    if image_size is not None and image_size not in capabilities.resolution_tiers:
        raise ValueError(
            f"Unsupported image resolution '{image_size}' for model '{capabilities.model}'"
        )
    if aspect_ratio is not None and image_size is not None:
        if (aspect_ratio, image_size) not in capabilities.pixels:
            raise ValueError(
                f"Unsupported image resolution combination '{aspect_ratio}/{image_size}' "
                f"for model '{capabilities.model}'"
            )

    if aspect_ratio is None and image_size is None:
        return None
    return [aspect_ratio, image_size]


def normalize_gemini_image_options(
    model: str,
    *,
    image_config: Any = None,
    response_format: Any = None,
) -> list[str | None] | None:
    """Normalize legacy ``imageConfig`` and the current ``responseFormat``.

    ``responseFormat`` is deliberately strict: for the Generate Content schema
    supported here it must be exactly ``{"image": {...}}``.  If both spellings
    are supplied they must describe the same resolution pair.
    """

    legacy_resolution: list[str | None] | None = None
    response_resolution: list[str | None] | None = None

    if image_config is not None:
        legacy_resolution = normalize_image_config(model, image_config)

    if response_format is not None:
        if not isinstance(response_format, dict):
            raise ValueError("generationConfig.responseFormat must be an object")
        if set(response_format) != {"image"}:
            raise ValueError(
                "generationConfig.responseFormat must contain exactly one 'image' object"
            )
        response_image = response_format.get("image")
        response_resolution = normalize_image_config(
            model,
            response_image,
            field_name="generationConfig.responseFormat.image",
            allow_person_generation=False,
        )

    if image_config is not None and response_format is not None:
        if legacy_resolution != response_resolution:
            raise ValueError(
                "generationConfig.imageConfig and generationConfig.responseFormat.image conflict"
            )
    return response_resolution if response_format is not None else legacy_resolution


__all__ = [
    "IMAGE_MODEL_CAPABILITIES",
    "ImageModelCapabilities",
    "canonical_image_model",
    "get_image_capabilities",
    "normalize_gemini_image_options",
    "normalize_image_config",
    "require_image_capabilities",
    "resolve_openai_image_size",
]
