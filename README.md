# 运单服务数据库上线演练 API（Waybill DB Cutover Rehearsal）

给定 SQLite 建表/样本 SQL、至多 5 条迁移语句，以及新旧两版应用的 SQL 探针与预期结果，
枚举所有可能的上线动作顺序，在**每个检查点实跑当时所有在线版本的探针**，
只有全部探针结果匹配预期才算通过；输出可上线顺序，或给出每个候选的具体阻塞步骤与原因。

## 1. 接口

### `POST /api/v1/rehearse`

请求体：

| 字段 | 说明 |
| --- | --- |
| `init_sql` | SQLite 建表 + 样本数据 SQL，分号分隔，多条 |
| `migrations` | 迁移语句数组，**1~5 条**，每个元素必须恰好一条 SQL |
| `probes` | 探针数组，每条含 `name`、`version`（`old`/`new`）、`statements`、`expected_rows` |

探针规则：

- `statements` 可先写后查，**最后一条必须是 SELECT/WITH**；
- 同一检查点的每条探针都从该检查点**同一份数据快照的独立副本**试跑，
  探针的 INSERT/UPDATE/DELETE 不会落回演练工作库，探针之间互不污染；
- `expected_rows` 与实际结果按**无序多重集**比较（行顺序不敏感、重复行敏感，
  即同值行出现 N 次就要匹配 N 次；`null`、整数、字符串按 SQLite 原值比较）。

动作与顺序语义：

- 动作集合：`migrate:1..n`、`activate:new`（开始双跑）、`deactivate:old`（旧版下线）；
- 迁移必须保持输入的相对顺序；`activate:new` 必须早于 `deactivate:old`；
- 起点仅 `old` 在线；初始检查点与每个动作之后都执行在线版本探针；
- 每个候选顺序都从**同一份初始库**重新播放，沿途只保留迁移写入；
- n 条迁移时候选数 = (n+2)!/(n!·2)，n=5 时仅 21 个候选。

响应（节选）：`feasible`、`selected_order`、`winner.checkpoints`（含每条探针的期望/实际行）、
`blockers`（每个失败候选的 `blocked_at` 与 `block_reason`）。

### `GET /healthz`

健康检查，Docker Compose 的 healthcheck 也调用它。

## 2. SQL 准入（只收事务内可回滚的语句）

`app/sql_guard.py` 两层把关：

1. **静态白名单**：仅允许
   `CREATE TABLE`、`CREATE UNIQUE INDEX`、`ALTER TABLE`、`DROP TABLE`、
   `INSERT`、`UPDATE`、`DELETE`，探针另允许 `SELECT`、`WITH`；
   禁止 `PRAGMA`、`ATTACH`、事务控制语句、触发器、视图、虚拟表、`IF EXISTS` 等。
   拆分器感知单引号/双引号/反引号与行/块注释，字符串里的分号不会误切。
2. **动态回滚验证**：每条 init/迁移语句先在沙箱连接的 `SAVEPOINT` 内实跑，
   回滚后比对库指纹（`sqlite_master` 结构 + 各表行数），
   有残留（隐式提交/不可回滚）或执行报错即拒绝（HTTP 400）。

## 3. 运行

### Docker Compose

```bash
docker compose up --build
curl http://localhost:8000/healthz
BASE_URL=http://localhost:8000 ./examples/call_api.sh
```

### 本地直跑（无 Docker 时）

```bash
pip install -r requirements.txt
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
python examples/call_api.py            # 同时演示可上线/不可上线两个请求
```

## 4. 示例：为什么必须"换序"才能上线

`examples/feasible_waybill_cutover.json` 模拟运单状态字段从字符串 `status`
切换为整型 `status_code`：

1. `ALTER TABLE ... ADD COLUMN status_code`
2. `UPDATE ...` 回填 10/90
3. 建 `status_code` 唯一索引
4. `ALTER TABLE ... DROP COLUMN status`

"先跑完 4 条迁移再双跑/下线"的朴素顺序必然失败——第 4 步删除 `status` 列时旧版仍在线，
旧探针直接报 `no such column: status`。API 选出的可行顺序为：

```
migrate:1 -> migrate:2 -> migrate:3 -> activate:new（双跑）
            -> deactivate:old（旧版下线） -> migrate:4
```

`examples/infeasible_blocked.json` 是对照：新版探针要求 `status_code` 为 10/90，
但迁移只加列、删列，从不回填，**任何顺序都阻塞**，响应逐条给出阻塞检查点和原因。

## 5. 测试

```bash
python -m pytest tests/ -q
```

覆盖：语句拆分/白名单/回滚验证、候选枚举约束、可上线与全阻塞场景、
初始检查点失败、预期不符、探针写隔离、多语句/PRAGMA/坏 SQL 的 400、HTTP 全链路。
