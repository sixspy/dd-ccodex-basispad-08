"""写路径资源锁。"""
from __future__ import annotations

import sqlite3
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/locks", tags=["locks"])


class LockBody(BaseModel):
    resource: str
    reason: str = ""
    ttl_sec: int = 120


def acquire_lock(conn, resource: str, holder: str, reason: str = "", ttl_sec: int = 120) -> None:
    """原子抢锁（basispad-08 委托限额互斥）。

    BEGIN IMMEDIATE 立即取得 SQLite 写锁：并发第二路在写锁上排队/失败，
    杜绝 deferred 事务下读旧快照导致的无锁双成。INSERT 撞 UNIQUE 即争用失败。
    """
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM write_locks WHERE expires_at < ? AND expires_at > 0", (now,))
    row = conn.execute(
        "SELECT * FROM write_locks WHERE resource=?", (resource,)
    ).fetchone()
    if row and row["holder"] != holder and row["expires_at"] > now:
        conn.execute("COMMIT")
        raise HTTPException(409, f"资源锁定中: {resource} by {row['holder']}")
    conn.execute("DELETE FROM write_locks WHERE resource=?", (resource,))
    try:
        conn.execute(
            "INSERT INTO write_locks(resource,holder,reason,expires_at) VALUES(?,?,?,?)",
            (resource, holder, reason, now + ttl_sec),
        )
    except sqlite3.IntegrityError as exc:  # 极端并发下 UNIQUE 撞键
        conn.execute("COMMIT")
        raise HTTPException(409, f"资源锁定中(争用): {resource}") from exc
    conn.execute("COMMIT")


def release_lock(conn, resource: str, holder: str) -> None:
    # basispad-08：释放不删行，保留互斥键争用痕迹；仅由 acquire 时按 TTL 清理过期行。
    # 置 expires_at=0 表示已释放的历史痕迹，不再阻塞后续抢锁。
    conn.execute(
        "UPDATE write_locks SET expires_at=0 WHERE resource=? AND holder=?",
        (resource, holder),
    )


@router.get("")
def list_locks(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute("SELECT * FROM write_locks ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


@router.post("/acquire")
def api_acquire(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        acquire_lock(conn, body.resource, user["username"], body.reason, body.ttl_sec)
        conn.commit()
    return {"ok": True, "resource": body.resource, "holder": user["username"]}


@router.post("/release")
def api_release(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        release_lock(conn, body.resource, user["username"])
        conn.commit()
    return {"ok": True}
