# 回测表现研究正式输入发布契约（v1）

首版不提供接口或上传按钮来伪造正式历史数据。部署方将已经审批、可复现的输入发布到配置的数据目录；后台只读校验，校验通过后自动登记**待人工确认**的候选计划。缺文件、依赖不符或信号成绩不符时不创建计划、不派发任务。

## 策略候选输入

路径：`backtest_jobs/research_baselines/strategy-v1.json`。它与 `formal-v1.json` 信号历史事实包分开：后者用于信号预测价值评估，不能代替策略成交用的历史日线快照。

```json
{
  "format": "tsp.performance.strategy-candidates.v1",
  "signal_baseline": "formal-v1.json 对应的 FrozenSignalBaseline 版本摘要",
  "snapshot": {
    "job_id": "已发布引擎研究任务摘要",
    "node_id": "已发布日K快照节点 ID",
    "snapshot_id": "已发布日K快照摘要"
  },
  "start": "2023-01-03",
  "end": "2025-12-31",
  "sell": {
    "exit_signals": [],
    "stop_loss": null,
    "take_profit": null,
    "trailing_stop": null,
    "trailing_take_profit_activate": null,
    "trailing_take_profit_drawdown": null,
    "max_hold_days": 5
  },
  "holding_days": 5,
  "costs": {
    "fees_pct": 0.0002,
    "commission_pct": 0.0002,
    "stamp_tax_pct": 0.0005,
    "slippage_bps": 5
  },
  "selection": {
    "min_trades": 30,
    "min_exit_days": 10,
    "min_mean": 0,
    "min_median": 0,
    "max_mean_drop": 0.01,
    "max_win_rate_drop": 0.05
  },
  "max_signals": 8,
  "max_pairs": 8,
  "dependencies": {
    "backtest_jobs/engine_jobs/<已发布快照所需文件>": "64 位小写十六进制 SHA-256",
    "instruments/<本回测依赖的标的资料>.parquet": "64 位小写十六进制 SHA-256"
  }
}
```

字段要求：

- 清单字段必须精确且完整；`signal_baseline` 必须等于当前已校验的正式信号基准版本，日期必须属于该基准冻结交易日历，起始日早于结束日。
- `snapshot` 必须引用现有引擎研究**已发布**的日线快照，快照范围覆盖回测窗口，且能提供现有策略回测要求的原始日K与完整复权因子。`snapshot_id`、任务发布状态和制品摘要由现有引擎研究契约验证。
- `sell` 必须精确包含全部字段。退出信号为空时，止损、止盈、移动规则或 `max_hold_days` 至少启用一项。字段沿用研究态策略既有校验与现有执行语义，不在此定义第二套撮合算法。
- `holding_days` 是现有全量回测的尾部观察天数，不等同于 `max_hold_days`。
- `costs` 明确包含现有策略回测使用的费用、印花税与滑点输入；`selection` 使用现有 `SelectionRules` 指标口径。门槛需由非最终研究样本定标，不能把示例数字当作生产推荐值。
- `max_signals` 限制入选单信号数，`max_pairs` 限制其后生成的双信号 AND 组合数；总计划不会超过确认批次上限。只从当前版本、同一正式基准、初检达标且预期跑赢的原始日线信号中选择；不使用本机初检、扫参变体、分钟信号或旧版本。
- `dependencies` 必须锁定快照/执行依赖。系统额外锁定策略清单本身、正式信号事实包以及所用信号和因子的文件摘要。标的资料若供快照回测派生字段使用，也必须在发布清单中锁定。任务执行、筛选与入库时重新核验依赖，变化即拒绝。

## 状态及安全边界

后台每次对账仅登记不可变研究计划。缺少该清单时显示“尚未发布正式策略研究快照和统一卖出规则”；存在初检中的信号时显示等待状态；无达标信号时明确显示暂无候选。清单字段或依赖校验失败会返回数据不足及具体校验原因。人工确认计划后才加入既有异步回测队列，继续使用 `mode=full`、双侧 `open_t+1` 和 `candidate_execution`。本机研究仍独立运行，不升级为正式成绩。

## 正式信号基准换版

先发布并保留按版本锁定的事实文件，最后原子替换 `formal-v1.json`。队列对账发现清单新增或换版时重新核验；未变化的清单不会反复扫描事实包。校验失败后，应在修正文件并核验依赖后重新发布清单。换版不删除旧版本报告，也不改写已排队作业绑定的数据。正式基准不可用时继续走本机研究，不把本机成绩标为正式。

## 普通日线策略正式初检（可选）

`strategy-v1.json` 可额外包含 `initial_checks`，按正式策略 ID 提供计算指纹及额外依赖。未配置时保留原有本机初检：

```json
{
  "initial_checks": {
    "strategy_id": {
      "fingerprint": "表现接口返回的策略计算指纹",
      "dependencies": {
        "financials/shares/part.parquet": "64 位小写十六进制 SHA-256"
      }
    }
  }
}
```

发布方仅列入已经核对完整执行依赖、可离线复现的版本。依赖合并活动正式信号事实包、共同依赖及逐策略依赖，同一路径不得给出不同摘要。清单必须覆盖现有引擎实际读取的标的资料、股本以及策略特有的信号、因子、财务、扩展过滤及其他可变文件；不能锁定的动态或外部输入不得按正式版本发布。运行前后检查摘要和策略版本，依赖变化不发布正式成绩。历史证据可从任务池查看，不覆盖旧报告。

初检使用清单的窗口、日线快照、次日开盘成交、尾部观察天数及成本，仍执行策略自身的入场和卖出定义，不使用候选卖出模板。初检只使用 `selection` 中的绝对样本与交易收益门槛，不套用候选对照门槛，也不会进入候选审核。快照必须覆盖实际预热和尾部观察所需日期。没有匹配指纹、快照无效或依赖无法校验时，若有本机日线则继续跑本机研究。

验收步骤见[回测表现研究测试说明](performance-research-testing.md)。
