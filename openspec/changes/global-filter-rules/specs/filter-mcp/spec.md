# 过滤规则 MCP

## Purpose

定义外部 Agent 参与过滤规则挖掘的权限边界：可以查询、可以提交候选、可以读验证结果，但不能启用、不能改定义。

## ADDED Requirements

### Requirement: MCP 只读查询
MCP SHALL 提供只读能力：列出信号库信号、查询已注册过滤规则及其状态与验证结果、查询每日池子与剔除清单。

#### Scenario: 查询规则库现状
- **WHEN** 外部 Agent 查询当前过滤规则
- **THEN** 返回每条规则的引用信号、状态、验证摘要与剔除比例

### Requirement: MCP 可提交候选并轮询
MCP SHALL 允许提交过滤规则候选，候选 SHALL 只引用信号库中已存在的信号。提交 SHALL 立即返回候选标识与待验证状态，验证在后台执行；外部 Agent SHALL 通过查询接口轮询结果，避免长周期验证导致超时与重复提交。

#### Scenario: 提交需要长周期验证的候选
- **WHEN** 外部 Agent 提交一条需要全市场多年数据的候选
- **THEN** 接口立即返回待验证状态，Agent 通过轮询获取结论

### Requirement: MCP 不能启用或修改
MCP SHALL NOT 提供启用、停用、删除过滤规则或修改信号定义的能力，相关请求 SHALL 被拒绝并返回可读原因。

#### Scenario: 尝试启用规则
- **WHEN** 外部 Agent 请求启用一条待确认候选
- **THEN** 系统拒绝，并提示需由用户在面板确认

#### Scenario: 尝试修改信号
- **WHEN** 外部 Agent 请求修改信号库中的信号条件
- **THEN** 系统拒绝，并提示信号定义只能在信号库页面修改