"""hivepress-04 缺证禁扣余：无合格正式定级证，正式扣余区必须零增。

能力主链：无合格正式定级证禁出库扣余。
盯点：定级证与扣余单错位——证书只覆盖 A 桶批，去扣 B 桶批的余量，或整桶无正式证。
"""
from __future__ import annotations

from tests import _hp04_support as S


def test_uncertified_bucket_formal_zone_zero_increase(client, auth):
    """整桶无任何定级证：任何扣余都必须拒写，正式扣余区零增、桶余不动。"""
    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-NO")
    fill = S.make_sealed_fill(client, auth, fill_code="F04-NO", session_id=s["id"], drum_id=1, kg=40)
    before = S.drum(client, auth, 1)["residual_kg"]
    assert before == 40.0

    r = S.try_cut(client, auth, cut_code="OUT-F04-NO", drum_id=1, ticket_id=fill["id"] * 9999, kg=5)
    assert r.status_code in (400, 404), r.text
    assert S.cut_rows(client, auth) == []
    assert S.drum(client, auth, 1)["residual_kg"] == before


def test_cert_does_not_cover_other_fill_on_same_drum(client, auth):
    """定级证只覆盖 B 桶批；A 桶批同桶无证。用 B 的证不能多吃 A 的那部分余量。"""
    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-MIS")
    # A：40kg，无证
    S.make_sealed_fill(client, auth, fill_code="F04-A", session_id=s["id"], drum_id=1, kg=40)
    # B：100kg，有正式证
    fb = S.make_sealed_fill(client, auth, fill_code="F04-B", session_id=s["id"], drum_id=1, kg=100)
    tb = S.make_ticket(client, auth, ticket_code="G04-B", fill_id=fb["id"], moisture=17.5, brix=81.0)
    assert S.drum(client, auth, 1)["residual_kg"] == 140.0

    # B 的证只能扣 B 的 100kg，不能扣到 A 的 40kg。
    over = S.try_cut(client, auth, cut_code="OUT04-MIS", drum_id=1, ticket_id=tb["id"], kg=120)
    assert over.status_code == 400, over.text
    assert S.cut_rows(client, auth) == []
    assert S.drum(client, auth, 1)["residual_kg"] == 140.0


def test_failed_cut_leaves_no_dirty_residual(client, auth):
    """双写落库：扣余 INSERT 失败时，桶余量不得单独下降（不增脏行，也不脏桶余）。"""
    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-DUP")
    f = S.make_sealed_fill(client, auth, fill_code="F04-DUP", session_id=s["id"], drum_id=1, kg=100)
    t = S.make_ticket(client, auth, ticket_code="G04-DUP", fill_id=f["id"], moisture=17.5, brix=81.0)

    assert S.try_cut(client, auth, cut_code="OUT04-DUP", drum_id=1, ticket_id=t["id"], kg=10).status_code == 200
    after_first = S.drum(client, auth, 1)["residual_kg"]
    rows_first = len(S.cut_rows(client, auth))
    assert after_first == 90.0 and rows_first == 1

    # 同号重复扣余，INSERT 撞唯一键：整笔失败，桶余与正式扣余区都不得变。
    dup = S.try_cut(client, auth, cut_code="OUT04-DUP", drum_id=1, ticket_id=t["id"], kg=10)
    assert dup.status_code >= 400, dup.text
    assert S.drum(client, auth, 1)["residual_kg"] == after_first
    assert len(S.cut_rows(client, auth)) == rows_first


def test_shadow_and_external_grade_rejected(client, auth):
    """影子证与等外证一律拒写正式扣余区。"""
    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-SHD")
    # 影子上路：封存前先采样不行，故封存后用影子证（影子证不绑定采样，可出）
    f = S.make_sealed_fill(client, auth, fill_code="F04-SHD", session_id=s["id"], drum_id=1, kg=50)
    shadow = S.make_ticket(client, auth, ticket_code="G04-SHD", fill_id=f["id"], moisture=17.5, brix=81.0, shadow=True)
    assert shadow["is_shadow"] == 1
    r = S.try_cut(client, auth, cut_code="OUT04-SHD", drum_id=1, ticket_id=shadow["id"], kg=5)
    assert r.status_code == 400, r.text
    assert S.cut_rows(client, auth) == []
    assert S.drum(client, auth, 1)["residual_kg"] == 50.0

    # 等外证：水分/糖度落在合格带外，正式出证
    f2 = S.make_sealed_fill(client, auth, fill_code="F04-EXT", session_id=s["id"], drum_id=2, kg=50)
    ext = S.make_ticket(client, auth, ticket_code="G04-EXT", fill_id=f2["id"], moisture=25.0, brix=60.0)
    assert ext["grade"] == "等外"
    r2 = S.try_cut(client, auth, cut_code="OUT04-EXT", drum_id=2, ticket_id=ext["id"], kg=5)
    assert r2.status_code == 400, r2.text
    assert S.cut_rows(client, auth) == []
    assert S.drum(client, auth, 2)["residual_kg"] == 50.0


def test_non_finite_kg_rejected_no_drum_zeroed(client, auth):
    """NaN/Inf 扣余公斤须拒写：不得绕过数值闸把整桶余量清零。"""
    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-NAN")
    f = S.make_sealed_fill(client, auth, fill_code="F04-NAN", session_id=s["id"], drum_id=1, kg=100)
    t = S.make_ticket(client, auth, ticket_code="G04-NAN", fill_id=f["id"], moisture=17.5, brix=81.0)

    for i, raw in enumerate(["NaN", "Infinity", "-Infinity"]):
        r = client.post(
            "/api/outbound",
            headers={**auth, "Content-Type": "application/json"},
            content=(
                '{"cut_code":"OUT04-NAN-%d","drum_id":1,"ticket_id":%d,"kg_out":%s}'
                % (i, t["id"], raw)
            ),
        )
        assert r.status_code >= 400, (raw, r.status_code, r.text)
    assert S.cut_rows(client, auth) == []
    assert S.drum(client, auth, 1)["residual_kg"] == 100.0


def test_failure_atomic_under_concurrent_unrelated_writer(client, auth):
    """双写期间别的写口（如 /api/samples）在共享连接上 commit，不得把半成品刷盘。

    并发写入无关表，令撞号的扣余在 UPDATE 桶余之后、INSERT 扣余行失败；
    回滚必须同时撤销桶余下降——不得出现"桶余掉了但没有扣余行"。
    """
    import threading

    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-CONC")
    f = S.make_sealed_fill(client, auth, fill_code="F04-CONC", session_id=s["id"], drum_id=1, kg=100)
    t = S.make_ticket(client, auth, ticket_code="G04-CONC", fill_id=f["id"], moisture=17.5, brix=81.0)

    assert S.try_cut(client, auth, cut_code="OUT04-CONC", drum_id=1, ticket_id=t["id"], kg=10).status_code == 200
    after = S.drum(client, auth, 1)["residual_kg"]
    assert after == 90.0

    stop = threading.Event()

    def noise():
        # 写无关表，尽力落在扣余 UPDATE 与 INSERT 之间提交。
        while not stop.is_set():
            client.post("/api/samples", headers=auth, json={"fill_id": f["id"], "moisture_pct": 18, "brix": 80})
            stop.wait(0.002)

    th = threading.Thread(target=noise, daemon=True)
    th.start()
    try:
        for _ in range(6):
            dup = S.try_cut(client, auth, cut_code="OUT04-CONC", drum_id=1, ticket_id=t["id"], kg=10)
            assert dup.status_code >= 400, dup.text
            assert S.drum(client, auth, 1)["residual_kg"] == after
            assert len(S.cut_rows(client, auth)) == 1
    finally:
        stop.set()
        th.join(timeout=5)
