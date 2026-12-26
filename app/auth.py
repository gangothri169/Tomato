from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.errors import AppError
from app.models import Role, User

bearer_scheme = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except Exception:
        return False


def create_access_token(
    user_id: str,
    role: str,
    extra: dict[str, Any] | None = None,
    expires_minutes: int | None = None,
) -> str:
    settings = get_settings()
    exp_min = expires_minutes or settings.JWT_EXPIRE_MINUTES
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": user_id,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=exp_min)).timestamp()),
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        return jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise AppError("TOKEN_EXPIRED", "Authentication token has expired", status_code=401)
    except jwt.InvalidTokenError:
        raise AppError("INVALID_TOKEN", "Invalid authentication token", status_code=401)


class AuthContext:
    def __init__(
        self,
        user_id: str,
        role: str,
        rider_id: str | None = None,
        restaurant_id: str | None = None,
        claims: dict[str, Any] | None = None,
    ) -> None:
        self.user_id = user_id
        self.role = role
        self.rider_id = rider_id
        self.restaurant_id = restaurant_id
        self.claims = claims or {}

    @property
    def is_admin(self) -> bool:
        return self.role == Role.ADMIN.value


def get_current_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    token_query: str | None = Query(default=None, alias="token"),
    db: Session = Depends(get_db),
) -> AuthContext:
    raw_token: str | None = None
    if credentials and credentials.credentials:
        raw_token = credentials.credentials
    elif token_query:
        raw_token = token_query
    if not raw_token:
        raise AppError("UNAUTHORIZED", "Missing Bearer authentication token", status_code=401)

    claims = decode_access_token(raw_token)
    user_id = claims.get("sub")
    role = claims.get("role")
    if not user_id or not role:
        raise AppError("INVALID_TOKEN", "Token payload missing required claims", status_code=401)

    # Confirm user exists if present in DB (fast PK lookup)
    user = db.get(User, user_id)
    if not user:
        raise AppError("UNAUTHORIZED", "User associated with token not found", status_code=401)

    return AuthContext(
        user_id=user.id,
        role=user.role,
        rider_id=claims.get("rider_id"),
        restaurant_id=claims.get("restaurant_id"),
        claims=claims,
    )


def require_roles(*allowed_roles: str):
    allowed = set(allowed_roles)

    def _checker(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
        if auth.role not in allowed and auth.role != Role.ADMIN.value:
            raise AppError(
                "FORBIDDEN",
                f"Role '{auth.role}' is not permitted for this action",
                status_code=403,
                details={"required_roles": sorted(allowed)},
            )
        return auth

    return _checker
