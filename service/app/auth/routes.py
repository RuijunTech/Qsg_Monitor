"""鉴权路由：登录换取 JWT，refresh 续期（轮换）。"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .fixtures import USERS
from .jwt import create_access_token, create_refresh_token, decode_refresh
from .schemas import TokenPayload

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


class RefreshRequest(BaseModel):
    refresh_token: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


def _issue(payload: TokenPayload) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(payload),
        refresh_token=create_refresh_token(payload),
    )


@router.post("/login")
def login(req: LoginRequest) -> TokenResponse:
    user = USERS.get(req.username)
    # TODO(M5+)：口令哈希比对，非明文。
    if not user or user["password"] != req.password:
        raise HTTPException(status_code=401, detail="invalid credentials")
    payload = TokenPayload(
        user_id=user["user_id"],
        tenant_id=user["tenant_id"],
        roles=user["roles"],
    )
    return _issue(payload)


@router.post("/refresh")
def refresh(req: RefreshRequest) -> TokenResponse:
    """用 refresh token 换一对新 token（refresh 同时轮换）。"""
    try:
        payload = decode_refresh(req.refresh_token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")
    return _issue(
        TokenPayload(
            user_id=payload.user_id,
            tenant_id=payload.tenant_id,
            roles=payload.roles,
        )
    )
