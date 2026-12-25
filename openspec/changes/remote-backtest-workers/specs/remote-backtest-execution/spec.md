## ADDED Requirements

### Requirement: 远程任务原子领取
云端 SHALL 使用 SQLite `BEGIN IMMEDIATE` 事务和条件更新原子领取远程策略回测任务，确保多个 worker 同时请求时同一任务只会分配给一个 worker，每台 worker 同时只执行一个任务。

#### Scenario: 并发领取同一任务
- **WHEN** 多个已准入 worker 同时请求领取任务且存在一条 revision 匹配的 queued 策略任务
- **THEN** 只有一个 worker 获得该任务，其他 worker 获得空结果或下一条不同任务

#### Scenario: 每台 worker 单任务
- **WHEN** worker 已有运行中的远程任务仍请求领取
- **THEN** 云端拒绝领取，不分配第二个任务

### Requirement: 执行心跳与超时回队
worker SHALL 在执行任务期间随 worker 心跳携带 `running_job_id` 和进度来续期任务 `lock_until`；云端 SHALL 将超过 `lock_until` 仍未续期的 `running` 任务重置为 `queued`。

#### Scenario: worker 失联后任务重新可领取
- **WHEN** 某 worker 领取任务后停止心跳且 `lock_until` 已过期
- **THEN** 云端清空该任务的 `worker_tasks.worker_id` 和锁信息并将主任务状态改回 `queued`，其他 revision 匹配的 worker 可以重新领取

#### Scenario: 心跳发现任务已失效
- **WHEN** worker 上报心跳时任务已取消或已不属于自己
- **THEN** 云端返回失效状态，worker 停止本地回测并丢弃结果

### Requirement: 结果校验与迟到结果拒绝
云端 SHALL 只接受当前执行该任务的 worker 上传的结果，并要求任务记录的 `data_revision` 仍等于当前 manifest revision；写入结果文件后原子更新任务状态。旧 worker、已取消/已失败任务、旧 revision 和已由其他 worker 完成的结果 MUST 被拒绝。

#### Scenario: 旧 worker 迟到上传
- **WHEN** 任务因锁超时被重新分配给 worker B 后，worker A 才上传原结果
- **THEN** 云端因 `worker_tasks.worker_id` 不匹配拒绝 worker A 的上传，不覆盖任务结果

#### Scenario: 同一 worker 重试上传幂等
- **WHEN** 同一 worker 已成功提交结果但响应丢失后再次上传
- **THEN** 云端识别任务已由该 worker 成功完成并直接返回成功，不重复写入结果

#### Scenario: 数据更新后拒绝旧结果
- **WHEN** 任务执行期间云端 manifest revision 已更新，worker 上传旧 revision 任务结果
- **THEN** 云端拒绝结果并将任务标记为 `failed`，提示数据已更新、请重新运行

### Requirement: 本机策略回测开关
系统设置「运行模式」tab 的云端模式下方 SHALL 提供「是否允许本机执行策略回测」radio（是/否），保存到现有偏好配置并实时生效，不要求重启服务。

#### Scenario: 开启开关时云端可正常回测
- **WHEN** 用户在设置「运行模式」tab 的云端模式选择「是」并提交策略回测
- **THEN** 本机按现有回测流程创建和执行任务，不创建 `worker_tasks` 派发记录

#### Scenario: 关闭开关时云端不执行策略回测
- **WHEN** 用户在设置「运行模式」tab 的云端模式选择「否」并提交或重试策略回测
- **THEN** 本机创建 `backtest_jobs` 记录和对应 `worker_tasks` 记录，本机执行线程不领取该策略任务，任务只能由已准入 worker 领取

#### Scenario: 同步入口被明确拦截
- **WHEN** 关闭本机策略回测时用户调用同步策略回测接口
- **THEN** 接口返回明确提示，说明当前不允许本机执行策略回测

#### Scenario: 修改开关无需重启
- **WHEN** 用户在「运行模式」tab 切换「是否允许本机执行策略回测」radio
- **THEN** 后续回测提交和本机任务领取立即按新状态执行，已进入 `worker_tasks` 的远程任务保持远程队列不受影响

### Requirement: 远程任务不改执行模式字段
云端 SHALL 使用独立 `worker_tasks` 表关联策略回测主任务，不向 `backtest_jobs` 添加 `execution_mode` 字段；本地队列 SHALL 排除存在 `worker_tasks` 记录的任务。

#### Scenario: 本地线程不领取远程派发任务
- **WHEN** 策略回测任务存在对应 `worker_tasks` 记录
- **THEN** 云端本地执行线程的领取查询不会选中该任务，只有 worker 领取接口可以将其变为 `running`

### Requirement: 现有队列生命周期识别远程任务
云端启动恢复 SHALL 跳过存在 `worker_tasks` 记录的活动任务，不将其误标为 `interrupted`；任务重试在关闭本机回测时 SHALL 同样创建 `worker_tasks` 记录。

#### Scenario: 云端重启不打断远程任务
- **WHEN** 云端服务重启且存在 queued/running 的 `worker_tasks` 任务
- **THEN** `recover_interrupted()` 不把该任务标记为 interrupted，由远程任务锁超时/心跳逻辑继续处理

#### Scenario: 重试远程任务仍进入远程队列
- **WHEN** 云端关闭本机策略回测并对失败的策略任务执行重试
- **THEN** 新任务同时创建 `worker_tasks` 记录，不进入云端本地执行线程

### Requirement: 第一阶段远程执行范围
第一阶段远程执行 SHALL 仅支持普通策略回测 `kind=strategy`，且仅支持不依赖分钟 K、扩展过滤数据等未同步数据集的普通日线回测；其他任务类型仍按本地方式处理。

#### Scenario: 非策略任务不进入远程队列
- **WHEN** 任务类型不是普通策略回测
- **THEN** 该任务不创建 `worker_tasks` 记录，仍按本地或其他既定方式处理

### Requirement: 结果归档与档案回写
worker SHALL 上传现有格式的原始回测结果文件；云端 SHALL 复用现有 `_json_safe`、`_extract_metrics` 计算指标，原子保存结果并调用 `strategy_profile.record_job` 回写策略档案。

#### Scenario: 远端回测成功后云端可查看结果
- **WHEN** worker 成功上传远程回测结果
- **THEN** 云端任务状态变为 `succeeded`，现有结果查询接口能读取该结果，任务列表和策略档案同步更新

### Requirement: worker 使用本地定义
本变更 SHALL NOT 新增定义快照、定义版本或自动下发策略/因子/信号机制。worker 使用本地已有定义；缺少策略或定义不一致时任务失败并向界面返回明确错误。

#### Scenario: worker 缺少策略定义
- **WHEN** worker 领取任务后本地不存在对应策略或所需因子/信号定义
- **THEN** 任务上报失败并展示“worker 缺少对应策略定义/定义加载失败”的明确错误，不自动修改或下发定义文件

### Requirement: worker 模式展示本机领取的回测任务
`backtest-tasks` 页面 SHALL 在 worker 模式下只显示「策略回测」只读视图，数据由 worker 本地代理接口携带节点 token 从云端 `GET /api/workers/tasks/mine` 获取，不在 worker 建立任务库。

#### Scenario: worker 模式查看本机任务
- **WHEN** 用户在 worker 模式打开 `backtest-tasks` 页面
- **THEN** 页面只展示当前 worker 领取过的策略任务，包含状态、策略名称、回测区间、开始/结束时间、错误信息和当前进度，不显示取消、重跑、删除按钮

#### Scenario: 云端模式查看全局任务池不受影响
- **WHEN** 用户在云端模式打开 `backtest-tasks` 页面
- **THEN** 页面继续展示整个系统的回测任务池，并显示远程执行节点与等待状态
