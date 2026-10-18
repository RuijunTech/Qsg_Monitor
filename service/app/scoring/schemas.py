"""评分版本管理接口的请求/响应模型（FastAPI 专用，契约常量见 contracts.py）。"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class UploadedFileInfo(BaseModel):
    kind: str = Field(description="factor | score")
    filename: str
    sha256: str
    size: int


class UploadSessionResponse(BaseModel):
    upload_session_id: str
    status: str
    files: List[UploadedFileInfo] = []


class ErrorResponse(BaseModel):
    detail: str
    code: Optional[str] = None


class CreateTaskRequest(BaseModel):
    operation: str = Field(description="upgrade | rollback")
    factor_upload_session_id: Optional[str] = None
    score_upload_session_id: Optional[str] = None
    target_release_id: Optional[str] = None


class TaskStepInfo(BaseModel):
    step_name: str
    step_order: int
    status: str


class CreateTaskResponse(BaseModel):
    task_id: str
    operation: str
    base_release_id: Optional[str] = None
    target_release_id: Optional[str] = None
    steps: List[TaskStepInfo] = []


class RuntimeStateResponse(BaseModel):
    desired_release_id: Optional[str] = None
    actual_release_id: Optional[str] = None
    candidate_release_id: Optional[str] = None
    previous_release_id: Optional[str] = None
    active_task_id: Optional[str] = None
    active_factor_segment: Optional[str] = None
    candidate_factor_segment: Optional[str] = None
    active_score_segment: Optional[str] = None
    candidate_score_segment: Optional[str] = None
    activation_seq: int
    generation: int
    state: str
    updated_at: str


class ReleaseInfo(BaseModel):
    release_id: str
    factor_release_id: str
    score_release_id: str
    factor_schema_version: int
    score_input_schema_version: int
    score_output_schema_version: int
    manifest_path: str
    status: str
    created_by: str
    created_at: str


class TaskLogInfo(BaseModel):
    log_id: Optional[int] = None
    level: str
    event_type: str
    message: str
    step_id: Optional[str] = None
    details: Optional[dict] = None
    created_at: str


class TaskLogListResponse(BaseModel):
    items: List[TaskLogInfo] = []
    total: int
    limit: int
    offset: int


class TaskDetailResponse(BaseModel):
    task_id: str
    operation: str
    status: str
    current_step: Optional[str] = None
    base_release_id: Optional[str] = None
    target_release_id: Optional[str] = None
    created_by: str
    created_at: str
    updated_at: str
    steps: List[TaskStepInfo] = []
    logs: List[TaskLogInfo] = []


class FactorAliasInfo(BaseModel):
    filename: str
    factor_name: str
    architecture: str
    abi_version: int
    enabled: bool
    updated_at: str


class CommandResponse(BaseModel):
    task_id: str
    status: str
    # 取消/失败收口时被回收的运行段（P0-4）
    purged: list[str] = []


class ConfirmResponse(BaseModel):
    task_id: str
    status: str
    release_id: str
    previous_release_id: Optional[str] = None
    factor_segment: str
    score_segment: str
    activation_seq: int
    # 切换后旧运行段的真实清理结果（P0-4）
    cleanup: Optional[dict] = None
    old_factor_segment: Optional[str] = None
    old_score_segment: Optional[str] = None


class RetryResponse(BaseModel):
    task_id: str
    status: str
    resume_step: Optional[str] = None


class RollbackRequest(BaseModel):
    target_release_id: str
    skip_observation: bool = False


class RollbackResponse(BaseModel):
    task_id: str
    operation: str
    status: str
    base_release_id: Optional[str] = None
    target_release_id: Optional[str]
    skip_observation: bool


class ValidationMetricInfo(BaseModel):
    metric_name: str
    actual_value: Optional[float] = None
    threshold_value: Optional[float] = None
    status: str
    observed_at: str
