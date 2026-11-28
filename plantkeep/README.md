# 分株留存服务（plantkeep）

园艺馆把一株观赏植物的保留名额分给多个活体温室。本服务用 **Python + FastAPI + SQLite**
管理**活体编号与承诺**，不涉及任何基因操作。

## 领域规则 → 实现

| 规则 | 实现 |
| --- | --- |
| 母株有来源分组与指定的最低活体备份数 | `mothers(source_group, min_backups)`；登记母株时同时建立母株本体植株 |
| 同一次分株产生多株子株，结成一个不可重复登记的来源批 | `POST /batches` 一次登记一个批 + 全部子株；`batches.code` 唯一，重复登记返回 409 |
| 备份由不同温室、不同分株批的已确认在架植株组成；一个温室最多贡献一个备份 | 备份数 = 候选株在 **(温室 × 第一代来源批)** 上的最大二部匹配（Kuhn 增广路，`domain.max_backup_matching`） |
| 子株再分株，后代按原母株之后第一代分株批归类；同一兄弟线的两个子批不能冒充独立来源 | 每个批维护 `root_batch_id`（亲本是母株本体时根批=自身，否则继承亲本所在批的根批）；匹配按根批去重 |
| 原母株自身不能计作备份 | 候选株查询排除 `is_mother_origin = 1` |
| 已有谱系可登记明确更正，不能成环或跨母株串出两个来源 | `POST /batches/{id}/corrections`：校验同母株、沿新亲本上溯不成环，重算根批，写入 `lineage_corrections` 审计表 |
| 待发借单占用对应植株 | 占用 = `approved` 借单全部植株 ∪ `dispatched` 借单未返架植株 |
| 批准须在扣掉本单及所有待发、已发的株后，每个涉及母株仍达到备份名额 | `POST /loans/{id}/approve` 对借单涉及的每个母株做匹配证明，不足则 409 并给出受限母株与在架见证株 |
| 实际发出要在同一确认中重核并逐株确证整单 | `POST /loans/{id}/dispatch` 在单个 `BEGIN IMMEDIATE` 事务里重算余量 + 逐株检查在架，整单原子发出；失败则先重估再 409 |
| 原单若未发可取消 | `POST /loans/{id}/cancel` 仅允许 `requested/approved/suspended` |
| 在架状态或谱系更正破坏余量：已发事实不回写；未发单按批准时间、单号顺序重试占用，保得住则保，其余停发，并解释受限母株与在架见证株 | `domain.reevaluate`：按 `(approved_at, id)` 贪心重试所有 `approved/suspended` 借单；停发原因（JSON）含受限母株、缺口与见证株，随借单详情返回。状态变更、谱系更正、取消、返架后自动触发 |
| 只记录已确认返架的植株，抵达事实不能凭展期结束默认 | 返架只有 `POST /loans/{id}/returns` 一条路径；通用状态接口拒绝把 `out_on_loan` 直接改回 `on_shelf`；不存展期日期、无任何到期自动返架 |
| 污染事件可记录一个或多个源株；源株及其当前分株谱系中的全部后代属于影响株 | `POST /contaminations` 登记事件与源株；`domain.descendants_by_lineage` 只沿 `batches.parent_plant_id → plants.batch_id` 向下扩展，源株自身也在清单内 |
| 兄弟株、同温室其他植株不因事件纳入；不推断环境或其他传播方式 | 影响集合只来自谱系子树，不读取温室字段；无任何环境邻近推断 |
| 影响株可记录待排查 / 已隔离 / 确认安全 | `POST /contaminations/{id}/dispositions`，状态 `pending / quarantined / confirmed_safe` |
| 可查询事件当前影响清单与待排查数量 | `GET /contaminations/{id}`（`plants`、`pending_count`、`pending_plant_ids` 等）；`GET /contaminations` 列表 |
| 谱系更正后按当前谱系更新影响清单；已有事件与处置记录保留；新进入清单且无处置记录的植株从待排查开始 | 更正事务内 `domain.refresh_events` 重算每个事件；影响清单实时按谱系计算，处置表只增不删；新成员在清单中无记录即视为 `pending` 并补基线记录，曾离开清单的植株重新进入后沿用旧处置 |

## 借单状态机

```
requested ──approve──▶ approved(待发,占用) ──dispatch──▶ dispatched(已发) ──全部返架──▶ closed
    │                     ▲   │                              │
    │              approve│   │reevaluate 保不住             │ 已发事实不回写
    │                     │   ▼                              │
    └──cancel──▶ cancelled◀──suspended(停发) ◀──cancel───────┘(不可取消)
```

- `requested` 不占用植株；`approved` 占用；`suspended` 释放占用、可被重估恢复。
- 批准时间取首次批准，重估恢复不改变优先级。

## 运行

```bash
pip install -r requirements.txt
uvicorn "app.main:create_app" --factory          # 默认 ./plantkeep.db
PLANTKEEP_DB=/data/plantkeep.db uvicorn "app.main:create_app" --factory
```

交互式文档：`http://127.0.0.1:8000/docs`

## 测试

```bash
python3 -m pytest tests/ -q     # 36 个规则测试
```

## API 一览

| 方法/路径 | 说明 |
| --- | --- |
| `POST /greenhouses` · `GET /greenhouses` | 温室 |
| `POST /mothers` · `GET /mothers` · `GET /mothers/{id}` | 母株（含本体植株） |
| `GET /mothers/{id}/backups` | 当前可证明备份数（扣除占用）与在架见证株 |
| `POST /batches` · `GET /batches/{id}` | 登记一次分株（批 + 子株） |
| `POST /batches/{id}/corrections` | 谱系更正（不成环、不跨母株） |
| `GET /plants` · `POST /plants/{id}/status` | 植株查询 / 在架状态变更 |
| `POST /loans` · `GET /loans` · `GET /loans/{id}` | 借单申请与查询 |
| `POST /loans/{id}/approve` · `/dispatch` · `/cancel` · `/returns` | 批准 / 发出 / 取消 / 确认返架 |
| `POST /contaminations` · `GET /contaminations` · `GET /contaminations/{id}` | 登记污染事件 / 事件列表 / 当前影响清单与待排查数 |
| `POST /contaminations/{id}/sources` | 为事件追加源株 |
| `POST /contaminations/{id}/dispositions` | 登记影响株处置（待排查 / 已隔离 / 确认安全） |
| `POST /admin/reevaluate` | 手动触发未发单重估（幂等） |

## 示例流程

```bash
curl -X POST :8000/greenhouses -d '{"name":"G1"}' -H 'Content-Type: application/json'
curl -X POST :8000/mothers -d '{"code":"M1","source_group":"兰科-北线","min_backups":2,"greenhouse_id":1}' ...
curl -X POST :8000/batches -d '{"code":"B1","parent_plant_id":1,"children":[{"code":"C1","greenhouse_id":1},{"code":"C2","greenhouse_id":2}]}' ...
curl -X POST :8000/loans -d '{"exhibition":"春季兰展","plant_ids":[3]}' ...
curl -X POST :8000/loans/1/approve      # 余量不足时 409，info 含受限母株与见证株
curl -X POST :8000/loans/1/dispatch     # 同事务重核 + 逐株确证后整单发出
curl -X POST :8000/loans/1/returns -d '{"plant_ids":[3]}' ...   # 显式确认返架
curl -X POST :8000/contaminations -d '{"source_plant_ids":[3],"note":"温室巡检确诊"}' ...
curl -X POST :8000/contaminations/1/dispositions \
     -d '{"plant_id":3,"status":"quarantined","reason":"已移入隔离区"}' ...
curl :8000/contaminations/1          # 当前影响清单、pending_count
```

## 污染事件边界

- 影响株 = 源株自身 + 沿 `batches.parent_plant_id` 能走到的全部子株后代（递归子批）；
  源株的兄弟株、亲本、同温室其他植株都**不**纳入。
- 只按分株谱系判断，不推断环境、接触或其他传播路径。
- 影响清单是实时计算视图，不是快照；谱系更正后立即反映新谱系。
- 处置记录逐 (事件, 植株) 保存并审计（`contamination_disposition_changes`）；
  植株暂时离开清单不删除记录，重新进入时沿用，只有从未登记过处置的新成员
  才从 `pending` 开始。

## 设计说明与边界

- **并发**：所有写操作在 `BEGIN IMMEDIATE` 事务内串行执行，批准/发出/重估看到的
  占用视图一致；SQLite 单写者对本场景足够。
- **在借植株报损**：`out_on_loan → unavailable` 允许（如展中损耗），已发事实不回写，
  该借单保持 `dispatched`，对应明细永远不会有 `returned_at`。
- **未发单**指已批准未发出的借单（`approved/suspended`）；从未批准的 `requested`
  借单不参与重估，需显式批准。
- 服务只记录活体编号、温室、来源批与承诺关系，不保存也不推断任何基因信息。
