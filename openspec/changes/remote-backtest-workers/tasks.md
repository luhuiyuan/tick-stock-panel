# 任务

> 目标：同一套 TSP 内增加云端控制面和远程策略回测 worker；不引入定义版本、运行时热切换和复杂租约。

## 1. 任务存储与现有队列接入

- [x] 1.1 `BacktestJobStore` schema 升到 v2，新增 `worker_nodes`、`worker_tasks(job_id, worker_id, data_revision, lock_until, heartbeat_at, created_at)`，兼容已有 v1 数据库
- [x] 1.2 `next_queued()` 排除存在 `worker_tasks` 记录的任务；关闭本机策略回测时不领取策略任务
- [x] 1.3 `recover_interrupted()` 启动恢复跳过有 `worker_tasks` 记录的任务，交由锁超时逻辑处理
- [x] 1.4 `submit` 与 `retry_job` 统一走派发判断：关闭本机策略回测时同一事务创建 `backtest_jobs` 和 `worker_tasks`；同步策略回测入口返回明确提示
- [x] 1.5 新增本机策略回测开关读写（复用 `preferences.py`）：云端模式默认开启，修改后对新任务立即生效无需重启

## 2. 云端节点管理

- [x] 2.1 实现节点自动注册 `POST /api/workers/register`：只配置云端地址即可上报主机信息并创建 pending 节点，返回 node_id/token，云端只存 token hash；无接入码
- [x] 2.2 实现节点心跳 `POST /api/workers/heartbeat`：校验 token/状态，更新 last_seen_at、版本、data_revision；携带运行任务时续期
- [x] 2.3 实现管理接口：节点列表/详情、通过、启用、停用、删除、重置 token；节点当前任务从 `worker_tasks` 关联查询
- [x] 2.4 worker 认证接口使用独立 Bearer token 并绕过面板 cookie 鉴权；注册接口加频率限制和 pending 数量上限
- [x] 2.5 协议版本不一致时节点可见但显示需升级，不派发任务、不允许下载数据

## 3. 数据 manifest 与 worker 同步

- [x] 3.1 固定同步表白名单：`instruments`、`kline_daily`、`kline_daily_enriched`、`adj_factor`、`financials`、`kline_index_daily`；复用 `data_backup.TABLES` 路径规范
- [x] 3.2 实现 manifest 后台生成与文件缓存（文件相对路径、大小、sha256、revision），使用 size/mtime→sha256 缓存避免请求时全量扫描
- [x] 3.3 实现 `GET /api/workers/data/manifest` 和整文件下载接口，做路径白名单与节点认证
- [x] 3.4 worker 新增 `DATA_DIR/worker/sync_state.json`，实现首次全量、后续按 sha256 增量下载、临时文件校验后原子替换、失败不更新 revision
- [x] 3.5 同步完成后刷新数据层缓存，不删除 manifest 外旧文件，不触碰非托管目录
- [x] 3.6 manifest revision 变化时：尚未领取的旧 revision 远程任务标记 failed；上传时 revision 已过期则拒绝结果并标记 failed

## 4. 远程任务领取与结果回传

- [x] 4.1 实现 `POST /api/workers/tasks/claim`：`BEGIN IMMEDIATE` 中校验 enabled、协议版本、无运行任务、data_revision 匹配后按 FIFO 领取 `kind=strategy` 任务
- [x] 4.2 实现心跳携带 `running_job_id` 续期与进度更新；续期失败返回任务失效，worker 停止子进程
- [x] 4.3 实现后台超时扫描：running 锁过期回 queued，cancelling 锁过期置 cancelled
- [x] 4.4 实现 `POST /api/workers/tasks/{job_id}/result`：校验 worker/job 状态/data_revision，流式接收原始结果，临时文件校验后原子写 `results/{job_id}.json.gz`
- [x] 4.5 云端复用 `_json_safe`、`_extract_metrics` 计算 metrics，事务更新 succeeded，并复用 `_persist_profile` 回写策略档案；同 worker 重试幂等，迟到/其他 worker 结果拒绝
- [x] 4.6 实现 `GET /api/workers/tasks/mine`：返回当前 worker 领取过的任务列表和状态，供只读页面展示

## 5. 设置页与 worker 模式

- [x] 5.1 设置页新增「运行模式」tab：云端模式显示本机回测开关+节点列表；worker 模式显示云端地址、连接、同步进度、当前任务
- [x] 5.2 保存运行模式到 `DATA_DIR/worker/mode.json` 并提示“重启 TSP 后生效”，不做运行时热切换
- [x] 5.3 启动时读取 mode：worker 模式不启动盘后调度、扩展拉取、财务同步、分钟刷新、实时行情、盘口/竞价、监控/模拟组合/通知、自动策略运行和本地回测 owner
- [x] 5.4 worker 模式启动后台线程：读取/注册节点身份、心跳、同步、空闲领取单任务、调用 `run_worker_task` 执行、上传结果、处理取消
- [x] 5.5 worker 模式拒绝本地回测提交并提示；定义缺失或不一致时任务失败并返回明确错误，不自动同步策略/因子/信号定义
- [x] 5.6 worker 模式 `backtest-tasks` 只显示「策略回测」只读视图和当前进度；新增本地代理接口用节点 token 查询云端；隐藏取消/重跑/删除，结果链接指向云端
- [x] 5.7 worker 模式保留只读页面、设置页和日志；启动时清理残留同步临时文件

## 6. 安全、测试与文档

- [x] 6.1 token 仅保存在受限凭据文件，不进 preferences/前端；worker API 与管理 API 权限隔离
- [x] 6.2 测试多 worker 并发领取只有一个成功、每 worker 单任务
- [x] 6.3 测试心跳续期、超时回队、取消、迟到结果、同 worker 重试幂等、data_revision 过期拒绝
- [x] 6.4 测试 manifest 缓存/增量同步/校验失败重试/原子替换/不删除旧文件
- [x] 6.5 测试本机回测开关、`next_queued` 排除、`recover_interrupted` 跳过远程任务、`retry_job` 正确派发
- [x] 6.6 测试 worker 启动服务裁剪、模式重启生效、只读任务页和定义缺失失败提示
- [x] 6.7 回归现有回测、策略、因子、任务存储、盘后管道和设置页测试
- [x] 6.8 更新部署文档：云端/worker 模式、运行模式 tab、节点通过流程、定义一致要求、固定同步数据范围和常见问题
