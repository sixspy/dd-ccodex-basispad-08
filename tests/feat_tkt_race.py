"""出入辛账 basispad-08 争用失败测：两路抢「委托限额互斥」无锁双成。

互斥键 ticket_limit_mutex：并发双请求 race_ticket_notional，
胜方继续写正式委托，败方 409 且只留争用痕迹（limit_checks.result=lock_busy），
正式委托册至多净增一笔，禁止无锁双成。

TestClient 的 anyio 门户会把跨线程调用串行化，无法复现真实并发，
故本文件起真实 uvicorn 服务（线程池），用 urllib 双发并发请求。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_app_race.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

ALPHA_SLEEVE = 1
BTC_INSTRUMENT = 1
MUTEX_RESOURCE = "ticket_limit_mutex"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server():
    dbmod.init_db()
    # 撑开互斥窗口，确保两路并发在 write_locks 上真实撞键（仅测试期门控）
    os.environ["BASISPAD_MUTEX_DWELL_MS"] = "250"
    port = _free_port()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)
    os.environ.pop("BASISPAD_MUTEX_DWELL_MS", None)


@pytest.fixture(scope="module")
def token(server):
    req = urllib.request.Request(
        server + "/api/auth/login",
        data=json.dumps({"username": "trader", "password": "trader123"}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())["token"]


def _post_ticket(base: str, token: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        base + "/api/tickets",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _body(code: str) -> dict:
    # 名义在限额内（2×67000=134000<=500000），争用点在互斥键而非限额本身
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


def test_race_ticket_notional_mutex_one_wins_one_traces(server, token):
    """脚本并发双请求 race_ticket_notional：恰一成一败，败方只留争用痕迹。"""
    barrier = threading.Barrier(2)
    results: dict[str, tuple[int, dict]] = {}

    def race(slot: str, code: str) -> None:
        barrier.wait()  # 同时放行，最大化抢锁窗口
        results[slot] = _post_ticket(server, token, _body(code))

    t1 = threading.Thread(target=race, args=("a", "TKT-RACE-1"))
    t2 = threading.Thread(target=race, args=("b", "TKT-RACE-2"))
    t1.start(); t2.start()
    t1.join(timeout=30); t2.join(timeout=30)
    assert set(results) == {"a", "b"}
    statuses = sorted(v[0] for v in results.values())
    # 现状无互斥：双双 200（无锁双成）→ 见红
    assert statuses == [200, 409], f"互斥失效，实际状态: {statuses}"

    loser = next(slot for slot, v in results.items() if v[0] == 409)
    loser_detail = results[loser][1].get("detail", results[loser][1])
    assert loser_detail.get("reason_code") == "TICKET_LIMIT_MUTEX_BUSY"

    # 正式委托册至多净增一笔
    with dbmod.connect() as conn:
        rows = conn.execute(
            "SELECT code FROM tickets WHERE code IN ('TKT-RACE-1','TKT-RACE-2')"
        ).fetchall()
        assert len(rows) == 1, f"正式册净增 {len(rows)} 笔，互斥被穿透"
        # 败方留争用痕迹于影子册
        busy = conn.execute(
            "SELECT * FROM limit_checks WHERE result='lock_busy'"
        ).fetchall()
        assert busy, "败方未在 limit_checks 留下 lock_busy 争用痕迹"
        # 互斥键登记在 write_locks（争用痕迹）
        locks = conn.execute(
            "SELECT DISTINCT resource FROM write_locks WHERE resource=?",
            (MUTEX_RESOURCE,),
        ).fetchall()
        assert locks, "write_locks 未出现委托限额互斥键"


def test_race_repeated_no_double_success(server, token):
    """多轮并发均不得双成（防偶发调度掩盖无锁缺陷）。"""
    for rnd in range(3):
        barrier = threading.Barrier(2)
        results: list[int] = []

        def race(code: str) -> None:
            barrier.wait()
            status, _ = _post_ticket(server, token, _body(code))
            results.append(status)

        t1 = threading.Thread(target=race, args=(f"TKT-RACE-R{rnd}-1",))
        t2 = threading.Thread(target=race, args=(f"TKT-RACE-R{rnd}-2",))
        t1.start(); t2.start()
        t1.join(timeout=30); t2.join(timeout=30)
        assert sorted(results) == [200, 409], f"第 {rnd} 轮互斥失效: {results}"

    with dbmod.connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) c FROM tickets WHERE code LIKE 'TKT-RACE-R%'"
        ).fetchone()["c"]
        assert n == 3, f"3 轮应只成 3 笔，实际 {n}"
