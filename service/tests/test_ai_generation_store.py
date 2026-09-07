"""版本存储：租户隔离、revision 单调、回滚不覆盖历史。"""

from uuid import uuid4

from app.ai_generation.models import ArtifactVersion, CustomArtifact
from app.ai_generation.store import InMemoryArtifactStore


def _mk(tenant="t1", user="u1", revision=1, expression="e0"):
    aid = uuid4()
    a = CustomArtifact(id=aid, tenant_id=tenant, owner_user_id=user, kind="signal", display_name="x")
    v = ArtifactVersion(
        artifact_id=aid, tenant_id=tenant, owner_user_id=user,
        revision=revision, kind="signal", expression=expression, source="ai_generated",
    )
    return a, v


def test_tenant_isolation():
    s = InMemoryArtifactStore()
    a1, v1 = _mk(tenant="t1")
    a2, v2 = _mk(tenant="t2")
    s.create(a1, v1)
    s.create(a2, v2)
    assert s.get("t1", a1.id) is not None
    assert s.get("t2", a1.id) is None  # 跨租户不可见
    assert len(s.list("t1")) == 1
    assert len(s.list("t2")) == 1


def test_revision_monotonic():
    s = InMemoryArtifactStore()
    a, v1 = _mk()
    s.create(a, v1)
    v2 = ArtifactVersion(
        artifact_id=a.id, tenant_id="t1", owner_user_id="u1",
        revision=2, kind="signal", expression="e2", source="manual_expression_edit",
    )
    s.append_version("t1", a.id, v2)
    a2 = s.get("t1", a.id)
    assert a2.latest_revision == 2
    assert a2.active_version_id == v2.id
    assert len(s.list_versions("t1", a.id)) == 2


def test_rollback_creates_new_revision_without_overwriting():
    s = InMemoryArtifactStore()
    a, v1 = _mk(expression="original")
    s.create(a, v1)
    v2 = ArtifactVersion(
        artifact_id=a.id, tenant_id="t1", owner_user_id="u1",
        revision=2, kind="signal", expression="changed", source="manual_expression_edit",
    )
    s.append_version("t1", a.id, v2)
    # 回滚到 v1
    v3 = ArtifactVersion(
        artifact_id=a.id, tenant_id="t1", owner_user_id="u1",
        revision=3, kind="signal", expression=v1.expression,
        source="rollback", source_version_id=v1.id,
    )
    s.append_version("t1", a.id, v3)

    a2 = s.get("t1", a.id)
    assert a2.latest_revision == 3
    assert a2.active_version_id == v3.id
    versions = s.list_versions("t1", a.id)
    assert [v.expression for v in versions] == ["original", "changed", "original"]
    assert versions[2].source == "rollback"
    assert versions[2].source_version_id == v1.id
