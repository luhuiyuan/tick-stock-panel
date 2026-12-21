# P-326 平均K线+EMA200+StochRSI策略另一回测

- **记录日期**：2026-12-20
- **状态**：待实现 / 待验证
- **来源**：抖音「Raykiibaba的小课堂」；视频 ID `7629753234353794175`
- **策略类型**：趋势跟踪
- **视频标题**：解密网红交易策略：从一个月100美元到7万美元 本视频不鼓励任何加密货币投资，仅为投资策略分享，不做任何投资建议。请勿相信任何评论区中任何引导投资的话术！
- **原始链接**：https://www.iesdouyin.com/share/video/7629753234353794175/?region=CN&mid=7629753091479063311&u_code=14h3afe8l&did=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&iid=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&with_sec_did=1&video_share_track_ver=&titleType=title&share_sign=OUNuepmBc0oPuzQbOahrQUWxVsnECqMsSTcZKXrAzmg-&share_version=400000&ts=1797726191&from_aid=1128&from_ssr=1&share_track_info=%7B%22link_description_type%22%3A%22%22%7D

## 1. 视频内容摘要

- 与P-331同一策略：Heikin Ashi + EMA200 + Stochastic RSI。做多：StochRSI超卖区金叉后不立即进场，等一根实体饱满、几乎无下影线的强绿平均K线且高点高于前一根K线；同时价格在EMA200上方。做空镜像。
- 比特币1小时图连续模拟100次交易（约148天）：总账户利润约+240%，胜率不高，靠少数回报超5倍的大行情弥补小亏。
- 原爆款视频称100美元一个月变7万美元（700倍），实际测试约100美元→340美元，能盈利但远没有宣传夸张。

## 2. 可量化拆解草案

| 环节 | 视频口径 / 规则 | 量化实现待确认 |
| :--- | :--- | :--- |
| H | e | i |
| 止 | 损 | ： |
| 每 | 笔 | 风 |

## 3. 与系统落地的关系

- 趋
- 势
- 跟
- 随
- 买
- 入
- 信
- 号
- （
- 已
- 做
- 回
- 测
- 验
- 证
- ）
- 。

## 4. 实现前待确认问题

1. StochRSI参数与强K线无下影容差未给；A股T+1。

## 5. 建议验证路径

1. 同P-331/P-350，可合并一次复现。

## 6. 风险与限制

- 胜率低、心理压力大；加密1h回测不代表A股；宣称700倍不采信。
- 本条目仅为策略研究记录，不构成投资建议。

## 7. 备注

与P-331、P-350重复同一策略，补充回测结果。
