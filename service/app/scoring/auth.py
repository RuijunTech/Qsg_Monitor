"""管理接口鉴权（P5-03）。

`get_current_user` 来自既有 JWT 依赖：管理接口默认仍要求登录，但**暂不要求
admin 角色**（`QSG_SCORING_REQUIRE_ADMIN` 默认 0）。整体权限模型落地前，
任何已登录用户都可以调用版本切换接口；需要恢复 admin 校验时把该环境变量设为 1。
"""

from __future__ import annotations

import os

from fastapi import Depends, HTTPException, status

from ..auth.deps import get_current_user
from ..auth.schemas import TokenPayload

ADMIN_ROLE = "admin"
REQUIRE_ADMIN_ENV = "QSG_SCORING_REQUIRE_ADMIN"


def admin_role_required() -> bool:
    return os.getenv(REQUIRE_ADMIN_ENV, "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def require_admin(user: TokenPayload = Depends(get_current_user)) -> TokenPayload:
    """已登录即可访问；`QSG_SCORING_REQUIRE_ADMIN=1` 时才校验 admin 角色。"""
    if admin_role_required() and ADMIN_ROLE not in (user.roles or []):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要 admin 角色",
        )
    return user
