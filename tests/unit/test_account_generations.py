import json
import os
from pathlib import Path

import pytest

from aistudio_api.infrastructure.account import account_store as account_store_module
from aistudio_api.infrastructure.account.account_store import (
    AccountStore,
    GenerationCleanupError,
    GenerationConflictError,
    GenerationNotFoundError,
    GenerationNotReadyError,
)
from aistudio_api.infrastructure.account.profile_bundle import (
    PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
)


def _save_test_account(store: AccountStore, account_id: str = "acc_test") -> str:
    store.save_account(
        name="test account",
        email=None,
        storage_state={"cookies": [], "origins": []},
        account_id=account_id,
    )
    return account_id


def test_legacy_registry_and_paths_remain_compatible(tmp_path: Path) -> None:
    accounts_dir = tmp_path / "accounts"
    account_dir = accounts_dir / "acc_legacy"
    account_dir.mkdir(parents=True)
    legacy_registry = {
        "accounts": {
            "acc_legacy": {
                "id": "acc_legacy",
                "name": "legacy account",
                "email": None,
                "created_at": "2026-01-01T00:00:00+00:00",
                "last_used": None,
            }
        },
        "active_account_id": "acc_legacy",
    }
    (accounts_dir / "registry.json").write_text(
        json.dumps(legacy_registry),
        encoding="utf-8",
    )
    (account_dir / "auth.json").write_text(
        json.dumps({"cookies": [], "origins": []}),
        encoding="utf-8",
    )
    (account_dir / "profile").mkdir()

    store = AccountStore(accounts_dir)

    assert store.get_active_account().id == "acc_legacy"
    assert store.get_active_auth_path() == account_dir / "auth.json"
    assert store.get_active_profile_path() == account_dir / "profile"
    assert store.get_auth_path("acc_legacy") == account_dir / "auth.json"
    assert store.get_profile_path("acc_legacy") == account_dir / "profile"

    state = store.get_generation_state("acc_legacy")
    assert state is not None
    assert state.activation_revision == 0
    assert state.candidate_generation_id is None
    assert state.active_generation_id is None
    assert state.previous_generation_id is None
    assert not (account_dir / "active-generation.json").exists()


def test_create_generation_builds_candidate_paths_and_metadata(
    tmp_path: Path,
) -> None:
    store = AccountStore(tmp_path / "accounts")
    account_id = _save_test_account(store)

    meta = store.create_generation(
        account_id,
        "gen_candidate",
        auth_state={"cookies": [], "origins": []},
        fingerprint_key="fingerprint-ref",
        proxy_ref="proxy-ref",
        producer="unit-test",
    )

    assert meta.generation_id == "gen_candidate"
    assert meta.account_id == account_id
    assert meta.fingerprint_key == "fingerprint-ref"
    assert meta.proxy_ref == "proxy-ref"
    assert meta.producer == "unit-test"
    assert store.get_generation(account_id, "gen_candidate") == meta

    auth_path = store.get_generation_auth_path(
        account_id,
        "gen_candidate",
        require_exists=True,
    )
    profile_path = store.get_generation_profile_path(account_id, "gen_candidate")
    assert auth_path is not None
    assert json.loads(auth_path.read_text(encoding="utf-8")) == {
        "cookies": [],
        "origins": [],
    }
    assert profile_path is not None and profile_path.is_dir()

    state = store.get_generation_state(account_id)
    assert state is not None
    assert state.candidate_generation_id == "gen_candidate"
    assert state.active_generation_id is None
    assert state.previous_generation_id is None
    assert state.activation_revision == 1
    # Candidate identity is read from GenerationMeta, never from active state.
    assert state.fingerprint_key is None
    assert state.proxy_ref is None
    raw_state = json.loads(
        (tmp_path / "accounts" / account_id / "active-generation.json").read_text(
            encoding="utf-8"
        )
    )
    assert raw_state["fingerprint_key"] is None
    assert raw_state["proxy_ref"] is None


def test_activation_is_cas_and_active_auth_uses_generation(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(
        account_id,
        "gen_one",
        auth_state={"cookies": [{"name": "placeholder"}], "origins": []},
        fingerprint_key="fingerprint-one",
        proxy_ref="proxy-one",
    )

    activated = store.activate_generation(
        account_id,
        "gen_one",
        expected_revision=1,
    )
    assert activated.active_generation_id == "gen_one"
    assert activated.candidate_generation_id is None
    assert activated.previous_generation_id is None
    assert activated.activation_revision == 2
    assert activated.fingerprint_key == "fingerprint-one"
    assert activated.proxy_ref == "proxy-one"
    assert store.get_active_auth_path() == (
        accounts_dir / account_id / "generations" / "gen_one" / "auth.json"
    )

    store.create_generation(
        account_id,
        "gen_two",
        auth_state={"cookies": [], "origins": []},
        fingerprint_key="fingerprint-two",
        proxy_ref="proxy-two",
    )
    with pytest.raises(GenerationConflictError):
        store.activate_generation(
            account_id,
            "gen_two",
            expected_revision=2,
        )

    unchanged = store.get_generation_state(account_id)
    assert unchanged is not None
    assert unchanged.active_generation_id == "gen_one"
    assert unchanged.candidate_generation_id == "gen_two"
    assert unchanged.activation_revision == 3
    assert unchanged.fingerprint_key == "fingerprint-one"
    assert unchanged.proxy_ref == "proxy-one"
    raw_pending_state = json.loads(
        (accounts_dir / account_id / "active-generation.json").read_text(
            encoding="utf-8"
        )
    )
    assert raw_pending_state["fingerprint_key"] == "fingerprint-one"
    assert raw_pending_state["proxy_ref"] == "proxy-one"

    candidate_meta = store.get_generation(account_id, "gen_two")
    assert candidate_meta is not None
    assert candidate_meta.fingerprint_key == "fingerprint-two"
    assert candidate_meta.proxy_ref == "proxy-two"

    # A separate store instance observes the on-disk CAS revision.
    second_store = AccountStore(accounts_dir)
    activated_two = second_store.activate_generation(
        account_id,
        "gen_two",
        expected_revision=3,
    )
    assert activated_two.active_generation_id == "gen_two"
    assert activated_two.previous_generation_id == "gen_one"
    assert activated_two.activation_revision == 4
    assert activated_two.fingerprint_key == "fingerprint-two"
    assert activated_two.proxy_ref == "proxy-two"


def test_generation_source_readiness_is_persisted_and_passed_can_activate(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    meta = store.create_generation(
        account_id,
        "gen_passed",
        auth_state={},
        source_readiness=PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    )

    assert meta.source_readiness == PROFILE_BUNDLE_BUILD_READINESS_PASSED
    manifest_path = (
        accounts_dir / account_id / "generations" / "gen_passed" / "manifest.json"
    )
    assert json.loads(manifest_path.read_text(encoding="utf-8"))[
        "source_readiness"
    ] == PROFILE_BUNDLE_BUILD_READINESS_PASSED
    reloaded = AccountStore(accounts_dir).get_generation(account_id, "gen_passed")
    assert reloaded is not None
    assert reloaded.source_readiness == PROFILE_BUNDLE_BUILD_READINESS_PASSED

    activated = store.activate_generation(
        account_id,
        "gen_passed",
        expected_revision=1,
    )
    assert activated.active_generation_id == "gen_passed"


@pytest.mark.parametrize(
    "source_readiness",
    [
        PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
        PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    ],
)
def test_blocked_source_readiness_never_changes_active_pointer_or_revision(
    tmp_path: Path,
    source_readiness: str,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(
        account_id,
        "gen_active",
        auth_state={},
        source_readiness=PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    )
    store.activate_generation(account_id, "gen_active", expected_revision=1)
    store.create_generation(
        account_id,
        "gen_blocked",
        auth_state={},
        source_readiness=source_readiness,
    )
    before = store.get_generation_state(account_id)
    assert before is not None
    state_path = accounts_dir / account_id / "active-generation.json"
    state_bytes = state_path.read_bytes()

    with pytest.raises(
        GenerationNotReadyError,
        match="readiness does not permit activation",
    ):
        store.activate_generation(
            account_id,
            "gen_blocked",
            expected_revision=before.activation_revision,
        )

    assert state_path.read_bytes() == state_bytes
    after = AccountStore(accounts_dir).get_generation_state(account_id)
    assert after == before
    assert after.active_generation_id == "gen_active"
    assert after.candidate_generation_id == "gen_blocked"


def test_legacy_generation_manifest_without_source_readiness_still_activates(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(account_id, "gen_legacy", auth_state={})
    manifest_path = (
        accounts_dir / account_id / "generations" / "gen_legacy" / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("source_readiness")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    reloaded_store = AccountStore(accounts_dir)
    reloaded = reloaded_store.get_generation(account_id, "gen_legacy")
    assert reloaded is not None
    assert reloaded.source_readiness is None
    activated = reloaded_store.activate_generation(
        account_id,
        "gen_legacy",
        expected_revision=1,
    )
    assert activated.active_generation_id == "gen_legacy"


def test_profile_bundle_import_generation_requires_source_readiness(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)

    with pytest.raises(ValueError, match="source readiness is required"):
        store.create_generation(
            account_id,
            "gen_missing_readiness",
            producer="profile-bundle-import",
        )

    generation = store.create_generation(
        account_id,
        "gen_imported",
        producer="profile-bundle-import",
        source_readiness=PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    )
    manifest_path = (
        accounts_dir
        / account_id
        / "generations"
        / generation.generation_id
        / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("source_readiness")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="generation manifest is invalid"):
        AccountStore(accounts_dir).get_generation(
            account_id,
            generation.generation_id,
        )


@pytest.mark.parametrize(
    "source_readiness",
    [
        "passed ",
        "project-api-key-required",
        "unknown",
        type("ReadinessSubclass", (str,), {})("passed"),
        True,
        1,
    ],
)
def test_generation_source_readiness_rejects_unknown_and_near_match_values(
    tmp_path: Path,
    source_readiness: object,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)

    with pytest.raises(ValueError, match="source readiness is invalid"):
        store.create_generation(
            account_id,
            "gen_invalid",
            source_readiness=source_readiness,  # type: ignore[arg-type]
        )
    assert not (accounts_dir / account_id / "generations").exists()
    state = store.get_generation_state(account_id)
    assert state is not None
    assert state.activation_revision == 0


def test_tampered_generation_readiness_fails_before_activation_state_changes(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(
        account_id,
        "gen_tampered",
        auth_state={},
        source_readiness=PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    )
    state_path = accounts_dir / account_id / "active-generation.json"
    state_bytes = state_path.read_bytes()
    manifest_path = (
        accounts_dir
        / account_id
        / "generations"
        / "gen_tampered"
        / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["source_readiness"] = "passed "
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="generation manifest is invalid"):
        store.activate_generation(
            account_id,
            "gen_tampered",
            expected_revision=1,
        )
    assert state_path.read_bytes() == state_bytes


def test_legacy_candidate_identity_is_reconciled_from_active_manifest(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(
        account_id,
        "gen_active",
        auth_state={},
        fingerprint_key="fingerprint-active",
        proxy_ref="proxy-active",
    )
    store.activate_generation(account_id, "gen_active", expected_revision=1)
    store.create_generation(
        account_id,
        "gen_candidate",
        auth_state={},
        fingerprint_key="fingerprint-candidate",
        proxy_ref="proxy-candidate",
    )

    state_path = accounts_dir / account_id / "active-generation.json"
    legacy_state = json.loads(state_path.read_text(encoding="utf-8"))
    legacy_state["fingerprint_key"] = "fingerprint-candidate"
    legacy_state["proxy_ref"] = "proxy-candidate"
    state_path.write_text(json.dumps(legacy_state), encoding="utf-8")

    # A fresh process reading an old, candidate-poisoned state sees the active
    # manifest identity while retaining all pointer/CAS information.
    reloaded = AccountStore(accounts_dir).get_generation_state(account_id)
    assert reloaded is not None
    assert reloaded.active_generation_id == "gen_active"
    assert reloaded.candidate_generation_id == "gen_candidate"
    assert reloaded.activation_revision == 3
    assert reloaded.fingerprint_key == "fingerprint-active"
    assert reloaded.proxy_ref == "proxy-active"


def test_no_active_generation_hides_candidate_identity_but_preserves_legacy_state(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(
        account_id,
        "gen_candidate",
        auth_state={},
        fingerprint_key="fingerprint-candidate",
        proxy_ref="proxy-candidate",
    )

    state_path = accounts_dir / account_id / "active-generation.json"
    candidate_state = json.loads(state_path.read_text(encoding="utf-8"))
    candidate_state["fingerprint_key"] = "fingerprint-candidate"
    candidate_state["proxy_ref"] = "proxy-candidate"
    state_path.write_text(json.dumps(candidate_state), encoding="utf-8")

    normalized = AccountStore(accounts_dir).get_generation_state(account_id)
    assert normalized is not None
    assert normalized.active_generation_id is None
    assert normalized.candidate_generation_id == "gen_candidate"
    assert normalized.fingerprint_key is None
    assert normalized.proxy_ref is None

    # Pointer-free state files predate generations; keep their legacy runtime
    # identity and accept the old `revision` spelling.
    legacy_account = _save_test_account(store, "acc_legacy_state")
    legacy_state_path = accounts_dir / legacy_account / "active-generation.json"
    legacy_state_path.write_text(
        json.dumps(
            {
                "revision": 7,
                "fingerprint_key": "fingerprint-legacy",
                "proxy_ref": "proxy-legacy",
            }
        ),
        encoding="utf-8",
    )
    legacy = AccountStore(accounts_dir).get_generation_state(legacy_account)
    assert legacy is not None
    assert legacy.activation_revision == 7
    assert legacy.active_generation_id is None
    assert legacy.candidate_generation_id is None
    assert legacy.fingerprint_key == "fingerprint-legacy"
    assert legacy.proxy_ref == "proxy-legacy"


def test_rollback_swaps_active_and_previous_with_cas(tmp_path: Path) -> None:
    store = AccountStore(tmp_path / "accounts")
    account_id = _save_test_account(store)
    store.create_generation(
        account_id,
        "gen_one",
        auth_state={},
        fingerprint_key="fingerprint-one",
        proxy_ref="proxy-one",
    )
    store.activate_generation(account_id, "gen_one", expected_revision=1)
    store.create_generation(
        account_id,
        "gen_two",
        auth_state={},
        fingerprint_key="fingerprint-two",
        proxy_ref="proxy-two",
    )
    store.activate_generation(account_id, "gen_two", expected_revision=3)

    with pytest.raises(GenerationConflictError):
        store.rollback_generation(account_id, expected_revision=3)

    rolled_back = store.rollback_generation(account_id, expected_revision=4)
    assert rolled_back.active_generation_id == "gen_one"
    assert rolled_back.previous_generation_id == "gen_two"
    assert rolled_back.candidate_generation_id is None
    assert rolled_back.activation_revision == 5
    assert rolled_back.fingerprint_key == "fingerprint-one"
    assert rolled_back.proxy_ref == "proxy-one"

    auth_path = store.get_active_auth_path()
    assert auth_path is not None
    assert auth_path.parent.name == "gen_one"


def test_rollback_requires_an_existing_previous_generation(tmp_path: Path) -> None:
    store = AccountStore(tmp_path / "accounts")
    account_id = _save_test_account(store)
    store.create_generation(account_id, "gen_only", auth_state={})
    store.activate_generation(account_id, "gen_only", expected_revision=1)

    with pytest.raises(GenerationNotFoundError):
        store.rollback_generation(account_id, expected_revision=2)


def test_json_writes_use_same_directory_replace_and_leave_no_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts_dir = tmp_path / "accounts"
    replaced: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def recording_replace(source: str | os.PathLike, target: str | os.PathLike) -> None:
        source_path = Path(source)
        target_path = Path(target)
        assert source_path.parent == target_path.parent
        assert source_path.suffix == ".tmp"
        # The temporary file must itself contain complete JSON before publish.
        json.loads(source_path.read_text(encoding="utf-8"))
        replaced.append((source_path, target_path))
        real_replace(source_path, target_path)

    monkeypatch.setattr(account_store_module.os, "replace", recording_replace)
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(account_id, "gen_atomic", auth_state={})

    replaced_targets = {target.name for _, target in replaced}
    assert {"auth.json", "meta.json", "registry.json"}.issubset(replaced_targets)
    assert {"manifest.json", "active-generation.json"}.issubset(
        replaced_targets
    )
    assert not list(accounts_dir.rglob("*.tmp"))


def test_failed_replace_preserves_previous_json_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = AccountStore(tmp_path / "accounts")
    account_id = _save_test_account(store)
    auth_path = store.get_auth_path(account_id)
    assert auth_path is not None
    before = auth_path.read_bytes()
    real_replace = os.replace

    def fail_auth_replace(source: str | os.PathLike, target: str | os.PathLike) -> None:
        if Path(target) == auth_path:
            raise OSError("simulated replace failure")
        real_replace(source, target)

    monkeypatch.setattr(account_store_module.os, "replace", fail_auth_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        store.save_account(
            name="changed",
            email=None,
            storage_state={"cookies": [{"name": "new"}]},
            account_id=account_id,
        )

    assert auth_path.read_bytes() == before
    assert not list(auth_path.parent.glob(".auth.json.*.tmp"))


def test_replaced_candidates_are_collected_but_current_pointers_are_retained(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(account_id, "gen_active", auth_state={})
    store.activate_generation(account_id, "gen_active", expected_revision=1)

    store.create_generation(account_id, "gen_failed_one", auth_state={})
    first_candidate_profile = (
        accounts_dir
        / account_id
        / "generations"
        / "gen_failed_one"
        / "profile"
    )
    (first_candidate_profile / "large-profile.bin").write_bytes(b"x" * 1024)
    store.create_generation(account_id, "gen_failed_two", auth_state={})
    state = store.get_generation_state(account_id)
    assert state is not None
    assert store.prune_generations(
        account_id,
        protected_generation_ids=(),
        expected_revision=state.activation_revision,
    ) == ("gen_failed_one",)

    assert state.active_generation_id == "gen_active"
    assert state.previous_generation_id is None
    assert state.candidate_generation_id == "gen_failed_two"
    generations_dir = accounts_dir / account_id / "generations"
    assert {path.name for path in generations_dir.iterdir()} == {
        "gen_active",
        "gen_failed_two",
    }
    assert store.get_generation(account_id, "gen_failed_one") is None


def test_repeated_activation_keeps_only_active_previous_and_rollback_pair(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    revision = 0

    for index in range(1, 6):
        generation_id = f"gen_{index}"
        store.create_generation(account_id, generation_id, auth_state={})
        revision += 1
        activated = store.activate_generation(
            account_id,
            generation_id,
            expected_revision=revision,
        )
        revision = activated.activation_revision
        store.prune_generations(
            account_id,
            protected_generation_ids=(),
            expected_revision=revision,
        )

    state = store.get_generation_state(account_id)
    assert state is not None
    assert state.active_generation_id == "gen_5"
    assert state.previous_generation_id == "gen_4"
    assert state.candidate_generation_id is None
    generations_dir = accounts_dir / account_id / "generations"
    assert {path.name for path in generations_dir.iterdir()} == {
        "gen_4",
        "gen_5",
    }

    rolled_back = store.rollback_generation(
        account_id,
        expected_revision=revision,
    )
    assert rolled_back.active_generation_id == "gen_4"
    assert rolled_back.previous_generation_id == "gen_5"
    assert {path.name for path in generations_dir.iterdir()} == {
        "gen_4",
        "gen_5",
    }


def test_cleanup_failure_preserves_committed_activation_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(account_id, "gen_one", auth_state={})
    store.activate_generation(account_id, "gen_one", expected_revision=1)
    store.create_generation(account_id, "gen_two", auth_state={})
    store.activate_generation(account_id, "gen_two", expected_revision=3)
    store.create_generation(account_id, "gen_three", auth_state={})

    real_rmtree = account_store_module.shutil.rmtree

    def fail_old_generation_cleanup(path: Path, *args, **kwargs) -> None:
        if Path(path).name == "gen_one":
            raise OSError("sensitive cleanup root cause")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(
        account_store_module.shutil,
        "rmtree",
        fail_old_generation_cleanup,
    )
    committed = store.activate_generation(
        account_id,
        "gen_three",
        expected_revision=5,
    )
    assert committed.active_generation_id == "gen_three"
    assert committed.previous_generation_id == "gen_two"
    with pytest.raises(GenerationCleanupError) as caught:
        store.prune_generations(
            account_id,
            protected_generation_ids=(),
            expected_revision=6,
        )

    rendered = f"{caught.value!s} {caught.value!r}"
    assert "gen_one" not in rendered
    assert "sensitive cleanup" not in rendered
    assert str(accounts_dir) not in rendered
    persisted = store.get_generation_state(account_id)
    assert persisted is not None
    assert persisted.active_generation_id == "gen_three"
    assert persisted.previous_generation_id == "gen_two"
    assert persisted.candidate_generation_id is None
    assert persisted.activation_revision == 6
    assert store.get_generation(account_id, "gen_three") is not None

    monkeypatch.setattr(account_store_module.shutil, "rmtree", real_rmtree)
    assert store.prune_generations(
        account_id,
        protected_generation_ids=(),
        expected_revision=6,
    ) == ("gen_one",)
    assert store.prune_generations(
        account_id,
        protected_generation_ids=(),
        expected_revision=6,
    ) == ()


def test_generation_state_write_failures_never_delete_referenced_generations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_test_account(store)
    store.create_generation(account_id, "gen_active", auth_state={})
    store.activate_generation(account_id, "gen_active", expected_revision=1)
    store.create_generation(account_id, "gen_existing_candidate", auth_state={})

    state_path = accounts_dir / account_id / "active-generation.json"
    before_state = state_path.read_bytes()
    generations_dir = accounts_dir / account_id / "generations"
    before_generations = {path.name for path in generations_dir.iterdir()}
    real_replace = account_store_module.os.replace

    def fail_state_replace(
        source: str | os.PathLike,
        target: str | os.PathLike,
    ) -> None:
        if Path(target) == state_path:
            raise OSError("simulated state publish failure")
        real_replace(source, target)

    monkeypatch.setattr(account_store_module.os, "replace", fail_state_replace)
    with pytest.raises(OSError, match="state publish failure"):
        store.create_generation(account_id, "gen_unpublished", auth_state={})
    assert state_path.read_bytes() == before_state
    assert {path.name for path in generations_dir.iterdir()} == before_generations
    assert not (generations_dir / "gen_unpublished").exists()

    with pytest.raises(OSError, match="state publish failure"):
        store.activate_generation(
            account_id,
            "gen_existing_candidate",
            expected_revision=3,
        )
    assert state_path.read_bytes() == before_state
    assert {path.name for path in generations_dir.iterdir()} == before_generations
    assert (generations_dir / "gen_active").is_dir()
    assert (generations_dir / "gen_existing_candidate").is_dir()


def test_stale_revision_never_collects_the_new_current_candidate(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    first_store = AccountStore(accounts_dir)
    account_id = _save_test_account(first_store)
    first_store.create_generation(account_id, "gen_active", auth_state={})
    first_store.activate_generation(account_id, "gen_active", expected_revision=1)
    first_store.create_generation(account_id, "gen_superseded", auth_state={})

    second_store = AccountStore(accounts_dir)
    second_store.create_generation(account_id, "gen_current", auth_state={})

    with pytest.raises(GenerationConflictError):
        first_store.activate_generation(
            account_id,
            "gen_superseded",
            expected_revision=3,
        )
    with pytest.raises(GenerationConflictError):
        first_store.prune_generations(
            account_id,
            protected_generation_ids=(),
            expected_revision=3,
        )

    state = first_store.get_generation_state(account_id)
    assert state is not None
    assert state.active_generation_id == "gen_active"
    assert state.candidate_generation_id == "gen_current"
    assert state.activation_revision == 4
    assert first_store.get_generation(account_id, "gen_superseded") is not None
    assert first_store.get_generation(account_id, "gen_current") is not None

    # A supervisor that still owns the stale runtime/job can pin it. Once that
    # lease is gone, retrying the same state revision removes only the orphan.
    assert first_store.prune_generations(
        account_id,
        protected_generation_ids={"gen_superseded"},
        expected_revision=4,
    ) == ()
    assert first_store.get_generation(account_id, "gen_superseded") is not None
    assert first_store.prune_generations(
        account_id,
        protected_generation_ids=(),
        expected_revision=4,
    ) == ("gen_superseded",)
