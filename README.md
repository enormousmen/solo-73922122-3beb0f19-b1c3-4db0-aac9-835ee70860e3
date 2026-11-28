# 运单服务数据库上线演练 API（Waybill DB Cutover Rehearsal）

给定 SQLite 建表/样本 SQL、至多 5 条迁移语句，以及新旧两版应用的 SQL 探针与预期结果，
枚举所有可能的上线动作顺序，在**每个检查点实跑当时所有在线版本的探针**，
只有全部探针结果匹配预期才算通过；输出可上线顺序，或给出每个候选的具体阻塞步骤与原因。

另提供**回退 API**：新版运单服务出故障时，按顺序实跑停写前的新版开单/改状态/撤单事务
（每笔可提交或回滚），以已提交存量生成旧版可直接查询的 SQLite 回退库。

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

### `POST /api/v1/rollback`

新版运单服务出故障、要切回旧版时使用。请求体：

| 字段 | 说明 |
| --- | --- |
| `init_sql` | 旧库初始化 SQL，必须建出 `waybills` 表；沿用样例结构，`note` 为可空客服备注 |
| `transactions` | 按执行顺序排列的新版事务；每笔 `commit`（默认 `true`）决定提交或回滚 |

每笔事务支持两种写法（二选一）：

| 写法 | 字段 |
| --- | --- |
| 结构化 | `kind`: `create` / `update_status` / `cancel`，加 `wb_no`、`status_code`、`note`、`created_at` |
| 原始 SQL | `sql`: 一条或多条 SQL 字符串；同属这一笔事务，一起提交或一起回滚 |

语义：

- 新版用**整数状态码**，撤单即**删行**；`wb_no` 在库内唯一（旧库没有唯一约束时自动补唯一索引）。
- 每笔事务在 SQLite 上单独 `BEGIN` 后实跑：`commit=false` 则 `ROLLBACK`，该笔不进入存量；
  `commit=true` 但执行失败（如单号重复、撤单不存在）返回 HTTP 400，不会静默跳过。
- 回退库只取**停写时已提交**的行：状态码 `10 → CREATED`、`90 → SIGNED`；
  仍存续的旧单保留原 `note`；撤单后重开同一单号是新行，`note` 为空。
- 若存量里还有 `10/90` 之外的状态码：**不生成回退文件**，`ok=false`，
  `unmapped_statuses` 列出全部 `wb_no` 与 `status_code`（原始状态文本时用 `status`）。
- 成功时 `db_base64` 是可直接用旧版 SQL 查询的 SQLite 文件（base64），
  `waybills` 字段同时给出回退库内容预览，`transaction_results` 逐笔说明提交/回滚结果。

下载文件：`POST /api/v1/rollback?download=true`，成功时直接返回
`application/vnd.sqlite3` 附件 `waybills_rollback.sqlite`；
无法生成回退库时仍返回 JSON（`ok=false`）。

```bash
# 生成回退库并落到本地，随后直接用 sqlite3 / 旧版 SQL 查询
curl -sS -X POST http://localhost:8000/api/v1/rollback?download=true \
  -H 'Content-Type: application/json' \
  --data-binary @examples/rollback_waybill.json \
  -o waybills_rollback.sqlite
sqlite3 waybills_rollback.sqlite \
  'SELECT wb_no, status, note FROM waybills ORDER BY wb_no;'

# 只看 JSON（含 db_base64 与每笔事务结果）
curl -sS -X POST http://localhost:8000/api/v1/rollback \
  -H 'Content-Type: application/json' \
  --data-binary @examples/rollback_waybill.json | python3 -m json.tool
```

`examples/rollback_waybill.json` 覆盖：开单提交、开单回滚（不入库）、改状态、
撤单、撤单后重开同号（备注为空），以及存续旧单备注保留。
`examples/rollback_blocked.json` 演示存量里存在状态码 `20` 时不产出文件、只列单号与状态码。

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
初始检查点失败、预期不符、探针写隔离、多语句/PRAGMA/坏 SQL 的 400、HTTP 全链路；
回退 API 覆盖事务提交/回滚、撤单重开清备注、10/90 还原、未知状态码不产出文件、
回退库单号唯一与旧版 SQL 可查询、下载与 400 分支。
