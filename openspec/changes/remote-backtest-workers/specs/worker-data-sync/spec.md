## ADDED Requirements

### Requirement: 固定范围的数据 manifest
云端 SHALL 按固定的普通日线回测标准表目录生成 manifest，包含单一 `revision`、文件相对路径、大小和 sha256 校验和；第一版固定包括 `instruments`、`kline_daily`、`kline_daily_enriched`、`adj_factor`、`financials` 和`kline_index_daily`，不按任务动态声明数据集。

#### Scenario: 获取并校验数据清单
- **WHEN** 已准入节点请求数据 manifest
- **THEN** 云端返回 `revision` 和固定白名单内的文件清单，文件路径不超出允许目录

### Requirement: manifest 生成与缓存
云端 manifest SHALL 后台生成并缓存，使用文件大小和修改时间缓存已计算的 sha256，不在每次 API 请求时全量扫描所有行情文件；盘后数据更新完成后刷新 manifest。

#### Scenario: 数据更新后刷新清单
- **WHEN** 云端完成盘后行情更新
- **THEN** manifest 在后台重新计算受影响文件摘要并生成新的 `revision`

### Requirement: 台式机增量同步
worker 模式 SHALL 使用现有 `DATA_DIR` 按 manifest 首次全量、后续按 sha256 增量同步固定托管表，并在校验通过后原子替换本地标准表文件。

#### Scenario: 增量下载并校验
- **WHEN** worker 发现云端 manifest 中存在缺失或 sha256 变化的文件
- **THEN** worker 下载到临时文件，校验 sha256 通过后原子替换到对应标准表路径，并在全部成功后更新本地 `sync_state.json` 的 revision

#### Scenario: 校验失败不污染现有数据
- **WHEN** 下载文件校验和不匹配
- **THEN** worker 不替换现有文件且不更新本地 revision，可重新下载该文件

#### Scenario: 不删除托管外文件
- **WHEN** worker 完成一次同步而本地存在 manifest 之外的文件
- **THEN** worker 保留这些文件，不删除非托管目录

### Requirement: 数据版本匹配与过期任务
远程任务 SHALL 记录创建时的 manifest `revision`；worker 只在本地 revision 与任务要求一致时领取。manifest 更新后，尚未领取且 revision 过期的任务 SHALL 标记为失败并提示重新提交，执行中任务上传时 revision 已过期则拒绝结果并标记失败。

#### Scenario: 节点数据版本落后时等待同步
- **WHEN** worker 本地 revision 低于任务要求的 revision
- **THEN** 云端不向该 worker 派发该任务，worker 先同步数据

#### Scenario: 数据更新后旧任务不长期排队
- **WHEN** 云端 manifest 更新而队列中某远程任务仍记录旧 revision
- **THEN** 云端将该任务标记为 `failed`，错误信息提示“行情数据已更新，请重新提交回测”

### Requirement: worker 模式同步互斥
worker 模式的数据同步 SHALL 与本地盘后/自动数据同步互斥；模式切换通过重启生效，不在同一进程中同时运行本地数据拉取和 worker 同步。

#### Scenario: worker 模式仅由 worker 同步
- **WHEN** TSP 以 worker 模式启动
- **THEN** 本地盘后同步、自动行情拉取和其他数据写入后台服务不启动，数据更新仅由云端 manifest 同步执行
