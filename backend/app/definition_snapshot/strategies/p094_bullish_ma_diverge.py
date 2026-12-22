"""此前四均线粘合（相对乖离≤2%），当日MA5>MA10>MA20>MA60且乖离放大、收盘站上MA5，按多头排列首次向上发散买入；跌破MA20离场。"""
import polars as pl

META = {
    "id": "p094_bullish_ma_diverge",
    "name": "P094 均线粘合向上发散",
    "description": "此前四均线粘合（相对乖离≤2%），当日MA5>MA10>MA20>MA60且乖离放大、收盘站上MA5，按多头排列首次向上发散买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P094', '均线排列', '向上发散'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'change_pct': 0.5, 'uf_p115_ma_spread4': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p094_bullish_ma_diverge_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
