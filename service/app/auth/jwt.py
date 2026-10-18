"""JWT 生成与校验（python-jose，HS256）。

SECRET_KEY 从环境变量读取；M4 用 .env.example 占位。

两段式：
- access token 短命（``ACCESS_TOKEN_TTL_MIN``，默认 60 分钟），走 Authorization: Bearer；
- refresh token 长命（``REFRESH_TOKEN_TTL_DAYS``，默认 7 天），只能用于
  ``POST /auth/refresh`` 换取新的 token 对（轮换），不能访问业务接口。

两者用 ``typ`` claim 区分。无状态、不落库：暂不支持主动吊销（TODO(M5+)）。
"""

import os
import time
import uuid

from jose import jwt

from .schemas import TokenPayload

SECRET = os.getenv("JWT_SECRET", "change-me")
ALGO = "HS256"
TTL_MIN = int(os.getenv("ACCESS_TOKEN_TTL_MIN", "60"))
REFRESH_TTL_DAYS = int(os.getenv("REFRESH_TOKEN_TTL_DAYS", "7"))

ACCESS_TYP = "access"
REFRESH_TYP = "refresh"


def _encode(payload: TokenPayload, typ: str, lifetime_s: int) -> str:
    claims = payload.model_dump(exclude={"exp"})
    claims["exp"] = int(time.time()) + lifetime_s
    claims["typ"] = typ
    # jti 保证同一秒内签发的 token 也互不相同（refresh 轮换依赖这一点）。
    claims["jti"] = uuid.uuid4().hex
    return jwt.encode(claims, SECRET, algorithm=ALGO)


def create_access_token(payload: TokenPayload) -> str:
    return _encode(payload, ACCESS_TYP, TTL_MIN * 60)


def create_refresh_token(payload: TokenPayload) -> str:
    return _encode(payload, REFRESH_TYP, REFRESH_TTL_DAYS * 24 * 3600)


def _decode(token: str, expected_typ: str) -> TokenPayload:
    claims = jwt.decode(token, SECRET, algorithms=[ALGO])
    # 兼容 typ 上线前签发的旧 token（无 typ 视为 access），避免升级即全员掉线。
    if claims.pop("typ", ACCESS_TYP) != expected_typ:
        raise ValueError(f"token type mismatch: expected {expected_typ}")
    claims.pop("jti", None)
    return TokenPayload(**claims)


def decode(token: str) -> TokenPayload:
    """校验 access token（业务接口用）。"""
    return _decode(token, ACCESS_TYP)


def decode_refresh(token: str) -> TokenPayload:
    """校验 refresh token（仅 /auth/refresh 用）。"""
    return _decode(token, REFRESH_TYP)
