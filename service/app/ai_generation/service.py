"""M7 生成/编辑/回滚编排。

信号 vs 策略两条路径分别走 PythonSignalActivation / StrategyConfigSync 语义；
M7 用内存 activation 表示"表达式即时生效"，真实 Python 沙盒执行与策略同步到
qsg-aggregation 属后续里程碑。
"""

from typing import Protocol
from uuid import UUID

from .catalog import MetadataCatalog
from .client import GenerationModelClient
from .models import (
    ArtifactVersion,
    CustomArtifact,
    EditExpressionRequest,
    GeneratedExpression,
    GenerateArtifactRequest,
)
from .prompts import PromptBuilder
from .store import InMemoryArtifactStore
from .validation import ExpressionValidationError, ExpressionValidator


class StrategyConfigSyncPort(Protocol):
    async def activate_strategy(self, strategy_id: str, expression: str, var_map: dict) -> None: ...


class PythonSignalActivationPort(Protocol):
    async def activate_signal(self, signal_id: str, expression: str, var_map: dict) -> None: ...


class InMemoryActivation:
    """内存激活器：代表 Python 侧信号/策略表达式"即时生效"（M7 骨架）。"""

    def __init__(self) -> None:
        self.signals: list = []
        self.strategies: list = []

    async def activate_signal(self, signal_id: str, expression: str, var_map: dict) -> None:
        self.signals.append({"signal_id": signal_id, "expression": expression, "var_map": var_map})

    async def activate_strategy(self, strategy_id: str, expression: str, var_map: dict) -> None:
        self.strategies.append({"strategy_id": strategy_id, "expression": expression, "var_map": var_map})


class ArtifactGenerationService:
    def __init__(
        self,
        *,
        client: GenerationModelClient,
        store: InMemoryArtifactStore,
        catalog: MetadataCatalog,
        validator: ExpressionValidator,
        prompts: PromptBuilder,
        activation: InMemoryActivation,
    ) -> None:
        self.client = client
        self.store = store
        self.catalog = catalog
        self.validator = validator
        self.prompts = prompts
        self.activation = activation

    async def generate(self, request: GenerateArtifactRequest, actor) -> CustomArtifact:
        available = self.catalog.list_available_signals()
        system = self.prompts.build_system_prompt(request.kind)
        messages = self.prompts.build_generation_messages(request, available)
        raw = await self.client.generate_json(system=system, messages=messages)

        expr = GeneratedExpression(
            name=raw.get("name") or request.name or request.description[:20],
            description=raw.get("description") or request.description,
            expression=str(raw.get("expression", "")),
            var_map=raw.get("var_map") or {},
            required_fields=raw.get("required_fields") or [],
        )
        self._validate(request.kind, expr, set(available))

        artifact = CustomArtifact(
            tenant_id=actor.tenant_id,
            owner_user_id=actor.user_id,
            kind=request.kind,
            display_name=expr.name,
        )
        version = ArtifactVersion(
            artifact_id=artifact.id,
            tenant_id=actor.tenant_id,
            owner_user_id=actor.user_id,
            revision=1,
            kind=request.kind,
            expression=expr.expression,
            var_map=expr.var_map,
            required_fields=expr.required_fields if request.kind == "signal" else [],
            source="ai_generated",
            generation_description=request.description,
        )

        # 先激活成功，再落库；激活失败则本次生成不产生新版本
        await self._activate(request.kind, expr)
        artifact.active_version_id = version.id
        artifact.latest_revision = 1
        return self.store.create(artifact, version)

    def edit_expression(
        self, artifact_id: UUID, request: EditExpressionRequest, actor
    ) -> ArtifactVersion:
        artifact = self.store.get(actor.tenant_id, artifact_id)
        if artifact is None:
            raise LookupError("artifact not found")
        available = set(self.catalog.list_available_signals())
        self._validate_edit(artifact.kind, request, available)

        version = ArtifactVersion(
            artifact_id=artifact_id,
            tenant_id=actor.tenant_id,
            owner_user_id=actor.user_id,
            revision=artifact.latest_revision + 1,
            kind=artifact.kind,
            expression=request.expression,
            var_map=request.var_map,
            required_fields=request.required_fields if artifact.kind == "signal" else [],
            source="manual_expression_edit",
        )
        return self.store.append_version(actor.tenant_id, artifact_id, version)

    def rollback(self, artifact_id: UUID, target_version_id: UUID, actor) -> ArtifactVersion:
        artifact = self.store.get(actor.tenant_id, artifact_id)
        if artifact is None:
            raise LookupError("artifact not found")
        target = next(
            (v for v in self.store.list_versions(actor.tenant_id, artifact_id) if v.id == target_version_id),
            None,
        )
        if target is None:
            raise LookupError("target version not found")

        # 回滚 = 复制目标版本内容为新的 active revision，历史保持线性可审计
        version = ArtifactVersion(
            artifact_id=artifact_id,
            tenant_id=actor.tenant_id,
            owner_user_id=actor.user_id,
            revision=artifact.latest_revision + 1,
            kind=artifact.kind,
            expression=target.expression,
            var_map=target.var_map,
            required_fields=target.required_fields,
            source="rollback",
            source_version_id=target.id,
        )
        return self.store.append_version(actor.tenant_id, artifact_id, version)

    def _validate(self, kind: str, expr: GeneratedExpression, available: set) -> None:
        if kind == "signal":
            self.validator.validate_signal(expr.expression, expr.var_map, expr.required_fields)
        else:
            if expr.required_fields:
                raise ExpressionValidationError("策略不允许 required_fields")
            self.validator.validate_strategy(expr.expression, expr.var_map, available)

    def _validate_edit(self, kind: str, request: EditExpressionRequest, available: set) -> None:
        if kind == "signal":
            self.validator.validate_signal(request.expression, request.var_map, request.required_fields)
        else:
            self.validator.validate_strategy(request.expression, request.var_map, available)

    async def _activate(self, kind: str, expr: GeneratedExpression) -> None:
        artifact_id = f"custom_{expr.name}"
        if kind == "signal":
            await self.activation.activate_signal(artifact_id, expr.expression, expr.var_map)
        else:
            await self.activation.activate_strategy(artifact_id, expr.expression, expr.var_map)
