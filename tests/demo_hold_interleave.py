"""真实 HTTP 交错演示：预览先判“暂缓”，再演开单/签收与改址交错。

对应题目时间线：
  1. 预览在同一时点判定重号 / 受影响待签单 / 能否办理，有受影响单即“暂缓”；
  2. 暂缓期间，门牌不变的部门照常开单、签收；
  3. 受影响单签掉一部分后，提交 hold 按提交时点的最新名单继续暂缓；
     全部签完后重新预览即可办理；
  4. 预览之后先入账的新单若仍待签且门牌将变，提交时挡住整批；
  5. 整批暂缓时门牌与投递单原状保留；重号整批退回；force 链路仍可用。

用法（先 `docker compose up --build` 或启动 uvicorn）：
  python tests/demo_hold_interleave.py
  MAILROOM_DEMO_BASE=http://localhost:8000 python tests/demo_hold_interleave.py

所有部门/袋号带运行后缀，可对同一个 SQLite 命名卷重复运行。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("MAILROOM_DEMO_BASE", "http://127.0.0.1:8000").rstrip("/")
RUN = time.strftime("%m%d%H%M%S") + f"-{os.getpid() % 10000:04d}"
ok = True


def call(method: str, path: str, body=None, expect=None):
    global ok
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )

    def _parse(raw: bytes, ctype: str):
        if "application/json" in (ctype or ""):
            return json.loads(raw or b"null")
        text = raw.decode("utf-8", errors="replace")
        try:  # 少数非 JSON 端点（如 /docs 的 HTML）不做断言解析
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return text

    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            code = r.status
            payload = _parse(r.read(), r.headers.get("Content-Type", ""))
    except urllib.error.HTTPError as e:
        code = e.code
        payload = _parse(e.read(), e.headers.get("Content-Type", ""))
    mark = "✓" if expect is None or code == expect else "✗"
    if expect is not None and code != expect:
        ok = False
    print(f"  {mark} {method} {path} -> {code}")
    return code, payload


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok
    print(f"    {'✓' if cond else '✗'} {name}" + ("" if cond else f"  <<< {detail}"))
    if not cond:
        ok = False


def dept_map() -> dict[str, str]:
    _, depts = call("GET", "/api/departments")
    return {d["code"]: d["door"] for d in depts}


def main() -> int:
    print(f"== 收发室 hold 改址交错演示  base={BASE}  run={RUN} ==")
    _, root = call("GET", "/", expect=200)
    check("服务根路径正常", root and root.get("status") == "ok", str(root))
    call("GET", "/docs", expect=200)  # Swagger UI 可打开（HTML）

    # ---------- 场景 1：预览即暂缓；暂缓期不变部门照常办；签完重查办理 ----------
    print("\n[场景1] 预览列出挡住本批的待签单 -> 结论“暂缓”；交错开单/签收后重查办理")
    p_code, p_old, p_new = f"P{RUN}", f"P1-{RUN}", f"P2-{RUN}"
    l_code, l_old = f"L{RUN}", f"L1-{RUN}"
    call("POST", "/api/departments", {"code": p_code, "name": "将换门牌部门", "door": p_old}, 201)
    call("POST", "/api/departments", {"code": l_code, "name": "门牌不变部门", "door": l_old}, 201)

    _, p1 = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-P1", "dept_code": p_code}, 201)
    _, l1 = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-L1", "dept_code": l_code}, 201)

    _, prev = call(
        "POST", "/api/departments/door-changes/preview",
        {"changes": [{"code": p_code, "door": p_new}], "mode": "hold"}, 200,
    )
    check("预览 can_apply=False（不再误报能改）", prev["can_apply"] is False, json.dumps(prev, ensure_ascii=False))
    check("预览 decision=hold / 文案=暂缓", prev["decision"] == "hold" and prev["decision_text"] == "暂缓",
          json.dumps(prev, ensure_ascii=False))
    check("预览名单就是那张受影响单",
          [a["tracking_no"] for a in prev["affected_active_deliveries"]] == [p1["tracking_no"]])
    check("三项判定带同一快照时点", bool(prev.get("snapshot_at")))

    code, defer = call(
        "POST", "/api/departments/door-changes",
        {"changes": [{"code": p_code, "door": p_new}], "mode": "hold"}, 409,
    )
    detail = defer.get("detail", {})
    check("提交 hold 返回 409 暂缓且带最新名单",
          isinstance(detail, dict) and detail.get("decision_text") == "暂缓"
          and [a["tracking_no"] for a in detail["affected_active_deliveries"]] == [p1["tracking_no"]],
          json.dumps(defer, ensure_ascii=False))
    dm = dept_map()
    check("整批暂缓：门牌全部原状", dm.get(p_code) == p_old and dm.get(l_code) == l_old, str(dm))

    # 交错：门牌不变的 LIB 再开一张单，两张都按原门牌签收
    _, l2 = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-L2", "dept_code": l_code}, 201)
    check("不变部门新单快照旧门牌", l2["door_on_slip"] == l_old)
    _, s1 = call("POST", "/api/deliveries/sign",
                 {"tracking_no": l1["tracking_no"], "actual_door": l_old}, 200)
    check("不变部门待签单签收成功", s1["result"] == "signed", str(s1))
    _, s2 = call("POST", "/api/deliveries/sign",
                 {"tracking_no": l2["tracking_no"], "actual_door": l_old}, 200)
    check("不变部门交错新开单也签收成功", s2["result"] == "signed", str(s2))
    # 被挡的 PHY 旧单在暂缓期按原门牌签完
    _, sp1 = call("POST", "/api/deliveries/sign",
                  {"tracking_no": p1["tracking_no"], "actual_door": p_old}, 200)
    check("受影响旧单暂缓期按原门牌签收成功", sp1["result"] == "signed", str(sp1))

    _, prev2 = call(
        "POST", "/api/departments/door-changes/preview",
        {"changes": [{"code": p_code, "door": p_new}], "mode": "hold"}, 200,
    )
    check("重查后名单清空 -> 可办理", prev2["can_apply"] is True and prev2["decision"] == "ready",
          json.dumps(prev2, ensure_ascii=False))
    _, applied = call(
        "POST", "/api/departments/door-changes",
        {"changes": [{"code": p_code, "door": p_new}], "mode": "hold"}, 200,
    )
    check("重查后 hold 提交改址成功且无撤单",
          applied["applied"] is True and applied["cancelled_deliveries"] == [], str(applied))
    dm = dept_map()
    check("目标部门已是新门牌、不变部门仍是旧门牌",
          dm.get(p_code) == p_new and dm.get(l_code) == l_old, str(dm))
    _, again = call("POST", "/api/deliveries/sign",
                    {"tracking_no": p1["tracking_no"], "actual_door": p_old}, 200)
    check("改址后已签旧单重报幂等返回原回执",
          again["result"] == "already_signed"
          and again["receipt"]["receipt_no"] == sp1["receipt"]["receipt_no"], str(again))

    # ---------- 场景 2：签掉一部分 -> 按提交时最新名单再暂缓 -> 签完 -> 重查办理 ----------
    print("\n[场景2] 两张受影响单签掉一张后直接再提交：按最新名单只剩一张并继续暂缓")
    m_code, m_old, m_new = f"M{RUN}", f"M1-{RUN}", f"M2-{RUN}"
    call("POST", "/api/departments", {"code": m_code, "name": "数学系", "door": m_old}, 201)
    _, m1 = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-M1", "dept_code": m_code}, 201)
    _, m2 = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-M2", "dept_code": m_code}, 201)
    call("POST", "/api/deliveries/sign", {"tracking_no": m1["tracking_no"], "actual_door": m_old}, 200)
    _, defer2 = call(
        "POST", "/api/departments/door-changes",
        {"changes": [{"code": m_code, "door": m_new}], "mode": "hold"}, 409,
    )
    fresh = [a["tracking_no"] for a in defer2["detail"]["affected_active_deliveries"]]
    check("再次暂缓名单只含仍待签的 m2", fresh == [m2["tracking_no"]], str(fresh))
    check("暂缓后门牌未变", dept_map().get(m_code) == m_old)
    call("POST", "/api/deliveries/sign", {"tracking_no": m2["tracking_no"], "actual_door": m_old}, 200)
    call("POST", "/api/departments/door-changes/preview",
         {"changes": [{"code": m_code, "door": m_new}]}, 200)
    _, ok_apply = call(
        "POST", "/api/departments/door-changes",
        {"changes": [{"code": m_code, "door": m_new}], "mode": "hold"}, 200,
    )
    check("全部签完重查后办理成功", ok_apply["cancelled_deliveries"] == []
          and dept_map().get(m_code) == m_new, str(ok_apply))

    # ---------- 场景 3：预览干净 -> 先入账的新单挡住提交 ----------
    print("\n[场景3] 预览后新入账的待签单（门牌将变）必须挡住本批")
    n_code, n_old, n_new = f"N{RUN}", f"N1-{RUN}", f"N2-{RUN}"
    call("POST", "/api/departments", {"code": n_code, "name": "计算机系", "door": n_old}, 201)
    _, clean = call("POST", "/api/departments/door-changes/preview",
                    {"changes": [{"code": n_code, "door": n_new}]}, 200)
    check("开单前预览可办理", clean["can_apply"] is True)
    _, nn = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-N-NEW", "dept_code": n_code}, 201)
    check("新单快照旧门牌且待签", nn["door_on_slip"] == n_old and nn["status"] == "active")
    _, defer3 = call(
        "POST", "/api/departments/door-changes",
        {"changes": [{"code": n_code, "door": n_new}], "mode": "hold"}, 409,
    )
    blocked = [a["tracking_no"] for a in defer3["detail"]["affected_active_deliveries"]]
    check("提交被新单挡住且名单为该新单", blocked == [nn["tracking_no"]], str(blocked))
    check("挡批后门牌仍是旧门牌", dept_map().get(n_code) == n_old)
    _, nn_now = call("GET", f"/api/deliveries/{nn['tracking_no']}")
    check("挡批后新单仍为 active（原状保留）", nn_now["status"] == "active", str(nn_now))
    call("POST", "/api/deliveries/sign", {"tracking_no": nn["tracking_no"], "actual_door": n_old}, 200)
    _, n_apply = call(
        "POST", "/api/departments/door-changes",
        {"changes": [{"code": n_code, "door": n_new}], "mode": "hold"}, 200,
    )
    check("新单签完后提交成功", n_apply["applied"] is True and dept_map().get(n_code) == n_new, str(n_apply))

    # ---------- 场景 4：重号 + 受影响单同一快照判定，整批退回 ----------
    print("\n[场景4] 改后重号（同时有受影响单）：重号优先，整批退回且一切不变")
    s_code, t_code = f"S{RUN}", f"T{RUN}"
    s_door, t_door, dup_door = f"S1-{RUN}", f"T1-{RUN}", f"DUP-{RUN}"
    call("POST", "/api/departments", {"code": s_code, "name": "生物系", "door": s_door}, 201)
    call("POST", "/api/departments", {"code": t_code, "name": "化学系", "door": t_door}, 201)
    _, s1_slip = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-S1", "dept_code": s_code}, 201)
    _, dup_prev = call(
        "POST", "/api/departments/door-changes/preview",
        {"changes": [{"code": s_code, "door": dup_door}, {"code": t_code, "door": dup_door}]}, 200,
    )
    check("预览结论 reject/整批退回", dup_prev["decision"] == "reject" and dup_prev["can_apply"] is False,
          json.dumps(dup_prev, ensure_ascii=False))
    check("重号名单与受影响单同时列出",
          dup_prev["duplicates_after"] == [dup_door]
          and [a["tracking_no"] for a in dup_prev["affected_active_deliveries"]] == [s1_slip["tracking_no"]])
    code, dup_err = call(
        "POST", "/api/departments/door-changes",
        {"changes": [{"code": s_code, "door": dup_door}, {"code": t_code, "door": dup_door}], "mode": "hold"}, 409,
    )
    check("提交重号返回 409 且提示重号", "重号" in json.dumps(dup_err, ensure_ascii=False), str(dup_err))
    dm = dept_map()
    check("重号退回后门牌不变、待签单仍 active",
          dm.get(s_code) == s_door and dm.get(t_code) == t_door
          and call("GET", f"/api/deliveries/{s1_slip['tracking_no']}")[1]["status"] == "active")

    # ---------- 场景 5：force 链路（撤单 -> 原袋重开 -> 新门牌签收） ----------
    print("\n[场景5] force 模式：立即改址、撤销受影响单、凭原袋号按新门牌重开签收")
    f_code, f_old, f_new = f"F{RUN}", f"F1-{RUN}", f"F2-{RUN}"
    call("POST", "/api/departments", {"code": f_code, "name": "物理系", "door": f_old}, 201)
    _, f_old_slip = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-F", "dept_code": f_code}, 201)
    _, fprev = call("POST", "/api/departments/door-changes/preview",
                    {"changes": [{"code": f_code, "door": f_new}], "mode": "force"}, 200)
    check("force 预览 ready 且仍列出受影响单",
          fprev["decision"] == "ready" and fprev["can_apply"] is True
          and [a["tracking_no"] for a in fprev["affected_active_deliveries"]] == [f_old_slip["tracking_no"]])
    _, fres = call("POST", "/api/departments/door-changes",
                   {"changes": [{"code": f_code, "door": f_new}], "mode": "force"}, 200)
    check("force 撤销旧单并改址", fres["cancelled_deliveries"] == [f_old_slip["tracking_no"]], str(fres))
    call("POST", "/api/deliveries/sign",
         {"tracking_no": f_old_slip["tracking_no"], "actual_door": f_old}, 409)
    _, fnew = call("POST", "/api/deliveries", {"bag_no": f"BAG-{RUN}-F", "dept_code": f_code}, 201)
    check("凭原袋号重开快照新门牌", fnew["door_on_slip"] == f_new)
    _, fsigned = call("POST", "/api/deliveries/sign",
                      {"tracking_no": fnew["tracking_no"], "actual_door": f_new}, 200)
    check("新单按新门牌签收", fsigned["result"] == "signed")

    print("\n" + ("全部演示断言通过 ✓" if ok else "存在失败断言 ✗"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
