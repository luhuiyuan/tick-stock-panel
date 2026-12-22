"""P-188-DMI底层逻辑与能量带（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p188_dmi_energy_band",
    "name": "P188 DMI多空能量带趋势",
    "description": "DMI(14,6)：+DI在-DI上方且ADX>25时买入，+DI跌破-DI离场；对应红带多头主导且趋势有质量的过滤口径。",
    "tags": ["待实现策略", "P188", "DMI"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p188_dmi_bull_adx_buy"]
EXIT_SIGNALS = ["csg_p188_dmi_bear_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
