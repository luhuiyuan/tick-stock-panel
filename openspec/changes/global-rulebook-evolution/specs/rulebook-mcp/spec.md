# 规则库 MCP 接口

## Purpose

定义外部 Agent（Claude Code / Codex 等）通过 MCP 访问全局规则体系的权限边界与可执行操作。

## ADDED Requirements

### Requirement: MCP 只读与候选提交权限
外部 Agent 经 MCP SHALL 可以查询规则库、信号库、权重与表现数据，运行回测与单规则评估，并提交新的规则/信号候选及其评估结果；外部 Agent SHALL NOT 通过 MCP 直接启用规则、修改权重、停用/删除规则或回滚版本。

#### Scenario: Agent 尝试启用规则
- **WHEN** 外部 Agent 通过 MCP 请求把一条候选直接设为生效
- **THEN** 系统拒绝该操作，候选仍须经用户确认

### Requirement: MCP 候选与人工候选同流程
经 MCP 提交的候选 SHALL 进入与人工录入相同的候选审核流程，经过单规则统计与组合复核后提交用户确认，无自动生效通道。

#### Scenario: MCP 提交候选
- **WHEN** 外部 Agent 提交一条新买入信号候选
- **THEN** 该候选进入候选审核列表，完成评估后等待用户确认

### Requirement: 外部访问审计与凭据隔离
MCP 的查询与提交操作 SHALL 记录调用者与操作日志；外部 Agent 的访问凭据 SHALL 与本地面板登录会话隔离，并按最小权限授予。

#### Scenario: 审计可追溯
- **WHEN** 外部 Agent 查询表现或提交候选
- **THEN** 系统记录该次访问的身份、时间与操作内容，可供审计查看