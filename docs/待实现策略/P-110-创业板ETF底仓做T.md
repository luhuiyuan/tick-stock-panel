# P-110 创业板ETF底仓做T

- **记录日期**：2026-12-20
- **状态**：待实现 / 待验证
- **来源**：抖音「剑平财富自由」；视频 ID `7708696794787548425`
- **策略类型**：日内做T
- **视频标题**：全年死磕一只创业板ETF，反复做T 全年死磕一只创业板ETF，反复做T
- **原始链接**：https://www.iesdouyin.com/share/video/7708696794787548425/?region=CN&mid=7708697411828452159&u_code=14h3afe8l&did=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&iid=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&with_sec_did=1&video_share_track_ver=&titleType=title&share_sign=WFkPuC8KqofbPHsJr9W6PCE86PsfZKtcCKMOwrSn3xk-&share_version=400000&ts=1797726108&from_aid=1128&from_ssr=1&share_track_info=%7B%22link_description_type%22%3A%22%22%7D

## 1. 视频内容摘要

- 前提：A股及创业板ETF是T+1，做T必须先用昨日以前持有的底仓，变相T+0；当天新买部分不能卖。
- 正T（先买后卖）：适合趋势向上或开盘流畅下跌时低吸；底仓1万份，底背离+小绿柱金叉时先买5000份，顶背离+小红柱死叉时再卖5000份。
- 反T（先卖后买）：适合趋势向下或开盘波段上涨时高抛；高位先卖5000份，底背离+小绿柱金叉再接回5000份，底仓数量不变、赚差价降成本。
- 高抛信号：顶背离（价格创新高而指标不创新高，或价格不创新高指标继续走低也算）+ MACD小红柱死叉。小红柱=该红柱比前面红柱小，且比前面绿柱也小，是相对大小非绝对大小。
- 低吸信号：底背离（价格创新低而指标不创新低）+ MACD小绿柱金叉。小绿柱=比前面绿柱小且比前面红柱也小。
- 纪律：横盘震荡无名显波段不做；只吃部分波段不追求买卖极值；不符合预期果断止损，绝不能让做T变被动加仓。
- 成本：选规模大、成交额高的ETF（如159915），ETF免印花税、佣金低；跨境/证券/黄金ETF才T+0，创业板ETF不是。
- 需分钟级MACD与背离识别，原文未给背离的严格算法。

## 3. 与系统落地的关系


## 4. 实现前待确认问题


## 5. 建议验证路径


## 6. 风险与限制

- 视频观点具有主观性，未提供完整回测统计，参数需自行验证。
- 本条目仅为策略研究记录，不构成投资建议。
