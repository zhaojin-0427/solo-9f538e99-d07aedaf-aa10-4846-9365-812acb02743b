"""收发室投递 API。

业务规则：
- 收发室登记部门门牌（门牌全局唯一）。
- 凭袋号 + 收件部门开投递单，单上快照当前门牌。
- 投递员报单号 + 实到门牌，门牌核对一致才签收并出具回执。
- 门牌整批互换：改后出现重号则整批退回（不写库）。
- 预览在同一快照时点同时给出“未知部门 / 改后重号 / 受影响待签单 / 能否办理”结论：
  hold 下只要有受影响待签单就判定为“暂缓”，can_apply=false。
- hold 模式：提交时在写事务内重新按同一时点判定，有“门牌将变且未签收”的单则整批暂缓
  （409 并列出最新名单），门牌与投递单原状保留；暂缓期间门牌不变部门的开单/签收照常，
  受影响旧单也仍可按原门牌签收；签完后可直接再提交（按最新名单暂缓）或重新预览后办理。
- force 模式：立即改址并撤销这些单，凭原袋号重开。
- 撤销的旧单不能签收；门牌没变的单照常签收。
- 每袋只签收一次；改址后重报已签单仍返回原回执（签收接口幂等）。
"""
from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, status

from . import database as db
from .schemas import (
    AffectedDelivery,
    DeptDoorItem,
    DeptOut,
    DeptRegister,
    DeliveryCreate,
    DeliveryOut,
    DoorChangePreview,
    DoorChangeRequest,
    DoorChangeResult,
    ReceiptOut,
    SignRequest,
    SignResponse,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="院系收发室投递 API",
    description="部门门牌登记、投递单开单/签收/回执、门牌整批互换（含重号退回与改址撤单）",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------- 工具函数 ----------------


def _gen_no(prefix: str) -> str:
    return f"{prefix}{db.now_iso()[2:8]}{secrets.token_hex(4).upper()}"


def _row_to_delivery(conn, row) -> DeliveryOut:
    sup_no = None
    if row["superseded_by"] is not None:
        cur = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE id = ?", (row["superseded_by"],)
        ).fetchone()
        sup_no = cur["tracking_no"] if cur else None
    return DeliveryOut(
        tracking_no=row["tracking_no"],
        bag_no=row["bag_no"],
        dept_code=row["dept_code"],
        door_on_slip=row["door_on_slip"],
        status=row["status"],
        created_at=row["created_at"],
        signed_at=row["signed_at"],
        cancelled_at=row["cancelled_at"],
        cancel_reason=row["cancel_reason"],
        superseded_by=sup_no,
    )


def _row_to_dept(row) -> DeptOut:
    return DeptOut(code=row["code"], name=row["name"], door=row["door"], updated_at=row["updated_at"])


def _row_to_receipt(row) -> ReceiptOut:
    return ReceiptOut(
        receipt_no=row["receipt_no"],
        tracking_no=row["tracking_no"],
        bag_no=row["bag_no"],
        dept_code=row["dept_code"],
        door_on_slip=row["door_on_slip"],
        actual_door=row["actual_door"],
        signed_at=row["signed_at"],
    )


@dataclass
class BatchVerdict:
    """一次门牌整批变更在同一数据时点上的判定结果。"""

    unknown: list[str]
    duplicates: list[str]
    affected: list[AffectedDelivery]
    decision: str  # ready | hold | reject
    decision_text: str  # 可办理 | 暂缓 | 整批退回
    message: str
    snapshot_at: str

    @property
    def can_apply(self) -> bool:
        """按本次 mode 能否直接提交并完成改址。"""
        return self.decision == "ready"


def evaluate_door_change(conn, changes: list[DeptDoorItem], mode: str = "hold") -> BatchVerdict:
    """在调用方提供的同一事务/连接内，按同一时点判定整批变更。

    三项判定共享同一份读快照：
    1. changes 中的部门是否都已登记（未知部门 -> 整批退回 404）；
    2. 改后全部门牌是否仍全局唯一（重号 -> 整批退回 409）；
    3. 哪些 active 投递单的单上门牌与改后门牌不一致（受影响待签单）。

    hold 模式下只要存在受影响待签单，结论就是“暂缓”，can_apply=False；
    force 模式下这些单会在执行时撤销，不构成阻断。
    本函数只读取，不写库；预览用 read_transaction 包快照，提交用
    BEGIN IMMEDIATE 写事务，保证“判定 -> 执行”之间不会混入并发写。
    """
    codes = [c.code for c in changes]
    if len(codes) != len(set(codes)):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "changes 中存在重复的部门编码")

    snapshot_at = db.now_iso()

    dept_rows = conn.execute("SELECT code, door FROM departments").fetchall()
    door_map = {r["code"]: r["door"] for r in dept_rows}

    unknown = [c for c in codes if c not in door_map]

    new_door_of = {c.code: c.door for c in changes}
    resulting = {code: new_door_of.get(code, door) for code, door in door_map.items()}

    seen: dict[str, str] = {}
    duplicate_doors: set[str] = set()
    for code, door in resulting.items():
        if door in seen:
            duplicate_doors.add(door)
        else:
            seen[door] = code
    duplicates = sorted(duplicate_doors)

    affected: list[AffectedDelivery] = []
    if codes:
        placeholders = ",".join("?" for _ in codes)
        rows = conn.execute(
            f"""SELECT tracking_no, bag_no, dept_code, door_on_slip, status, created_at
                FROM deliveries
                WHERE status = 'active' AND dept_code IN ({placeholders})
                ORDER BY id""",
            codes,
        ).fetchall()
        for r in rows:
            # 以投递单快照门牌为准：改后部门门牌与单上门牌不一致，即“门牌将变且待签收”
            if new_door_of.get(r["dept_code"], r["door_on_slip"]) != r["door_on_slip"]:
                affected.append(
                    AffectedDelivery(
                        tracking_no=r["tracking_no"],
                        bag_no=r["bag_no"],
                        dept_code=r["dept_code"],
                        door_on_slip=r["door_on_slip"],
                        status=r["status"],
                        created_at=r["created_at"],
                    )
                )

    if unknown:
        return BatchVerdict(
            unknown=unknown,
            duplicates=duplicates,
            affected=affected,
            decision="reject",
            decision_text="整批退回",
            message=f"以下部门未登记：{', '.join(unknown)}；整批退回，未做任何修改",
            snapshot_at=snapshot_at,
        )

    if duplicates:
        return BatchVerdict(
            unknown=unknown,
            duplicates=duplicates,
            affected=affected,
            decision="reject",
            decision_text="整批退回",
            message=f"改址后出现重号门牌 {duplicates}；整批退回，未做任何修改",
            snapshot_at=snapshot_at,
        )

    if affected and mode == "hold":
        nos = "、".join(a.tracking_no for a in affected)
        return BatchVerdict(
            unknown=unknown,
            duplicates=duplicates,
            affected=affected,
            decision="hold",
            decision_text="暂缓",
            message=(
                f"有 {len(affected)} 张门牌将变且尚未签收的投递单（{nos}）挡住本批，"
                "整批暂缓，门牌与投递单均保持原状；可待这些单签收后重新预览再办理，"
                "或直接用 force 模式改址并撤销旧单"
            ),
            snapshot_at=snapshot_at,
        )

    if affected:
        return BatchVerdict(
            unknown=unknown,
            duplicates=duplicates,
            affected=affected,
            decision="ready",
            decision_text="可办理",
            message=(
                f"无重号、无未知部门；force 模式可办理，将改址并撤销 "
                f"{len(affected)} 张受影响待签单，凭原袋号重开"
            ),
            snapshot_at=snapshot_at,
        )

    return BatchVerdict(
        unknown=unknown,
        duplicates=duplicates,
        affected=affected,
        decision="ready",
        decision_text="可办理",
        message="无重号、无未知部门、无受影响待签单，可以办理",
        snapshot_at=snapshot_at,
    )


def _preview_data(conn, changes: list[DeptDoorItem], mode: str = "hold"):
    """旧内部接口兼容包装：返回 (unknown, duplicates, affected, resulting)。

    新代码请直接使用 ``evaluate_door_change``（带同一时点结论）。
    调用方需已开启事务（预览用 read_transaction、提交用 transaction），
    因此这里的补充查询仍落在同一快照内。
    """
    verdict = evaluate_door_change(conn, changes, mode)
    door_map = {r["code"]: r["door"] for r in conn.execute("SELECT code, door FROM departments").fetchall()}
    new_door_of = {c.code: c.door for c in changes}
    resulting = {code: new_door_of.get(code, door) for code, door in door_map.items()}
    return verdict.unknown, verdict.duplicates, verdict.affected, resulting


# ---------------- 根路径 ----------------


@app.get("/", tags=["meta"])
def root():
    return {"service": "mailroom-delivery-api", "docs": "/docs", "status": "ok"}


# ---------------- 部门 / 门牌 ----------------


@app.post("/api/departments", response_model=DeptOut, status_code=status.HTTP_201_CREATED, tags=["departments"])
def register_department(payload: DeptRegister):
    """登记部门及其门牌（新部门；门牌全局唯一）。"""
    with db.transaction() as conn:
        exists = conn.execute(
            "SELECT 1 FROM departments WHERE code = ?", (payload.code,)
        ).fetchone()
        if exists:
            raise HTTPException(status.HTTP_409_CONFLICT, f"部门 {payload.code} 已登记，请走门牌整批变更接口")
        dup = conn.execute("SELECT code FROM departments WHERE door = ?", (payload.door,)).fetchone()
        if dup:
            raise HTTPException(status.HTTP_409_CONFLICT, f"门牌 {payload.door} 已被部门 {dup['code']} 使用")
        ts = db.now_iso()
        conn.execute(
            "INSERT INTO departments (code, name, door, updated_at) VALUES (?, ?, ?, ?)",
            (payload.code, payload.name, payload.door, ts),
        )
        row = conn.execute("SELECT * FROM departments WHERE code = ?", (payload.code,)).fetchone()
        return _row_to_dept(row)


@app.get("/api/departments", response_model=list[DeptOut], tags=["departments"])
def list_departments():
    conn = db.get_conn()
    try:
        rows = conn.execute("SELECT * FROM departments ORDER BY code").fetchall()
        return [_row_to_dept(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/departments/door-changes/preview", response_model=DoorChangePreview, tags=["departments"])
def preview_door_change(payload: DoorChangeRequest):
    """预览整批改址：在同一数据快照上判定未知部门、改后重号、受影响未签收单与能否办理。

    hold（默认）下只要存在受影响待签单，结论即为 ``decision=hold`` /
    ``decision_text="暂缓"`` / ``can_apply=false``；预览本身不写库。
    """
    with db.read_transaction() as conn:
        verdict = evaluate_door_change(conn, payload.changes, payload.mode)
        return DoorChangePreview(
            mode=payload.mode,
            decision=verdict.decision,  # type: ignore[arg-type]
            decision_text=verdict.decision_text,
            message=verdict.message,
            snapshot_at=verdict.snapshot_at,
            duplicates_after=verdict.duplicates,
            unknown_departments=verdict.unknown,
            affected_active_deliveries=verdict.affected,
            can_apply=verdict.can_apply,
        )


@app.post("/api/departments/door-changes", response_model=DoorChangeResult, tags=["departments"])
def apply_door_change(payload: DoorChangeRequest):
    """整批改址。

    所有判定与写入都在同一个 ``BEGIN IMMEDIATE`` 事务内按同一时点完成：
    - 未知部门 -> 404；改后重号 -> 409：整批退回，不写任何数据；
    - hold 且存在受影响待签单 -> 409「暂缓」，响应列出提交时点的最新名单，
      门牌与投递单原状保留（事务内未做任何写入即结束）；
    - 其余情况执行改址；force 还会撤销受影响的待签单（记原因），凭原袋号重开。

    预览之后、提交之前新入账且仍待签的受影响单，会在本事务的判定中被抓到并挡住本批。
    """
    with db.transaction() as conn:
        verdict = evaluate_door_change(conn, payload.changes, payload.mode)

        if verdict.unknown:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"以下部门未登记，整批退回：{', '.join(verdict.unknown)}",
            )
        if verdict.duplicates:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"改址后出现重号门牌 {verdict.duplicates}，整批退回，未做任何修改",
            )
        if verdict.decision == "hold":
            # 整批暂缓：此刻尚未执行任何 UPDATE，with 退出时 commit 空事务，原状保留。
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail={
                    "message": verdict.message,
                    "decision": "hold",
                    "decision_text": "暂缓",
                    "mode": "hold",
                    "snapshot_at": verdict.snapshot_at,
                    "affected_active_deliveries": [a.model_dump() for a in verdict.affected],
                },
            )

        affected = verdict.affected
        cancelled_nos: list[str] = []
        ts = db.now_iso()
        for a in affected:
            new_door = next(c.door for c in payload.changes if c.code == a.dept_code)
            cur = conn.execute(
                """UPDATE deliveries
                   SET status = 'cancelled', cancelled_at = ?,
                       cancel_reason = ?
                 WHERE tracking_no = ? AND status = 'active'""",
                (
                    ts,
                    f"部门 {a.dept_code} 门牌由 {a.door_on_slip} 变更为 {new_door}，旧单撤销，请凭原袋号 {a.bag_no} 重开",
                    a.tracking_no,
                ),
            )
            # 判定与更新在同一写事务快照内；若行数不为 1，说明状态已被并发改动，整批回滚。
            if cur.rowcount != 1:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"投递单 {a.tracking_no} 的状态在判定后发生变化，请重新预览后再提交",
                )
            cancelled_nos.append(a.tracking_no)

        for c in payload.changes:
            conn.execute(
                "UPDATE departments SET door = ?, updated_at = ? WHERE code = ?",
                (c.door, ts, c.code),
            )

        updated_rows = conn.execute(
            f"SELECT * FROM departments WHERE code IN ({','.join('?' for _ in payload.changes)}) ORDER BY code",
            [c.code for c in payload.changes],
        ).fetchall()

        note = (
            f"已改址 {len(payload.changes)} 个部门，撤销旧单 {len(cancelled_nos)} 张，可凭原袋号重开"
            if cancelled_nos
            else f"已改址 {len(payload.changes)} 个部门，无受影响未签收单"
        )
        return DoorChangeResult(
            applied=True,
            mode=payload.mode,
            updated_departments=[_row_to_dept(r) for r in updated_rows],
            cancelled_deliveries=cancelled_nos,
            note=note,
        )


# ---------------- 投递单 ----------------


@app.post("/api/deliveries", response_model=DeliveryOut, status_code=status.HTTP_201_CREATED, tags=["deliveries"])
def create_delivery(payload: DeliveryCreate):
    """凭袋号和收件部门开单，单上快照部门当前门牌。"""
    with db.transaction() as conn:
        dept = conn.execute("SELECT * FROM departments WHERE code = ?", (payload.dept_code,)).fetchone()
        if not dept:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"收件部门 {payload.dept_code} 未登记")

        active = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE bag_no = ? AND status = 'active'",
            (payload.bag_no,),
        ).fetchone()
        if active:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"袋号 {payload.bag_no} 已有未签收投递单 {active['tracking_no']}，不能重复开单",
            )
        signed = conn.execute(
            "SELECT tracking_no FROM deliveries WHERE bag_no = ? AND status = 'signed'",
            (payload.bag_no,),
        ).fetchone()
        if signed:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"袋号 {payload.bag_no} 已签收（投递单 {signed['tracking_no']}），每袋只签收一次",
            )

        ts = db.now_iso()
        tracking_no = _gen_no("DN")
        cur = conn.execute(
            """INSERT INTO deliveries (tracking_no, bag_no, dept_code, door_on_slip, status, created_at)
               VALUES (?, ?, ?, ?, 'active', ?)""",
            (tracking_no, payload.bag_no, payload.dept_code, dept["door"], ts),
        )
        new_id = cur.lastrowid
        # 关联“上一张”被撤销且尚未挂接新单的历史单，便于追溯完整撤销链
        # （只挂 superseded_by IS NULL 的撤销单，避免多代重开时改写更早的链节）。
        conn.execute(
            "UPDATE deliveries SET superseded_by = ? "
            "WHERE bag_no = ? AND status = 'cancelled' AND superseded_by IS NULL",
            (new_id, payload.bag_no),
        )
        row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (new_id,)).fetchone()
        return _row_to_delivery(conn, row)


@app.get("/api/deliveries", response_model=list[DeliveryOut], tags=["deliveries"])
def list_deliveries(
    status_filter: Optional[str] = Query(None, alias="status"),
    dept_code: Optional[str] = None,
):
    sql = "SELECT * FROM deliveries WHERE 1=1"
    params: list = []
    if status_filter:
        if status_filter not in ("active", "signed", "cancelled"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "status 只能是 active/signed/cancelled")
        sql += " AND status = ?"
        params.append(status_filter)
    if dept_code:
        sql += " AND dept_code = ?"
        params.append(dept_code)
    sql += " ORDER BY id"
    conn = db.get_conn()
    try:
        return [_row_to_delivery(conn, r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


@app.get("/api/deliveries/{tracking_no}", response_model=DeliveryOut, tags=["deliveries"])
def get_delivery(tracking_no: str):
    conn = db.get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE tracking_no = ?", (tracking_no,)
        ).fetchone()
        if not row:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"投递单 {tracking_no} 不存在")
        return _row_to_delivery(conn, row)
    finally:
        conn.close()


@app.get("/api/bags/{bag_no}", tags=["deliveries"])
def get_bag_history(bag_no: str):
    """一个袋号的全部投递单（含撤销历史）及最新回执。"""
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM deliveries WHERE bag_no = ? ORDER BY id", (bag_no,)
        ).fetchall()
        if not rows:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"袋号 {bag_no} 没有任何投递单")
        receipt = conn.execute(
            "SELECT r.*, d.tracking_no FROM receipts r JOIN deliveries d ON d.id = r.delivery_id "
            "WHERE r.bag_no = ? ORDER BY r.id DESC LIMIT 1",
            (bag_no,),
        ).fetchone()
        return {
            "bag_no": bag_no,
            "deliveries": [_row_to_delivery(conn, r).model_dump() for r in rows],
            "latest_receipt": _row_to_receipt(receipt).model_dump() if receipt else None,
        }
    finally:
        conn.close()


# ---------------- 签收 / 回执 ----------------


@app.post("/api/deliveries/sign", response_model=SignResponse, tags=["signing"])
def sign_delivery(payload: SignRequest):
    """投递员报单号和实到门牌签收；已签单重报返回原回执（幂等）。"""
    with db.transaction() as conn:
        d = conn.execute(
            "SELECT * FROM deliveries WHERE tracking_no = ?", (payload.tracking_no,)
        ).fetchone()
        if not d:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"投递单 {payload.tracking_no} 不存在")

        if d["status"] == "cancelled":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"投递单 {payload.tracking_no} 已撤销，不能签收；请凭原袋号 {d['bag_no']} 重开新单",
            )

        if d["status"] == "signed":
            r = conn.execute(
                "SELECT r.*, dl.tracking_no FROM receipts r JOIN deliveries dl ON dl.id = r.delivery_id "
                "WHERE r.delivery_id = ?",
                (d["id"],),
            ).fetchone()
            return SignResponse(result="already_signed", receipt=_row_to_receipt(r))

        # active：核对实到门牌与单上门牌
        if payload.actual_door != d["door_on_slip"]:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"实到门牌 {payload.actual_door} 与投递单门牌 {d['door_on_slip']} 不一致，拒绝签收",
            )

        ts = db.now_iso()
        receipt_no = _gen_no("RC")
        cur = conn.execute(
            """INSERT INTO receipts
               (receipt_no, delivery_id, bag_no, dept_code, door_on_slip, actual_door, signed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                receipt_no,
                d["id"],
                d["bag_no"],
                d["dept_code"],
                d["door_on_slip"],
                payload.actual_door,
                ts,
            ),
        )
        conn.execute(
            "UPDATE deliveries SET status = 'signed', signed_at = ? WHERE id = ?",
            (ts, d["id"]),
        )
        r = conn.execute(
            "SELECT r.*, dl.tracking_no FROM receipts r JOIN deliveries dl ON dl.id = r.delivery_id "
            "WHERE r.id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return SignResponse(result="signed", receipt=_row_to_receipt(r))


@app.get("/api/receipts/{receipt_no}", response_model=ReceiptOut, tags=["signing"])
def get_receipt(receipt_no: str):
    conn = db.get_conn()
    try:
        r = conn.execute(
            "SELECT r.*, d.tracking_no FROM receipts r JOIN deliveries d ON d.id = r.delivery_id "
            "WHERE r.receipt_no = ?",
            (receipt_no,),
        ).fetchone()
        if not r:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"回执 {receipt_no} 不存在")
        return _row_to_receipt(r)
    finally:
        conn.close()
