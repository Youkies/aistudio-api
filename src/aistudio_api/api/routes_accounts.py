"""账号管理路由。"""

from __future__ import annotations

from typing import NoReturn

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from aistudio_api.api.dependencies import get_account_service

router = APIRouter(prefix="/accounts")

class AccountResponse(BaseModel):
    id: str
    name: str
    email: str | None
    created_at: str
    last_used: str | None


def _legacy_account_api_gone() -> NoReturn:
    """Return a stable, credential-free tombstone for unsafe singleton APIs."""

    raise HTTPException(
        status_code=410,
        detail={
            "message": (
                "This legacy singleton account endpoint has been removed; "
                "use the generation-based runtime management API."
            ),
            "type": "legacy_account_api_gone",
        },
    )


@router.post(
    "/login/start", deprecated=True, response_model=None, status_code=410
)
async def login_start() -> NoReturn:
    """Tombstone the temporary-context login flow."""

    _legacy_account_api_gone()


@router.get(
    "/login/status/{session_id}",
    deprecated=True,
    response_model=None,
    status_code=410,
)
async def login_status(session_id: str) -> NoReturn:
    """Tombstone status reads tied to the removed login flow."""

    del session_id
    _legacy_account_api_gone()


@router.get("", response_model=list[AccountResponse])
async def list_accounts(
    account_service=Depends(get_account_service),
):
    """列出所有账号。"""
    accounts = account_service.list_accounts()
    return [
        AccountResponse(
            id=a.id,
            name=a.name,
            email=a.email,
            created_at=a.created_at,
            last_used=a.last_used,
        )
        for a in accounts
    ]


@router.get("/active", deprecated=True, response_model=None, status_code=410)
async def get_active_account() -> NoReturn:
    """Tombstone the obsolete process-global active-account pointer."""

    _legacy_account_api_gone()


@router.post(
    "/{account_id}/activate", deprecated=True, response_model=None, status_code=410
)
async def activate_account(account_id: str) -> NoReturn:
    """Tombstone in-place BrowserSession credential switching."""

    del account_id
    _legacy_account_api_gone()


@router.delete(
    "/{account_id}", deprecated=True, response_model=None, status_code=410
)
async def delete_account(account_id: str) -> NoReturn:
    """Tombstone deletion that bypasses generation drain and retirement."""

    del account_id
    _legacy_account_api_gone()


@router.put("/{account_id}", deprecated=True, response_model=None, status_code=410)
async def update_account(account_id: str) -> NoReturn:
    """Tombstone legacy mutations pending the generation management API."""

    del account_id
    _legacy_account_api_gone()


@router.post(
    "/import-cookies", deprecated=True, response_model=None, status_code=410
)
async def import_cookies() -> NoReturn:
    """Tombstone plaintext Cookie import and singleton browser injection."""

    _legacy_account_api_gone()
