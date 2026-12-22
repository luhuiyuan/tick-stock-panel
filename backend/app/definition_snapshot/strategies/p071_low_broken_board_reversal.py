"""当日最高触及涨停价但收盘未封住（炸板），60日价格区间位置<20%且相对5日均量<1.5倍时买入，博弈低位炸板后的短线反弹；跌破MA10离场。"""
import polars as pl

META = {
    "id": "p071_low_broken_board_reversal",
    "name": "P071 低位缩量炸板反弹",
    "description": "当日最高触及涨停价但收盘未封住（炸板），60日价格区间位置<20%且相对5日均量<1.5倍时买入，博弈低位炸板后的短线反弹；跌破MA10离场。",
    "tags": ['待实现策略', 'P071', '炸板', '低位', '量价'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'change_pct': 0.5, 'uf_p067_range_position_60': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p071_low_broken_board_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
