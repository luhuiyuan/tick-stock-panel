"""标的维表同步服务。

盘前 9:10 调用 tf.exchanges.get_instruments("SH"/"SZ"/"BJ", type="stock")
获取全量标的元数据，flatten ext 字段，写入 instruments.parquet。

Starter+ 盘后可用 quotes.get(universes) 顺便补充 name。
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from time import sleep

import polars as pl

from app.market_time import cn_today
from app.services.fs_utils import atomic_write_parquet
from app.tickflow import client as tf_client
from app.tickflow.client import get_single_attempt_client as get_client

logger = logging.getLogger(__name__)

_EXCHANGES = {"SH": "沪市", "SZ": "深市", "BJ": "北交所"}
_SZ_RANGES = {"00", "30"}
_RETRY_DELAYS = (1, 2)


class InstrumentSyncError(RuntimeError):
    """名单更新失败。只有原表仍覆盖三市时，盘后任务才能沿用原表。"""

    def __init__(self, reason: str, *, can_reuse: bool) -> None:
        self.can_reuse = can_reuse
        action = "已保留原名单" if can_reuse else "本次未写入，本地暂无完整名单"
        super().__init__(f"股票名单同步失败，{reason}。{action}。请在数据页点击「立即同步」重试。")


def _market_names(markets: Iterable[str]) -> str:
    return "、".join(f"{_EXCHANGES[ex]}（{ex}）" for ex in markets)


def _provider_exchanges(provider) -> tuple[str, ...]:
    """数据源声明的股票市场覆盖范围；未声明或无效时按三市要求。

    qatdx 等基于 pytdx 的源不提供北交所（market=2 直接报错），硬要求 BJ 会让
    维表同步永远失败，这类源需声明 ``instrument_exchanges``。
    """
    declared = getattr(provider, "instrument_exchanges", None)
    if isinstance(declared, (tuple, list, set, frozenset)):
        markets = tuple(ex for ex in _EXCHANGES if ex in declared)
        if markets:
            return markets
    return tuple(_EXCHANGES)


def _coverage_error(symbols: Iterable[str | None], expected: tuple[str, ...],
                    *, allow_extra: bool = False) -> str | None:
    # 首次同步和修复残缺名单也要校验两个深市板块，不能以旧文件的覆盖范围为准。
    # allow_extra: 既有名单里可以有数据源不覆盖的市场（例如切到 qatdx 前留下的 BJ），
    # 只要 expected 覆盖完整即可沿用。
    allowed = tuple(_EXCHANGES) if allow_extra else expected
    markets = set()
    sz_ranges = set()
    seen = set()
    for symbol in symbols:
        code, _, market = (symbol or "").rpartition(".")
        if market not in allowed or len(code) != 6 or not code.isascii() or not code.isdigit():
            return f"{_market_names(allowed)}股票代码或市场异常"
        if symbol in seen:
            return f"{_market_names([market])}股票代码重复"
        seen.add(symbol)
        markets.add(market)
        if market == "SZ":
            sz_ranges.add(code[:2])
    missing = [ex for ex in expected if ex not in markets]
    if missing:
        return f"缺少{_market_names(missing)}数据"
    if "SZ" in expected and (missing_ranges := _SZ_RANGES - sz_ranges):
        return f"缺少深市（SZ）{'、'.join(sorted(missing_ranges))}代码段"
    return None


def _can_reuse(path: Path, expected: tuple[str, ...] = tuple(_EXCHANGES)) -> bool:
    if not path.is_file():
        return False
    try:
        symbols = pl.read_parquet(path, columns=["symbol"], glob=False)["symbol"]
        return _coverage_error(symbols, expected, allow_extra=True) is None
    except Exception as exc:  # noqa: BLE001
        logger.warning("原股票名单无法读取: %s", type(exc).__name__)
        return False


def _flatten_instruments(items: list[dict], *, current_limits: bool = True) -> list[dict]:
    """把 SDK 返回的 Instrument 列表 flatten 成扁平行。"""
    rows = []
    for item in items:
        row = {
            "symbol": item.get("symbol"),
            "name": item.get("name"),
            "code": item.get("code"),
            "exchange": item.get("exchange"),
            "region": item.get("region"),
            "type": item.get("type"),
        }
        ext = item.get("ext") or {}
        row["listing_date"] = ext.get("listing_date", item.get("listing_date"))
        row["total_shares"] = ext.get("total_shares", item.get("total_shares"))
        row["float_shares"] = ext.get("float_shares", item.get("float_shares"))
        row["tick_size"] = ext.get("tick_size", item.get("tick_size"))
        row["limit_up"] = ext.get("limit_up", item.get("limit_up")) if current_limits else None
        row["limit_down"] = ext.get("limit_down", item.get("limit_down")) if current_limits else None
        rows.append(row)
    return rows


def _resolve_provider(provider_name: str):
    from app.data_providers import custom as custom_sources
    from app.data_providers.registry import _PROVIDERS as _builtin_providers

    if provider_name not in _builtin_providers and not custom_sources.is_custom_provider(provider_name):
        return None
    if provider_name in _builtin_providers:
        return _builtin_providers[provider_name]()
    return custom_sources.get_provider(provider_name)


def _custom_instrument_fetcher() -> Callable[[], list[dict]] | None:
    """跟随日 K 数据源。未提供名单接口时才用 TickFlow。"""
    from app.services import preferences

    provider_name = preferences.get_daily_data_provider()
    if provider_name == "tickflow":
        return None
    provider = _resolve_provider(provider_name)
    if provider is None:
        return None
    fetch = getattr(provider, "get_instruments", None)
    if not callable(fetch):
        return None

    expected = _provider_exchanges(provider)

    def fetch_rows() -> list[dict]:
        items = fetch("stock")
        if isinstance(items, pl.DataFrame):
            items = items.to_dicts()
        rows = _flatten_instruments(items or [])
        if not rows:
            return []
        return _enrich_shares_via_provider(provider, rows)

    # 供 _fetch_complete_snapshot 读取该源要求的市场范围，不改变调用契约。
    fetch_rows.instrument_exchanges = expected  # type: ignore[attr-defined]
    return fetch_rows


def _fetch_instruments_via_provider() -> list[dict] | None:
    """兼容旧调用: 尝试从当前非 TickFlow provider 获取并补全标的。"""
    from app.services import preferences

    provider_name = preferences.get_daily_data_provider()
    if provider_name == "tickflow":
        return None
    provider = _resolve_provider(provider_name)
    if provider is None:  # 未知 provider 或没有自定义源
        return None
    if not hasattr(provider, "get_instruments"):
        return None
    try:
        items = provider.get_instruments("stock")
        if isinstance(items, pl.DataFrame):
            items = items.to_dicts()
        items = items or []
    except Exception as e:  # noqa: BLE001
        logger.warning("provider %s get_instruments 失败: %s", provider_name, e)
        return None
    rows = _flatten_instruments(items)
    if not rows:
        # 返回 [] 而非 None 会被上层当成"维表同步成功但 0 行", 直接跳过 tickflow
        # 兜底并静默产出空池。这里显式降级, 让上层走 tickflow 拿一份可用维表。
        logger.warning(
            "provider %s 未返回任何标的, 回退 tickflow 维表", provider_name,
        )
        return None
    logger.info("instruments via %s: %d stocks", provider_name, len(rows))
    rows = _enrich_shares_via_provider(provider, rows)
    return rows


def _current_provider_name() -> str:
    """当前日K数据源名, 仅用于日志; 读取失败不影响同步。"""
    try:
        from app.services import preferences

        return preferences.get_daily_data_provider()
    except Exception:  # noqa: BLE001
        return "unknown"


def _enrich_shares_via_provider(provider, rows: list[dict]) -> list[dict]:
    """用 provider 的权威股本接口补全 get_instruments 未提供的股本字段。

    qatdx 的 get_instruments 只返回标识字段, 真实股本在 get_financials("shares")
    里(由 client.finance 返回 zongguben/liutongguben, 已换算成股)。维表若只靠
    历史维表补全, 而历史维表本身也为空, 会陷入死循环永远 null。这里直接从权威
    源补, 才是治本。

    只在 provider 暴露 get_financials 时进行; 单只失败/超时跳过, 不伪造股本。
    """
    if not hasattr(provider, "get_financials"):
        return rows
    need = [r["symbol"] for r in rows if r.get("total_shares") is None]
    if not need:
        return rows

    by_symbol: dict[str, tuple[float | None, float | None]] = {}
    batch_size = 300
    n_batches = (len(need) + batch_size - 1) // batch_size
    failed_batches = 0
    for start in range(0, len(need), batch_size):
        batch = need[start:start + batch_size]
        try:
            part = provider.get_financials("shares", batch)
        except Exception as exc:  # noqa: BLE001
            failed_batches += 1
            logger.warning(
                "provider %s get_financials(shares) 批次 %d/%d 失败, 该批保持 null: %s",
                getattr(provider, "name", "?"), start // batch_size + 1, n_batches, exc,
            )
            continue
        if part is None or part.is_empty():
            continue
        for s in part.to_dicts():
            by_symbol[s["symbol"]] = (s.get("total_shares"), s.get("float_shares"))
    if not by_symbol:
        if failed_batches:
            logger.warning(
                "provider %s get_financials(shares) 全部 %d 批失败, 维表股本保持 null",
                getattr(provider, "name", "?"), failed_batches,
            )
        return rows

    filled = 0
    for r in rows:
        pair = by_symbol.get(r["symbol"])
        if not pair:
            continue
        tot, flt = pair
        if r.get("total_shares") is None:
            r["total_shares"] = tot if tot is not None else flt
        if r.get("float_shares") is None and flt is not None:
            r["float_shares"] = flt
        if r.get("total_shares") is not None or r.get("float_shares") is not None:
            filled += 1
    logger.info(
        "instruments 股本经 %s.get_financials 权威补全: %d/%d 标的",
        getattr(provider, "name", "?"), filled, len(need),
    )
    return rows


def _fetch_complete_snapshot(path: Path) -> list[dict]:
    """TickFlow 按市场重试。插件一次返回全量，不能拼接不同轮次的残缺名单。"""
    custom_fetch = _custom_instrument_fetcher()
    requests: dict[tuple[str, ...], Callable[[], list[dict]]]
    if custom_fetch is not None:
        # 自定义源按自身声明的市场范围校验；未声明时仍要求三市齐全。
        markets = getattr(custom_fetch, "instrument_exchanges", None)
        requests = {(tuple(markets) if markets else tuple(_EXCHANGES)): custom_fetch}
        current_limits = True
    else:
        tf = get_client()
        requests = {
            (ex,): partial(tf.exchanges.get_instruments, ex, instrument_type="stock")
            for ex in _EXCHANGES
        }
        # 免费接口的限价来自历史行情，不能盖上同步日期当作当日权威价。
        current_limits = tf_client.current_mode() == "api_key"

    complete: dict[tuple[str, ...], list[dict]] = {}
    for attempt, delay in enumerate((0, *_RETRY_DELAYS), start=1):
        if delay:
            sleep(delay)
        failures = []
        for expected, fetch in requests.items():
            if expected in complete:
                continue
            try:
                rows = _flatten_instruments(fetch() or [], current_limits=current_limits)
                reason = _coverage_error((row["symbol"] for row in rows), expected)
                if reason is None:
                    complete[expected] = rows
                    logger.info("instruments %s: %d stocks", "/".join(expected), len(rows))
                    continue
            except Exception as exc:  # noqa: BLE001
                reason = f"{_market_names(expected)}拉取失败"
                # 第三方异常可能包含 URL 和凭证，只记录异常类型。
                logger.warning("get_instruments(%s): %s", "/".join(expected), type(exc).__name__)
            failures.append(reason)
        if not failures:
            return [row for key in requests for row in complete[key]]
        summary = "，".join(failures)
        logger.warning("股票名单第 %d 次同步未完成: %s", attempt, summary)

    required = tuple(ex for key in requests for ex in key)
    raise InstrumentSyncError(
        f"{summary}，已重试 {len(_RETRY_DELAYS)} 次", can_reuse=_can_reuse(path, required),
    )


def sync_instruments(data_dir: Path) -> int:
    """全量同步标的维表 → data/instruments/instruments.parquet。

    返回写入的行数。任一市场重试耗尽则抛出 InstrumentSyncError，不改原文件。
    """
    out = data_dir / "instruments" / "instruments.parquet"
    all_rows = _fetch_complete_snapshot(out)
    df = pl.DataFrame(all_rows)
    df = _preserve_instrument_fields(df, data_dir)
    df = df.with_columns(pl.lit(cn_today()).alias("as_of"))

    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(df, out)

    logger.info("instruments synced: %d rows → %s", df.height, out)
    return df.height


# 股本与静态交易规则字段: 部分行情源的标的维表只有代码/名称/市场/类型。
# 这些字段缺失会让 enriched 的 turnover_rate / 市值为空, 进而让依赖换手率与流通市值的
# 策略筛不出任何标的 —— 因此绝不能用 null 覆盖已有值。涨跌停价随交易日变化，不从旧表继承。
_SHARE_FIELDS = ("listing_date", "total_shares", "float_shares", "tick_size")


def _preserve_instrument_fields(df: pl.DataFrame, data_dir: Path) -> pl.DataFrame:
    """用现有维表补全 provider 未提供的名称、股本和交易规则字段。

    新增标的仍保留 null (没有历史值可用, 不伪造); 只在同一 symbol 上把
    provider 的空值替换为既有值, 并在日志里给出补全规模。
    """
    if "name" in df.columns:
        df = df.with_columns(pl.col("name").cast(pl.Utf8).str.strip_chars().replace("", None))
    available = [c for c in ("name", *_SHARE_FIELDS) if c in df.columns]
    if not available:
        return df
    if all(df[c].null_count() == 0 for c in available):
        return df  # provider 已提供全部字段, 无需补全

    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        logger.warning(
            "instruments provider 缺少标的信息且无历史维表可补全: %s",
            "/".join(c for c in available if df[c].null_count()),
        )
        return df
    try:
        existing = pl.read_parquet(path, glob=False)
    except Exception as e:  # noqa: BLE001
        logger.warning("instruments 历史维表读取失败, 无法补全股本字段: %s", e)
        return df
    if "symbol" not in existing.columns:
        return df

    keep = ["symbol", *[c for c in available if c in existing.columns]]
    if len(keep) <= 1:
        return df
    # 手工补录可能与旧行重复，不能在补齐字段时把新名单扩成多行。
    previous = existing.select(keep).unique("symbol", keep="last")
    merged = df.join(previous, on="symbol", how="left", suffix="_prev")
    filled: list[str] = []
    for col in keep[1:]:
        prev = f"{col}_prev"
        if prev not in merged.columns:
            continue
        # 逐行 coalesce: provider 有值用 provider, 为空才回落历史值。这样
        # 「部分标的缺字段」也能补齐, 而不只处理整列为空的源。
        if merged[col].null_count() and merged[prev].is_not_null().any():
            merged = merged.with_columns(
                pl.coalesce(pl.col(col), pl.col(prev)).alias(col)
            )
            filled.append(col)
    merged = merged.drop([f"{c}_prev" for c in keep[1:] if f"{c}_prev" in merged.columns])
    if filled:
        restored = int(merged.select(
            [pl.col(c).is_not_null().sum() for c in filled]
        ).row(0)[0])
        logger.info(
            "instruments provider 缺 %s, 已逐行从历史维表补全 (首列非空 %d/%d)",
            "/".join(filled), restored, merged.height,
        )
    return merged


def enrich_names_from_quotes(
    data_dir: Path,
    quotes_data: list[dict],
) -> int:
    """从 quotes 响应中提取 name，更新 instruments 维表（兜底补充）。

    盘后 quotes.get(universes) 返回的数据中包含 ext.name，
    用来补充 instruments 中可能缺失的 name。
    """
    if not quotes_data:
        return 0

    # 构建 symbol → name 映射
    name_map: dict[str, str] = {}
    for q in quotes_data:
        symbol = q.get("symbol", "")
        ext = q.get("ext") or {}
        name = ext.get("name") or q.get("name", "")
        if symbol and name:
            name_map[symbol] = name

    if not name_map:
        return 0

    inst_path = data_dir / "instruments" / "instruments.parquet"
    if not inst_path.exists():
        return 0

    df = pl.read_parquet(inst_path, glob=False)

    # 只更新空 name 的行
    updates = pl.DataFrame({
        "symbol": list(name_map.keys()),
        "_new_name": list(name_map.values()),
    })
    df = df.join(updates, on="symbol", how="left")
    df = df.with_columns(
        pl.when(pl.col("name").is_null() | (pl.col("name") == ""))
        .then(pl.col("_new_name"))
        .otherwise(pl.col("name"))
        .alias("name"),
    ).drop("_new_name")

    atomic_write_parquet(df, inst_path)
    logger.info("instruments name enriched from quotes: %d names", len(name_map))
    return len(name_map)
