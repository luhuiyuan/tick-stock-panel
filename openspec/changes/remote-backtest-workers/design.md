# 设计：远程回测 worker

## 1. 目标与边界

目标：

1. 云端作为唯一控制面：维护行情数据、回测任务、节点和结果。
2. 台式机运行同一套 TSP，worker 模式从云端同步数据、领取普通策略回测并上传结果。
3. worker 可切回云端模式恢复本地服务；多台 worker 不会同时领取同一任务。

明确不做：

- 不新增第二套后端、前端、回测引擎或任务格式。
- 不新增定义快照、定义版本或自动下发策略/因子/信号代码的机制。worker 使用本地已有定义，缺失或不一致时任务失败并提示。
- 不引入 Redis、独立 lease 系统或复杂 attempt/fencing。
- 不做模式运行时热切换：保存模式后重启 TSP 生效。
- 第一阶段只远程执行普通策略回测 `kind=strategy`，不支持其他任务类型，不支持依赖分钟 K、扩展过滤数据等额外数据集的策略。
- 不新增独立缓存目录，复用 `DATA_DIR`。
- 不修改 `backtest_jobs` 增加 `execution_mode` 字段，使用独立 `worker_tasks` 派发表。

## 2. 总体架构

- 云端：完整 TSP 服务，新增节点管理、数据 manifest 下载、远程任务领取/结果上传 API；系统设置增加「运行模式」tab。
- worker：同一套 TSP，以 `DATA_DIR/worker/mode.json` 区分 `cloud` / `worker`。worker 模式启动单个后台线程完成注册、心跳、同步、领取、执行、上传。
- 模式切换：页面保存模式后提示重启生效。启动时读取模式，worker 模式不启动本地数据拉取、盘后调度、实时行情、监控和自动回测等后台服务。
- 云端和 worker 共用 `BacktestJobStore`、`run_worker_task`、结果格式和 `DATA_DIR` 目录布局。

## 3. 云端节点管理

### 3.1 节点模型

云端 SQLite 新表 `worker_nodes`：

```text
id               节点 UUID
name             节点名称（默认主机名）
token_hash       节点 token 哈希
status           pending | enabled | disabled
last_seen_at     最后心跳时间
app_version      TSP 版本
protocol_version 协议版本
platform         系统信息
data_revision    当前同步的 manifest revision
created_at
approved_at
```

当前执行任务不冗余存在节点表，展示节点列表时从 `worker_tasks` 关联查询。

- `pending`：已注册待通过，只能心跳，不能下载数据或领取任务。
- `enabled`：可同步、领取、上传。
- `disabled`：不派新任务；正在执行的任务可通过已有取消流程终止。
- 离线由 `last_seen_at` 动态判断。

### 3.2 接入流程

不使用接入码：

1. worker 模式保存云端地址并连接，云端自动创建 `pending` 节点并返回 `node_id`、节点 token。
2. worker 保存 `DATA_DIR/worker/node.json` 与 `credentials.json`。
3. 管理员在「设置 → 运行模式 → 云端模式」的节点列表点击「通过」。
4. 节点变为 `enabled` 后，心跳响应允许同步数据与领取任务。

worker 接口使用 `Authorization: Bearer <node_token>`，云端只存哈希；token 不进入 preferences 或普通 API 响应。注册接口做频率限制，pending 节点数量做上限。

### 3.3 设置页「运行模式」tab

不新增独立页面，在现有设置页 `TABS` 中增加「运行模式」：

- 顶部 radio：`云端模式` / `worker 模式`。
- 选择云端模式时展示：
  - 「是否允许本机执行策略回测」radio：`是` / `否`。
  - 回测节点列表：名称、状态、最后心跳、版本、平台、数据版本、当前任务；pending 节点显示「通过」，enabled 节点可停用/删除。
- 选择 worker 模式时展示：
  - 云端地址保存/连接。
  - 节点状态、最后心跳、数据版本、同步进度、当前任务。
- 模式保存后页面提示「重启 TSP 后生效」；当前进程不热切换。
- 不提供接入码，不在「回测」页面增加开关。

### 3.4 接口

worker 认证接口前缀 `/api/workers`（独立 Bearer token 校验，不走面板 cookie 鉴权）：

- `POST /register`：自动注册并返回 node_id、token。
- `POST /heartbeat`：心跳，携带 `running_job_id` 和进度时可续期任务。
- `GET /me`：节点状态。
- `GET /data/manifest`：获取 manifest。
- `GET /data/files/{path}`：整文件下载。
- `POST /tasks/claim`：领取一条远程策略任务。
- `POST /tasks/{job_id}/result`：上传原始回测结果。
- `GET /tasks/mine`：查询本机领取的任务列表与状态。

管理端接口 `/api/backtest-workers`：

- 节点列表/详情、approve、enable、disable、delete、reset-token。
- `GET/PUT /settings` 读写「是否允许本机执行策略回测」，保存在现有 `preferences.json`。

### 3.5 本机策略回测开关

- 位于「设置 → 运行模式 → 云端模式」，保存到现有偏好配置，默认开启。
- 开启：策略回测按现有流程进入本地队列并执行。
- 关闭：新提交的普通策略回测创建 `backtest_jobs`，同一事务创建 `worker_tasks`；本地执行线程不领取。
- 关闭时，`backtest-jobs/submit`、`retry_job` 和同步策略回测入口统一返回明确提示；其他重型任务不在本开关范围。
- 已进入 `worker_tasks` 的远程任务不因重新开启本地回测而回退到云端。
- 本开关只改数据库/偏好判断，修改立即对新任务生效，不要求重启。

### 3.6 worker 端任务展示

- 复用 `backtest-tasks` 页面，不新增页面。
- 云端模式保持现有全局任务池与远程节点展示。
- worker 模式只显示「策略回测」一个 tab，标题为「本机领取的任务」，只读：
  - 列表展示任务 ID、策略名称、回测区间、状态、开始/结束时间、错误信息、当前进度。
  - 不提供取消、重跑、删除按钮。
  - 浏览器请求 worker 本地新增的代理接口 `/api/worker-tasks/list`，由 worker 后端携带节点 token 调云端 `GET /api/workers/tasks/mine`；不在 worker 建任务库。
  - 结果查看链接指向云端配置地址的任务详情；需要时用户在云端重新登录。
- 设置页 worker 模式只显示当前任务摘要。

## 4. 台式机运行模式

### 4.1 配置与持久化

- 复用 `DATA_DIR`、现有 `settings.data_dir`。
- `DATA_DIR/worker/` 保存：`mode.json`、`node.json`、`credentials.json`、`sync_state.json`、日志。
- 模式值：`cloud`、`worker`。首次默认 `cloud`。
- `mode.json` 由设置有写入权限的接口保存；保存后返回 `restart_required=true`。

### 4.2 启动行为

`cloud` 模式：保持现有 TSP 全部功能。

`worker` 模式：

- 不启动本地盘后调度、扩展数据拉取、财务同步、分钟刷新、实时行情轮询、盘口/竞价采集、监控/模拟组合/通知、自动策略运行和本地回测 owner。
- 保留数据目录、只读 API、设置页、`backtest-tasks` 本机任务只读视图和 worker 后台线程。
- 本地「回测」提交入口拒绝执行并提示当前为 worker 模式。
- worker 线程启动后执行：注册/恢复身份、心跳、同步、空闲领单、执行、上传。

### 4.3 模式切换

- 页面保存新模式后提示“重启 TSP 后生效”。
- 重启后按 `mode.json` 启动对应服务；启动时检查 `DATA_DIR/worker` 是否残留同步临时文件并清理。
- 如果前端覆盖重启，worker 模式会把托管行情目录按云端 manifest 校正，页面在保存时提示会覆盖本地行情文件。

## 5. 数据同步

### 5.1 固定同步范围

不按任务声明数据集。第一版固定同步普通日线回测依赖的标准表：

- `instruments`
- `kline_daily`
- `kline_daily_enriched`
- `adj_factor`
- `financials`
- 回测基准使用的`kline_index_daily`

不包括：`backtest_jobs`、结果、日志、偏好、模拟组合、缓存、分钟 K、`ext_data`、`backtest_filter_data` 等。第一版不允许依赖这些未同步数据的任务远程执行。

不定义新的策略/因子/信号同步机制。部署或现有配置备份导入保证 worker 与云端定义一致。

### 5.2 Manifest

```json
{
  "revision": "sha256",
  "generated_at": "...",
  "tables": {
    "kline_daily": {
      "files": [{"path": "date=2026-12-24/part.parquet", "size": 123, "sha256": "..."}]
    }
  }
}
```

- 路径限定在同步表白名单内，文件使用内容 sha256。
- `revision` 由所有同步文件摘要生成，作为唯一远程数据版本。
- manifest 在后台生成/刷新并落盘缓存，使用 size/mtime → sha256 缓存，不在每次请求时全量扫描。
- 盘后同步完成后刷新 manifest；worker 心跳上报当前 `data_revision`。

### 5.3 worker 同步流程

1. 获取 manifest 与本地 `sync_state.json` 比较。
2. 首次下载全部缺失文件；后续只下载缺失或 sha256 不一致文件。
3. 下载到临时文件，校验 sha256 后原子替换到 `DATA_DIR` 标准路径。
4. 部分文件失败不更新本地 revision，可重新下载。
5. 不删除 manifest 外旧文件；不触碰非托管目录。
6. 同步期间 worker 不领取任务；同步写入与本地只读请求隔离，完成后刷新数据层缓存。
7. 只在 worker 模式执行；模式切换通过重启保证没有本地同步并发写。

### 5.4 数据版本与旧任务

- 创建远程任务时把当前 manifest `revision` 写入 `worker_tasks.data_revision`。
- worker 只在本地 `data_revision == 任务要求` 时领取。
- 云端 manifest 更新后，尚未领取且 data_revision 已过期的远程任务标记为 `failed`，错误信息为“行情数据已更新，请重新提交回测”，不长期排队。
- 已执行任务上传时若任务 data_revision 已不等于当前 manifest revision，云端拒绝结果并将任务标记为 `failed`（数据已更新），与现有日 K 修正后拒绝旧结果的语义一致。

## 6. 远程回测任务

### 6.1 表结构

`backtest_jobs` 保持主表字段不变。新增 `worker_tasks`：

```text
job_id          主任务 ID，主键，关联 backtest_jobs.id
worker_id       领取节点，未领取为 NULL
data_revision   创建任务时的 manifest revision
lock_until      占用到期时间
heartbeat_at    最近心跳
created_at      入队时间
```

`BacktestJobStore` schema 从 v1 升到 v2，自动创建新表和 `worker_nodes`，不改旧任务数据。

### 6.2 创建、领取与现有队列接入

- 仅普通 `kind=strategy` 任务可进入 `worker_tasks`。
- 关闭本机回测时，提交/重试在同一 SQLite 事务中创建任务和 `worker_tasks`。
- 本地 `next_queued()` 增加 `NOT EXISTS worker_tasks` 条件；关闭本机回测时也不领取策略任务。
- `recover_interrupted()` 启动恢复跳过存在 `worker_tasks` 的任务，远程任务按锁超时回队逻辑处理。
- `retry_job()` 在关闭本机回测时也必须创建 `worker_tasks`，不能绕过派发。
- worker 领取在 `BEGIN IMMEDIATE` 中校验节点 enabled、协议版本一致、无当前运行任务、本地 data_revision 等于任务要求，然后原子领取并将主任务置为 `running`。

### 6.3 心跳、取消与超时

- worker 心跳携带 `running_job_id` 和进度；同请求续期 `lock_until` 并更新进度。
- 续期失败表示任务已被取消或回收，worker 停止子进程并丢弃结果。
- 云端定时扫描：`running` 且锁过期 → 主任务回 `queued`、清空 worker_id/锁；`cancelling` 且锁过期 → `cancelled`。
- 管理员取消沿用现有 `cancelling/cancelled` 状态；worker 心跳看到取消后停止执行。

### 6.4 结果上传

- worker 上传现有 `results/{job_id}.json.gz` 原始结果及 worker_id、finished_at；不上传业务 metrics。
- 云端顺序：
  1. 校验节点、worker_id、主任务 `running`、data_revision 仍为当前 manifest。
  2. 校验/解压结果，使用云端现有 `_json_safe`、`_extract_metrics` 计算 metrics。
  3. 原子写入结果文件并在事务中把任务置为 `succeeded`、写 metrics/result_path。
  4. 复用 `_persist_profile` / `strategy_profile.record_job` 回写档案。
- 同 worker 成功重试幂等；其他 worker、已取消/已失败任务拒绝。
- 上传接口限制请求体大小并流式落临时文件，校验通过后原子替换。

### 6.5 单任务与空队列

- 每台 worker 同时只执行一个远程任务。
- worker 无任务时轮询心跳/领取；不提供并发度配置。

## 7. 安全与兼容

- 仅要求 `protocol_version` 与服务端一致；不一致节点展示“需要升级”，不派发、不下载数据。
- worker 路由使用节点 Bearer token，不经过面板 cookie 鉴权；管理端接口保持原有面板鉴权。
- 文件路径必须位于白名单标准表目录，拒绝绝对路径、`..`、符号链接。
- worker 只主动出站访问云端，不开放入站端口。
- 自动注册限流；pending 节点设置上限，管理员可删除。

## 8. 复用现有实现

| 能力 | 复用位置 | 说明 |
| --- | --- | --- |
| 任务存储 | `app/services/backtest_job_store.py` | schema v2 新增节点/派发表；主表不变 |
| 回测执行 | `run_worker_task`、`StrategyBacktestService` | 直接复用，不新增引擎 |
| 结果与指标 | `BacktestJobStore.write_result`、`_extract_metrics`、`strategy_profile.record_job` | 云端统一处理结果 |
| 数据表与原子写 | `data_backup.TABLES`、`fs_utils` | 固定同步表、路径校验、临时文件原子替换 |
| 生命周期 | `bootstrap/lifespan.py` | 按启动模式跳过本地后台服务 |
| 设置页 | `pages/Settings.tsx` 的 `TABS` | 新增懒加载「运行模式」面板 |
| 任务页 | `custom/backtest-tasks/Page.tsx` | 按模式切换全局/本机只读视图 |
| 偏好配置 | `services/preferences.py` | 保存本机回测开关 |

## 9. 实施顺序

1. `BacktestJobStore` schema v2、节点/派发表、队列排除/恢复/重试接入。
2. 节点自动注册/心跳/通过/停用 API、版本检查。
3. manifest 生成缓存、文件下载、worker 固定表同步与 revision 更新。
4. 远程任务领取/心跳续期/超时/结果上传与云端 metrics/档案回写。
5. 设置「运行模式」tab、偏好开关、启动模式裁剪、worker 后台线程。
6. worker 模式 `backtest-tasks` 只读视图和本地代理接口。
7. 并发、超时、同步、重启恢复和现有功能回归测试。
