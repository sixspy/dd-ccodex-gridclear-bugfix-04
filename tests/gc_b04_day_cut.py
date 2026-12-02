"""gridclear-bugfix-04 · 红测甲：切日瞬间旧曲线写入新日。

夹具「切日瞬间旧曲线写入新日」：
  旧日 2026-11-30 申报中，次日 2026-12-01 待开市；
  切日瞬间陈旧客户端仍持旧日键，把旧日曲线点写到新日时段。

正确性口径（甲写法，唯一口径，不混乙写法影子错日匣）：
  交易日键与曲线写入同事务对齐；串日则事务失败、正式新日册无新行；
  败方记痕（audit_logs 留「串日写曲线拦截」）。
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
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b04_day_cut.db")
    init_db()
    _ensure_next_day()
    yield


def _ensure_next_day() -> None:
    """夹具：待开市次日与其首时段（幂等）。"""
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


def _bid_payload(period_id: int, day_key: str, segment_no: int = 9) -> dict:
    return {
        "period_id": period_id,
        "unit_code": "U-TH-01",
        "segment_no": segment_no,
        "price_yuan_mwh": 999.0,
        "quantity_mwh": 5.0,
        "trade_date": day_key,
    }


def _day_key_misalignments() -> int:
    """日键错位行数：曲线落库日键与时段所属交易日不一致即错位。"""
    with connect() as conn:
        return conn.execute(
            """SELECT COUNT(*) c FROM bid_segments bs
               JOIN delivery_periods dp ON dp.id=bs.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE bs.trade_date IS NOT NULL AND bs.trade_date <> md.trade_date"""
        ).fetchone()["c"]


def test_cross_day_curve_write_rejected_after_cut():
    """切日后旧日键曲线写新日时段：整笔拒写，正式新日册无旧曲线点。"""
    c = TestClient(app)
    h = _auth(c)
    th = _auth(c, "trader", "bid123")
    new_pid = _period_id(c, h, NEW_DAY)

    cut = c.post(
        "/api/market/days/cut",
        headers=h,
        json={"from_date": OLD_DAY, "to_date": NEW_DAY},
    )
    assert cut.status_code == 200, f"合法切日应成功: {cut.status_code} {cut.text}"

    # 切日瞬间陈旧客户端持旧日键，把旧曲线点写到新日时段 → 串日写曲线
    resp = c.post("/api/market/bids", headers=th, json=_bid_payload(new_pid, OLD_DAY))
    assert resp.status_code == 409, (
        f"串日写曲线必须 409，实际 {resp.status_code}（旧曲线点落入新日册）"
    )
    assert "串日" in resp.json()["detail"]

    # 补强核对零四：旧日曲线点不得出现在新日册主键下
    bids = c.get(f"/api/market/bids/{new_pid}", headers=h).json()["items"]
    assert not any(
        b["unit_code"] == "U-TH-01" and b["segment_no"] == 9 for b in bids
    ), "正式新日册出现旧曲线点"
    assert _day_key_misalignments() == 0, "库内存在日键错位的曲线行"

    # 败方记痕：串日写曲线被拦截须留痕
    with connect() as conn:
        traces = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='串日写曲线拦截'"
        ).fetchone()["c"]
    assert traces >= 1, "串日写曲线被拦截但未记痕"


def test_cut_day_book_closed_for_curve_writes():
    """切日后旧日册封闭：对齐旧日键的曲线写入同样整笔拒写。"""
    c = TestClient(app)
    h = _auth(c)
    th = _auth(c, "trader", "bid123")
    old_pid = _period_id(c, h, OLD_DAY)

    cut = c.post(
        "/api/market/days/cut",
        headers=h,
        json={"from_date": OLD_DAY, "to_date": NEW_DAY},
    )
    assert cut.status_code == 200

    resp = c.post(
        "/api/market/bids", headers=th, json=_bid_payload(old_pid, OLD_DAY, segment_no=8)
    )
    assert resp.status_code == 409, (
        f"日册已切，旧日曲线写入必须 409，实际 {resp.status_code}"
    )

    bids = c.get(f"/api/market/bids/{old_pid}", headers=h).json()["items"]
    assert not any(b["segment_no"] == 8 for b in bids), "已切日册出现新曲线点"


def test_aligned_write_before_cut_lands_with_day_key():
    """对照：切日前日键对齐的曲线写入成功，且日键随曲线落库可断言。"""
    c = TestClient(app)
    h = _auth(c)
    th = _auth(c, "trader", "bid123")
    old_pid = _period_id(c, h, OLD_DAY)

    resp = c.post(
        "/api/market/bids", headers=th, json=_bid_payload(old_pid, OLD_DAY, segment_no=7)
    )
    assert resp.status_code == 200

    bids = c.get(f"/api/market/bids/{old_pid}", headers=h).json()["items"]
    mine = [b for b in bids if b["segment_no"] == 7]
    assert len(mine) == 1
    assert mine[0]["trade_date"] == OLD_DAY, "曲线行未落日键，日键不可断言"
    assert _day_key_misalignments() == 0
