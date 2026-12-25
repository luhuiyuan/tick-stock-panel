## Why

云主机内存不足，执行策略回测时容易 OOM；个人台式机算力和内存更充足，但当前 TSP 只能在单机内完成数据同步、任务调度和回测，无法把重计算安全地分流到台式机，也无法把结果统一回收到云端查看。

本变更在**同一套 TSP 代码库**内增加云端回测节点能力：云端作为控制面管理数据、节点和远程任务；台式机 TSP 可以切换为 worker 模式，从云端同步数据、领取普通策略回测任务、本地回测并上传结果；也可以切回云端模式继续正常使用。

## What Changes

- 在系统设置「设置」页面新增「运行模式」tab：
  - 顶部选择 `云端模式` / `worker 模式`，保存后重启 TSP 生效。
  - 云端模式展示「是否允许本机执行策略回测」radio（是/否）和回测节点列表。
  - worker 模式展示云端地址、连接状态、同步进度和当前任务。
- TSP 增加持久化运行模式 `cloud` / `worker`。worker 只需配置云端地址即可自动注册并出现在节点列表，不使用接入码；管理员首次在列表中点击「通过」后节点才可同步数据和领取任务。
- 云端维护行情数据 manifest 和单一 `data_revision`；worker 按 manifest 首次全量、后续增量同步到现有 `DATA_DIR`，不新增独立缓存目录。
- 第一阶段只远程执行普通策略回测 `kind=strategy`，且仅支持不依赖分钟 K、扩展过滤数据等额外数据集的普通日线回测；每台 worker 同一时间只执行一个远程任务。
- 不新增定义快照或定义版本机制。worker 使用本地已有的策略、因子、信号和覆盖配置；定义缺失或不一致时任务直接失败并给出明确错误，定义同步由部署/现有配置备份导入负责。
- 不修改 `backtest_jobs` 增加执行模式字段；新增独立 `worker_tasks` 派发表保存 `worker_id`、`lock_until`、`heartbeat_at`、`data_revision`。现有本地领取、启动恢复和重试逻辑识别并绕过派发表任务。
- 云端模式关闭本机策略回测时，普通策略回测只进入远程队列；支持本机回测时继续走现有流程。开关保存到偏好配置，修改后对新任务立即生效，无需重启服务。
- 不使用独立 lease/Redis/分布式锁：依赖现有 SQLite `BEGIN IMMEDIATE` 原子领取、心跳续期、超时回队和上传时 worker 校验。
- worker 模式在启动时关闭本地盘后同步、实时行情轮询、监控等后台服务；模式切换不做运行时热切换，保存后提示重启生效。
- 复用现有 `backtest-tasks` 页面：云端模式展示全局任务池，worker 模式只读展示本机领取的普通策略回测任务，不新增页面。
- 继续复用现有 `DATA_DIR`、回测引擎、因子/指标计算、`BacktestJobStore` 和结果格式，不维护第二套系统实现。

## Capabilities

### New Capabilities

- `worker-node-management`: 云端节点自动注册、审批/停用、心跳与版本/数据状态管理。
- `worker-data-sync`: 固定标准行情数据 manifest 发布与台式机增量同步。
- `remote-backtest-execution`: 普通策略回测的远程派发、原子领取、心跳续期、结果上传和任务展示。
- `desktop-worker-mode`: 运行模式配置、worker 模式下后台服务裁剪和云端连接。

## Impact

- 后端：`app/services/backtest_job_store.py`、`app/api/backtest_jobs.py`、`app/bootstrap/lifespan.py`、`app/services/preferences.py`，新增 worker 相关 service/API；复用 `app/services/data_backup.py` 的表清单和 `fs_utils` 原子写。
- 前端：系统设置新增「运行模式」tab；`backtest-tasks` 在 worker 模式切换为只读的「本机领取的任务」视图；不改「回测」策略回测页面。
- 数据：云端 SQLite 升级 schema，增加 `worker_nodes`、`worker_tasks`；台式机 `DATA_DIR/worker/` 保存模式、节点身份、同步状态和日志；行情数据继续写入现有标准目录。
- 明确不做：定义快照/版本机制、运行时热切换所有后台服务、定义自动同步、其他重型任务远程分发、远程任务取消/重跑/删除操作。
- 部署：云端与 worker 使用同一版本程序和一致的自定义定义；协议版本不一致的节点保留展示但不派发任务。
