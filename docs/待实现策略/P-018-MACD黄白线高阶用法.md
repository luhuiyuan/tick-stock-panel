# P-018 MACD黄白线高阶用法

- **记录日期**：2026-12-20
- **状态**：资料记录 / 非策略
- **来源**：抖音「财经班长」；视频 ID `7686751346808114467`
- **策略类型**：技术指标 / MACD认知
- **视频标题**：MACD指标精讲
- **原始链接**：https://www.iesdouyin.com/share/video/7686751346808114467/?region=CN&mid=7686751329707952959&u_code=14h3afe8l&did=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&iid=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&with_sec_did=1&video_share_track_ver=&titleType=title&share_sign=gkljNbyLyXBP0e6BfnMJZydxfkdSUP5W22Hy85npwJo-&share_version=400000&ts=1797726124&from_aid=1128&from_ssr=1&share_track_info=%7B%22link_description_type%22%3A%22%22%7D

## 1. 视频内容摘要

- MACD由DIF白线、DEA黄线、红绿柱、零轴五大元素组成；DIF代表短期成本（EMA12-EMA26），DEA代表中期成本，差值反映中短期持仓成本分歧。
- 黄白线级别大于红绿柱；背离不代表马上见顶/见底，只预示交易者动能变化。
- 多周期：本级别一次金叉/死叉，对应次级别往往有2次以上交叉，可在次级别第二次信号提前埋伏。
- DIF/DEA可套用道氏理论做双底/双顶、趋势线；视频提及‘反转数值’但未公开具体阈值。

## 2. 可量化拆解草案

| 环节 | 视频口径 / 规则 | 量化实现待确认 |
| :--- | :--- | :--- |
| 指标参数 | DIF=EMA12-EMA26, DEA=EMA(DIF,9), MACD柱=2*(DIF-DEA) | 标准参数可调 |
| 趋势 | DIF/DEA在零轴上方为多头成本优势，下方为空头 | filter: DIF>0 / DIF<0 |
| 顶底形态 | DIF/DEA双底、双顶或趋势线破位 | 用摆动点识别；待量化 |
| 多周期 | 日线金叉在次级别有多次交叉，可用次级别确认 | 大周期+小周期共振 |
| 反转数值 | 作者未给出具体公式/阈值 | 无法实现，待补充 |

## 3. 与系统落地的关系

- 属于指标认知讲解，缺少明确买卖规则，暂不直接进入信号库。
- 可作为MACD类信号的设计参考（多周期、黄白线形态、零轴位置）。

## 4. 实现前待确认问题

1. ‘黄白线五大核心用法’中具体量化规则有多少可落地？
2. 视频所说的‘反转数值’是什么？没有给出则无法实现。
3. MACD参数是否固定12/26/9？
4. 多周期确认用什么级别组合？

## 5. 建议验证路径

1. 若要实现，先拆成标准MACD规则（零轴、金叉、背离、双底）分别做事件研究。

## 6. 风险与限制

- 视频只讲认知与片段案例，核心‘反转数值’未公开，无法完整复现。
- 本条目仅为策略研究记录，不构成投资建议。
