"""Authentication and operator management."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Request, status
from sqlalchemy import select, update

from app.api.deps import (
    AdminPrincipal,
    ClientIp,
    CurrentPrincipal,
    DbSession,
    RequestId,
    Services,
)
from app.container import Container
from app.core.exceptions import (
    AuthenticationError,
    ConflictError,
    NotFoundError,
    RateLimitError,
)
from app.core.logging import get_logger
from app.core.security import create_access_token, hash_password, verify_password
from app.database.session import session_scope_optional
from app.models.operator import Operator
from app.schemas.auth import (
    LoginRequest,
    OperatorCreateRequest,
    OperatorResponse,
    OperatorUpdateRequest,
    PasswordChangeRequest,
    TokenResponse,
)
from app.schemas.common import MessageResponse

logger = get_logger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
async def login(
    payload: LoginRequest,
    session: DbSession,
    services: Services,
    request_id: RequestId,
    source_ip: ClientIp,
) -> TokenResponse:
    """Exchange credentials for a bearer token.

    Failures are deliberately indistinguishable to the caller (unknown user
    and wrong password give the same message) but are logged and audited
    distinctly. Failed attempts are throttled per (source, username) and per
    source; see :func:`_throttle_keys`.
    """
    account_key, source_key = _throttle_keys(source_ip, payload.username)
    try:
        services.login_account_limiter.ensure_allowed(account_key)
        services.login_source_limiter.ensure_allowed(source_key)
    except RateLimitError:
        logger.warning("login_throttled", username=payload.username, source_ip=source_ip)
        raise

    result = await session.execute(
        select(Operator).where(Operator.username == payload.username)
    )
    operator = result.scalar_one_or_none()

    if operator is None or not verify_password(payload.password, operator.password_hash):
        services.login_account_limiter.record(account_key)
        services.login_source_limiter.record(source_key)
        await _record_rejected_login(
            services,
            result="FAILED",
            operator_id=operator.id if operator is not None else None,
            username=payload.username,
            reason="invalid credentials",
            request_id=request_id,
            source_ip=source_ip,
            count_failure=operator is not None,
        )
        logger.warning("login_failed", username=payload.username, source_ip=source_ip)
        raise AuthenticationError("Invalid username or password")

    if not operator.is_active:
        await _record_rejected_login(
            services,
            result="REJECTED",
            operator_id=operator.id,
            username=operator.username,
            reason="account disabled",
            request_id=request_id,
            source_ip=source_ip,
            count_failure=False,
        )
        raise AuthenticationError("This account is disabled")

    services.login_account_limiter.reset(account_key)

    token, expires_at = create_access_token(
        operator.id, operator.username, operator.role, services.settings
    )
    operator.last_login_at = datetime.now(UTC)
    operator.failed_login_count = 0

    await services.events.audit(
        action="LOGIN",
        result="SUCCESS",
        operator_id=operator.id,
        operator_username=operator.username,
        operator_role=str(operator.role),
        request_id=request_id,
        source_ip=source_ip,
        session=session,
    )
    logger.info("login_success", username=operator.username, role=str(operator.role))
    return TokenResponse(
        access_token=token,
        expires_at=expires_at,
        operator=OperatorResponse.model_validate(operator),
    )


def _throttle_keys(source_ip: str | None, username: str) -> tuple[str, str]:
    source = source_ip or "unknown"
    return f"{source}|{username.strip().lower()}", source


async def _record_rejected_login(
    services: Container,
    *,
    result: str,
    operator_id: uuid.UUID | None,
    username: str,
    reason: str,
    request_id: str,
    source_ip: str | None,
    count_failure: bool,
) -> None:
    """Persist a refused sign-in in its own transaction.

    The request's session is rolled back when the 401 propagates, so writing
    the audit row (or the failed-attempt counter) there silently erased the
    record of every failed sign-in. A separate, committed transaction keeps
    the evidence; if the database is unreachable the refusal is still logged.
    """
    async with session_scope_optional() as independent:
        if independent is None:
            logger.error(
                "login_refusal_not_persisted", result=result, username=username,
                source_ip=source_ip,
            )
            return
        if count_failure and operator_id is not None:
            await independent.execute(
                update(Operator)
                .where(Operator.id == operator_id)
                .values(failed_login_count=Operator.failed_login_count + 1)
            )
        await services.events.audit(
            action="LOGIN",
            result=result,
            operator_id=operator_id,
            operator_username=username,
            request_id=request_id,
            source_ip=source_ip,
            failure_reason=reason,
            session=independent,
        )


@router.get("/me", response_model=OperatorResponse)
async def me(principal: CurrentPrincipal, session: DbSession) -> OperatorResponse:
    operator = await session.get(Operator, principal.operator_id)
    if operator is None:
        raise NotFoundError("Operator account no longer exists")
    return OperatorResponse.model_validate(operator)


@router.post("/password", response_model=MessageResponse)
async def change_password(
    payload: PasswordChangeRequest,
    principal: CurrentPrincipal,
    session: DbSession,
    services: Services,
    request_id: RequestId,
) -> MessageResponse:
    operator = await session.get(Operator, principal.operator_id)
    if operator is None:
        raise NotFoundError("Operator account no longer exists")
    if not verify_password(payload.current_password, operator.password_hash):
        await services.events.audit(
            action="PASSWORD_CHANGE",
            result="FAILED",
            operator_id=operator.id,
            operator_username=operator.username,
            request_id=request_id,
            failure_reason="current password incorrect",
            # Own transaction: the request's is rolled back by the 401 below.
            session=None,
        )
        raise AuthenticationError("Current password is incorrect")

    operator.password_hash = hash_password(payload.new_password)
    await services.events.audit(
        action="PASSWORD_CHANGE",
        result="SUCCESS",
        operator_id=operator.id,
        operator_username=operator.username,
        request_id=request_id,
        session=session,
    )
    return MessageResponse(message="Password updated")


# ---------------------------------------------------------------------------
# operator administration
# ---------------------------------------------------------------------------
@router.get("/operators", response_model=list[OperatorResponse])
async def list_operators(
    _: AdminPrincipal, session: DbSession
) -> list[OperatorResponse]:
    result = await session.execute(select(Operator).order_by(Operator.username))
    return [OperatorResponse.model_validate(o) for o in result.scalars().all()]


@router.post(
    "/operators", response_model=OperatorResponse, status_code=status.HTTP_201_CREATED
)
async def create_operator(
    payload: OperatorCreateRequest,
    principal: AdminPrincipal,
    session: DbSession,
    services: Services,
    request_id: RequestId,
) -> OperatorResponse:
    existing = await session.execute(
        select(Operator).where(Operator.username == payload.username)
    )
    if existing.scalar_one_or_none() is not None:
        raise ConflictError(
            f"Operator {payload.username} already exists",
            details={"username": payload.username},
        )

    operator = Operator(
        username=payload.username,
        full_name=payload.full_name,
        password_hash=hash_password(payload.password),
        role=payload.role,
        is_active=True,
    )
    session.add(operator)
    await session.flush()

    await services.events.audit(
        action="OPERATOR_CREATED",
        result="SUCCESS",
        operator_id=principal.operator_id,
        operator_username=principal.username,
        operator_role=str(principal.role),
        request_id=request_id,
        detail={"created_username": payload.username, "role": str(payload.role)},
        session=session,
    )
    logger.info("operator_created", username=payload.username, role=str(payload.role))
    return OperatorResponse.model_validate(operator)


@router.patch("/operators/{operator_id}", response_model=OperatorResponse)
async def update_operator(
    operator_id: uuid.UUID,
    payload: OperatorUpdateRequest,
    principal: AdminPrincipal,
    session: DbSession,
    services: Services,
    request_id: RequestId,
) -> OperatorResponse:
    operator = await session.get(Operator, operator_id)
    if operator is None:
        raise NotFoundError(
            f"Operator {operator_id} does not exist",
            details={"operator_id": str(operator_id)},
        )

    changes: dict[str, object] = {}
    if payload.full_name is not None:
        operator.full_name = payload.full_name
        changes["full_name"] = payload.full_name
    if payload.role is not None:
        operator.role = payload.role
        changes["role"] = str(payload.role)
    if payload.is_active is not None:
        if not payload.is_active and operator.id == principal.operator_id:
            raise ConflictError("An administrator cannot deactivate their own account")
        operator.is_active = payload.is_active
        changes["is_active"] = payload.is_active

    await services.events.audit(
        action="OPERATOR_UPDATED",
        result="SUCCESS",
        operator_id=principal.operator_id,
        operator_username=principal.username,
        operator_role=str(principal.role),
        request_id=request_id,
        detail={"target": operator.username, "changes": changes},
        session=session,
    )
    return OperatorResponse.model_validate(operator)


@router.post("/logout", response_model=MessageResponse)
async def logout(
    principal: CurrentPrincipal,
    services: Services,
    session: DbSession,
    request_id: RequestId,
    request: Request,
) -> MessageResponse:
    """Record the logout.

    Tokens are stateless and short-lived, so this does not revoke anything --
    it records that the operator stepped away, which matters when reading the
    audit trail of a mission.
    """
    await services.events.audit(
        action="LOGOUT",
        result="SUCCESS",
        operator_id=principal.operator_id,
        operator_username=principal.username,
        operator_role=str(principal.role),
        request_id=request_id,
        source_ip=request.client.host if request.client else None,
        session=session,
    )
    return MessageResponse(
        message="Logged out",
        detail={"note": "The bearer token remains valid until it expires"},
    )
