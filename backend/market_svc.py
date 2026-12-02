"""交易日历、主体、机组与申报曲线查询。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher, require_trader_or_dispatcher, require_user
from db import connect, now_iso, write_audit, write_history

router = APIRouter(tags=["market"])

# bugfix-04：市场日状态机。任一时刻至多一个「申报中」日册；
# 切日 = 申报中→已切日 且 待开市→申报中，同事务 CAS，互斥恰一胜。
DAY_STATUS_ACTIVE = "申报中"
DAY_STATUS_CUT = "已切日"
DAY_STATUS_PENDING = "待开市"


class BidSegmentIn(BaseModel):
    period_id: int
    unit_code: str
    segment_no: int
    price_yuan_mwh: float
    quantity_mwh: float
    trade_date: str  # 日键：客户端自认的交易日，须与时段所属日对齐


class DayCutIn(BaseModel):
    from_date: str
    to_date: str


def _trace_rejection(actor: str, action: str, target: str, detail: dict) -> None:
    """败方记痕：被拒请求在独立连接留审计痕（曲线写事务本身已失败回滚）。"""
    try:
        with connect() as conn:
            write_audit(conn, actor, action, target, detail)
            conn.commit()
    except Exception:
        pass  # 记痕失败不遮蔽既有的 409 判定


@router.get("/api/market/days")
def market_days(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM market_days ORDER BY trade_date DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/market/days/cut")
def cut_market_day(body: DayCutIn, authorization: AuthHeader):
    """切日：旧日册封闭、新日册开张。键「切日串写互斥」——

    BEGIN IMMEDIATE 串行化 + 状态 CAS：恰一刀成，败方 409 并记痕；
    幻影切日（原日非申报中 / 目标日非待开市 / 日不存在）整笔拒写。
    """
    user = require_dispatcher(authorization)
    reject: tuple[str, str, dict] | None = None
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT * FROM market_days WHERE trade_date=?", (body.from_date,)
        ).fetchone()
        new = conn.execute(
            "SELECT * FROM market_days WHERE trade_date=?", (body.to_date,)
        ).fetchone()
        if old is None or new is None or body.from_date == body.to_date:
            reject = (
                "幻影切日拦截",
                "幻影切日：交易日不存在或自相切",
                {"from_date": body.from_date, "to_date": body.to_date},
            )
        elif old["market_status"] != DAY_STATUS_ACTIVE:
            if old["market_status"] == DAY_STATUS_CUT:
                reject = (
                    "切日互斥竞争失败",
                    "切日串写互斥：原日已切，本刀为败方",
                    {"from_date": body.from_date, "to_date": body.to_date,
                     "from_status": old["market_status"]},
                )
            else:
                reject = (
                    "幻影切日拦截",
                    "幻影切日：原日并非申报中日册",
                    {"from_date": body.from_date, "to_date": body.to_date,
                     "from_status": old["market_status"]},
                )
        elif new["market_status"] != DAY_STATUS_PENDING:
            reject = (
                "幻影切日拦截",
                "幻影切日：目标日非待开市",
                {"from_date": body.from_date, "to_date": body.to_date,
                 "to_status": new["market_status"]},
            )
        if reject:
            conn.rollback()
        else:
            cur_old = conn.execute(
                "UPDATE market_days SET market_status=? WHERE trade_date=? AND market_status=?",
                (DAY_STATUS_CUT, body.from_date, DAY_STATUS_ACTIVE),
            )
            cur_new = conn.execute(
                "UPDATE market_days SET market_status=? WHERE trade_date=? AND market_status=?",
                (DAY_STATUS_ACTIVE, body.to_date, DAY_STATUS_PENDING),
            )
            if cur_old.rowcount != 1 or cur_new.rowcount != 1:
                conn.rollback()
                reject = (
                    "切日互斥竞争失败",
                    "切日串写互斥：CAS 未命中，本刀为败方",
                    {"from_date": body.from_date, "to_date": body.to_date},
                )
            else:
                write_history(
                    conn, "market_days", old["id"], "market_status",
                    DAY_STATUS_ACTIVE, DAY_STATUS_CUT, user,
                )
                write_history(
                    conn, "market_days", new["id"], "market_status",
                    DAY_STATUS_PENDING, DAY_STATUS_ACTIVE, user,
                )
                write_audit(
                    conn, user, "切日", f"day:{body.from_date}->{body.to_date}",
                    {"from_date": body.from_date, "to_date": body.to_date},
                )
                conn.commit()
    if reject:
        action, msg, detail = reject
        _trace_rejection(user, action, f"day:{body.from_date}->{body.to_date}", detail)
        raise HTTPException(409, msg)
    return {"cut": True, "from_date": body.from_date, "to_date": body.to_date}


@router.get("/api/market/periods")
def delivery_periods(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY md.trade_date, dp.hour_start"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/participants")
def participants(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM participants ORDER BY participant_key"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/units")
def generating_units(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT gu.*, p.participant_name AS owner_name
               FROM generating_units gu
               LEFT JOIN participants p ON p.participant_key=gu.owner_key
               ORDER BY gu.unit_code"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/bids/{period_id}")
def bids_for_period(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT bs.*, gu.unit_name, gu.fuel_type
               FROM bid_segments bs
               JOIN generating_units gu ON gu.unit_code=bs.unit_code
               WHERE bs.period_id=?
               ORDER BY bs.unit_code, bs.segment_no""",
            (period_id,),
        ).fetchall()
    return {"period_id": period_id, "items": [dict(r) for r in rows]}


@router.post("/api/market/bids")
def submit_bid(body: BidSegmentIn, authorization: AuthHeader):
    """申报曲线写入：日键与曲线写入同事务对齐（甲写法）。

    BEGIN IMMEDIATE 内校验：日键须等于时段所属交易日，且该日册仍申报中；
    串日则事务失败、正式新日册无新行，败方记痕「串日写曲线拦截」。
    """
    user = require_trader_or_dispatcher(authorization)
    reject: tuple[str, dict] | None = None
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        per = conn.execute(
            """SELECT dp.id, md.trade_date, md.market_status
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE dp.id=?""",
            (body.period_id,),
        ).fetchone()
        if not per:
            conn.rollback()
            raise HTTPException(404, "交割时段不存在")
        if body.trade_date != per["trade_date"]:
            reject = (
                "串日写曲线：日键与时段所属交易日不符",
                {"day_key": body.trade_date, "period_trade_date": per["trade_date"],
                 "period_id": body.period_id, "unit_code": body.unit_code,
                 "segment_no": body.segment_no},
            )
        elif per["market_status"] != DAY_STATUS_ACTIVE:
            reject = (
                "串日写曲线：日册已切，禁止写入旧日曲线",
                {"day_key": body.trade_date, "day_status": per["market_status"],
                 "period_id": body.period_id, "unit_code": body.unit_code,
                 "segment_no": body.segment_no},
            )
        if reject:
            conn.rollback()
        else:
            gate = conn.execute(
                "SELECT state FROM gate_states WHERE period_id=?", (body.period_id,)
            ).fetchone()
            if gate and gate["state"] == "closed":
                conn.rollback()
                raise HTTPException(409, "申报闸已关，不可再报")
            conn.execute(
                """INSERT INTO bid_segments(period_id,unit_code,segment_no,price_yuan_mwh,
                   quantity_mwh,bid_status,submitted_by,submitted_at,trade_date)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(period_id,unit_code,segment_no) DO UPDATE SET
                     price_yuan_mwh=excluded.price_yuan_mwh,
                     quantity_mwh=excluded.quantity_mwh,
                     submitted_by=excluded.submitted_by,
                     submitted_at=excluded.submitted_at,
                     trade_date=excluded.trade_date""",
                (
                    body.period_id,
                    body.unit_code,
                    body.segment_no,
                    body.price_yuan_mwh,
                    body.quantity_mwh,
                    "submitted",
                    user,
                    now_iso(),
                    per["trade_date"],
                ),
            )
            write_audit(conn, user, "提交报价段", body.unit_code, body.model_dump())
            conn.commit()
    if reject:
        msg, detail = reject
        _trace_rejection(user, "串日写曲线拦截", f"period:{body.period_id}", detail)
        raise HTTPException(409, msg)
    return {"saved": True}


@router.get("/api/market/dashboard/{period_id}")
def period_dashboard(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        per = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE dp.id=?""",
            (period_id,),
        ).fetchone()
        if not per:
            raise HTTPException(404, "交割时段不存在")
        snap = conn.execute(
            """SELECT * FROM clearing_snapshots WHERE period_id=?
               ORDER BY id DESC LIMIT 1""",
            (period_id,),
        ).fetchone()
        gate = conn.execute(
            "SELECT state FROM gate_states WHERE period_id=?", (period_id,)
        ).fetchone()
        lock = conn.execute(
            "SELECT locked FROM congestion_locks WHERE period_id=?", (period_id,)
        ).fetchone()
        formal_sum = conn.execute(
            """SELECT COALESCE(SUM(energy_mwh),0) s FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal'""",
            (period_id,),
        ).fetchone()["s"]
    return {
        "period": dict(per),
        "gate_state": gate["state"] if gate else "open",
        "congestion_locked": bool(lock and lock["locked"]),
        "latest_snapshot": dict(snap) if snap else None,
        "formal_settlement_mwh": formal_sum,
    }