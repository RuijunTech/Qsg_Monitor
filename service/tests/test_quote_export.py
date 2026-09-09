"""导出工具封装测试：断言命令结构，不实际执行 cp / quote_export。"""

from app.quote.export import build_export_commands, SRV_QUOTE_DATA


def test_build_export_commands_structure():
    cmds = build_export_commands("20260909", "/tmp/qwork")
    # 应包含 cp --sparse 与 quote_export
    joined = [" ".join(c) for c in cmds]
    assert any("cp" in j and "--sparse=always" in j for j in joined)
    assert any("quote_export" in j for j in joined)
    # 源路径来自 /srv/quote/data
    assert any(f"{SRV_QUOTE_DATA}/20260909/mdbx.dat" in j for j in joined)


def test_build_export_commands_uses_workdir():
    cmds = build_export_commands("20260909", "/tmp/qwork")
    joined = " ".join(" ".join(c) for c in cmds)
    assert "/tmp/qwork" in joined
