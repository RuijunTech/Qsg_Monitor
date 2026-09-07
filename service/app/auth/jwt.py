"""JWT 生成与校验（python-jose，HS256）。

SECRET_KEY 从环境变量读取；M4 用 .env.example 占位。
"""

import os
import time

from jose import jwt

from .schemas import TokenPayload

SECRET = os.getenv("JWT_SECRET", "change-me")
ALGO = "HS256"
TTL_MIN = int(os.getenv("ACCESS_TOKEN_TTL_MIN", "60"))


def create_access_token(payload: TokenPayload) -> str:
    claims = payload.model_dump(exclude={"exp"})
    claims["exp"] = int(time.time()) + TTL_MIN * 60
    return jwt.encode(claims, SECRET, algorithm=ALGO)


def decode(token: str) -> TokenPayload:
    claims = jwt.decode(token, SECRET, algorithms=[ALGO])
    return TokenPayload(**claims)
