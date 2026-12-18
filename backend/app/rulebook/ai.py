"""自然语言策略 → 规则库候选定义（提示词 + JSON 解析与校验）。

只生成候选定义，不落盘；由调用方走 `RulebookService.submit_candidate`
进入统一的静态检查、单规则统计、留出样本外验证与人工确认流程。
"""
from __future__ import annotations

import json
import re

from app.rulebook.data import FEATURE_FIELDS, UNSUPPORTED_FIELDS
from app.rulebook.dsl import validate_candidate_definition

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.DOTALL)
_TYPE_LABELS = {
    "hard_rule": "硬规则（一票否决/保留过滤）",
    "soft_rule": "软规则（多条件加权打分，需 threshold）",
    "buy_signal": "买入信号（所有条件同时满足，池内触发买入）",
    "sell_signal": "普通卖出信号（所有条件同时满足，池内触发卖出）",
    "risk_sell": "风控卖出（只含 params：stop_loss_pct / take_profit_pct / max_hold_days）",
}


def _fields_text() -> str:
    return ", ".join(sorted(FEATURE_FIELDS))


def build_messages(text: str) -> list[dict]:
    unsupported = "；".join(f"{k}: {v}" for k, v in UNSUPPORTED_FIELDS.items())
    system = f"""你是 A 股量化规则设计专家。用户会描述一个选股规则、买入信号、卖出信号或风控规则（可能来自短视频口述、帖子或笔记）。请把它转写成本系统规则库的一条候选定义，供后续回测评估；不合格的思路也可以输出一条尽量贴近原意的规则，由系统评估决定是否达标。

可用字段（只能使用以下字段，白名单之外一律禁止）：
{_fields_text()}
不可用字段/数据（禁止使用）：{unsupported}。注意：没有历史 ST/退市/次新股状态、没有历史行业分类、没有换手率日频数据，不要把“剔除 ST / 次新股 / 特定行业”写进条件；行业约束由系统在组合层处理。

可用类型 type 及含义：
- hard_rule：{_TYPE_LABELS['hard_rule']}；用 hard_exclude=true 表示“命中即剔除”，false 表示“命中才保留”。
- soft_rule：{_TYPE_LABELS['soft_rule']}；每个条件可带 weight（默认 1），命中条件按 weight 累加，总分 >= threshold 视为规则命中。
- buy_signal：{_TYPE_LABELS['buy_signal']}；买入信号评估触发后 5 日绝对收益，不做加权 threshold。
- sell_signal：{_TYPE_LABELS['sell_signal']}；评估触发后 5 日下跌（收益取反）。
- risk_sell：{_TYPE_LABELS['risk_sell']}；参数为 {{"stop_loss_pct": 0.05, "take_profit_pct": 0.10, "max_hold_days": 10}}。

条件格式：{{"left": "字段", "op": ">|>=|<|<=|==|!=", "right": "数字 或 field:另一字段", "leftDays": 0, "rightDays": 0, "weight": 1}}
- right 引用另一字段必须加 "field:" 前缀，例如 field:ma20；数字直接写数字或数字字符串。
- leftDays/rightDays 表示 N 个交易日前的值，范围 0~60（0=当日），绝不允许负数或未来数据。
- 常见特征：close/open/high/low/volume/amount、change_pct、ma5/ma10/ma20/ma30/ma60、ema5/ema12/ema26、high_60d、momentum_5d/10d/20d、vol_ratio_5d、annual_vol_20d、limit_up_5d/limit_up_10d、consecutive_limit_ups、pullback_5d、avg_amount_5d 等（只能使用上面白名单里的字段）。

要求：
1. 只输出一个 JSON 对象，禁止 markdown 代码块、禁止解释。
2. JSON 结构：
{{"name": "简短中文名称(≤20字)", "type": "soft_rule", "description": "一句话说明", "conditions": [...], "threshold": 1.0}}
   hard_rule 额外给 "hard_exclude": true/false；risk_sell 用 "params" 替代 conditions/threshold。
3. conditions 最多 8 条；优先用最少条件准确表达；如用户描述包含多个独立加分项（如“近期涨停过”“放量”“站上20日线”），用 soft_rule 并把各条件权重设为 1，threshold 取 1~2。
4. 规则含义与用户描述不一致时，按最接近且可回测的方式表达，并在 description 里说明近似口径。"""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": text},
    ]


def _extract_json_object(text: str) -> dict:
    raw = text.strip()
    m = _FENCED_JSON_RE.search(raw)
    if m:
        raw = m.group(1).strip()
    try:
        obj = json.loads(raw)
    except ValueError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("AI 未返回合法 JSON 对象") from None
        try:
            obj = json.loads(raw[start:end + 1])
        except ValueError as e:
            raise ValueError(f"AI 返回 JSON 解析失败: {e}") from e
    if not isinstance(obj, dict):
        raise ValueError("AI 返回 JSON 不是对象")
    return obj


def parse_and_normalize(text: str, rule_id: str, source: str) -> dict:
    """解析 AI JSON 并套用规则库白名单校验，返回规范化候选规则定义。"""
    raw = _extract_json_object(text)
    rule = {k: raw.get(k) for k in ("name", "type", "description", "conditions", "threshold", "hard_exclude", "params") if raw.get(k) is not None}
    rule["id"] = rule_id
    rule["source"] = source
    rule.setdefault("name", rule_id)
    rule.setdefault("type", "soft_rule")
    if isinstance(rule.get("conditions"), list):
        for c in rule["conditions"]:
            if isinstance(c, dict):
                if c.get("weight") in (None, ""):
                    c.pop("weight", None)
                    if rule.get("type") == "soft_rule":
                        c["weight"] = 1.0
                for k in ("leftDays", "rightDays"):
                    if c.get(k) in (None, ""):
                        c[k] = 0
    return validate_candidate_definition(rule)
