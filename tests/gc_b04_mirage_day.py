"""gridclear-bugfix-04 · 红测乙：幻影切日不得被交易日历页当成合法切日。

交易日历页的数据源是 /api/market/days 与 /api/audit/logs：
凡未被服务端互斥接受的切日/串日写，都不得在日历页呈现为合法切日（假通）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db, now_iso

OLD_DAY = "2026-11-30"
NEW_DAY = "2026-12-01"


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b04_mirage_day.db")
    init_db()
    _ensure_next_day()
    yield


def _ensure_next_day() -> None:
    """夹具：待开市次日（幂等）。"""
    with connect() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO market_days(trade_date,market_status,bid_deadline,remark,created_at)
               VALUES (?,?,?,?,?)""",
            (NEW_DAY, "待开市", "2026-11-30T16:00:00", "切日夹具次日", now_iso()),
        )
        md = conn.execute(
            "SELECT id FROM market_days WHERE trade_date=?", (NEW_DAY,)
        ).fetchone()
        per = conn.execute(
            "SELECT id FROM delivery_periods WHERE market_day_id=? AND period_code='P-0830'",
            (md["id"],),
        ).fetchone()
        if not per:
            cur = conn.execute(
                """INSERT INTO delivery_periods(market_day_id,period_code,hour_start,hour_end,demand_mwh,gate_state)
                   VALUES (?,?,?,?,?,?)""",
                (md["id"], "P-0830", "08:30", "09:00", 400.0, "open"),
            )
            pid = cur.lastrowid
            conn.execute(
                "INSERT OR IGNORE INTO gate_states(period_id,state) VALUES (?,?)",
                (pid, "open"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO congestion_locks(period_id,locked) VALUES (?,0)",
                (pid,),
            )
        conn.commit()


def _auth(c: TestClient, user="dispatcher", password="grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()[
        "token"
    ]
    return {"Authorization": "Bearer " + tok}


def _period_id(c: TestClient, h: dict, trade_date: str, code="P-0830") -> int:
    items = c.get("/api/market/periods", headers=h).json()["items"]
    for p in items:
        if p["trade_date"] == trade_date and p["period_code"] == code:
            return p["id"]
    raise AssertionError(f"时段不存在: {trade_date} {code}")


def _calendar(c: TestClient, h: dict) -> dict:
    """交易日历页数据：trade_date -> market_status。"""
    items = c.get("/api/market/days", headers=h).json()["items"]
    return {d["trade_date"]: d["market_status"] for d in items}


def _audit_actions(c: TestClient, h: dict) -> list[str]:
    items = c.get("/api/audit/logs", headers=h, params={"limit": 200}).json()["items"]
    return [a["action"] for a in items]


def test_mirage_cut_rejected_and_calendar_unmoved():
    """幻影切日（原日从未处于申报中）必须被拦，日历页不得假通。"""
    c = TestClient(app)
    h = _auth(c)

    resp = c.post(
        "/api/market/days/cut",
        headers=h,
        json={"from_date": NEW_DAY, "to_date": OLD_DAY},
    )
    assert resp.status_code == 409, (
        f"幻影切日必须 409，实际 {resp.status_code}（日历页将假通为合法切日）"
    )

    days = _calendar(c, h)
    assert days[OLD_DAY] == "申报中", "幻影切日后日历页原日状态被改"
    assert days[NEW_DAY] == "待开市", "幻影切日后日历页目标日状态被改"

    actions = _audit_actions(c, h)
    assert "切日" not in actions, "幻影切日被记成合法切日"
    assert "幻影切日拦截" in actions, "幻影切日被拦但未记痕（败方记痕缺失）"


def test_mirage_cut_unknown_day_rejected():
    """幻影切日（交易日不存在）同样被拦且记痕，日历页不动。"""
    c = TestClient(app)
    h = _auth(c)

    resp = c.post(
        "/api/market/days/cut",
        headers=h,
        json={"from_date": "2099-01-01", "to_date": NEW_DAY},
    )
    assert resp.status_code == 409

    days = _calendar(c, h)
    assert days[OLD_DAY] == "申报中"
    assert days[NEW_DAY] == "待开市"
    assert "幻影切日拦截" in _audit_actions(c, h)


def test_cross_day_write_not_recorded_as_legit_cut():
    """串日写曲线被拦后，日历页与审计不得把它呈现为又一次合法切日。"""
    c = TestClient(app)
    h = _auth(c)
    th = _auth(c, "trader", "bid123")
    new_pid = _period_id(c, h, NEW_DAY)

    cut = c.post(
        "/api/market/days/cut",
        headers=h,
        json={"from_date": OLD_DAY, "to_date": NEW_DAY},
    )
    assert cut.status_code == 200

    resp = c.post(
        "/api/market/bids",
        headers=th,
        json={
            "period_id": new_pid,
            "unit_code": "U-TH-01",
            "segment_no": 9,
            "price_yuan_mwh": 999.0,
            "quantity_mwh": 5.0,
            "trade_date": OLD_DAY,
        },
    )
    assert resp.status_code == 409

    days = _calendar(c, h)
    assert days[OLD_DAY] == "已切日"
    assert days[NEW_DAY] == "申报中"

    actions = _audit_actions(c, h)
    assert actions.count("切日") == 1, "串日写被记成额外合法切日（假通）"
    assert "串日写曲线拦截" in actions, "串日写曲线被拦但未记痕"
