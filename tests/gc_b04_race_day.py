"""gridclear-bugfix-04 · 红测丙：切日串写互斥争用对打。

压迫 128（>110）并发请求对打切日窗口：
64 路切日抢互斥、32 路对齐旧键曲线写、32 路错位旧键曲线写。
键「切日串写互斥」：切日恰成一次，败方记痕；串日写曲线不得双成。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db, now_iso

OLD_DAY = "2026-11-30"
NEW_DAY = "2026-12-01"
CUTS = 64
ALIGNED_WRITES = 32
CROSS_WRITES = 32
PRESSURE = CUTS + ALIGNED_WRITES + CROSS_WRITES  # 128 > 110


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b04_race_day.db")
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


def test_race_gc_b04_day_cut():
    """切日并发对打：互斥恰一胜，串日写曲线不得双成，败方记痕。"""
    assert PRESSURE > 110, "压迫必须大于110"
    c = TestClient(app)
    h = _auth(c)
    th = _auth(c, "trader", "bid123")
    old_pid = _period_id(c, h, OLD_DAY)
    new_pid = _period_id(c, h, NEW_DAY)

    start = threading.Event()
    cut_statuses: list[int] = []
    aligned_results: list[tuple[int, int]] = []  # (segment_no, status)
    cross_results: list[tuple[int, int]] = []

    def fire_cut() -> None:
        start.wait()
        r = c.post(
            "/api/market/days/cut",
            headers=h,
            json={"from_date": OLD_DAY, "to_date": NEW_DAY},
        )
        cut_statuses.append(r.status_code)

    def fire_aligned(seg: int) -> None:
        start.wait()
        r = c.post(
            "/api/market/bids",
            headers=th,
            json={
                "period_id": old_pid,
                "unit_code": "U-TH-01",
                "segment_no": seg,
                "price_yuan_mwh": 300.0 + seg,
                "quantity_mwh": 1.0,
                "trade_date": OLD_DAY,
            },
        )
        aligned_results.append((seg, r.status_code))

    def fire_cross(seg: int) -> None:
        start.wait()
        r = c.post(
            "/api/market/bids",
            headers=th,
            json={
                "period_id": new_pid,
                "unit_code": "U-TH-01",
                "segment_no": seg,
                "price_yuan_mwh": 300.0 + seg,
                "quantity_mwh": 1.0,
                "trade_date": OLD_DAY,
            },
        )
        cross_results.append((seg, r.status_code))

    # 三路请求交错提交，切日与写曲线真正对打（否则切日先占满线程池）
    tasks = (
        [("cut", 0)] * CUTS
        + [("aligned", 200 + i) for i in range(ALIGNED_WRITES)]
        + [("cross", 300 + i) for i in range(CROSS_WRITES)]
    )
    interleaved = []
    buckets = {}
    for kind, seg in tasks:
        buckets.setdefault(kind, []).append(seg)
    while any(buckets.values()):
        for kind in ("cut", "aligned", "cross"):
            if buckets[kind]:
                interleaved.append((kind, buckets[kind].pop(0)))

    with ThreadPoolExecutor(max_workers=32) as ex:
        futs = []
        for kind, seg in interleaved:
            if kind == "cut":
                futs.append(ex.submit(fire_cut))
            elif kind == "aligned":
                futs.append(ex.submit(fire_aligned, seg))
            else:
                futs.append(ex.submit(fire_cross, seg))
        start.set()
        for f in futs:
            f.result()

    assert len(cut_statuses) + len(aligned_results) + len(cross_results) == PRESSURE

    # 键「切日串写互斥」：64 路抢切日，恰一路成，败方 409
    assert cut_statuses.count(200) == 1, (
        f"切日互斥被击穿，双成/多成: 200×{cut_statuses.count(200)}"
    )
    assert cut_statuses.count(409) == CUTS - 1

    # 错位旧键写新日时段：全部 409，串日写曲线不得双成
    assert all(st == 409 for _, st in cross_results), "错位串日写曲线出现成功"

    with connect() as conn:
        # 对齐旧键写：200 ⟺ 行在旧日册且日键对齐；409 ⟺ 无行
        for seg, st in aligned_results:
            row = conn.execute(
                "SELECT trade_date FROM bid_segments WHERE period_id=? AND segment_no=?",
                (old_pid, seg),
            ).fetchone()
            if st == 200:
                assert row is not None and row["trade_date"] == OLD_DAY
            else:
                assert st == 409 and row is None

        # 补强核对零四：旧日曲线点不得出现在新日册主键下
        dirty = conn.execute(
            """SELECT COUNT(*) c FROM bid_segments bs
               JOIN delivery_periods dp ON dp.id=bs.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE md.trade_date=? AND bs.trade_date <> ?""",
            (NEW_DAY, NEW_DAY),
        ).fetchone()["c"]
        assert dirty == 0, "新日册主键下出现旧日曲线点"

        # 日键错位与曲线脏点分开查：全局日键必须对齐
        mis = conn.execute(
            """SELECT COUNT(*) c FROM bid_segments bs
               JOIN delivery_periods dp ON dp.id=bs.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE bs.trade_date IS NOT NULL AND bs.trade_date <> md.trade_date"""
        ).fetchone()["c"]
        assert mis == 0, "库内存在日键错位的曲线行"

        # 败方记痕：切日败方与串日写败方一一对应
        cut_traces = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='切日互斥竞争失败'"
        ).fetchone()["c"]
        assert cut_traces == CUTS - 1, "切日败方记痕缺失"
        write_losers = sum(1 for _, st in aligned_results if st == 409) + len(
            cross_results
        )
        write_traces = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='串日写曲线拦截'"
        ).fetchone()["c"]
        assert write_traces == write_losers, "串日写曲线败方记痕缺失"

        # 日历终态：恰一次合法切日
        st_old = conn.execute(
            "SELECT market_status s FROM market_days WHERE trade_date=?", (OLD_DAY,)
        ).fetchone()["s"]
        st_new = conn.execute(
            "SELECT market_status s FROM market_days WHERE trade_date=?", (NEW_DAY,)
        ).fetchone()["s"]
        assert st_old == "已切日" and st_new == "申报中"
        legit_cuts = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='切日'"
        ).fetchone()["c"]
        assert legit_cuts == 1


# 题面指定名（禁止跳过）：race_gc_b04_day_cut
race_gc_b04_day_cut = test_race_gc_b04_day_cut


def test_double_cut_second_loses():
    """顺序双切：第二刀必败且记痕（切日互斥的确定性版本）。"""
    c = TestClient(app)
    h = _auth(c)
    first = c.post(
        "/api/market/days/cut",
        headers=h,
        json={"from_date": OLD_DAY, "to_date": NEW_DAY},
    )
    assert first.status_code == 200
    second = c.post(
        "/api/market/days/cut",
        headers=h,
        json={"from_date": OLD_DAY, "to_date": NEW_DAY},
    )
    assert second.status_code == 409, "双请求抢切日互斥双成（第二刀未败）"
    with connect() as conn:
        traces = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='切日互斥竞争失败'"
        ).fetchone()["c"]
    assert traces == 1, "切日败方未记痕"
