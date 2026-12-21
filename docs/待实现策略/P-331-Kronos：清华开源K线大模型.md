# P-331 Kronos：清华开源K线大模型

- **记录日期**：2026-12-20
- **状态**：资料记录 / 非策略
- **来源**：抖音「程序员三千」；视频 ID `7542490764418747663`
- **策略类型**：AI量化工具
- **视频标题**：清华大学信息科学研究院开源、专门为k线设计的模型
- **原始链接**：https://www.iesdouyin.com/share/video/7542490764418747663/?region=CN&mid=7542490765948111642&u_code=14h3afe8l&did=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&iid=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&with_sec_did=1&video_share_track_ver=&titleType=title&share_sign=R5lroDL8ZPQzIQm5ky9ivUftlm4AEG2J_uFngJ47BIw-&share_version=400000&ts=1797726194&from_aid=1128&from_ssr=1&share_track_info=%7B%22link_description_type%22%3A%22%22%7D

## 1. 视频内容摘要

- 介绍清华信息科学研究院开源的Kronos金融K线基础模型：基于全球45+交易所海量K线数据训练，采用K-line Tokenizer + 自回归Transformer预训练；开源多个规模（Kronos-small/medium/large，参数约4.1M/24.7M/102.3M）及Tokenizer，可在Hugging Face获取。
- 宣称只需几行代码即可用KronosPredictor进行K线预测，称对国内沪深市场适配较好。

## 3. 与系统落地的关系

- A
- I
- 预
- 测
- 工
- 具
- /
- 模
- 型
- 资
- 源
- ，
- 非
- 具
- 体
- 交
- 易
- 策
- 略
- 。

## 4. 实现前待确认问题

1. 视频未给出预测信号如何转化为买卖规则、阈值与回测结果；预测准确率与收益未验证。

## 5. 建议验证路径

1. 如需使用，应作为预测因子接入现有回测框架，严格样本外验证，不可直接作为交易信号。

## 6. 风险与限制

- 模型预测能力与金融实用性未经独立验证；宣称不采信；依赖算力。
- 本条目仅为策略研究记录，不构成投资建议。

## 7. 备注

工具/模型介绍类，非策略；可留作后续AI因子研究参考。
