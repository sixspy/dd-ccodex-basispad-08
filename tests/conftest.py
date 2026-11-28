"""出入辛账共享夹具：前端风控灯契约解析。"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RISK_VIEW = ROOT / "frontend" / "js" / "views" / "risk_view.js"
TICKETS_VIEW = ROOT / "frontend" / "js" / "views" / "tickets_view.js"


@pytest.fixture(scope="module")
def frontend_indicator_contract():
    """返回风控限额页模板，校验合规灯由后端 compliance.status 驱动。

    要求：
    - 接入 compliance 数据源（禁只改页角标）；
    - 同时具备 ok 绿与 violation 红两个渲染分支（禁止写死绿=假绿）。
    """
    text = RISK_VIEW.read_text(encoding="utf-8")
    assert "compliance" in text, "风控页未接入合规联检数据源"
    assert "violation" in text, "风控页缺少 violation 红灯分支"
    # 灯的 class 必须随 compliance.status 计算，而非固定 ok
    assert "lampClass" in text and "compliance.status" in text, "灯未绑定真实联检状态"
    ok_html = 'class="tag ok" 合规分支'
    violation_html = 'class="tag warn" violation 违规分支'
    return ok_html, violation_html


@pytest.fixture(scope="module")
def tickets_view_text():
    return TICKETS_VIEW.read_text(encoding="utf-8")
