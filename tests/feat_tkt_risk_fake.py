"""出入辛账 basispad-08 失败测乙：风控页把影子超限单当成已合规假绿。

甲路径下不存在影子委托草案；本测试盯的是"假灯"反模式——
正式 open 委托名义超限额时，风控合规灯必须显红/告警，禁止展示绿色合规。
后端 /api/risk/compliance 与 /api/risk/reconciliation 须如实对账，
前端风控限额页按状态着色（ok 绿 / violation 红 / no_limit 灰）。
"""
from __future__ import annotations

import os
import sys
import time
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

ALPHA_SLEEVE = 1
BTC_INSTRUMENT = 1
BTC_LIMIT = 500000.0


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


def _seed_open_ticket(code: str, price: float, qty: float) -> None:
    """直接向正式 tickets 册种一笔 open 委托（模拟绕过联查落库的历史事故单）。"""
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO tickets(code,sleeve_id,instrument_id,side,order_type,price,qty,"
            "filled_qty,status,leverage,created_by,created_at,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                code, ALPHA_SLEEVE, BTC_INSTRUMENT, "buy", "limit", price, qty,
                0, "open", 5, "trader", time.time(), "假绿复现种单",
            ),
        )
        conn.commit()


def test_compliance_endpoint_exists(client, headers):
    """风控合规联检端点必须存在（现状缺失即见红）。"""
    r = client.get("/api/risk/compliance", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "status" in body
    assert "violations" in body


def test_over_notional_open_ticket_is_not_fake_green(client, headers):
    """正式 open 委托名义超限时，合规灯禁止为 ok（假绿）。"""
    _seed_open_ticket("TKT-FAKE-1", 67000.0, 10.0)  # 670000 > 500000
    body = client.get("/api/risk/compliance", headers=headers).json()
    assert body["status"] != "ok", "超限 open 单仍显绿色合规=假绿"
    assert body["status"] == "violation"
    codes = [v["ticket_code"] for v in body["violations"]]
    assert "TKT-FAKE-1" in codes
    v = next(x for x in body["violations"] if x["ticket_code"] == "TKT-FAKE-1")
    assert v["notional"] == pytest.approx(670000.0)
    assert v["max_order_notional"] == pytest.approx(BTC_LIMIT)
    assert v["reason_code"] == "REJECT_NOTIONAL_EXCEEDED"


def test_compliance_green_only_when_all_official_open_within_limit(client, headers):
    """全部正式 open/partial 委托在限额内才允许显绿。"""
    _seed_open_ticket("TKT-FAKE-2", 67000.0, 1.0)  # 67000 <= 500000，合规单
    body = client.get("/api/risk/compliance", headers=headers).json()
    # 上一例的 TKT-FAKE-1 仍在库中，状态须仍为 violation
    assert body["status"] == "violation"
    assert any(v["ticket_code"] == "TKT-FAKE-1" for v in body["violations"])
    assert not any(v["ticket_code"] == "TKT-FAKE-2" for v in body["violations"])


def test_reconciliation_shadow_vs_official_books(client, headers):
    """影子限额检查册与正式委托册分册联查对账。"""
    r = client.post(
        "/api/tickets",
        headers=headers,
        json={
            "code": "TKT-FAKE-3", "sleeve_id": ALPHA_SLEEVE, "instrument_id": BTC_INSTRUMENT,
            "side": "buy", "order_type": "limit", "price": 67000.0, "qty": 10.0, "leverage": 5,
        },
    )
    # 甲路径：超限整笔拒写
    assert r.status_code == 409
    rec = client.get("/api/risk/reconciliation", headers=headers).json()
    assert rec["official_book"] == "tickets"
    assert rec["shadow_book"] == "limit_checks"
    # 影子册有 rejected 痕迹，正式册无该 code
    shadow = [s for s in rec["shadow_checks"] if s["ticket_code"] == "TKT-FAKE-3"]
    assert shadow and shadow[0]["result"] == "rejected"
    official_codes = [t["code"] for t in rec["official_tickets"]]
    assert "TKT-FAKE-3" not in official_codes
    # 影子记 rejected 而正式册存在的错配必须为零（分册一致性）
    mismatches = rec.get("mismatches", [])
    assert all(m.get("ticket_code") != "TKT-FAKE-3" for m in mismatches)


def test_risk_view_renders_red_indicator_source(frontend_indicator_contract):
    """风控限额页前端不得把 violation 渲染成 ok 绿（禁只改页角标，灯须由真实状态驱动）。"""
    view = (ROOT / "frontend" / "js" / "views" / "risk_view.js").read_text(encoding="utf-8")
    # 灯 class 由 compliance.status 计算：ok→ok 绿，其余→warn 红
    assert "compliance.status" in view
    assert "st === \"ok\" ? \"ok\" : \"warn\"" in view, "缺少 violation 红灯分支"
    # 违规清单渲染原因码，禁止把超限单标成已合规
    assert "REJECT_NOTIONAL_EXCEEDED" not in view or "v.reason_code" in view
    assert "violations.length" in view
    ok_html, violation_html = frontend_indicator_contract
    assert "ok" in ok_html and "violation" in violation_html
