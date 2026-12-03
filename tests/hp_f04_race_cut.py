"""hivepress-04 争用：定级证/扣余令牌争用，败方正式扣余行数不得抬升。

双写落库：争用败方只能留痕，禁止继续写正式扣余行或再减桶余。
"""
from __future__ import annotations

import concurrent.futures

from tests import _hp04_support as S


def _race(cuts):
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(cuts)) as ex:
        futs = [ex.submit(c) for c in cuts]
        return [f.result() for f in futs]


def test_race_single_winner_no_double_spend(client, auth):
    """两笔 80kg 并发对 100kg 桶：至多一笔成功，正式扣余行数与桶余量账实一致。"""
    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-RC")
    f = S.make_sealed_fill(client, auth, fill_code="F04-RC", session_id=s["id"], drum_id=1, kg=100)
    t = S.make_ticket(client, auth, ticket_code="G04-RC", fill_id=f["id"], moisture=17.5, brix=81.0)

    before = S.drum(client, auth, 1)["residual_kg"]
    assert before == 100.0

    def mk(i):
        return lambda: S.try_cut(client, auth, cut_code=f"OUT04-RC{i}", drum_id=1, ticket_id=t["id"], kg=80)

    res = _race([mk(0), mk(1)])
    ok = [r for r in res if r.status_code == 200]
    assert len(ok) <= 1, [r.text for r in res]
    rows = S.cut_rows(client, auth)
    assert len(rows) == len(ok)
    spent = sum(r["kg_out"] for r in rows)
    assert abs((before - S.drum(client, auth, 1)["residual_kg"]) - spent) < 1e-6


def test_loser_row_count_does_not_rise(client, auth):
    """争用败方：正式扣余行数不得抬升，痕迹表须记 lost。"""
    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-LS")
    f = S.make_sealed_fill(client, auth, fill_code="F04-LS", session_id=s["id"], drum_id=1, kg=100)
    t = S.make_ticket(client, auth, ticket_code="G04-LS", fill_id=f["id"], moisture=17.5, brix=81.0)

    # 先由另一写口占锁，模拟扣余令牌争用；本单须败，且零增行。
    other = S.second_writer_token()
    assert client.post("/api/mutex/acquire", headers=other, json={"lock_name": "drum:1"}).status_code == 200
    try:
        before_rows = len(S.cut_rows(client, auth))
        before_res = S.drum(client, auth, 1)["residual_kg"]
        r = S.try_cut(client, auth, cut_code="OUT04-LS", drum_id=1, ticket_id=t["id"], kg=10)
        assert r.status_code in (409, 400), r.text
        assert len(S.cut_rows(client, auth)) == before_rows
        assert S.drum(client, auth, 1)["residual_kg"] == before_res
        # 败方只能留痕：痕迹表须记一条 lost，且不是正式扣余行。
        traces = client.get("/api/mutex", headers=auth).json()["traces"]
        assert any(tr["lock_name"] == "drum:1" and tr["outcome"] == "lost" for tr in traces)
    finally:
        client.post("/api/mutex/release", headers=other, json={"lock_name": "drum:1"})


def test_no_noise_pollution_no_phantom_rows(client, auth):
    """并发噪声写口（/api/samples）下，扣余仍须零 500、行数=成功数、账实精确。

    共享连接被其他写口反复 commit 时，扣余若仍读/写共享连接，会在 release
    或 commit 处抛 "no transaction is active"——扣余行已落盘但请求报 500，
    形成幻影行。扣余须全程走专用连接，不受污染。
    """
    import threading

    S.prep(client, auth)
    s = S.make_session(client, auth, "EX-F04-NZ")
    tids = {}
    for did in (1, 2, 3):
        f = S.make_sealed_fill(client, auth, fill_code=f"F04-NZ{did}", session_id=s["id"], drum_id=did, kg=100)
        tids[did] = S.make_ticket(client, auth, ticket_code=f"G04-NZ{did}", fill_id=f["id"], moisture=17.5, brix=81.0)["id"]

    stop = threading.Event()

    def noise():
        while not stop.is_set():
            client.post("/api/samples", headers=auth, json={"fill_id": 1, "moisture_pct": 18, "brix": 80})
            stop.wait(0.002)

    th = threading.Thread(target=noise, daemon=True)
    th.start()
    results = {}
    try:
        import concurrent.futures

        def cut(i):
            did = (i % 3) + 1
            code = f"OUT04-NZ{i}"
            r = S.try_cut(client, auth, cut_code=code, drum_id=did, ticket_id=tids[did], kg=1)
            results[code] = (r.status_code, did)
            return r.status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(cut, range(45)))
    finally:
        stop.set()
        th.join(timeout=5)

    assert not any(sc >= 500 for sc, _ in results.values()), [k for k, v in results.items() if v[0] >= 500][:5]
    rows = S.cut_rows(client, auth)
    ok_codes = {k for k, (sc, _) in results.items() if sc == 200}
    row_codes = {r["cut_code"] for r in rows}
    # 幻影：报错却有行；丢失：成功却无行——两者都必须为零。
    assert row_codes >= ok_codes
    assert row_codes == ok_codes
    by_drum = {d: sum(r["kg_out"] for r in rows if r["drum_id"] == d) for d in (1, 2, 3)}
    for d in (1, 2, 3):
        assert abs((100.0 - S.drum(client, auth, d)["residual_kg"]) - by_drum[d]) < 1e-6
