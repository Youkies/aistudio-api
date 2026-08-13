"""Console account plane: bulk import, plaintext inventory, manual login.

This plane exists for the operator's own browser console.  Unlike
``/management``, it deliberately returns the stored credentials in clear text
so an operator can see which account a profile belongs to.  It is therefore
gated by :func:`require_console_key` and must never be exposed anonymously.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from aistudio_api.api.account_status import (
    current_runtime_context,
    resolve_runtime_status,
)
from aistudio_api.api.dependencies import get_account_store
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_parser import (
    ParsedAccount,
    normalize_proxy_url,
    normalize_totp_secret,
    parse_accounts,
)
from aistudio_api.application.account_usage import account_usage
from aistudio_api.application.request_log import bodies_enabled, request_log
from aistudio_api.application.enrollment_service import (
    EnrollmentRequest,
    EnrollmentService,
)
from aistudio_api.config import settings
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.credential_store import (
    AccountCredentials,
    CredentialStore,
    InvalidCredentialRecord,
)
from aistudio_api.infrastructure.account.identity import (
    InvalidAccountIdentity,
    canonicalize_google_email,
    derive_managed_account_id,
)
from aistudio_api.infrastructure.account.persistent_login import LoginCredentials

router = APIRouter(prefix="/admin", tags=["console"])

_TOTP_PERIOD = 30


class ParseRequest(BaseModel):
    text: str = Field(default="", max_length=2_000_000)
    default_proxy_url: str | None = None


class ParsedRow(BaseModel):
    line_number: int
    email: str
    password: str
    recovery_email: str | None = None
    totp_secret: str | None = None
    proxy_url: str | None = None


class ParseIssueRow(BaseModel):
    line_number: int
    reason: str
    email: str | None = None


class ParseResponse(BaseModel):
    accounts: list[ParsedRow]
    issues: list[ParseIssueRow]


class ImportRequest(ParseRequest):
    """Import options; the console queues a login for every imported row."""

    auto_login: bool = True


class ImportResultRow(BaseModel):
    line_number: int
    email: str
    account_id: str | None = None
    status: str
    reason: str | None = None
    job_id: str | None = None
    login: str | None = None


class ImportResponse(BaseModel):
    created: int
    updated: int
    failed: int
    queued: int
    results: list[ImportResultRow]
    issues: list[ParseIssueRow]


class BatchLoginRequest(BaseModel):
    """Queue logins for specific accounts, or for every account that needs one."""

    account_ids: list[str] | None = None
    include_active: bool = False


class BatchLoginRow(BaseModel):
    account_id: str
    email: str | None = None
    job_id: str | None = None
    status: str


class BatchLoginResponse(BaseModel):
    queued: int
    skipped: int
    failed: int
    results: list[BatchLoginRow]


class CredentialUpdate(BaseModel):
    email: str | None = None
    password: str | None = None
    recovery_email: str | None = None
    totp_secret: str | None = None
    proxy_url: str | None = None
    note: str | None = None
    enabled: bool | None = None


class AccountCard(BaseModel):
    account_id: str
    email: str | None
    password: str | None
    recovery_email: str | None
    totp_secret: str | None
    totp_code: str | None
    totp_expires_in: int | None
    proxy_url: str | None
    note: str | None
    enabled: bool
    has_credentials: bool
    active_generation_id: str | None
    candidate_generation_id: str | None
    revision: int
    runtime_status: str
    lifecycle: str
    job_state: str | None
    job_error: str | None
    created_at: str | None
    last_used: str | None
    usage: dict[str, Any]


class AccountSummary(BaseModel):
    total: int
    active: int
    candidate: int
    unprovisioned: int
    ready: int
    with_credentials: int
    disabled: int
    jobs_pending: int
    requests: int
    success: int
    rate_limited: int
    errors: int


class AccountListResponse(BaseModel):
    identity_ready: bool
    enrollment_ready: bool
    # Hot capacity is a separate axis from account lifecycle: an activated
    # account owns a persistent Profile on disk but only ``runtime_target`` of
    # them ever hold a live browser at once.
    runtime_target: int
    runtime_ready: int
    enrollment_concurrency: int
    summary: AccountSummary
    accounts: list[AccountCard]


class LoginResponse(BaseModel):
    account_id: str
    email: str
    job_id: str
    state: str


def get_credential_store(
    store: AccountStore = Depends(get_account_store),
) -> CredentialStore:
    return CredentialStore(store.accounts_dir)


def _require_identity_key() -> bytes:
    key = settings.identity_key
    if key is None:
        raise HTTPException(
            503,
            detail={
                "message": (
                    "Account import requires AISTUDIO_IDENTITY_KEY so managed "
                    "account IDs stay stable across restarts."
                ),
                "type": "identity_key_missing",
            },
        )
    return key


def _derive_account_id(email: str) -> str:
    return derive_managed_account_id(email, _require_identity_key())


def _totp_snapshot(secret: str | None) -> tuple[str | None, int | None]:
    """Return the current TOTP code and its remaining validity in seconds."""

    if not secret:
        return None, None
    try:
        import pyotp

        code = pyotp.TOTP(secret).now()
    except Exception:
        return None, None
    remaining = _TOTP_PERIOD - int(time.time()) % _TOTP_PERIOD
    return code, remaining


def _apply_default_proxy(
    account: ParsedAccount,
    default_proxy_url: str | None,
) -> str | None:
    if account.proxy_url is not None:
        return account.proxy_url
    return default_proxy_url


async def _latest_jobs_by_account() -> dict[str, Any]:
    service = runtime_state.enrollment_service
    if service is None or getattr(service, "is_closed", False):
        return {}
    try:
        jobs = await service.list_jobs()
    except Exception:
        return {}
    latest: dict[str, Any] = {}
    for job in jobs:
        current = latest.get(job.account_id)
        if current is None or job.updated_at >= current.updated_at:
            latest[job.account_id] = job
    return latest


def _live_enrollment_service() -> EnrollmentService | None:
    service = runtime_state.enrollment_service
    if service is None or getattr(service, "is_closed", False):
        return None
    return service


async def _queue_login(
    service: EnrollmentService,
    record: AccountCredentials,
) -> tuple[str | None, str]:
    """Submit one enrollment job, mapping every failure to a stable status.

    Batch callers must keep going when a single account is disabled or already
    enrolling, so conflicts are reported per row instead of aborting the batch.
    """

    from aistudio_api.application.enrollment_service import (
        EnrollmentConflict,
        EnrollmentServiceClosed,
        InvalidEnrollmentRequest,
    )

    if not record.enabled:
        return None, "disabled"
    request = EnrollmentRequest(
        account_id=record.account_id,
        credentials=LoginCredentials(
            email=record.email,
            password=record.password,
            totp_secret=record.totp_secret,
            recovery_email=record.recovery_email,
        ),
        proxy_url=record.proxy_url,
    )
    try:
        job = await service.submit(request)
    except EnrollmentConflict:
        return None, "already_running"
    except EnrollmentServiceClosed:
        return None, "unavailable"
    except InvalidEnrollmentRequest:
        return None, "invalid"
    except Exception:
        # Provisioner and resolver exceptions can carry credentials, so the
        # reason is deliberately collapsed to an opaque status.
        return None, "failed"
    return job.job_id, "queued"


def _lifecycle(active_id: str | None, candidate_id: str | None) -> str:
    if active_id is not None:
        return "active"
    if candidate_id is not None:
        return "candidate"
    return "unprovisioned"


@router.post("/accounts/parse", response_model=ParseResponse)
async def parse_pasted_accounts(payload: ParseRequest) -> ParseResponse:
    """Preview how a pasted block splits, without touching any storage."""

    default_proxy = normalize_proxy_url(payload.default_proxy_url)
    report = parse_accounts(payload.text)
    return ParseResponse(
        accounts=[
            ParsedRow(
                line_number=account.line_number,
                email=account.email,
                password=account.password,
                recovery_email=account.recovery_email,
                totp_secret=account.totp_secret,
                proxy_url=_apply_default_proxy(account, default_proxy),
            )
            for account in report.accounts
        ],
        issues=[
            ParseIssueRow(
                line_number=issue.line_number,
                reason=issue.reason,
                email=issue.email,
            )
            for issue in report.issues
        ],
    )


@router.post("/accounts/import", response_model=ImportResponse)
async def import_pasted_accounts(
    payload: ImportRequest,
    store: AccountStore = Depends(get_account_store),
    credentials: CredentialStore = Depends(get_credential_store),
) -> ImportResponse:
    """Register parsed accounts and, by default, queue a login for each.

    Submitting is cheap: ``EnrollmentService`` admits at most
    ``AISTUDIO_ENROLLMENT_CONCURRENCY`` jobs into a browser at a time, so a
    large paste queues rather than launching one browser per account.
    """

    _require_identity_key()
    default_proxy = normalize_proxy_url(payload.default_proxy_url)
    report = parse_accounts(payload.text)
    service = _live_enrollment_service() if payload.auto_login else None

    results: list[ImportResultRow] = []
    created = updated = failed = queued = 0
    for account in report.accounts:
        try:
            canonical = canonicalize_google_email(account.email)
            account_id = _derive_account_id(canonical)
        except InvalidAccountIdentity:
            failed += 1
            results.append(
                ImportResultRow(
                    line_number=account.line_number,
                    email=account.email,
                    status="failed",
                    reason="invalid_email",
                )
            )
            continue

        existed = store.get_account(account_id) is not None
        try:
            if existed:
                store.set_account_identity(
                    account_id,
                    email=canonical,
                    name=canonical,
                )
            else:
                store.save_account(
                    name=canonical,
                    email=canonical,
                    storage_state={},
                    account_id=account_id,
                )
            stored = credentials.put(
                AccountCredentials(
                    account_id=account_id,
                    email=canonical,
                    password=account.password,
                    recovery_email=account.recovery_email,
                    totp_secret=account.totp_secret,
                    proxy_url=_apply_default_proxy(account, default_proxy),
                )
            )
        except (InvalidCredentialRecord, OSError, ValueError):
            failed += 1
            results.append(
                ImportResultRow(
                    line_number=account.line_number,
                    email=account.email,
                    account_id=account_id,
                    status="failed",
                    reason="storage_failed",
                )
            )
            continue

        if existed:
            updated += 1
        else:
            created += 1

        job_id: str | None = None
        login_status: str | None = None
        if payload.auto_login:
            if service is None:
                login_status = "unavailable"
            else:
                job_id, login_status = await _queue_login(service, stored)
                if login_status == "queued":
                    queued += 1
        results.append(
            ImportResultRow(
                line_number=account.line_number,
                email=canonical,
                account_id=account_id,
                status="updated" if existed else "created",
                job_id=job_id,
                login=login_status,
            )
        )

    return ImportResponse(
        created=created,
        updated=updated,
        failed=failed,
        queued=queued,
        results=results,
        issues=[
            ParseIssueRow(
                line_number=issue.line_number,
                reason=issue.reason,
                email=issue.email,
            )
            for issue in report.issues
        ],
    )


@router.get("/accounts", response_model=AccountListResponse)
async def list_account_cards(
    store: AccountStore = Depends(get_account_store),
    credentials: CredentialStore = Depends(get_credential_store),
) -> AccountListResponse:
    """Return every managed account with its plaintext credentials and usage."""

    manager, pool = current_runtime_context()
    records = credentials.list_all()
    jobs = await _latest_jobs_by_account()
    usage_snapshot = account_usage.snapshot()

    try:
        accounts = store.list_accounts()
    except Exception:
        raise HTTPException(
            500,
            detail={"message": "Account inventory failed", "type": "internal_error"},
        ) from None

    known_ids = {account.id for account in accounts}
    cards: list[AccountCard] = []
    for account in accounts:
        try:
            state = store.get_generation_state(account.id)
        except Exception:
            state = None
        active_id = state.active_generation_id if state is not None else None
        candidate_id = state.candidate_generation_id if state is not None else None
        revision = state.activation_revision if state is not None else 0
        record = records.get(account.id)
        totp_code, totp_expires_in = _totp_snapshot(
            record.totp_secret if record is not None else None
        )
        job = jobs.get(account.id)
        usage = usage_snapshot.get(account.id, {})
        cards.append(
            AccountCard(
                account_id=account.id,
                email=(record.email if record is not None else account.email),
                password=record.password if record is not None else None,
                recovery_email=record.recovery_email if record is not None else None,
                totp_secret=record.totp_secret if record is not None else None,
                totp_code=totp_code,
                totp_expires_in=totp_expires_in,
                proxy_url=record.proxy_url if record is not None else None,
                note=record.note if record is not None else None,
                enabled=record.enabled if record is not None else True,
                has_credentials=record is not None,
                active_generation_id=active_id,
                candidate_generation_id=candidate_id,
                revision=revision,
                runtime_status=resolve_runtime_status(
                    account.id,
                    active_id,
                    manager=manager,
                    pool=pool,
                ),
                lifecycle=_lifecycle(active_id, candidate_id),
                job_state=None if job is None else job.state.value,
                job_error=(
                    None
                    if job is None or job.error_code is None
                    else job.error_code.value
                ),
                created_at=account.created_at,
                last_used=usage.get("last_used"),
                usage=usage,
            )
        )

    # A credential record without a registry entry means the account directory
    # was removed out of band. Surface it instead of silently hiding the row.
    for account_id, record in records.items():
        if account_id in known_ids:
            continue
        totp_code, totp_expires_in = _totp_snapshot(record.totp_secret)
        cards.append(
            AccountCard(
                account_id=account_id,
                email=record.email,
                password=record.password,
                recovery_email=record.recovery_email,
                totp_secret=record.totp_secret,
                totp_code=totp_code,
                totp_expires_in=totp_expires_in,
                proxy_url=record.proxy_url,
                note=record.note,
                enabled=record.enabled,
                has_credentials=True,
                active_generation_id=None,
                candidate_generation_id=None,
                revision=0,
                runtime_status="unregistered",
                lifecycle="unprovisioned",
                job_state=None,
                job_error=None,
                created_at=record.created_at,
                last_used=None,
                usage={},
            )
        )

    cards.sort(key=lambda card: ((card.email or "").casefold(), card.account_id))
    try:
        runtime_ready = int(pool.ready_count) if pool is not None else 0
    except Exception:
        runtime_ready = 0
    return AccountListResponse(
        identity_ready=settings.identity_key is not None,
        enrollment_ready=_live_enrollment_service() is not None,
        runtime_target=runtime_state.runtime_target,
        runtime_ready=runtime_ready,
        enrollment_concurrency=settings.enrollment_concurrency,
        summary=AccountSummary(
            total=len(cards),
            active=sum(card.lifecycle == "active" for card in cards),
            candidate=sum(card.lifecycle == "candidate" for card in cards),
            unprovisioned=sum(card.lifecycle == "unprovisioned" for card in cards),
            ready=sum(card.runtime_status == "ready" for card in cards),
            with_credentials=sum(card.has_credentials for card in cards),
            disabled=sum(not card.enabled for card in cards),
            jobs_pending=sum(
                card.job_state in ("queued", "running") for card in cards
            ),
            requests=sum(int(card.usage.get("requests", 0)) for card in cards),
            success=sum(int(card.usage.get("success", 0)) for card in cards),
            rate_limited=sum(int(card.usage.get("rate_limited", 0)) for card in cards),
            errors=sum(int(card.usage.get("errors", 0)) for card in cards),
        ),
        accounts=cards,
    )


@router.patch("/accounts/{account_id}", response_model=AccountCard)
async def update_account_credentials(
    account_id: str,
    payload: CredentialUpdate,
    store: AccountStore = Depends(get_account_store),
    credentials: CredentialStore = Depends(get_credential_store),
) -> AccountCard:
    """Edit one stored credential record in place."""

    existing = credentials.get(account_id)
    if existing is None:
        raise HTTPException(
            404,
            detail={"message": "No credentials for this account", "type": "not_found"},
        )

    changes = payload.model_dump(exclude_unset=True)
    if "email" in changes and changes["email"]:
        try:
            canonical = canonicalize_google_email(changes["email"])
        except InvalidAccountIdentity:
            raise HTTPException(
                400,
                detail={"message": "Email is invalid", "type": "invalid_request"},
            ) from None
        if settings.identity_key is not None and _derive_account_id(
            canonical
        ) != account_id:
            raise HTTPException(
                409,
                detail={
                    "message": (
                        "Changing the email would change the managed account ID; "
                        "import it as a new account instead."
                    ),
                    "type": "identity_conflict",
                },
            )
        changes["email"] = canonical
    if "totp_secret" in changes and changes["totp_secret"]:
        secret = normalize_totp_secret(changes["totp_secret"])
        if secret is None:
            raise HTTPException(
                400,
                detail={
                    "message": "TOTP secret must be base32",
                    "type": "invalid_request",
                },
            )
        changes["totp_secret"] = secret
    if "proxy_url" in changes and changes["proxy_url"]:
        proxy = normalize_proxy_url(changes["proxy_url"])
        if proxy is None:
            raise HTTPException(
                400,
                detail={"message": "Proxy URL is invalid", "type": "invalid_request"},
            )
        changes["proxy_url"] = proxy

    try:
        updated = credentials.update(account_id, **changes)
    except InvalidCredentialRecord:
        raise HTTPException(
            400,
            detail={"message": "Credential update is invalid", "type": "invalid_request"},
        ) from None
    if updated is None:
        raise HTTPException(
            404,
            detail={"message": "No credentials for this account", "type": "not_found"},
        )

    manager, pool = current_runtime_context()
    try:
        state = store.get_generation_state(account_id)
    except Exception:
        state = None
    active_id = state.active_generation_id if state is not None else None
    candidate_id = state.candidate_generation_id if state is not None else None
    totp_code, totp_expires_in = _totp_snapshot(updated.totp_secret)
    usage = account_usage.get(account_id).to_dict()
    return AccountCard(
        account_id=account_id,
        email=updated.email,
        password=updated.password,
        recovery_email=updated.recovery_email,
        totp_secret=updated.totp_secret,
        totp_code=totp_code,
        totp_expires_in=totp_expires_in,
        proxy_url=updated.proxy_url,
        note=updated.note,
        enabled=updated.enabled,
        has_credentials=True,
        active_generation_id=active_id,
        candidate_generation_id=candidate_id,
        revision=state.activation_revision if state is not None else 0,
        runtime_status=resolve_runtime_status(
            account_id,
            active_id,
            manager=manager,
            pool=pool,
        ),
        lifecycle=_lifecycle(active_id, candidate_id),
        job_state=None,
        job_error=None,
        created_at=updated.created_at,
        last_used=usage.get("last_used"),
        usage=usage,
    )


@router.delete("/accounts/{account_id}")
async def delete_account_entry(
    account_id: str,
    purge: bool = Query(default=False),
    store: AccountStore = Depends(get_account_store),
    credentials: CredentialStore = Depends(get_credential_store),
) -> dict[str, Any]:
    """Remove stored credentials, and the account itself when unprovisioned."""

    try:
        state = store.get_generation_state(account_id)
    except Exception:
        state = None
    if state is not None and state.active_generation_id is not None:
        raise HTTPException(
            409,
            detail={
                "message": (
                    "This account still serves an active generation; retire it "
                    "before deleting."
                ),
                "type": "conflict",
            },
        )

    try:
        removed_credentials = credentials.delete(account_id)
    except InvalidCredentialRecord:
        raise HTTPException(
            500,
            detail={"message": "Credential removal failed", "type": "internal_error"},
        ) from None

    removed_account = False
    has_generation = state is not None and any(
        (
            state.candidate_generation_id,
            state.previous_generation_id,
        )
    )
    if purge and not has_generation:
        try:
            removed_account = store.delete_account(account_id)
        except Exception:
            raise HTTPException(
                500,
                detail={"message": "Account removal failed", "type": "internal_error"},
            ) from None

    return {
        "account_id": account_id,
        "credentials_removed": removed_credentials,
        "account_removed": removed_account,
    }


@router.post("/accounts/{account_id}/login", response_model=LoginResponse)
async def start_account_login(
    account_id: str,
    credentials: CredentialStore = Depends(get_credential_store),
) -> LoginResponse:
    """Queue an enrollment job using the stored credentials for this account."""

    record = credentials.get(account_id)
    if record is None:
        raise HTTPException(
            404,
            detail={"message": "No credentials for this account", "type": "not_found"},
        )
    if not record.enabled:
        raise HTTPException(
            409,
            detail={"message": "This account is disabled", "type": "conflict"},
        )

    service: EnrollmentService | None = runtime_state.enrollment_service
    if service is None or getattr(service, "is_closed", False):
        raise HTTPException(
            503,
            detail={
                "message": "Enrollment service is unavailable",
                "type": "management_unavailable",
            },
        )

    request = EnrollmentRequest(
        account_id=account_id,
        credentials=LoginCredentials(
            email=record.email,
            password=record.password,
            totp_secret=record.totp_secret,
            recovery_email=record.recovery_email,
        ),
        proxy_url=record.proxy_url,
    )
    try:
        job = await service.submit(request)
    except Exception as exc:
        raise _login_error(exc) from None
    return LoginResponse(
        account_id=account_id,
        email=record.email,
        job_id=job.job_id,
        state=job.state.value,
    )


@router.get("/requests")
async def list_request_records(
    limit: int = Query(default=100, ge=1, le=1000),
    outcome: str | None = Query(default=None),
    model: str | None = Query(default=None),
    account_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Return the most recent request records, newest first.

    Records are metadata only unless ``AISTUDIO_REQUEST_LOG_BODIES`` is on, in
    which case ``body_ref`` names the captured wire body on the data volume.
    """

    return {
        "totals": request_log.totals(),
        "capacity": request_log.capacity,
        "bodies_enabled": bodies_enabled(),
        "records": request_log.snapshot(
            limit=limit,
            outcome=outcome,
            model=model,
            account_id=account_id,
        ),
    }


@router.post("/accounts/login-batch", response_model=BatchLoginResponse)
async def start_batch_login(
    payload: BatchLoginRequest,
    store: AccountStore = Depends(get_account_store),
    credentials: CredentialStore = Depends(get_credential_store),
) -> BatchLoginResponse:
    """Queue logins for the selected accounts, or for everything that needs one.

    With no explicit selection this targets accounts that have credentials but
    no active generation, so re-running it after a partial batch only picks up
    the ones still missing a Profile.
    """

    service = _live_enrollment_service()
    if service is None:
        raise HTTPException(
            503,
            detail={
                "message": "Enrollment service is unavailable",
                "type": "management_unavailable",
            },
        )

    records = credentials.list_all()
    if payload.account_ids is None:
        targets = list(records.values())
    else:
        requested = list(dict.fromkeys(payload.account_ids))
        targets = [records[key] for key in requested if key in records]

    results: list[BatchLoginRow] = []
    queued = skipped = failed = 0
    for record in targets:
        if not payload.include_active:
            try:
                state = store.get_generation_state(record.account_id)
            except Exception:
                state = None
            if state is not None and state.active_generation_id is not None:
                skipped += 1
                results.append(
                    BatchLoginRow(
                        account_id=record.account_id,
                        email=record.email,
                        status="already_active",
                    )
                )
                continue

        job_id, status = await _queue_login(service, record)
        if status == "queued":
            queued += 1
        elif status in ("disabled", "already_running"):
            skipped += 1
        else:
            failed += 1
        results.append(
            BatchLoginRow(
                account_id=record.account_id,
                email=record.email,
                job_id=job_id,
                status=status,
            )
        )

    return BatchLoginResponse(
        queued=queued,
        skipped=skipped,
        failed=failed,
        results=results,
    )


def _login_error(exc: Exception) -> HTTPException:
    from aistudio_api.application.enrollment_service import (
        EnrollmentConflict,
        EnrollmentServiceClosed,
        InvalidEnrollmentRequest,
    )

    if isinstance(exc, InvalidEnrollmentRequest):
        return HTTPException(
            400,
            detail={"message": "Invalid enrollment request", "type": "invalid_request"},
        )
    if isinstance(exc, EnrollmentConflict):
        return HTTPException(
            409,
            detail={
                "message": "An enrollment is already running for this account",
                "type": "conflict",
            },
        )
    if isinstance(exc, EnrollmentServiceClosed):
        return HTTPException(
            503,
            detail={
                "message": "Enrollment service is unavailable",
                "type": "management_unavailable",
            },
        )
    return HTTPException(
        500,
        detail={"message": "Enrollment operation failed", "type": "internal_error"},
    )


__all__ = ["router"]
