from aistudio_api.application.profile_probe import DEFAULT_PROFILE_PROBE_MODEL
from aistudio_api.config import (
    DEFAULT_PLAYGROUND_BOOTSTRAP_MODEL,
    DEFAULT_TEXT_MODEL,
    PLAYGROUND_BOOTSTRAP_MODEL,
)


def test_profile_probe_model_is_independent_from_user_default_text_model():
    assert DEFAULT_PLAYGROUND_BOOTSTRAP_MODEL == DEFAULT_TEXT_MODEL
    assert PLAYGROUND_BOOTSTRAP_MODEL == DEFAULT_PLAYGROUND_BOOTSTRAP_MODEL
    assert DEFAULT_TEXT_MODEL == "gemma-4-31b-it"
    assert DEFAULT_PROFILE_PROBE_MODEL == PLAYGROUND_BOOTSTRAP_MODEL
