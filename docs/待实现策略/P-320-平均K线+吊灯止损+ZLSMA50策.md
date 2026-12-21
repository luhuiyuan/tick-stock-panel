# P-320 平均K线+吊灯止损+ZLSMA50策略验证

- **记录日期**：2026-12-20
- **状态**：待实现 / 待验证
- **来源**：抖音「千千静听」；视频 ID `7630774261268046570`
- **策略类型**：趋势跟踪
- **视频标题**：【指标篇】价值286W美金的80%胜率策略，真的这么神吗？
- **原始链接**：https://www.iesdouyin.com/share/video/7630774261268046570/?region=CN&mid=7095980861472000804&u_code=14h3afe8l&did=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&iid=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&with_sec_did=1&video_share_track_ver=&titleType=title&share_sign=6PVjMDxaA7QFR4n9U..lr72Ove1gIUU6Ks9M.kBKrc0-&share_version=400000&ts=1797726181&from_aid=1128&from_ssr=1&share_track_info=%7B%22link_description_type%22%3A%22%22%7D

## 1. 视频内容摘要

- 图表设置：标准蜡烛图换成Heikin Ashi平均K线；添加Chandelier Exit（Atr周期 1、Atr乘数 2，仅保留买卖信号）；添加ZLSMA均线长度50作为趋势裁判。
- 规则：做多=价格在ZLSMA50上方 且 吊灯止损指标出现买入信号，两者同时满足；做空镜像（均线下方+卖出信号）。
- 止损=入场K线最低点下方（空头最高点上方）；止盈=浮盈达风险1.5倍先减部分仓，剩余仓位跟踪止损（依据吊灯止损/均线转折）直至趋势结束全部离场。
- 100次实测（比特币5分钟图、每笔风险2%账户）：胜率55%（宣传80%），总回报约226%；靠趋势行情的大盈利覆盖震荡小亏。

## 2. 可量化拆解草案

| 环节 | 视频口径 / 规则 | 量化实现待确认 |
| :--- | :--- | :--- |
| H | e | i |
| 趋 | 势 | 过 |
| 触 | 发 | ： |
| 止 | 损 | ： |
| 止 | 盈 | ： |

## 3. 与系统落地的关系

- 趋
- 势
- 过
- 滤
- +
- A
- T
- R
- 吊
- 灯
- 止
- 损
- 的
- 趋
- 势
- 跟
- 随
- 信
- 号
- 。

## 4. 实现前待确认问题

1. TradingView内置Chandelier Exit的ATR周期参数名需核实；ZLSMA定义（零滞后均线公式）未给；'跟踪止损'具体依据未明。
2. 减仓比例未说明。

## 5. 建议验证路径

1. 日线或5分钟数据复现100次交易，统计胜率、盈亏比、总收益；与固定止损/固定止盈对比。
2. 注意Heikin Ashi为合成价格，成交与止损以真实价为准。

## 6. 风险与限制

- 5分钟高频、加密市场；A股T+1不可直接套用；原宣传80%胜率不采信，实测55%。
- 本条目仅为策略研究记录，不构成投资建议。

## 7. 备注

回测结果已附带，与P-331/P-356为同一策略的不同验证，可合并参考。
