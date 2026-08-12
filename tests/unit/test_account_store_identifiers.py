from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from aistudio_api.infrastructure.account import account_store as account_store_module
from aistudio_api.infrastructure.account.account_store import (
    AccountStore,
    GenerationCleanupError,
    InvalidIdentifierError,
)


@pytest.fixture(autouse=True)
def _disable_legacy_data_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        account_store_module,
        "_resolve_legacy_auth_file",
        lambda: None,
    )


def _storage_state() -> dict[str, Any]:
    return {"cookies": [], "origins": []}


def _snapshot_tree(root: Path) -> dict[str, tuple[str, bytes | None]]:
    snapshot: dict[str, tuple[str, bytes | None]] = {}
    if not root.exists():
        return snapshot
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            snapshot[relative] = ("directory", None)
        else:
            snapshot[relative] = ("file", path.read_bytes())
    return snapshot


def _save_account(store: AccountStore, account_id: str = "acc_safe") -> str:
    store.save_account(
        name="test account",
        email=None,
        storage_state=_storage_state(),
        account_id=account_id,
    )
    return account_id


INVALID_IDENTIFIERS = [
    "",
    ".",
    "..",
    "../escape",
    "/absolute",
    r"C:\absolute",
    r"\\server\share",
    "nested/path",
    r"nested\path",
    "contains..dots",
    "trailing.",
    "white space",
    "control\nvalue",
    "unicode-账号",
    "NUL",
    "con.txt",
    "COM1",
    "lpt9.backup",
    "a" * 129,
]


@pytest.mark.parametrize("account_id", INVALID_IDENTIFIERS + ["registry.json"])
def test_save_rejects_unsafe_account_ids_before_any_write(
    tmp_path: Path,
    account_id: str,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    before = _snapshot_tree(accounts_dir)

    with pytest.raises(InvalidIdentifierError):
        store.save_account(
            name="must not persist",
            email=None,
            storage_state=_storage_state(),
            account_id=account_id,
        )

    assert _snapshot_tree(accounts_dir) == before


@pytest.mark.parametrize("generation_id", INVALID_IDENTIFIERS)
def test_create_rejects_unsafe_generation_ids_before_any_write(
    tmp_path: Path,
    generation_id: str,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_account(store)
    before = _snapshot_tree(accounts_dir)

    with pytest.raises(InvalidIdentifierError):
        store.create_generation(
            account_id,
            generation_id,
            auth_state=_storage_state(),
        )

    assert _snapshot_tree(accounts_dir) == before
    assert not (accounts_dir / account_id / ".generation.lock").exists()


def test_all_public_account_id_entry_points_reject_before_path_access(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    valid_account = _save_account(store)
    store.create_generation(valid_account, "gen_safe", auth_state={})

    outside = tmp_path / "outside-sensitive"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("unchanged", encoding="utf-8")
    unsafe_account = "../outside-sensitive"

    operations: list[Callable[[], object]] = [
        lambda: store.get_account(unsafe_account),
        lambda: store.set_active_account(unsafe_account),
        lambda: store.save_account(
            name="unsafe",
            email=None,
            storage_state={},
            account_id=unsafe_account,
        ),
        lambda: store.delete_account(unsafe_account),
        lambda: store.update_account(unsafe_account, "unsafe"),
        lambda: store.get_auth_path(unsafe_account),
        lambda: store.get_auth_path_optional(unsafe_account),
        lambda: store.get_profile_path(unsafe_account),
        lambda: store.get_generation_state(unsafe_account),
        lambda: store.get_generation(unsafe_account, "gen_safe"),
        lambda: store.get_generation_auth_path(unsafe_account, "gen_safe"),
        lambda: store.get_generation_profile_path(unsafe_account, "gen_safe"),
        lambda: store.save_generation_auth(unsafe_account, "gen_safe", {}),
        lambda: store.create_generation(unsafe_account, "gen_new"),
        lambda: store.prune_generations(
            unsafe_account,
            protected_generation_ids=(),
            expected_revision=0,
        ),
        lambda: store.activate_generation(
            unsafe_account,
            "gen_safe",
            expected_revision=1,
        ),
        lambda: store.rollback_generation(unsafe_account, expected_revision=1),
    ]

    before = _snapshot_tree(tmp_path)
    for operation in operations:
        with pytest.raises(InvalidIdentifierError) as caught:
            operation()
        rendered = f"{caught.value!s} {caught.value!r}"
        assert "outside-sensitive" not in rendered
        assert _snapshot_tree(tmp_path) == before
        assert sentinel.read_text(encoding="utf-8") == "unchanged"


def test_all_public_generation_id_entry_points_reject_before_path_access(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_account(store)
    unsafe_generation = "../outside-sensitive"

    operations: list[Callable[[], object]] = [
        lambda: store.get_generation(account_id, unsafe_generation),
        lambda: store.get_generation_auth_path(account_id, unsafe_generation),
        lambda: store.get_generation_profile_path(account_id, unsafe_generation),
        lambda: store.save_generation_auth(account_id, unsafe_generation, {}),
        lambda: store.create_generation(account_id, unsafe_generation),
        lambda: store.prune_generations(
            account_id,
            protected_generation_ids={unsafe_generation},
            expected_revision=0,
        ),
        lambda: store.activate_generation(
            account_id,
            unsafe_generation,
            expected_revision=0,
        ),
    ]

    before = _snapshot_tree(tmp_path)
    for operation in operations:
        with pytest.raises(InvalidIdentifierError) as caught:
            operation()
        rendered = f"{caught.value!s} {caught.value!r}"
        assert "outside-sensitive" not in rendered
        assert _snapshot_tree(tmp_path) == before
    assert not (accounts_dir / account_id / ".generation.lock").exists()


def test_casefold_collisions_are_rejected_before_writes(tmp_path: Path) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_account(store, "Acc_Legacy")
    before_account_collision = _snapshot_tree(accounts_dir)

    with pytest.raises(InvalidIdentifierError, match="conflicts"):
        store.save_account(
            name="case collision",
            email=None,
            storage_state={},
            account_id="acc_legacy",
        )
    assert _snapshot_tree(accounts_dir) == before_account_collision

    store.create_generation(account_id, "Gen-One", auth_state={})
    before_generation_collision = _snapshot_tree(accounts_dir)
    with pytest.raises(InvalidIdentifierError, match="conflicts"):
        store.create_generation(account_id, "gen-one", auth_state={})
    assert _snapshot_tree(accounts_dir) == before_generation_collision


def test_orphan_storage_name_cannot_alias_new_account_on_other_filesystems(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    orphan = accounts_dir / "Acc_Orphan"
    orphan.mkdir()
    before = _snapshot_tree(accounts_dir)

    with pytest.raises(InvalidIdentifierError, match="conflicts"):
        store.save_account(
            name="collision",
            email=None,
            storage_state={},
            account_id="acc_orphan",
        )

    assert _snapshot_tree(accounts_dir) == before


def test_registry_rejects_unsafe_mismatched_and_case_colliding_ids(
    tmp_path: Path,
) -> None:
    variants = [
        {
            "accounts": {
                "../outside-sensitive": {
                    "id": "../outside-sensitive",
                    "name": "unsafe",
                    "email": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            },
            "active_account_id": "../outside-sensitive",
        },
        {
            "accounts": {
                "acc_key": {
                    "id": "acc_other",
                    "name": "mismatch",
                    "email": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            },
            "active_account_id": "acc_key",
        },
        {
            "accounts": {
                "Acc_Case": {
                    "id": "Acc_Case",
                    "name": "first",
                    "email": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                },
                "acc_case": {
                    "id": "acc_case",
                    "name": "second",
                    "email": None,
                    "created_at": "2026-01-01T00:00:00+00:00",
                },
            },
            "active_account_id": "Acc_Case",
        },
    ]

    for index, registry in enumerate(variants):
        accounts_dir = tmp_path / f"accounts-{index}"
        accounts_dir.mkdir()
        registry_path = accounts_dir / "registry.json"
        registry_path.write_text(json.dumps(registry), encoding="utf-8")
        before = _snapshot_tree(accounts_dir)

        store = AccountStore(accounts_dir)
        with pytest.raises(InvalidIdentifierError) as caught:
            store.list_accounts()

        rendered = f"{caught.value!s} {caught.value!r}"
        assert "outside-sensitive" not in rendered
        assert _snapshot_tree(accounts_dir) == before


def test_corrupt_generation_state_and_manifest_ids_fail_closed(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_account(store)
    store.create_generation(account_id, "gen_safe", auth_state={})

    state_path = accounts_dir / account_id / "active-generation.json"
    state_document = json.loads(state_path.read_text(encoding="utf-8"))
    state_document["candidate_generation_id"] = "../outside-sensitive"
    state_path.write_text(json.dumps(state_document), encoding="utf-8")
    state_before = _snapshot_tree(accounts_dir)

    with pytest.raises(InvalidIdentifierError) as state_error:
        AccountStore(accounts_dir).get_generation_state(account_id)
    assert "outside-sensitive" not in repr(state_error.value)
    assert _snapshot_tree(accounts_dir) == state_before

    state_document["candidate_generation_id"] = "gen_safe"
    state_path.write_text(json.dumps(state_document), encoding="utf-8")
    manifest_path = (
        accounts_dir
        / account_id
        / "generations"
        / "gen_safe"
        / "manifest.json"
    )
    manifest_document = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_document["generation_id"] = "../outside-sensitive"
    manifest_path.write_text(json.dumps(manifest_document), encoding="utf-8")
    manifest_before = _snapshot_tree(accounts_dir)

    with pytest.raises(ValueError) as manifest_error:
        AccountStore(accounts_dir).get_generation(account_id, "gen_safe")
    assert "outside-sensitive" not in repr(manifest_error.value)
    assert _snapshot_tree(accounts_dir) == manifest_before


def test_generated_and_legacy_safe_identifiers_remain_compatible(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)

    generated_account = store.save_account(
        name="generated",
        email=None,
        storage_state={},
    )
    assert re.fullmatch(r"acc_[0-9a-f]{8}", generated_account.id)
    generated_generation = store.create_generation(generated_account.id)
    assert re.fullmatch(r"gen_[0-9a-f]{16}", generated_generation.generation_id)

    standard_uuid = "550e8400-e29b-41d4-a716-446655440000"
    uuid_account = _save_account(store, standard_uuid)
    explicit_generation = store.create_generation(
        uuid_account,
        "gen_candidate.v1",
    )
    assert explicit_generation.account_id == standard_uuid
    assert explicit_generation.generation_id == "gen_candidate.v1"

    for path in (
        store.get_auth_path(uuid_account),
        store.get_profile_path(uuid_account),
        store.get_generation_auth_path(uuid_account, "gen_candidate.v1"),
        store.get_generation_profile_path(uuid_account, "gen_candidate.v1"),
    ):
        assert path is not None
        path.relative_to(accounts_dir)


def test_generation_cleanup_rejects_unknown_directory_names_without_deleting(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_account(store)
    store.create_generation(account_id, "gen_active", auth_state={})
    store.activate_generation(account_id, "gen_active", expected_revision=1)

    generations_dir = accounts_dir / account_id / "generations"
    unknown_dir = generations_dir / "bad..generation"
    unknown_dir.mkdir()
    unknown_sentinel = unknown_dir / "keep.txt"
    unknown_sentinel.write_text("unchanged", encoding="utf-8")
    account_sentinel = accounts_dir / account_id / "meta.json"
    before_account_meta = account_sentinel.read_bytes()

    store.create_generation(account_id, "gen_new_candidate", auth_state={})
    with pytest.raises(GenerationCleanupError) as caught:
        store.prune_generations(
            account_id,
            protected_generation_ids=(),
            expected_revision=3,
        )

    rendered = f"{caught.value!s} {caught.value!r}"
    assert "bad..generation" not in rendered
    assert str(accounts_dir) not in rendered
    state = store.get_generation_state(account_id)
    assert state is not None
    assert state.active_generation_id == "gen_active"
    assert state.candidate_generation_id == "gen_new_candidate"
    assert (generations_dir / "gen_active").is_dir()
    assert (generations_dir / "gen_new_candidate").is_dir()
    assert unknown_sentinel.read_text(encoding="utf-8") == "unchanged"
    assert account_sentinel.read_bytes() == before_account_meta


def test_generation_cleanup_never_follows_safe_named_directory_symlink(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_account(store)
    store.create_generation(account_id, "gen_active", auth_state={})
    store.activate_generation(account_id, "gen_active", expected_revision=1)

    outside = tmp_path / "outside-sensitive"
    outside.mkdir()
    outside_sentinel = outside / "keep.txt"
    outside_sentinel.write_text("unchanged", encoding="utf-8")
    generations_dir = accounts_dir / account_id / "generations"
    link = generations_dir / "gen_external"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("directory symlinks are unavailable")

    store.create_generation(account_id, "gen_new_candidate", auth_state={})
    with pytest.raises(GenerationCleanupError):
        store.prune_generations(
            account_id,
            protected_generation_ids=(),
            expected_revision=3,
        )

    state = store.get_generation_state(account_id)
    assert state is not None
    assert state.active_generation_id == "gen_active"
    assert state.candidate_generation_id == "gen_new_candidate"
    assert link.is_symlink()
    assert outside_sentinel.read_text(encoding="utf-8") == "unchanged"


def test_generation_cleanup_requires_a_matching_regular_manifest(
    tmp_path: Path,
) -> None:
    accounts_dir = tmp_path / "accounts"
    store = AccountStore(accounts_dir)
    account_id = _save_account(store)
    store.create_generation(account_id, "gen_active", auth_state={})
    store.activate_generation(account_id, "gen_active", expected_revision=1)
    store.create_generation(account_id, "gen_orphan", auth_state={})
    store.create_generation(account_id, "gen_current", auth_state={})

    manifest_path = (
        accounts_dir
        / account_id
        / "generations"
        / "gen_orphan"
        / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["account_id"] = "acc_unknown"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    before = _snapshot_tree(accounts_dir)

    with pytest.raises(GenerationCleanupError) as caught:
        store.prune_generations(
            account_id,
            protected_generation_ids=(),
            expected_revision=4,
        )

    assert "acc_unknown" not in repr(caught.value)
    assert _snapshot_tree(accounts_dir) == before
