"""冷位与出库扣余。"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from backend import store
from backend.mutex import acquire, release, require_holder
from backend.policy import PolicyError, assert_formal_ticket, is_qualified_grade


def list_placements(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT p.*, d.drum_code, d.residual_kg
        FROM cold_placements p
        JOIN drum_units d ON d.id=p.drum_id
        ORDER BY p.id DESC
        """,
    )


def list_cuts(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT c.*, d.drum_code, g.ticket_code, g.grade
        FROM outbound_cuts c
        JOIN drum_units d ON d.id=c.drum_id
        JOIN grade_tickets g ON g.id=c.ticket_id
        ORDER BY c.id DESC
        """,
    )


def get_cut(conn, cut_id: int) -> dict | None:
    return store.fetchone(
        conn,
        """
        SELECT c.*, d.drum_code, g.ticket_code, g.grade, g.status AS ticket_status
        FROM outbound_cuts c
        JOIN drum_units d ON d.id=c.drum_id
        JOIN grade_tickets g ON g.id=c.ticket_id
        WHERE c.id=?
        """,
        (cut_id,),
    )


def _certified_cut_total(conn, fill_id: int) -> float:
    row = store.fetchone(
        conn,
        """SELECT COALESCE(SUM(c.kg_out),0) AS s
           FROM outbound_cuts c
           JOIN grade_tickets g ON g.id=c.ticket_id
           WHERE g.fill_id=?""",
        (fill_id,),
    )
    return float(row["s"]) if row else 0.0


def outbound_cut(
    conn,
    *,
    cut_code: str,
    drum_id: int,
    ticket_id: int,
    kg_out: float,
    actor: str,
) -> dict:
    """甲写法：定级证联查、扣余落表、桶余递减同一事务；任一步失败整笔回滚。

    缺合格正式定级证（影子/等外/未封存/证↔桶错位/累计超证）一律拒写，
    正式扣余区与桶余量同败不增脏行。

    双写落库用独立连接 + BEGIN IMMEDIATE：两笔写只在该连接可见，别的请求在
    共享连接上的 commit 不会提前把"已降桶余、未落扣余行"的半成品刷盘。
    """
    try:
        kg = float(kg_out)
    except (TypeError, ValueError):
        raise PolicyError("扣余公斤须为有效数值")
    if not math.isfinite(kg) or kg <= 0:
        raise PolicyError("扣余公斤须为正")

    lock_name = f"drum:{drum_id}"
    with store.write_guard():
        # 全程使用专用连接：验证明细、扣余落表、桶余递减、写口令牌都不碰共享连接。
        # 否则并发的其他写口（如 /api/samples）在共享连接上的 commit 会把本事务
        # 的半成品提前刷盘，或在 release 时抛"no transaction is active"留下幻影行。
        wconn = store.open_write_connection(conn)
        try:
            acquire(wconn, lock_name, actor)
            try:
                require_holder(wconn, lock_name, actor)
                # 独立连接 + BEGIN IMMEDIATE：两笔写只在本连接可见，失败可整笔回滚。
                wconn.execute("BEGIN IMMEDIATE")
                try:
                    # 事务内重读，避免并发写口读到旧桶余。
                    drum = store.fetchone(wconn, "SELECT * FROM drum_units WHERE id=?", (drum_id,))
                    if not drum:
                        raise LookupError("蜜桶不存在")
                    ticket = store.fetchone(wconn, "SELECT * FROM grade_tickets WHERE id=?", (ticket_id,))
                    if not ticket:
                        raise LookupError("定级证不存在")
                    assert_formal_ticket(ticket)
                    if not is_qualified_grade(ticket.get("grade")):
                        raise PolicyError("等外定级证禁止出库扣余")

                    fill = store.fetchone(wconn, "SELECT * FROM drum_fills WHERE id=?", (ticket["fill_id"],))
                    if not fill or fill["drum_id"] != drum_id:
                        raise PolicyError("定级证与蜜桶不匹配")
                    if not fill["sealed"]:
                        raise PolicyError("桶批未封存，禁止扣余")

                    # 证书只覆盖其绑定的桶批：累计扣余不得超过该批入桶量。
                    capacity = float(fill["kg_filled"])
                    already = _certified_cut_total(wconn, fill["id"])
                    if already + kg > capacity + 1e-9:
                        raise PolicyError("扣余累计超过该定级证覆盖的桶批量")
                    if kg > float(drum["residual_kg"]) + 1e-9:
                        raise PolicyError("扣余超过桶内余量")

                    now = datetime.now(timezone.utc).isoformat()
                    new_residual = float(drum["residual_kg"]) - kg
                    status = "空桶" if new_residual <= 1e-9 else "有蜜"
                    wconn.execute(
                        "UPDATE drum_units SET residual_kg=?, status=?, updated_at=? WHERE id=?",
                        (max(0.0, new_residual), status, now, drum_id),
                    )
                    cur = wconn.execute(
                        """INSERT INTO outbound_cuts(cut_code, drum_id, ticket_id, kg_out, created_at, operator)
                           VALUES (?,?,?,?,?,?)""",
                        (cut_code, drum_id, ticket_id, kg, now, actor),
                    )
                    cid = cur.lastrowid
                    store.write_journal(
                        wconn,
                        actor,
                        "outbound.cut",
                        f"cut:{cid}",
                        {"kg_out": kg, "residual": new_residual},
                    )
                    wconn.commit()
                except BaseException:
                    # 双写同事务：任一写失败（含唯一键冲突）整笔回滚。
                    wconn.rollback()
                    raise
                result = get_cut(wconn, cid)
            finally:
                release(wconn, lock_name, actor)
        finally:
            if wconn is not conn:
                wconn.close()
    return result


def cold_board(conn) -> dict:
    placements = list_placements(conn)
    cuts = list_cuts(conn)
    drums = store.fetchall(conn, "SELECT * FROM drum_units")
    slotted = sum(1 for d in drums if d.get("cold_slot"))
    return {
        "placement_count": len(placements),
        "cut_count": len(cuts),
        "slotted_drums": slotted,
        "residual_kg_total": round(sum(float(d["residual_kg"]) for d in drums), 2),
    }
