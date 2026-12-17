# tick-stock-panel MCP 服务器

通过 stdio MCP 将工作台的公开接口交给 AI 客户端，用于查行情、读扩展表和策略、核对告警及运行回测。这份指南对应当前 TSP 候选工作区。

```
AI 客户端 ⇄ MCP stdio (本服务器) ⇄ HTTP + Bearer Token ⇄ 面板开放网关
```

权限、限流、契约全部复用面板的开放接口层 — 本服务器只是一层薄桥, 面板侧的 Token scope 是最终权威。

## 准备

1. 启动工作台，按需同步数据。打开「设置 → 开放接口 → 新建 Token」，勾选「用于本机 MCP」和任务所需权限。
2. 保存仅显示一次的 Token 到客户端环境。准备 Python 3.11+、uv 和本项目的 `mcp-server` 目录。

## 配置到 MCP 客户端

下面是采用 `mcpServers` 配置的 stdio 客户端示例。将目录替换为本机的实际绝对路径。

```json
{
  "mcpServers": {
    "tick-stock-panel": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/tick-stock-panel/mcp-server", "run", "--frozen", "tsp-mcp-server"],
      "env": {
        "TSP_BASE": "http://127.0.0.1:3018",
        "TSP_TOKEN": "tspmcp_xxxx",
        "TSP_SCOPES": "read:market,read:ext,read:analysis"
      }
    }
  }
}
```

- `TSP_BASE` 默认为 `http://127.0.0.1:3018`。只能直连后端的 HTTP 或 HTTPS 端口，允许 `127.0.0.1`、`[::1]` 和 `localhost`（固定为 `127.0.0.1`）。不要填写开发前端端口、代理地址或路径。请求不使用环境代理，也不跟随重定向。
- `TSP_TOKEN` 使用以 `tspmcp_` 开头的本机专用令牌。升级时请替换原来的普通令牌并重启 MCP 客户端。旧令牌仍可供普通脚本使用，不再使用的令牌可在面板吊销。
- `TSP_SCOPES`: 逗号分隔, 决定暴露哪些工具 (默认只读三档)。**真正的权限裁决在面板网关** — 声明了没授权的 scope, 调用会得到 403, AI 能看到错误并停止

### 本机访问边界

MCP 只使用 stdio，不监听网络端口。后端要求专用令牌从回环地址直接访问本机地址，拒绝带转发标记的请求，也不签发事件流票据。`API_TOKEN_LOCAL_ONLY=0` 不能解除此限制。普通 API 令牌和网页会话仍沿用原有规则。

Docker 部署时，MCP 进程需要与面板共享网络命名空间才能通过回环地址直连。可在同一容器中运行，或在本机通过 `--network container:TickFlow_Stock_Panel` 启动独立的 MCP 容器。宿主机通过映射端口访问时，后端可能看到网桥地址并拒绝请求。

请勿通过隧道或隐藏来源的代理转发本机接口。后端无法区分这类本机中转和直连，也无法限制客户端拿到结果后是否发送给云端模型。

### 验证连接

在仓库根目录执行。终端先配置 `TSP_TOKEN`，必要时设置 `TSP_BASE`。使用只读权限验证时，Token 应包含 `read:market` 和 `read:analysis`。

```bash
uv --directory mcp-server run --frozen python smoke_test.py
```

冒烟会进行握手、列出工具，并查询标的、市场总览和市场环境。查询示例使用已同步的本地数据。单独运行 `tsp-mcp-server` 时，进程等待客户端在标准输入上发 JSON-RPC 消息。

## 工具清单 (按 scope)

| scope | 工具 | 说明 |
| :--- | :--- | :--- |
| `read:market` | `search_instrument` | 代码/名称/拼音搜标的 |
| | `get_kline` | 标的日K (前复权) |
| | `get_index_kline` | 指数日K |
| | `get_market_overview` | 涨跌家数/成交额/涨停连板/情绪 |
| `read:analysis` | `get_regime_state` | 最新市场环境阶段 |
| | `list_strategies` / `get_strategy_detail` | 策略清单与定义 |
| | `get_recent_alerts` | 最近告警 |
| `read:ext` | `list_ext_tables` / `query_ext_table` | 自有数据表查询 |
| `write:ext` | `write_ext_rows` | 写入扩展表 (进入策略数据面, 慎授) |
| `run:backtest` | `run_backtest` | 通过 Tivelo 运行普通策略回测，沿用默认前复权 |

先让客户端成功调用 `search_instrument`，再把返回的代码交给 `get_kline`。需要回测时从 `list_strategies` 获取本机策略 ID。MCP 回测使用默认前复权。要使用后复权或动态复权，可在面板的「复权方式」选择，或通过 [Open API](../examples/open-api/README.md) 的 `price_basis` 指定。

## 设计说明

- **薄桥原则**: 所有权限/限流/契约由面板网关裁决, 本服务器不持有任何业务逻辑, 面板升级自动受益
- 工具返回原文 JSON, 错误以可读文本返回 — LLM 可据此自行纠正参数
- 更底层的 REST 契约与示例见 [examples/open-api](../examples/open-api/README.md) 与 [docs/features.md → 开放接口](../docs/features.md)

如果工具可见但返回 403，分别核对 Token scope、`TSP_BASE` 和开放接口网络门禁。部署问题或要让 AI 开发扩展，见 [AI 接入指南](../docs/ai-integration.md)。

## 研究 MCP（隔离验收阶段）

研究桥是独立命令 `tsp-research-mcp-server`，不改变上面的普通 stdio 配置。仅在已显式装配研究 HTTP 的隔离宿主使用：`TSP_RESEARCH_BASE` 指向环回 IP 的 HTTP(S) origin，`TSP_RESEARCH_TOKEN` 使用该宿主签发的本机研究凭据。工具共 14 个：`research_capabilities`、`research_evolution_guide`、`research_data_status`、`research_list_inputs`、`research_strategy_parameters`、`research_strategy_ranking`、`research_factor_inputs`、`research_preflight`、`research_submit`、`research_status`、`research_history`、`research_result`、`research_cancel`、`research_release`。策略研究与参数进化先调用只读的 `research_evolution_guide`，按返回的 `evolution-v1` 流程（步骤、约束、失败即停策略、停止条件、汇报字段、与 `capabilities` 一致的限额）执行。策略研究走工作区行情与普通策略回测队列，且每次请求只评估一组参数：先读 `research_data_status`，用 `research_strategy_ranking` 选取目标策略（`ensure_baseline=true` 会为缺失基线排队回测并返回任务号），再读参数域并发起 `research_preflight`；请求为 `{strategy_id, start, end, params?, symbols?, ...}`，省略 `params` 即默认参数基线，`candidates`、`include_baseline`、`objective`、`validation` 等批量字段会直接被拒绝，省略 `symbols` 表示全市场。确认后才用 `research_submit` 提交返回的 `plan_id` 与幂等键。每次提交必须携带本机标识（`X-Research-Client` 请求头，`tsp-research-mcp-server` 默认取主机名，或用 `TSP_RESEARCH_CLIENT` 覆盖；也可用 `client` 参数兜底）：首次提交会自动取得该策略的研究锁（租约 30 分钟无活动自动过期），其他电脑提交同一策略会返回 `STRATEGY_BUSY`，人工锁定的策略返回 `STRATEGY_LOCKED`，结束（含失败或提前停止）必须调用 `research_release` 显式释放。`research_strategy_ranking` 每项带 `research_state`（idle/queued/running/studying/locked）与 `studied`，可用 `exclude_studied=true` 跳过已研究策略；`research_history` 支持按 `strategy_id` 过滤并返回每组参数的区间与基线标记。候选对比与留出区间复核由调用方逐个提交单参数请求并读取各自 `summary.metrics` 完成。因子研究保持原快照链路与请求结构。因子仅评估明确候选或固定权重组合；独立确认缺少日历或逐日资格会拒绝，不会改为探索。

HTTPS Streamable HTTP 仅在本机隔离验证：`make_research_mcp_https` 默认关闭，不挂载到普通工作台。隔离宿主在后端进程中加载本包和锁定 MCP SDK，显式注入研究服务、Host 与 socket 对端白名单，仅使用直连 TLS（关闭 ASGI 代理头解析，不配置转发代理），并使用独立的 HTTPS 研究凭据。真实 Codex CLI/Claude Code 连接及任何远程启用不属于本机验收结论。参见[实施台账](../openspec/changes/qd-style-research-mcp/implementation-plan.md)。

`research_list_inputs(kind="strategy"|"snapshot", offset=0, limit=50)` 返回 `items` 和 `next_offset`（`snapshot` 供因子研究使用）。快照仅显示管理员为当前研究主体发布的条目；空列表不代表引擎无历史。策略列表是普通 Matrix 的待预检定义，输入、参数和依赖仍以预检为准。`research_capabilities` 公布 `limits`、`request_schemas` 和 `examples`；从快照条目取 `snapshot_ref`，并从 `symbols` 选择标的。因子研究仍使用 `start..max_research_end`；策略研究使用 `start..max_strategy_end`，且正式区间最多 366 个自然日（首尾均含）。策略预检从快照内最多向前读取 730 个自然日，按标的和实际参数检查起点前的有效 bar；不足返回 `RESEARCH_DEPENDENCIES_UNVERIFIED`（`missing=warmup`）。相应上界为 `null` 表示无可预检区间。无可优化参数的策略可用 `candidates: []` 只运行基线和适用诊断。`end` 仍是快照的物理覆盖上界，不一定可用于预检。请求 schema 区分显式候选和自动搜索、因子探索和独立确认；日期、参数有效域和历史证据仍由预检核验，先预检后提交。策略预检的 `recommendation_budget` 只说明预算能否达到试验数门槛，不表示推荐通过。
