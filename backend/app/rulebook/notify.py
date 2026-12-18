"""规则库飞书推送：复用现有 Webhook 渠道与设置，失败静默降级。"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def _feishu_target() -> tuple[str, str]:
    from app.services import preferences

    target = preferences.get_feishu_webhook("feishu") or {}
    url = str(target.get("url") or preferences.get_feishu_webhook_url() or "")
    secret = str(target.get("secret") or preferences.get_feishu_webhook_secret() or "")
    return url, secret


def push_feishu(title: str, subtitle: str, content: str) -> bool:
    url, secret = _feishu_target()
    if not url:
        logger.info("rulebook push skipped: feishu webhook not configured")
        return False
    from app.services import webhook_adapter

    ok = webhook_adapter.send_feishu_card(url, title, subtitle, content, secret)
    logger.info("rulebook push(%s) %s", title, "sent" if ok else "failed")
    return bool(ok)


def format_daily(daily: dict) -> str:
    lines = [f"**标的池 {len(daily.get('pool') or [])} 只**"]
    for x in (daily.get("pool") or [])[:12]:
        lines.append(f"- {x.get('symbol')} {x.get('name') or ''} 得分 {x.get('score')}")
    if len(daily.get("pool") or []) > 12:
        lines.append(f"- ……其余 {len(daily.get('pool') or []) - 12} 只见面板")
    fired = [s for s in (daily.get("signals") or []) if s.get("triggered")]
    lines.append(f"\n**买入信号触发 {len(fired)} 只**")
    for s in fired[:12]:
        lines.append(f"- {s.get('symbol')} {s.get('name') or ''} 建议仓位 {round(float(s.get('after_constraints_weight') or s.get('suggested_weight') or 0) * 100, 1)}%")
        if s.get("skip_reason"):
            lines.append(f"  - {s.get('skip_reason')}")
    if not fired:
        lines.append("- 无")
    return "\n".join(lines)


def format_evolution(version: dict, rows: list[dict]) -> str:
    changes = [r for r in rows if r.get("action") not in ("hold", "low_sample")]
    disabled = [r for r in rows if r.get("action") == "disabled"]
    lines = [f"**版本 {version.get('id')} · 调整 {len(changes)} 条，停用 {len(disabled)} 条**"]
    for r in changes[:15]:
        lines.append(f"- {r.get('name') or r.get('rule_id')}：{r.get('action')} {r.get('weight_before')} → {r.get('weight_after')}（{r.get('reason') or '连续确认'}）")
    if len(changes) > 15:
        lines.append(f"- ……其余 {len(changes) - 15} 条见面板")
    if not changes:
        lines.append("- 本月无权重调整")
    return "\n".join(lines)


def notify_daily(cfg: dict, daily: dict) -> bool:
    if not int(cfg.get("feishu_push_enabled", 0) or 0):
        return False
    try:
        return push_feishu("规则库每日清单", str(daily.get("date") or ""), format_daily(daily))
    except Exception as e:  # noqa: BLE001
        logger.warning("rulebook daily push failed: %s", e)
        return False


def notify_evolution(cfg: dict, version: dict, rows: list[dict]) -> bool:
    if not int(cfg.get("feishu_push_enabled", 0) or 0):
        return False
    try:
        window = version.get("window") or {}
        subtitle = f"{window.get('main_start') or ''} ~ {window.get('end') or ''}"
        return push_feishu("规则库月度调权", subtitle, format_evolution(version, rows))
    except Exception as e:  # noqa: BLE001
        logger.warning("rulebook evolution push failed: %s", e)
        return False
