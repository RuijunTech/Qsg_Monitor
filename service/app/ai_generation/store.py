"""按租户隔离的内存版本库。

M7 内存态重启即丢失是明确骨架限制；接口与领域模型不绑定内存实现，后续可换 Postgres。
"""

from collections import defaultdict
from typing import Dict, List, Optional
from uuid import UUID

from .models import ArtifactVersion, CustomArtifact


class InMemoryArtifactStore:
    def __init__(self) -> None:
        self._artifacts: Dict[UUID, CustomArtifact] = {}
        self._versions: Dict[UUID, List[ArtifactVersion]] = defaultdict(list)

    def create(self, artifact: CustomArtifact, version: ArtifactVersion) -> CustomArtifact:
        self._artifacts[artifact.id] = artifact
        self._versions[artifact.id].append(version)
        return artifact

    def get(self, tenant_id: str, artifact_id: UUID) -> Optional[CustomArtifact]:
        a = self._artifacts.get(artifact_id)
        return a if a is not None and a.tenant_id == tenant_id else None

    def list(self, tenant_id: str, kind: Optional[str] = None) -> List[CustomArtifact]:
        out = [a for a in self._artifacts.values() if a.tenant_id == tenant_id]
        if kind:
            out = [a for a in out if a.kind == kind]
        return out

    def get_active_version(self, tenant_id: str, artifact_id: UUID) -> Optional[ArtifactVersion]:
        a = self.get(tenant_id, artifact_id)
        if a is None or a.active_version_id is None:
            return None
        for v in self._versions.get(artifact_id, []):
            if v.id == a.active_version_id:
                return v
        return None

    def list_versions(self, tenant_id: str, artifact_id: UUID) -> List[ArtifactVersion]:
        if self.get(tenant_id, artifact_id) is None:
            return []
        return list(self._versions.get(artifact_id, []))

    def append_version(self, tenant_id: str, artifact_id: UUID, version: ArtifactVersion) -> ArtifactVersion:
        a = self.get(tenant_id, artifact_id)
        if a is None:
            raise KeyError("artifact not found")
        self._versions[artifact_id].append(version)
        a.latest_revision = version.revision
        a.active_version_id = version.id
        a.updated_at = version.created_at
        return version
