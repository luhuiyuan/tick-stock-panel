"""全局规则库默认配置与种子规则。

口径说明（与 openspec/changes/global-rulebook-evolution 对齐）:
- 评估只看绝对收益，不引入外部基准；
- 数据源不提供历史 ST/停牌/退市/次新状态，评估不做资格过滤并标注幸存者偏差；
- 涨跌停使用不复权价 + 板块默认幅度（10%/20%/30%），不识别历史 ST 5% 档；
- 行业归属只有当前快照，历史回测不启用行业约束。
"""
from __future__ import annotations

from copy import deepcopy

WEIGHT_MIN = 0.2
WEIGHT_MAX = 2.0
WEIGHT_INIT = 1.0
WEIGHT_STEP = 0.2

SOURCES = ("面板录入", "对话转写", "MCP", "种子规则")

DEFAULT_SETTINGS: dict = {
    # 评估窗口
    "eval_years": 5,
    "mature_offset": 5,          # 评估窗口前移的交易日数，保证 5 日持有期成熟
    "main_window": 60,           # 月末调权主窗口（交易日）
    "aux_window": 20,            # 月末调权辅助窗口（交易日）
    "holdout_months": 6,         # 候选准入留出窗口（自然月，6~12）
    "horizons": [1, 5, 10, 20],
    "default_hold_days": 5,
    # 漏斗与仓位
    "pool_threshold": 0.5,       # 软规则加权总分入池线
    "top_n": 50,                 # 入池数量上限
    "buy_threshold": 1.0,        # 买入信号加权门槛
    "sell_threshold": 1.0,       # 普通卖出信号加权门槛
    "max_positions": 10,
    "single_position_cap": 0.10,
    "max_exposure": 0.80,
    "industry_cap": 0.30,
    "cash_floor": 0.05,
    "drawdown_brake": 0.15,      # 组合回撤超过该值后总仓上限减半
    "vol_target": 0.25,          # 年化波动率反向缩放目标
    # 流动性 / 成交
    "liquidity_min_amount": 2.0e7,
    "amount_participation": 0.02,
    "commission_pct": 0.00025,
    "min_commission": 5.0,
    "stamp_tax_pct": 0.001,
    "slippage_pct": 0.002,
    "initial_cash": 1_000_000.0,
    # 准入与调权
    "min_eval_samples": 30,
    "min_signal_samples": 10,
    "min_discrimination": 0.001,
    "min_rank_ic": 0.005,
    "min_icir": 0.0,
    "min_monotonicity": 0.3,
    "min_win_rate": 0.48,
    "min_net_return": 0.0,
    "min_t_stat": 0.5,
    "min_portfolio_return": -0.10,   # 候选组合回测复核：开发窗口绝对收益下限
    "min_portfolio_sharpe": -1.0,    # 候选组合回测复核：开发窗口夏普下限
    "multiple_testing_base_t": 1.2,
    "correlation_threshold": 0.85,
    "top_pct": 0.30,
    "bottom_pct": 0.30,
    "confirm_months": 2,
    "disable_tail_months": 2,
    "extreme_drop_pct": 0.05,
    # 通知（复用现有飞书 Webhook 默认通道 id=feishu；0=关闭，1=开启）
    "feishu_push_enabled": 0,
    # 模拟组合风控默认
    "risk_stop_loss_pct": 0.05,
    "risk_take_profit_pct": 0.10,
    "risk_max_hold_days": 10,
    "data_note": "仅使用现有日线覆盖样本；无历史 ST/停牌/退市/新股资格，存在幸存者偏差；涨跌停按不复权价与板块默认幅度近似，不识别历史 ST 5%；复权价用于指标与收益计算；绝对价格阈值使用不复权原始价。",
}


def seed_rules() -> list[dict]:
    """首批种子规则与信号，统一以权重 1.0 冷启动生效。"""
    return [
        {
            "id": "seed_above_ma60",
            "name": "股价在60日线以下剔除",
            "type": "hard_rule",
            "description": "硬规则：收盘价低于 60 日均线的股票一票否决。",
            "conditions": [{"left": "close", "op": "<", "right": "field:ma60"}],
            "hard_exclude": True,
            "weight": WEIGHT_INIT,
            "status": "active",
            "locked": False,
            "source": "种子规则",
            "version": 1,
        },
        {
            "id": "seed_recent_limit_up",
            "name": "近期涨停过加分",
            "type": "soft_rule",
            "description": "软规则：近 5 个交易日内出现涨停则加分。",
            "conditions": [{"left": "limit_up_5d", "op": ">=", "right": "1", "weight": 1.0}],
            "threshold": 1.0,
            "weight": WEIGHT_INIT,
            "status": "active",
            "locked": False,
            "source": "种子规则",
            "version": 1,
        },
        {
            "id": "seed_volume_expand",
            "name": "放量加分",
            "type": "soft_rule",
            "description": "软规则：成交量高于 5 日均量 1.5 倍则加分。",
            "conditions": [{"left": "vol_ratio_5d", "op": ">=", "right": "1.5", "weight": 1.0}],
            "threshold": 1.0,
            "weight": WEIGHT_INIT,
            "status": "active",
            "locked": False,
            "source": "种子规则",
            "version": 1,
        },
        {
            "id": "seed_limit_up_pullback",
            "name": "涨停回调买入",
            "type": "buy_signal",
            "description": "买入信号：近 5 日涨停过，随后回调 2%~7% 且不破 20 日线。",
            "conditions": [
                {"left": "limit_up_5d", "op": ">=", "right": "1"},
                {"left": "change_pct", "op": "<=", "right": "-0.02"},
                {"left": "change_pct", "op": ">=", "right": "-0.07"},
                {"left": "close", "op": ">=", "right": "field:ma20"},
            ],
            "weight": WEIGHT_INIT,
            "status": "active",
            "locked": False,
            "source": "种子规则",
            "version": 1,
        },
        {
            "id": "seed_break_ma20",
            "name": "跌破20日线卖出",
            "type": "sell_signal",
            "description": "普通卖出信号：持仓标的收盘跌破 20 日线。",
            "conditions": [{"left": "close", "op": "<", "right": "field:ma20"}],
            "weight": WEIGHT_INIT,
            "status": "active",
            "locked": False,
            "source": "种子规则",
            "version": 1,
        },
        {
            "id": "seed_risk_sell",
            "name": "风控卖出（止损/止盈/到期）",
            "type": "risk_sell",
            "description": "风控类：止损 5%、止盈 10%、最长持有 10 个交易日，任一触发即卖。",
            "params": {"stop_loss_pct": 0.05, "take_profit_pct": 0.10, "max_hold_days": 10},
            "weight": WEIGHT_INIT,
            "status": "active",
            "locked": True,
            "source": "种子规则",
            "version": 1,
        },
    ]


def default_state() -> dict:
    return {"rules": [], "initialized": False}


def default_settings_copy() -> dict:
    return deepcopy(DEFAULT_SETTINGS)
