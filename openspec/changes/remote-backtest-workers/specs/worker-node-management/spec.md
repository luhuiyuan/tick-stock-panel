## ADDED Requirements

### Requirement: 回测节点自动注册与审批
worker 只需配置云端地址即可自动注册并出现在云端回测节点列表中，不需要接入码；云端 SHALL 只允许管理员点击通过且处于启用状态的节点同步数据和领取任务。

#### Scenario: 新节点注册进入待审批
- **WHEN** worker 模式配置云端地址并连接
- **THEN** 云端自动创建状态为 `pending` 的节点记录并返回节点 ID 与节点 token，节点显示在设置「运行模式」tab 的节点列表中，此时不能领取任务或下载数据

#### Scenario: 管理员准入后节点开始工作
- **WHEN** 管理员在设置「运行模式」tab 的节点列表点击「通过」
- **THEN** 节点状态变为 `enabled`，心跳响应允许其同步数据并领取远程回测任务

### Requirement: 节点状态与权限控制
云端 SHALL 支持停用节点、重置节点 token 和删除节点，并立即阻止被停用节点领取新任务；节点当前任务 SHALL 从 `worker_tasks` 关联查询，不在节点表重复保存。

#### Scenario: 停用节点停止派单
- **WHEN** 管理员停用已准入节点
- **THEN** 云端不再向该节点分配新任务，该节点心跳返回停用状态，其 token 不能继续执行未授权操作

### Requirement: 节点状态与版本展示
云端 SHALL 在设置「运行模式」tab（云端模式）展示回测节点列表，包含节点名称、审批/启用状态、最后心跳、TSP 版本、协议版本、本地数据版本和当前任务。

#### Scenario: 协议版本不一致节点不派单
- **WHEN** 节点上报的 `protocol_version` 与云端协议版本不一致
- **THEN** 节点仍可在页面查看并显示需要升级，但云端不向其派发回测任务、不允许下载数据

### Requirement: worker 接口独立认证
worker 接口 SHALL 使用节点 Bearer token 认证，不要求面板 cookie 登录；云端只保存 token 哈希，token 不返回给管理列表或写入普通 preferences。自动注册接口 SHALL 做频率限制并限制 pending 节点数量。

#### Scenario: 未通过节点只能心跳
- **WHEN** `pending` 或 `disabled` 节点调用数据下载或任务领取接口
- **THEN** 云端拒绝请求，只允许其调用心跳和查询自身状态
