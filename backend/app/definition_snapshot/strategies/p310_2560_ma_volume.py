"""P310 2560量价趋势（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p310_2560_ma_volume",
    "name": "P310 2560量价趋势",
    "description": "股价突破或回踩25日均价线，同时5日均量线与60日均量线金叉或回踩企稳后重新放量时买入；收盘跌破MA25离场。",
    "tags": ["待实现策略", "P-310", "均线", "量价"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p310_ma25_slope_1d": 0.5, "uf_p310_vol_ratio_5_60": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p310_2560_buy"]
EXIT_SIGNALS = ["csg_p310_break_ma25_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
