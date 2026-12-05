# 院系收发室投递 API（FastAPI + SQLite）

院系换办公室期间，收发室持续投递文件袋。本服务用 SQLite 记录**门牌、投递单、回执**，
支持部门门牌登记、凭袋号开单、投递员核门牌签收、门牌整批互换（重号整批退回、改址撤单重开）。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在线演示（Swagger UI）
```

SQLite 数据持久化在命名卷 `mailroom-data`（容器内 `/data/mailroom.db`）。

本地无 Docker 时：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 数据模型

| 表 | 关键字段 | 约束 |
|---|---|---|
| `departments` | code、name、door、updated_at | 部门 code 唯一；门牌应用层保证全局唯一 |
| `deliveries` | tracking_no、bag_no、dept_code、**door_on_slip（开单时门牌快照）**、status | 单号唯一；部分唯一索引保证每袋至多一张 `active` 单、至多一张 `signed` 单 |
| `receipts` | receipt_no、delivery_id、door_on_slip、actual_door、signed_at | 回执号唯一，外键关联投递单 |

投递单状态：`active`（待签收）→ `signed`（已签收）/ `cancelled`（改址撤销）。

## 业务规则与对应接口

1. **登记部门门牌**：`POST /api/departments`，门牌重复返回 409。
2. **凭袋号+收件部门开单**：`POST /api/deliveries`，单上快照部门当前门牌；
   同袋已有未签收单或已签收单均拒绝（409，每袋只签收一次）。
3. **核门牌签收**：`POST /api/deliveries/sign`，报单号+实到门牌，
   与单上门牌不一致拒绝签收；一致则置 `signed` 并出具回执。
   已签收单重报**幂等返回原回执**（`result=already_signed`），改址后重报也给原回执。
4. **门牌整批互换**：
   - `POST /api/departments/door-changes/preview` 先预览：在**同一个只读快照事务**里同时判定
     改后是否重号、哪些未签收单受影响、以及能否办理，返回 `decision`
     （`ready` 可办理 / `hold` 暂缓 / `reject` 整批退回）、`decision_text`（中文展示）、
     `message`、`snapshot_at` 与 `can_apply`。
     **hold（默认）下只要存在“门牌将变且仍待签收”的单，`can_apply=false` 且显示“暂缓”**；
     重号/未知部门优先判定为 `reject`。`mode=force` 的预览则把受影响单作为将撤销清单列出，
     结论仍为 `ready`。
   - `POST /api/departments/door-changes` 执行，整个过程在一个 `BEGIN IMMEDIATE` 事务里，
     并在**提交时点重新按同一时点判定**（预览与提交之间的开单/签收交错不会被漏判）：
     - 改后出现重号 / 存在未登记部门 → **整批退回**，不写任何数据（409/404）。
     - `mode=hold`：存在“门牌将变且未签收”的单 → **整批暂缓（409）**，响应
       `detail.decision="hold"`、`detail.decision_text="暂缓"` 与**提交时点的最新名单**；
       门牌和投递单原状保留，旧单仍可按原门牌签收。预览后新入账且仍待签的受影响单
       同样会挡住本批。
     - 暂缓（初查）期间，**门牌不在批次里的部门照常开单、签收**；受影响单若在此期间签完，
       可直接再次提交 hold（按最新名单要么继续暂缓、要么办理），也可重新预览确认名单清空后办理。
     - `mode=force`：立即改址并撤销受影响的未签收单（记撤销原因），投递员**凭原袋号重开**，
       新单快照新门牌；旧撤销单签收返回 409。
   - 门牌不在变更批次里的部门，其投递单不受影响、照常签收；已签收单永不撤销。
   - 多代“撤销→重开”的 `superseded_by` 只挂接尚未链过的上一张撤销单，撤销链不被改写。
5. **追溯**：`GET /api/bags/{bag_no}` 查一个袋号的全部投递单（含撤销链 `superseded_by`）和最新回执。

## 修复与自测（预览/开单/签收交错）

本次修复的核心缺陷：旧版预览的 `can_apply` 只看“未知部门 + 改后重号”，
即使 `affected_active_deliveries` 已列出挡住本批的待签单仍返回 `can_apply=true`，
且部门表与投递表的读取不在同一快照内。修复后三项判定共享同一时点，
有受影响待签单即明确返回“暂缓”；提交端在写事务内重查，覆盖预览后的交错变化。

```bash
pip install -r requirements.txt httpx pytest
pytest tests/ -q          # 17 个端到端用例（TestClient）：
                           #   tests/test_api.py 9 个原有用例（含修正后的预览断言）
                           #   tests/test_hold_interleave.py 8 个交错/暂缓/新单挡批用例
python tests/smoke_http.py          # 需先起 uvicorn，真实 HTTP 全流程冒烟
python tests/demo_hold_interleave.py  # 真实 HTTP 五幕交错演示（部门/袋号带后缀，可重复跑）
```

`tests/demo_hold_interleave.py` 覆盖：预览即暂缓 → 暂缓期不变部门交错开单签收、
受影响旧单签完重查办理；签掉一部分后按提交时最新名单再暂缓；预览后新入账单挡批；
重号+受影响单同快照整批退回；force 撤单重开链路。

## 目录

```
app/main.py        API 路由与业务规则（同一时点判定、hold 暂缓/force 撤单）
app/database.py    SQLite 连接、写事务/只读快照事务、建表/索引
app/schemas.py     Pydantic 模型（预览结论 decision/decision_text/…）
tests/test_api.py              原有 9 个端到端用例
tests/test_hold_interleave.py  hold 预览与开单/签收交错的 8 个用例
tests/conftest.py              临时 SQLite 测试夹具与辅助函数
tests/smoke_http.py            真实 HTTP 全流程冒烟
tests/demo_hold_interleave.py  真实 HTTP 五幕交错演示脚本
Dockerfile / docker-compose.yml
```
