"""委托单。"""
from __future__ import annotations

import os
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict
from locks import acquire_lock, release_lock
from models import (
    ORDER_TYPES,
    REASON_NOTIONAL_EXCEEDED,
    SIDES,
    TICKET_LIMIT_MUTEX,
)
from policies import (
    assert_writable_role,
    evaluate_order_notional,
    raise_mutex_busy,
    round_px,
    round_qty,
    write_limit_check,
)

router = APIRouter(prefix="/api/tickets", tags=["tickets"])


class TicketBody(BaseModel):
    code: str
    sleeve_id: int
    instrument_id: int
    side: str
    order_type: str = "limit"
    price: float | None = None
    qty: float
    leverage: float = 1
    note: str = ""


@router.get("")
def list_tickets(status: str | None = None, sleeve_id: int | None = None, user=Depends(current_user)):
    sql = "SELECT * FROM tickets WHERE 1=1"
    args: list = []
    if status:
        sql += " AND status=?"
        args.append(status)
    if sleeve_id:
        sql += " AND sleeve_id=?"
        args.append(sleeve_id)
    sql += " ORDER BY id DESC"
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


@router.get("/{tid}")
def get_ticket(tid: int, user=Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not row:
            raise HTTPException(404, "委托不存在")
        fills = [dict(r) for r in conn.execute("SELECT * FROM fills WHERE ticket_id=?", (tid,)).fetchall()]
        return {**dict(row), "fills": fills}


@router.post("")
def create_ticket(body: TicketBody, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    if body.side not in SIDES:
        raise HTTPException(400, "side 非法")
    if body.order_type not in ORDER_TYPES:
        raise HTTPException(400, "order_type 非法")
    # 持有标识按请求唯一：同账号并发双请求不得因同名而重入互斥键
    holder = f"{user['username']}:{uuid.uuid4().hex[:12]}"
    actor = user["username"]
    with connect() as conn:
        sleeve = conn.execute("SELECT * FROM sleeves WHERE id=?", (body.sleeve_id,)).fetchone()
        if not sleeve:
            raise HTTPException(404, "策略簿不存在")
        if sleeve["status"] != "active":
            raise HTTPException(409, "策略簿非 active，禁止下单")
        inst = conn.execute("SELECT * FROM instruments WHERE id=?", (body.instrument_id,)).fetchone()
        if not inst or inst["status"] != "active":
            raise HTTPException(404, "标的不可用")
        if body.leverage > inst["max_leverage"]:
            raise HTTPException(400, "杠杆超限")
        qty = round_qty(body.qty, inst["lot_size"])
        if qty <= 0:
            raise HTTPException(400, "数量无效")
        price = body.price
        if body.order_type != "market":
            if price is None:
                raise HTTPException(400, "限价单须给 price")
            price = round_px(price, inst["tick_size"])
        mark = conn.execute(
            "SELECT mark FROM mark_prices WHERE instrument_id=?", (body.instrument_id,)
        ).fetchone()
        ref = price if price is not None else (mark["mark"] if mark else 0)
        if conn.execute("SELECT 1 FROM tickets WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "code 已存在")

        # 双会话互斥键「委托限额互斥」：胜方继续，败方只留争用痕迹（lock_busy），正式册零增
        try:
            acquire_lock(conn, TICKET_LIMIT_MUTEX, holder, "basispad-08 委托限额互斥", ttl_sec=30)
        except HTTPException as lock_err:
            busy = raise_mutex_busy(
                conn,
                ticket_code=body.code, sleeve_id=body.sleeve_id, instrument_id=body.instrument_id,
                ref_price=ref, qty=qty, holder=holder,
            )
            conn.commit()  # 争用痕迹须落库
            raise busy from lock_err

        try:
            # 测试期持锁驻留：仅 BASISPAD_TEST 且显式给定毫秒数时生效，
            # 用于撑开互斥窗口让并发请求真实撞锁；生产环境默认 0，无额外延迟。
            dwell = float(os.environ.get("BASISPAD_MUTEX_DWELL_MS", "0") or 0) / 1000.0
            if dwell > 0 and os.environ.get("BASISPAD_TEST"):
                time.sleep(dwell)
            # 创建委托时联查限额；超 max_order_notional 整笔拒写（甲路径，正式册零增）
            try:
                _limit, order_notional = evaluate_order_notional(
                    conn,
                    ticket_code=body.code, sleeve_id=body.sleeve_id,
                    instrument_id=body.instrument_id, ref_price=ref, qty=qty, holder=holder,
                )
            except HTTPException as rej:
                # 拒单原因码进审计；影子册已在 evaluate 内留痕，正式 tickets 册零增
                payload = rej.detail if isinstance(rej.detail, dict) else {}
                reason_code = payload.get("reason_code", REASON_NOTIONAL_EXCEEDED)
                audit(
                    conn, actor, "reject", "ticket", body.code,
                    f"{reason_code} notional={payload.get('detail_data', {}).get('notional')} "
                    f"cap={payload.get('detail_data', {}).get('max_order_notional')}",
                )
                conn.commit()
                raise

            now = time.time()
            cur = conn.execute(
                "INSERT INTO tickets(code,sleeve_id,instrument_id,side,order_type,price,qty,filled_qty,"
                "status,leverage,created_by,created_at,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    body.code,
                    body.sleeve_id,
                    body.instrument_id,
                    body.side,
                    body.order_type,
                    price,
                    qty,
                    0,
                    "open",
                    body.leverage,
                    actor,
                    now,
                    body.note,
                ),
            )
            tid = cur.lastrowid
            # 影子通过痕迹标记 official_written=1，与正式册分册联查对账
            write_limit_check(
                conn,
                ticket_code=body.code, sleeve_id=body.sleeve_id, instrument_id=body.instrument_id,
                ref_price=ref, qty=qty, order_notional=order_notional,
                max_order_notional=_limit["max_order_notional"], result="passed",
                official_written=1, holder=holder,
            )
            audit(conn, actor, "create", "ticket", tid, body.code)
            conn.commit()
            return row_to_dict(conn.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone())
        finally:
            release_lock(conn, TICKET_LIMIT_MUTEX, holder)
            conn.commit()


@router.post("/{tid}/cancel")
def cancel_ticket(tid: int, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    with connect() as conn:
        row = conn.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not row:
            raise HTTPException(404, "委托不存在")
        if row["status"] not in ("open", "partial"):
            raise HTTPException(409, "当前状态不可撤")
        conn.execute("UPDATE tickets SET status='cancelled' WHERE id=?", (tid,))
        audit(conn, user["username"], "cancel", "ticket", tid, row["code"])
        conn.commit()
        return {"ok": True, "status": "cancelled"}
