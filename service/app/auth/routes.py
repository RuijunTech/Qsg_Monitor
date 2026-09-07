"""鉴权路由：登录换取 JWT。"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .fixtures import USERS
from .jwt import create_access_token
from .schemas import TokenPayload

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(req: LoginRequest) -> dict:
    user = USERS.get(req.username)
    # TODO(M5+)：口令哈希比对，非明文。
    if not user or user["password"] != req.password:
        raise HTTPException(status_code=401, detail="invalid credentials")
    payload = TokenPayload(
        user_id=user["user_id"],
        tenant_id=user["tenant_id"],
        roles=user["roles"],
    )
    return {"access_token": create_access_token(payload), "token_type": "bearer"}
