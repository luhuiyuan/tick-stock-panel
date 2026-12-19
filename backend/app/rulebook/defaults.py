"""全局过滤规则默认配置。

口径说明（与 openspec/changes/global-filter-rules 对齐）:
- 过滤规则只有一条语义：信号命中 = 不可操作 = 剔除；
- 可操作池 = 全市场 − 所有启用过滤规则命中并集；不设数量上限、评分、权重；
- 评估只看绝对收益：剔除组 vs 保留组，区分度 = 保留组均值 − 剔除组均值；
- 数据源不提供历史 ST/停牌/退市/新股状态，评估报告必须标注口径限制。
"""
from __future__ import annotations

from copy import deepcopy

SOURCES = ("面板录入", "MCP")
RULE_STATUSES = ("candidate", "active", "disabled", "rejected")

DEFAULT_SETTINGS: dict = {
    # 评估窗口
    "eval_years": 5,
    "holdout_months": 6,             # 最近 6 个自然月为留出窗口
    "horizons": [1, 5, 10, 20],      # 多持有窗口（交易日）
    "main_horizon": 5,               # 主判定窗口（交易日）
    # 单条过滤规则准入
    "min_eval_samples": 100,         # 开发窗口有效剔除样本数下限
    "min_discrimination": 0.0005,    # 主窗口区分度下限（0.05%）
    "max_negative_month_ratio": 0.40,  # 按月区分度为负的月份占比上限
    "max_removal_ratio": 0.60,       # 每日平均剔除比例上限
    "min_pool_size": 200,            # 叠加已启用规则后的日均池子规模下限
    "min_pool_ratio": 0.05,          # 叠加后的日均池子占全市场比例下限
    # 误杀机会成本
    "false_kill_top_pct": 0.10,      # 剔除组内后续涨幅前 10% 样本
    "strong_gain_threshold": 0.10,   # 显著大涨阈值（+10%）
    # 冗余判定：与某条启用规则命中重叠率 >= 阈值且边际区分度 <= 下限
    "redundancy_threshold": 0.80,
    "data_note": (
        "仅使用本地可得日线样本；数据源无历史 ST、停牌、退市、新股资格状态，"
        "过滤只能基于当日可得状态，历史评估结果可能偏乐观；复权价用于指标与收益计算，"
        "绝对价格阈值使用不复权原始价，涨跌停按不复权价与板块默认幅度近似。"
    ),
}


def default_settings_copy() -> dict:
    return deepcopy(DEFAULT_SETTINGS)