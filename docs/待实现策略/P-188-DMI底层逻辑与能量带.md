# P-188 DMI底层逻辑与能量带

- **记录日期**：2026-12-20
- **状态**：待实现 / 待验证
- **来源**：抖音「风向云」；视频 ID `7699844399303380287`
- **策略类型**：DMI/趋势质量
- **视频标题**：DMI指标的底层密码。 DMI（趋向指标）底层逻辑——方向、力量、状态一次看全。
- **原始链接**：https://www.iesdouyin.com/share/video/7699844399303380287/?region=CN&mid=7699844500467649306&u_code=14h3afe8l&did=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&iid=MS4wLjABAAAANwkJuWIRFOzg5uCpDRpMj4OX-QryoDgn-yYlXQnRwQQ&with_sec_did=1&video_share_track_ver=&titleType=title&share_sign=Rbbr_tvl1M_59rTp5IkPU4EG96o2qey3fcCYwPXhM.M-&share_version=400000&ts=1797726138&from_aid=1128&from_ssr=1&share_track_info=%7B%22link_description_type%22%3A%22%22%7D

## 1. 视频内容摘要

- 公式：TR=max(当日高-低, |高-昨收|, |低-昨收|)；HD=今日高-昨日高，LD=昨日低-今日低；DMP=Σ(H D>0且HD>LD时取HD)（N=14），DMM=Σ(LD>0且LD>HD时取LD)；PDI=DMP/TR、MDI=DMM/TR；ADX/ADXR 衡量PDI与MDI的差距及差距的移动平均。
- 含义：PDI/MDI定方向（谁占优），差值/ADX/ADXR定趋势质量，差距越大越一边倒。
- 用法一：红绿能量带（多能量线在空能量线上方=红带多头主导，下方=绿带空头主导）定方向；ADX在25上方趋势有质量，ADX<25时色带再红也是假信号、忽略。
- 用法二：个股多能量（白线）叠加大盘多能量（粉线）；白线>粉线说明个股多头推进力强于大盘=真强，优先关注；白线<粉线只是跟随，忽略。白线上穿粉线可标紫色柱提醒独立走强。
- 作者称做成了改进DMI指标（多空能量带+信号标）；本质仍是经典DMI/ADX过滤体系，阈值仅给出ADX 25，参数N=14、M=6；无回测数据。

## 3. 与系统落地的关系


## 4. 实现前待确认问题


## 5. 建议验证路径


## 6. 风险与限制

- 视频观点具有主观性，未提供完整回测统计，参数需自行验证。
- 本条目仅为策略研究记录，不构成投资建议。
