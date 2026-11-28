"""业务策略与计算辅助。"""
from __future__ import annotations

import time

from fastapi import HTTPException

from models import (
    LIMIT_CHECK_RESULTS,
    REASON_LIMIT_NOT_CONFIGURED,
    REASON_MUTEX_BUSY,
    REASON_NOTIONAL_EXCEEDED,
    TICKET_LIMIT_MUTEX,
)


def assert_writable_role(role: str) -> None:
    if role == "viewer":
        raise HTTPException(403, "只读账号禁止写入")


def round_px(px: float, tick: float) -> float:
    if tick <= 0:
        return px
    return round(round(px / tick) * tick, 10)


def round_qty(qty: float, lot: float) -> float:
    if lot <= 0:
        return qty
    return round(round(qty / lot) * lot, 10)


def notional(price: float, qty: float) -> float:
    return abs(price * qty)


def active_order_limits(conn, sleeve_id: int, instrument_id: int):
    """联查适用限额：标的级（instrument_id 精确匹配）与簿级（instrument_id IS NULL）。

    只认 status='active' 的限额行；调用方须在多条中取最严（min max_order_notional）。
    """
    return conn.execute(
        "SELECT * FROM risk_limits WHERE sleeve_id=? AND status='active' "
        "AND (instrument_id=? OR instrument_id IS NULL) ORDER BY max_order_notional ASC",
        (sleeve_id, instrument_id),
    ).fetchall()


def write_limit_check(
    conn,
    *,
    ticket_code: str,
    sleeve_id: int,
    instrument_id: int,
    ref_price: float,
    qty: float,
    order_notional: float,
    result: str,
    reason_code: str = "",
    max_order_notional: float | None = None,
    official_written: int = 0,
    holder: str = "",
) -> None:
    """影子限额检查册留痕（limit_checks），与正式 tickets 册分册。"""
    if result not in LIMIT_CHECK_RESULTS:
        raise ValueError(f"非法 limit_checks.result: {result}")
    conn.execute(
        "INSERT INTO limit_checks(ticket_code,sleeve_id,instrument_id,ref_price,qty,notional,"
        "max_order_notional,result,reason_code,official_written,holder,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ticket_code, sleeve_id, instrument_id, ref_price, qty, order_notional,
            max_order_notional, result, reason_code, official_written, holder, time.time(),
        ),
    )


def evaluate_order_notional(
    conn,
    *,
    ticket_code: str,
    sleeve_id: int,
    instrument_id: int,
    ref_price: float,
    qty: float,
    holder: str,
):
    """创建委托时联查限额（甲路径）。

    返回 (limit_row, order_notional)。无 active 限额行或名义超 max_order_notional
    均整笔拒写：写影子 limit_checks + 审计原因码后抛 409，正式 tickets 册零增。
    """
    order_notional = notional(ref_price, qty)
    limits = active_order_limits(conn, sleeve_id, instrument_id)
    if not limits:
        write_limit_check(
            conn,
            ticket_code=ticket_code, sleeve_id=sleeve_id, instrument_id=instrument_id,
            ref_price=ref_price, qty=qty, order_notional=order_notional,
            result="no_limit", reason_code=REASON_LIMIT_NOT_CONFIGURED, holder=holder,
        )
        raise HTTPException(
            status_code=409,
            detail={
                "message": "未配置生效限额，禁止开仓",
                "reason_code": REASON_LIMIT_NOT_CONFIGURED,
                "detail_data": {
                    "sleeve_id": sleeve_id,
                    "instrument_id": instrument_id,
                    "notional": order_notional,
                    "max_order_notional": None,
                },
            },
        )
    strictest = limits[0]  # ORDER BY max_order_notional ASC，首条即最严
    cap = strictest["max_order_notional"]
    if order_notional > cap:
        write_limit_check(
            conn,
            ticket_code=ticket_code, sleeve_id=sleeve_id, instrument_id=instrument_id,
            ref_price=ref_price, qty=qty, order_notional=order_notional,
            max_order_notional=cap, result="rejected",
            reason_code=REASON_NOTIONAL_EXCEEDED, holder=holder,
        )
        raise HTTPException(
            status_code=409,
            detail={
                "message": "超过单笔名义限额，整笔拒写",
                "reason_code": REASON_NOTIONAL_EXCEEDED,
                "detail_data": {
                    "sleeve_id": sleeve_id,
                    "instrument_id": instrument_id,
                    "notional": order_notional,
                    "max_order_notional": cap,
                },
            },
        )
    return strictest, order_notional


def raise_mutex_busy(conn, *, ticket_code: str, sleeve_id: int, instrument_id: int,
                     ref_price: float, qty: float, holder: str) -> HTTPException:
    """互斥败方：只留争用痕迹（lock_busy），正式委托册零增。"""
    write_limit_check(
        conn,
        ticket_code=ticket_code, sleeve_id=sleeve_id, instrument_id=instrument_id,
        ref_price=ref_price, qty=qty, order_notional=notional(ref_price, qty),
        result="lock_busy", reason_code=REASON_MUTEX_BUSY, holder=holder,
    )
    return HTTPException(
        status_code=409,
        detail={
            "message": f"委托限额互斥键争用失败: {TICKET_LIMIT_MUTEX}",
            "reason_code": REASON_MUTEX_BUSY,
            "detail_data": {"mutex": TICKET_LIMIT_MUTEX, "ticket_code": ticket_code},
        },
    )


def funding_payment(position_qty: float, rate: float, mark: float) -> float:
    """多头支付正费率；空头收取。"""
    return -position_qty * mark * rate


def unrealized_pnl(qty: float, avg_entry: float, mark: float) -> float:
    return qty * (mark - avg_entry)


def used_margin(qty: float, mark: float, leverage: float) -> float:
    lev = max(leverage, 0.01)
    return abs(qty * mark) / lev


def available_equity(equity: float, used: float) -> float:
    return equity - used


def should_liquidate(equity: float, used: float, maintain_ratio: float = 0.05) -> bool:
    if used <= 0:
        return False
    return equity / used < maintain_ratio


def apply_fill_to_position(qty: float, avg: float, fill_side: str, fill_qty: float, fill_px: float):
    signed = fill_qty if fill_side == "buy" else -fill_qty
    new_qty = qty + signed
    if qty == 0 or (qty > 0 and signed > 0) or (qty < 0 and signed < 0):
        # 同向加仓
        total = abs(qty) + fill_qty
        new_avg = ((abs(qty) * avg) + (fill_qty * fill_px)) / total if total else fill_px
        realized = 0.0
    elif abs(signed) <= abs(qty) and ((qty > 0 and signed < 0) or (qty < 0 and signed > 0)):
        # 减仓
        realized = (fill_px - avg) * (-signed if qty > 0 else signed)
        # 简化：部分平仓均价不变
        new_avg = avg if new_qty != 0 else 0.0
        if new_qty == 0:
            new_avg = 0.0
    else:
        # 反向翻仓
        close_qty = abs(qty)
        realized = (fill_px - avg) * (close_qty if qty > 0 else -close_qty)
        open_qty = abs(new_qty)
        new_avg = fill_px if open_qty else 0.0
    return new_qty, new_avg, realized


def settle_batch_code(seq: int) -> str:
    return f"SET-{seq:04d}"


def liq_code(seq: int) -> str:
    return f"LIQ-{seq:04d}"
