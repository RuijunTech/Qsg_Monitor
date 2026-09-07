"""鉴权依赖：从 Authorization: Bearer 或 ?token= 解析当前用户。

EventSource 无法自定义 header，故允许 ?token= query 参数作为 fallback。
TODO(M5+)：改用短期签名 URL 或 httpOnly cookie，避免 token 出现在 access log。
"""

from typing import Optional

from fastapi import Depends, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .jwt import decode
from .schemas import TokenPayload

_bearer = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    token: Optional[str] = Query(default=None),
) -> TokenPayload:
    raw = credentials.credentials if credentials else token
    if not raw:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        return decode(raw)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
