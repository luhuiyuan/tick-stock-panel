# 公共指标与因子补齐

## Purpose

定义待实现策略转化过程中公共指标/因子的复用、补齐、注册与一致性要求，避免每篇策略单独造指标或出现各计算路径口径不一致。

## ADDED Requirements

### Requirement: 先盘点后补齐
新增任何指标或因子前 SHALL 对照现有 `pipeline.INDICATOR_COLUMNS`、`ENRICHED_STORAGE_COLS`、`custom_signals.allowed_fields()` 和 `factors.registry` 做去重盘点；已存在的字段 MUST 直接复用。

#### Scenario: 需要 RSI(7)
- **WHEN** 多篇策略需要 7 日 RSI 且现有白名单没有该字段
- **THEN** 盘点确认缺口后，在公共指标/因子管线补齐一次 `rsi_7`，后续策略统一复用

### Requirement: 公共指标单一实现
多个策略共用的基础指标 SHALL 在 `app/indicators/pipeline.py` 实现并注册到现有因子目录；可由现有字段公式表达的派生指标 SHALL 优先落为自定义/复合因子，不得在策略模块或回测脚本中内联私有公式。

#### Scenario: 策略私有派生值
- **WHEN** 某策略需要“收盘价相对 MA25 的乖离率”
- **THEN** 优先复用 `ma25` 或用因子 DSL 定义派生因子，不在策略 Python 代码中临时计算

### Requirement: 注册与字段目录一致
新增公共指标 MUST 同时登记到现有字段目录和依赖/预热元数据，并 MUST 进入信号条件白名单；不得新增与现有目录平行的第二套字段白名单。

#### Scenario: 新增指标可被信号引用
- **WHEN** 公共指标 `ema_200` 完成注册
- **THEN** `custom_signals.allowed_fields()` 可解析该字段，信号校验通过，且回测面板包含该列

### Requirement: 全路径口径一致
新增指标在历史全量计算、增量 enriched 更新、实时快照和策略回测中 MUST 使用同一公式与同一窗口语义，并明确空值、预热期与复权口径。

#### Scenario: 历史与实时一致
- **WHEN** 同一股票在同一交易日分别通过历史重算和实时快照计算 `rsi_7`
- **THEN** 两者非空且数值一致，预热期不足时均返回空值而不是以不完整窗口填充

### Requirement: 指标计算可验证
每个新增公共指标 MUST 有独立单元测试，覆盖手算对照、窗口边界、缺失值和至少一个策略回测引用场景。

#### Scenario: 手算对照
- **WHEN** 用固定小型行情样例计算新指标
- **THEN** 单元测试断言管线输出与手算结果在误差范围内一致