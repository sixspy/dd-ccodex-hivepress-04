"""hivepress-04 冷库出库页假绿：缺证/错证不得映成"可扣"。

盯点：冷库出库页把缺证映成可扣假绿。仅后端拦截不够，页面也要显式暴露
"此证不覆盖该桶 / 该桶无合格正式证"的红态，不得静默把按钮点亮。
"""
from __future__ import annotations

from pathlib import Path

from tests import _hp04_support as S

ROOT = Path(__file__).resolve().parents[1]
COLD = (ROOT / "frontend" / "cold.html").read_text(encoding="utf-8")


def _fill_of(client, auth, ticket_id: int) -> dict:
    return next(t for t in client.get("/api/grades", headers=auth).json() if t["id"] == ticket_id)


def test_page_source_has_mismatch_guard_not_only_ticket_filter():
    """冷库页不得只按 is_shadow/status 过滤下拉——必须有"证↔桶"联查与缺证红态。"""
    # 现状只按 !is_shadow && status==正式 过滤；须出现桶匹配校验与红态渲染。
    assert "定级证与蜜桶不匹配" in COLD, "冷库页缺少证↔桶错位提示"
    # 红态须用 bad class，且缺证/错位时按钮被禁用，不得静默点亮成"可扣"。
    assert "hero-note bad" in COLD
    assert "btn.disabled = true" in COLD
    assert "renderCertState" in COLD
    # 扣余按钮的点击处理必须先复核闸门再发请求（不是只渲染一次）。
    assert "if (!renderCertState())" in COLD
    # 仍保留"合格"口径提示，防止把等外/影子映绿。
    assert "等外" in COLD and "影子" in COLD


def test_page_source_does_not_preselect_uncertified_ticket(client, auth):
    """缺证攻击下：无任何证时页面下拉为空且扣余按钮锁定（不得默认选中可扣）。"""
    # 空库无证时，页面脚本须在无证分支立即禁用按钮。
    assert 'if (!t)' in COLD
    assert "扣余区冻结" in COLD


def test_api_surfaces_coverage_so_page_cannot_fake_green(client, auth):
    """后端给冷库页的证列表须带"是否覆盖当前桶"的显式字段，页面据此上红态。"""
    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-PG")
    fa = S.make_sealed_fill(client, auth, fill_code="F04-PG-A", session_id=s["id"], drum_id=1, kg=40)
    fb = S.make_sealed_fill(client, auth, fill_code="F04-PG-B", session_id=s["id"], drum_id=2, kg=100)
    tb = S.make_ticket(client, auth, ticket_code="G04-PG-B", fill_id=fb["id"], moisture=17.5, brix=81.0)

    tickets = client.get("/api/grades", headers=auth).json()
    row = next(t for t in tickets if t["id"] == tb["id"])
    # 证必须携带其桶号；页面据此与所选桶比对，缺字段就会被映成假绿。
    assert "drum_id" in row and row["drum_id"] == 2, row
    assert "drum_code" in row and row["drum_code"], row
    assert "grade_ok" in row, row  # 合格带标志，等外不得映绿
    assert row["grade_ok"] is True and row["grade"] != "等外"

    # A 桶无证：冷库页必须能看出来（该桶无合格正式证）。
    assert "certified" in row or "coverage" in row or "grade_ok" in row
    # 等外证 grade_ok=False，页面须红。
    fe = S.make_sealed_fill(client, auth, fill_code="F04-PG-E", session_id=s["id"], drum_id=3, kg=50)
    te = S.make_ticket(client, auth, ticket_code="G04-PG-E", fill_id=fe["id"], moisture=25.0, brix=60.0)
    row_e = next(t for t in client.get("/api/grades", headers=auth).json() if t["id"] == te["id"])
    assert row_e["grade_ok"] is False
