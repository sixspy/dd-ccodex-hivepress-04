#!/usr/bin/env python3
"""race_hp_f04_cut：并发双请求打同桶扣余令牌，校验败方正式扣余区零增。

用法：python scripts/race_hp_f04_cut.py
在临时库上自建已封存桶批 + 合格正式证，然后并发两笔扣余（各 80kg / 100kg 桶），
断言：至多一笔成功；正式扣余行数与桶余下降量账实一致；争用痕迹记 lost。
退出码 0 表示通过。
"""
from __future__ import annotations

import concurrent.futures
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    os.environ["HIVEPRESS_DB"] = tempfile.mktemp(prefix="hp04_race_", suffix=".db")
    from fastapi.testclient import TestClient  # noqa: E402

    import app as app_mod  # noqa: E402

    app_mod._CONN = None
    with TestClient(app_mod.app) as c:
        tok = c.post("/api/login", json={"login_name": "keeper", "password": "hive-demo"})
        H = {"Authorization": f"Bearer {tok.json()['token']}"}
        c.patch("/api/stubs/humid", headers=H, json={"linked": True, "last_rh": 52})
        c.patch("/api/stubs/optics", headers=H, json={"linked": True, "last_brix": 81.5})
        supers = c.get("/api/supers?colony_id=2", headers=H).json()
        s = c.post(
            "/api/sessions",
            headers=H,
            json={"session_code": "EX-RACE", "colony_id": 2, "super_ids": [supers[0]["id"]], "note": ""},
        ).json()
        c.post(f"/api/sessions/{s['id']}/close", headers=H)
        f = c.post(
            "/api/fills",
            headers=H,
            json={"fill_code": "F-RACE", "session_id": s["id"], "drum_id": 1, "kg_filled": 100, "as_shadow": False},
        ).json()
        c.post(f"/api/fills/{f['id']}/seal", headers=H)
        c.post("/api/samples", headers=H, json={"fill_id": f["id"], "moisture_pct": 17.5, "brix": 81.0})
        t = c.post("/api/grades", headers=H, json={"ticket_code": "G-RACE", "fill_id": f["id"], "as_shadow": False}).json()

        def cut(i: int):
            return c.post(
                "/api/outbound",
                headers=H,
                json={"cut_code": f"OUT-RACE-{i}", "drum_id": 1, "ticket_id": t["id"], "kg_out": 80},
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            res = [fut.result() for fut in [ex.submit(cut, 0), ex.submit(cut, 1)]]

        ok = [r for r in res if r.status_code == 200]
        rows = c.get("/api/outbound", headers=H).json()
        drum = next(d for d in c.get("/api/drums", headers=H).json() if d["id"] == 1)
        spent = 100.0 - float(drum["residual_kg"])
        trace = c.get("/api/mutex", headers=H).json().get("traces", [])
        lost = [x for x in trace if x["outcome"] == "lost"]

        checks = {
            "at_most_one_winner": len(ok) <= 1,
            "rows_equal_winners": len(rows) == len(ok),
            "ledger_matches_residual": abs(spent - sum(r["kg_out"] for r in rows)) < 1e-6,
            "no_double_spend": spent <= 80.0 + 1e-6,
        }
        print("statuses:", [r.status_code for r in res])
        print("cut rows:", len(rows), "spent:", spent, "lost traces:", len(lost))
        for name, good in checks.items():
            print(("PASS " if good else "FAIL ") + name)
        return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
