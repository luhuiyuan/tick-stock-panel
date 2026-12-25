## ADDED Requirements

### Requirement: 运行模式设置
TSP SHALL 在系统设置新增「运行模式」tab：顶部提供云端模式/worker 模式 radio；云端模式显示「是否允许本机执行策略回测」radio 和节点列表，worker 模式显示云端地址、连接状态、同步进度和当前任务。模式 SHALL 保存到 `DATA_DIR/worker/mode.json`，保存后提示重启生效。

#### Scenario: 保存 worker 模式
- **WHEN** 用户在设置「运行模式」tab 选择 worker 模式并填写云端地址保存
- **THEN** 系统持久化模式为 `worker` 并提示重启 TSP 后生效，当前进程不热切换后台服务

#### Scenario: 保存云端模式
- **WHEN** 用户从 worker 模式切换回云端模式并保存
- **THEN** 系统持久化模式为 `cloud` 并提示重启 TSP 后生效

### Requirement: 按启动模式裁剪后台服务
TSP 启动时 SHALL 读取 `DATA_DIR/worker/mode.json`；worker 模式 MUST NOT 启动本地盘后调度、扩展数据拉取、财务同步、分钟刷新、实时行情轮询、盘口/竞价采集、监控/模拟组合/通知和本地回测 owner，只运行 worker 后台线程及只读页面。

#### Scenario: worker 模式启动
- **WHEN** TSP 以 worker 模式启动
- **THEN** 本地数据同步和自动业务后台线程不启动，worker 线程负责连接云端、同步数据、领取和执行远程任务

#### Scenario: 云端模式启动
- **WHEN** TSP 以云端模式启动
- **THEN** 保持现有全部后台服务和本地功能，同时提供 worker 节点管理与远程任务派发

### Requirement: worker 节点配置与自动注册
worker 模式 SHALL 提供云端地址配置，连接成功后持久化节点身份与 token，并在重启后自动恢复连接；不使用接入码。

#### Scenario: 首次接入云端
- **WHEN** worker 启动且配置了云端地址但本地没有节点身份
- **THEN** TSP 调用云端自动注册接口并保存 `DATA_DIR/worker/node.json` 与 `credentials.json`，界面显示等待通过状态，节点显示在云端设置「运行模式」tab 的节点列表中

#### Scenario: 重启后恢复节点身份
- **WHEN** 已注册节点重启 TSP 且模式仍为 `worker`
- **THEN** TSP 自动读取本地节点身份和 token 连接云端，无需重新配置

### Requirement: worker 模式限制本地业务
worker 模式 SHALL 拒绝本地策略回测提交，并在 `backtest-tasks` 页面只读展示本机领取的远程任务；启动时清理残留同步临时文件。

#### Scenario: worker 模式提交本地回测被拒绝
- **WHEN** 用户在 worker 模式通过本地回测入口提交策略回测
- **THEN** 系统拒绝执行并提示当前为 worker 模式，不能在本机执行本地回测

#### Scenario: 切换 worker 模式提示覆盖本地数据
- **WHEN** 用户保存 worker 模式且本地存在已同步表的旧文件
- **THEN** 页面提示重启后 worker 模式会按云端 manifest 覆盖托管行情文件
