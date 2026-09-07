"""鉴权数据模型。"""

from typing import List, Optional

from pydantic import BaseModel


class TokenPayload(BaseModel):
    user_id: str
    tenant_id: str
    roles: List[str] = []
    exp: Optional[int] = None
