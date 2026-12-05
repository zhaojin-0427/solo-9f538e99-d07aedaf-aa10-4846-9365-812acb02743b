"""hold 改址修复的交错场景自测。

覆盖题目要求的完整时间线：
1. 预览在同一时点判定重号 / 受影响待签单 / 能否办理，有受影响单即“暂缓”；
2. 暂缓（初查）期间，门牌不变的部门照常开单、签收；
3. 受影响单签完一部分后，可按提交时重查的名单继续暂缓，也可重新预览后办理；
4. 预览之后先入账的新单若仍待签且门牌将变，提交时必须挡住整批；
5. 整批暂缓时门牌与投递单原状保留；
6. force 预览/执行语义保持不变。
"""
from __future__ import annotations

from conftest import (  # type: ignore
    doors_snapshot,
    open_delivery,
    preview_change,
    register_dept,
    sign_slip,
    submit_hold,
)


# ---------- 预览：同一时点结论 ----------


def test_preview_hold_verdict_when_affected_active(client):
    register_dept(client, "PHY", "A101")
    register_dept(client, "CHEM", "A102")
    slip = open_delivery(client, "BAG-PREVIEW-1", "PHY")

    r = preview_change(client, [{"code": "PHY", "door": "B201"}, {"code": "CHEM", "door": "B202"}])
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["mode"] == "hold"
    assert p["decision"] == "hold"
    assert p["decision_text"] == "暂缓"
    assert p["can_apply"] is False
    assert p["snapshot_at"]
    assert [a["tracking_no"] for a in p["affected_active_deliveries"]] == [slip["tracking_no"]]
    assert p["duplicates_after"] == []
    assert p["unknown_departments"] == []
    assert "暂缓" in p["message"]

    # 只改没有待签单的 CHEM：同一快照下结论为可办理
    r = preview_change(client, [{"code": "CHEM", "door": "C303"}])
    assert r.status_code == 200
    p2 = r.json()
    assert p2["decision"] == "ready"
    assert p2["decision_text"] == "可办理"
    assert p2["can_apply"] is True
    assert p2["affected_active_deliveries"] == []


def test_preview_reject_verdicts_and_lists_all_findings_at_once(client):
    register_dept(client, "PHY", "A101")
    register_dept(client, "CHEM", "A102")
    slip = open_delivery(client, "BAG-DUP-1", "PHY")

    # 改后重号，同时 PHY 还有受影响待签单：预览一次返回全部事实，结论为整批退回
    r = preview_change(client, [{"code": "PHY", "door": "X1"}, {"code": "CHEM", "door": "X1"}])
    assert r.status_code == 200
    p = r.json()
    assert p["decision"] == "reject"
    assert p["decision_text"] == "整批退回"
    assert p["can_apply"] is False
    assert p["duplicates_after"] == ["X1"]
    assert [a["tracking_no"] for a in p["affected_active_deliveries"]] == [slip["tracking_no"]]

    # 未知部门同样是退回结论
    r = preview_change(client, [{"code": "PHY", "door": "Y1"}, {"code": "GHOST", "door": "Y2"}])
    p = r.json()
    assert p["decision"] == "reject"
    assert p["unknown_departments"] == ["GHOST"]
    assert p["can_apply"] is False

    # changes 内部门编码重复 -> 400
    r = preview_change(client, [{"code": "PHY", "door": "Y1"}, {"code": "PHY", "door": "Y2"}])
    assert r.status_code == 400


def test_preview_force_mode_still_reports_affected_but_ready(client):
    register_dept(client, "PHY", "A101")
    slip = open_delivery(client, "BAG-FORCE-PRE", "PHY")

    r = preview_change(client, [{"code": "PHY", "door": "B201"}], mode="force")
    assert r.status_code == 200
    p = r.json()
    assert p["mode"] == "force"
    assert p["decision"] == "ready"
    assert p["can_apply"] is True
    assert [a["tracking_no"] for a in p["affected_active_deliveries"]] == [slip["tracking_no"]]


# ---------- 交错 1：暂缓期间，门牌不变的部门照常开单/签收；受影响旧单也可签 ----------


def test_defer_window_unchanged_dept_keeps_operating_then_requery_apply(client):
    register_dept(client, "PHY", "A101")  # 本批要改成 B201
    register_dept(client, "LIB", "L100")  # 不在批次里，门牌不变

    phy_old = open_delivery(client, "BAG-WIN-PHY", "PHY")
    lib_1 = open_delivery(client, "BAG-WIN-LIB1", "LIB")

    # 先预览：明确暂缓
    r = preview_change(client, [{"code": "PHY", "door": "B201"}])
    assert r.json()["decision"] == "hold"

    # 正式提交 hold：409 暂缓，返回提交时点名单，库不变
    r = submit_hold(client, [{"code": "PHY", "door": "B201"}])
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["decision"] == "hold" and detail["decision_text"] == "暂缓"
    assert [a["tracking_no"] for a in detail["affected_active_deliveries"]] == [phy_old["tracking_no"]]
    assert doors_snapshot(client) == {"PHY": "A101", "LIB": "L100"}
    assert client.get(f"/api/deliveries/{phy_old['tracking_no']}").json()["status"] == "active"
    assert client.get(f"/api/deliveries/{lib_1['tracking_no']}").json()["status"] == "active"

    # 初查/暂缓期间：门牌不变的 LIB 继续开单
    lib_2 = open_delivery(client, "BAG-WIN-LIB2", "LIB")
    assert lib_2["door_on_slip"] == "L100"

    # LIB 两张单按原门牌正常签收
    for slip in (lib_1, lib_2):
        r = sign_slip(client, slip["tracking_no"], "L100")
        assert r.status_code == 200, r.text
        assert r.json()["result"] == "signed"

    # 被挡住的 PHY 旧单此时也按原门牌签完
    r = sign_slip(client, phy_old["tracking_no"], "A101")
    assert r.status_code == 200, r.text
    assert r.json()["result"] == "signed"

    # 重查（重新预览）：名单清空 -> 可办理
    r = preview_change(client, [{"code": "PHY", "door": "B201"}])
    p = r.json()
    assert p["decision"] == "ready" and p["can_apply"] is True
    assert p["affected_active_deliveries"] == []

    # 再提交 hold：顺利改址，且没有需要撤销的单（受影响单都已签收，永不撤销）
    r = submit_hold(client, [{"code": "PHY", "door": "B201"}])
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["applied"] is True and result["cancelled_deliveries"] == []
    assert doors_snapshot(client) == {"PHY": "B201", "LIB": "L100"}

    # 已签的 PHY 旧单改址后重报：幂等返回原回执，回执门牌仍是 A101
    r = sign_slip(client, phy_old["tracking_no"], "A101")
    assert r.status_code == 200
    body = r.json()
    assert body["result"] == "already_signed"
    assert body["receipt"]["door_on_slip"] == "A101"

    # LIB 袋历史与回执完好
    hist = client.get("/api/bags/BAG-WIN-LIB2").json()
    assert [d["status"] for d in hist["deliveries"]] == ["signed"]
    assert hist["latest_receipt"]["actual_door"] == "L100"


# ---------- 交错 2：签掉一部分 -> 按提交时最新名单再暂缓 -> 签完 -> 重查办理 ----------


def test_partial_sign_then_resubmit_defers_with_fresh_list(client):
    register_dept(client, "MATH", "M100")  # -> M200
    m1 = open_delivery(client, "BAG-MATH-1", "MATH")
    m2 = open_delivery(client, "BAG-MATH-2", "MATH")

    r = preview_change(client, [{"code": "MATH", "door": "M200"}])
    assert {a["tracking_no"] for a in r.json()["affected_active_deliveries"]} == {
        m1["tracking_no"],
        m2["tracking_no"],
    }

    # 先签掉第一张
    assert sign_slip(client, m1["tracking_no"], "M100").status_code == 200

    # 不重新预览，直接按同一变更提交 hold：服务端按提交时点重查，只剩 m2 挡住 -> 再暂缓
    r = submit_hold(client, [{"code": "MATH", "door": "M200"}])
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert [a["tracking_no"] for a in detail["affected_active_deliveries"]] == [m2["tracking_no"]]
    assert doors_snapshot(client) == {"MATH": "M100"}
    assert client.get(f"/api/deliveries/{m1['tracking_no']}").json()["status"] == "signed"
    assert client.get(f"/api/deliveries/{m2['tracking_no']}").json()["status"] == "active"

    # 剩下的 m2 签完
    assert sign_slip(client, m2["tracking_no"], "M100").status_code == 200

    # 重查后办理
    assert preview_change(client, [{"code": "MATH", "door": "M200"}]).json()["can_apply"] is True
    r = submit_hold(client, [{"code": "MATH", "door": "M200"}])
    assert r.status_code == 200, r.text
    assert r.json()["cancelled_deliveries"] == []
    assert doors_snapshot(client) == {"MATH": "M200"}


# ---------- 交错 3：预览时无遮挡，预览后先入账的新单挡住提交 ----------


def test_new_active_slip_entered_after_preview_blocks_submit(client):
    register_dept(client, "CS", "C100")  # -> C200

    # 预览时还没有任何单：结论可办理
    r = preview_change(client, [{"code": "CS", "door": "C200"}])
    assert r.json()["can_apply"] is True

    # “先入账”的新单：开在预览之后、提交之前，快照旧门牌且仍待签
    new_slip = open_delivery(client, "BAG-CS-NEW", "CS")
    assert new_slip["door_on_slip"] == "C100" and new_slip["status"] == "active"

    # 提交 hold：提交时点重查必须抓到这张新单并挡住整批
    r = submit_hold(client, [{"code": "CS", "door": "C200"}])
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert [a["tracking_no"] for a in detail["affected_active_deliveries"]] == [new_slip["tracking_no"]]
    # 整批暂缓：门牌不变、新单仍 active
    assert doors_snapshot(client) == {"CS": "C100"}
    assert client.get(f"/api/deliveries/{new_slip['tracking_no']}").json()["status"] == "active"

    # 再次预览同样显示暂缓
    r = preview_change(client, [{"code": "CS", "door": "C200"}])
    p = r.json()
    assert p["decision"] == "hold" and p["can_apply"] is False
    assert [a["tracking_no"] for a in p["affected_active_deliveries"]] == [new_slip["tracking_no"]]

    # 新单按原门牌签完，重查后 hold 办理成功，且不撤销任何单
    assert sign_slip(client, new_slip["tracking_no"], "C100").status_code == 200
    r = submit_hold(client, [{"code": "CS", "door": "C200"}])
    assert r.status_code == 200, r.text
    assert r.json()["cancelled_deliveries"] == []
    assert doors_snapshot(client) == {"CS": "C200"}


# ---------- 整批暂缓：多部门同时受影响时全部原状保留 ----------


def test_whole_batch_defer_with_multiple_affected_preserves_everything(client):
    register_dept(client, "P", "P1")
    register_dept(client, "Q", "Q1")
    p_slip = open_delivery(client, "BAG-BATCH-P", "P")
    q_slip = open_delivery(client, "BAG-BATCH-Q", "Q")

    changes = [{"code": "P", "door": "P2"}, {"code": "Q", "door": "Q2"}]
    r = submit_hold(client, changes)
    assert r.status_code == 409
    blocked = {a["tracking_no"] for a in r.json()["detail"]["affected_active_deliveries"]}
    assert blocked == {p_slip["tracking_no"], q_slip["tracking_no"]}

    assert doors_snapshot(client) == {"P": "P1", "Q": "Q1"}
    for sn in (p_slip["tracking_no"], q_slip["tracking_no"]):
        assert client.get(f"/api/deliveries/{sn}").json()["status"] == "active"

    # 两张单都能按旧门牌签收
    assert sign_slip(client, p_slip["tracking_no"], "P1").status_code == 200
    assert sign_slip(client, q_slip["tracking_no"], "Q1").status_code == 200

    # 重查后整批办理
    r = submit_hold(client, changes)
    assert r.status_code == 200, r.text
    assert r.json()["cancelled_deliveries"] == []
    assert doors_snapshot(client) == {"P": "P2", "Q": "Q2"}


# ---------- 并发交错的服务级补充：开单与 hold 提交串行化后不丢判定 ----------


def test_hold_submit_and_concurrent_create_are_serialized(client):
    """顺序模拟两种交错次序，结果都必须线性一致：

    次序 A：新单先入账 -> hold 被新单挡住（见 test_new_active...）。
    次序 B：hold 先判定无遮挡并改址提交 -> 之后开单快照新门牌，不应出现
    “门牌已变但单上仍是旧门牌的 active 单”。
    """
    register_dept(client, "RACE", "R1")

    # B 次序：先提交成功
    r = submit_hold(client, [{"code": "RACE", "door": "R2"}])
    assert r.status_code == 200, r.text
    assert doors_snapshot(client) == {"RACE": "R2"}

    # 改址完成后新开的单必须快照新门牌，按新门牌可签
    slip = open_delivery(client, "BAG-RACE-AFTER", "RACE")
    assert slip["door_on_slip"] == "R2"
    assert sign_slip(client, slip["tracking_no"], "R2").status_code == 200
