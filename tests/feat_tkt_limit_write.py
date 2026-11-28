"""出入辛账 basispad-08 失败测甲：名义超限仍创建限价委托。

口径（甲路径，见 docs/basispad-08-correctness.md）：
超 max_order_notional 须整笔拒写——委托正式册 tickets 零增，
拒单原因码 REJECT_NOTIONAL_EXCEEDED 进审计，影子限额检查册 limit_checks 留痕。
本文件只讲超名义拒单案，不涉及冻结禁下等邻题。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_app.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

# 交班点名：SLV-ALPHA=1，BTC-USDT-PERP=1，阈值 500000，BTC 标记价 67500
ALPHA_SLEEVE = 1
BTC_INSTRUMENT = 1
BTC_LIMIT = 500000.0
BTC_MARK = 67500.0
REJECT_CODE = "REJECT_NOTIONAL_EXCEEDED"


def _err_payload(response) -> dict:
    """解包 FastAPI 错误信封 {"detail": {message, reason_code, detail_data}}。"""
    body = response.json()
    return body.get("detail", body) if isinstance(body.get("detail"), dict) else body


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def headers(client):
    r = client.post("/api/auth/login", json={"username": "trader", "password": "trader123"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _over_limit_body(code: str) -> dict:    # 10 BTC × 67000 = 670000 > 500000，名义超限仍试图创建限价委托
    return {
        "code": code,
        "sleeve_id": ALPHA_SLEEVE,
        "instrument_id": BTC_INSTRUMENT,
        "side": "buy",
        "order_type": "limit",
        "price": 67000.0,
        "qty": 10.0,
        "leverage": 5,
    }


def _within_limit_body(code: str) -> dict:
    # 2 BTC × 67000 = 134000 <= 500000，降到限额内才可建
    return {
        "code": code,
        "sleeve_id": ALPHA_SLEEVE,
        "instrument_id": BTC_INSTRUMENT,
        "side": "buy",
        "order_type": "limit",
        "price": 67000.0,
        "qty": 2.0,
        "leverage": 5,
    }


def test_over_notional_limit_order_is_rejected(client, headers):
    """名义超限仍创建限价委托：必须整笔拒写（409 + 原因码）。"""
    before = client.get("/api/tickets", headers=headers).json()
    r = client.post("/api/tickets", headers=headers, json=_over_limit_body("TKT-REJ-A1"))
    assert r.status_code == 409, r.text
    payload = _err_payload(r)
    assert payload.get("reason_code") == REJECT_CODE
    # 交班点名：回包须带账户名义与限额阈值
    detail = payload.get("detail_data", {})
    assert detail.get("notional") == pytest.approx(670000.0)
    assert detail.get("max_order_notional") == pytest.approx(BTC_LIMIT)
    assert detail.get("sleeve_id") == ALPHA_SLEEVE
    assert detail.get("instrument_id") == BTC_INSTRUMENT


def test_over_notional_official_book_zero_growth(client, headers):
    """超限拒写后委托正式册 tickets 零增，且无该 code 的 open 委托。"""
    before_n = len(client.get("/api/tickets", headers=headers).json())
    client.post("/api/tickets", headers=headers, json=_over_limit_body("TKT-REJ-A2"))
    after = client.get("/api/tickets", headers=headers).json()
    # 独立断言：无论回包状态如何，正式册行数不得增加（现状 200 落 open 即见红）
    assert len(after) == before_n, "正式委托册零增被破坏"
    assert all(t["code"] != "TKT-REJ-A2" for t in after)
    with dbmod.connect() as conn:
        hit = conn.execute("SELECT 1 FROM tickets WHERE code=?", ("TKT-REJ-A2",)).fetchone()
        assert hit is None, "超限单不得落入正式 tickets 册"


def test_reject_reason_code_enters_audit(client, headers):
    """拒单原因码须进审计。"""
    r = client.post("/api/tickets", headers=headers, json=_over_limit_body("TKT-REJ-A3"))
    assert r.status_code == 409
    rows = client.get("/api/audit?limit=50", headers=headers).json()
    hits = [
        x for x in rows
        if x["action"] == "reject" and x["entity"] == "ticket" and REJECT_CODE in x["detail"]
    ]
    assert hits, "审计册缺少带 REJECT_NOTIONAL_EXCEEDED 的拒单记录"


def test_shadow_limit_check_book_records_rejection(client, headers):
    """影子与正式分册联查：拒写只在 limit_checks 影子册留痕，正式册零改。"""
    r = client.post("/api/tickets", headers=headers, json=_over_limit_body("TKT-REJ-A4"))
    assert r.status_code == 409
    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT * FROM limit_checks WHERE ticket_code=? ORDER BY id DESC LIMIT 1",
            ("TKT-REJ-A4",),
        ).fetchone()
        assert row is not None, "影子限额检查册 limit_checks 缺少拒写痕迹"
        assert row["result"] == "rejected"
        assert row["reason_code"] == REJECT_CODE
        assert row["notional"] == pytest.approx(670000.0)
        assert row["max_order_notional"] == pytest.approx(BTC_LIMIT)
        assert row["official_written"] == 0


def test_rejected_order_cannot_reach_matcher(client, headers):
    """被拒委托无正式 id，撮合页无法放大敞口（独立于回包状态码验证）。"""
    client.post("/api/tickets", headers=headers, json=_over_limit_body("TKT-REJ-A5"))
    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT id FROM tickets WHERE code=?", ("TKT-REJ-A5",)
        ).fetchone()
        assert row is None, "超限单不得有正式委托 id，撮合不得触达"
        # 即便误落册，撮合也不得对其产生成交
        fills = conn.execute(
            "SELECT 1 FROM fills f JOIN tickets t ON f.ticket_id=t.id WHERE t.code=?",
            ("TKT-REJ-A5",),
        ).fetchall()
        assert not fills


def test_within_limit_order_still_creates_open(client, headers):
    """降到限额内才可建：正式 open 委托正常落册。"""
    before = client.get("/api/tickets", headers=headers).json()
    r = client.post("/api/tickets", headers=headers, json=_within_limit_body("TKT-OK-A1"))
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["status"] == "open"
    after = client.get("/api/tickets", headers=headers).json()
    assert len(after) == len(before) + 1
    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT * FROM limit_checks WHERE ticket_code=?", ("TKT-OK-A1",)
        ).fetchone()
        assert row is not None and row["result"] == "passed"
        assert row["official_written"] == 1


def test_strictest_limit_wins_when_two_rows_apply(client, headers):
    """标的级与簿级限额同时适用时取最严：簿级 1000000 不得盖过标的级 500000。"""
    # 3 BTC × 67000 = 201000：过簿级(1000000)但超标的级(500000)? 否——构造 8 BTC=536000
    body = _within_limit_body("TKT-REJ-A6")
    body["code"] = "TKT-REJ-A6"
    body["qty"] = 8.0  # 536000 > 500000（标的级最严），虽 < 簿级 1000000
    r = client.post("/api/tickets", headers=headers, json=body)
    assert r.status_code == 409
    assert _err_payload(r).get("reason_code") == REJECT_CODE


def test_missing_limit_row_must_not_silently_pass(client, headers):
    """无任何适用限额行时不得静默放行：BTC-USD-INV(instrument_id=4) 无 risk_limits 行。

    现状 `if lim` 短路导致无约束即放行，大额名义仍落正式 open——事故同款缺口。
    正确行为：拒绝建仓（无 active 限额=禁止开仓），正式册零增并留影子 no_limit 痕迹。
    """
    with dbmod.connect() as conn:
        covered = conn.execute(
            "SELECT 1 FROM risk_limits WHERE sleeve_id=1 AND "
            "(instrument_id IS NULL OR instrument_id=4) AND status='active'"
        ).fetchone()
        assert covered is None, "夹具前提：该标的无适用限额行"
    before_n = len(client.get("/api/tickets", headers=headers).json())
    body = {
        "code": "TKT-REJ-A7",
        "sleeve_id": ALPHA_SLEEVE,
        "instrument_id": 4,  # BTC-USD-INV，标记价 67490
        "side": "buy",
        "order_type": "limit",
        "price": 67490.0,
        "qty": 10.0,
        "leverage": 5,
    }
    r = client.post("/api/tickets", headers=headers, json=body)
    assert r.status_code == 409, r.text
    assert _err_payload(r).get("reason_code") == "RISK_LIMIT_NOT_CONFIGURED"
    after_n = len(client.get("/api/tickets", headers=headers).json())
    assert after_n == before_n, "无限额行静默放行，正式册被写入"
    with dbmod.connect() as conn:
        shadow = conn.execute(
            "SELECT * FROM limit_checks WHERE ticket_code=? ORDER BY id DESC LIMIT 1",
            ("TKT-REJ-A7",),
        ).fetchone()
        assert shadow is not None and shadow["result"] == "no_limit"
