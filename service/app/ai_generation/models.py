"""M7 领域模型（Pydantic v2）。"""

from datetime import datetime, timezone
from typing import Dict, List, Literal, Optional
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

ArtifactKind = Literal["signal", "strategy"]
ArtifactFormat = Literal["expression"]  # M7 仅表达式；three_part_code 预留
ArtifactStatus = Literal["active", "superseded"]
VersionSource = Literal["ai_generated", "manual_expression_edit", "rollback"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GenerateArtifactRequest(BaseModel):
    kind: ArtifactKind
    description: str
    name: Optional[str] = None


class EditExpressionRequest(BaseModel):
    """高级模式：编辑边界止于表达式层，不给代码级编辑。"""

    expression: str
    var_map: Dict[str, str]
    # 仅信号需要；策略忽略
    required_fields: List[dict] = []


class GeneratedExpression(BaseModel):
    """Claude 输出的规范化产物。"""

    name: str
    description: str = ""
    expression: str
    var_map: Dict[str, str] = {}
    required_fields: List[dict] = []  # 仅信号；策略必须为空


class ArtifactVersion(BaseModel):
    """不可变版本快照。"""

    id: UUID = Field(default_factory=uuid4)
    artifact_id: UUID
    tenant_id: str
    owner_user_id: str
    revision: int
    kind: ArtifactKind
    format: ArtifactFormat = "expression"
    expression: str
    var_map: Dict[str, str] = {}
    required_fields: List[dict] = []
    source: VersionSource
    source_version_id: Optional[UUID] = None
    created_at: str = Field(default_factory=_now)
    generation_description: str = ""
    validation_summary: str = ""


class CustomArtifact(BaseModel):
    """稳定的资源身份。"""

    id: UUID = Field(default_factory=uuid4)
    tenant_id: str
    owner_user_id: str
    kind: ArtifactKind
    display_name: str
    active_version_id: Optional[UUID] = None
    latest_revision: int = 0
    created_at: str = Field(default_factory=_now)
    updated_at: str = Field(default_factory=_now)
