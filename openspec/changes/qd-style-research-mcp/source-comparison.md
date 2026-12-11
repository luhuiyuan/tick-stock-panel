# QD / TSP 源码对照与待定契约

源码基线：QD `0b88f90c`、TSP `fdd6d420`。以下是静态源码核对，不是部署接口、真实数据或跨引擎数值验收。标为「建议」的取舍尚未确认，不作为实施许可。QD 路径相对于 QD 根目录，TSP 路径相对于 TSP 根目录。

## 已核实：参数如何发现、如何定范围

| 环节 | QD | TSP / 可复用边界 |
|---|---|---|
| Agent 入口和归属 | `mcp_server/src/quantdinger_mcp/server.py::get_evolution_parameter_space` 调 `/api/agent/v1/research/evolution/parameter-space`；该路由要求读权限，`strategy_evolution/service.py::parameter_space` 按 `user_id` 和 `source_id` 取策略源。Agent 不必解析源码。 | `backend/app/api/strategy.py::_strategy_detail` 暴露策略的 `params` 和合并保存覆盖后的 `params_defaults`。可做研究发现入口的投影，避免另设 TSP 参数声明语法；参数发现权限仍由研究 Gateway 验证。 |
| 声明与默认值 | `backend_api_python/app/services/strategy_params.py::canonical_strategy_param_schema` 从 `# @param` 取名、类型和默认值，合并同名已保存 schema 中兼容的类型及补充属性；源码自带数值候选时，从候选端点取范围、从相邻差取得步长。没有声明才退回已保存 schema。 | TSP 已有 `meta.params`、用户覆盖、优化输入覆盖三个层次；API 要区分定义默认值和本轮有效基线值，不能把用户曾保存的值当作新定义默认值。冻结实际使用的版本和基线。 |
| 边界与推荐 | `backend_api_python/app/services/strategy_evolution/parameter_space.py::build_parameter_space/_normalize_parameter` 规范化范围和步长，非等距离散值保留为选项。数值声明缺完整边界时 `_infer_numeric_range` 按类型、名字和默认值推导；`_recommended_numeric_range` 另给面向搜索的子范围。例：已声明 `lookback=20`、未声明范围时可推导 `10–40`、步长 `1`。布尔/文本的可优化性按该分类分支决定，不能默认所有参数可调。没有声明时，仅部分机器人可通过白名单常量识别；普通策略可返回空空间。 | `backend/app/backtest/optimizer.py::_candidates_for` 支持候选列表及数值 `min/max/step`，读取声明的类型/边界/选项校验并去重。其内部存在默认边界和宽松转换，不应由公网接口静默继承；先确定研究契约，再复用合法候选展开。QD 机器人常量适配不是普通 TSP 策略所需功能。 |
| 提交与约束 | `backend_api_python/app/routes/agent_v1/evolution.py::_prepare` 取有权限的源并核对 `sourceHash`（客户端提供时）；`services/strategy_evolution/service.py::_parameter_rows` 拒绝未知、不可优化、超范围或非法步长，最多 8 个选择项。`constraints.py` 还识别显式约束及受支持的源码 guard，搜索可拒绝不满足的组合。 | TSP 首版已要求预检后按冻结计划提交；需把同一参数域与约束用于外部显式批次和程序搜索。QD 的 8 项限制不自动成为 TSP 默认上限；由能力发现公布有效限制。跨参约束有无权威声明、哪些 TSP 策略可检测，仍需核对；不默认移植 QD 的源码 guard 推断。 |

**建议交给 Agent 的信息**：对象版本、参数标识及类型、定义默认值、有效基线值、可优化状态及原因、范围或离散选项、步长、单位、范围来源、推荐子范围，以及可机器检查的已知组合约束。权威允许范围与建议必须可区分；查询不运行回测。

**已确认的 TSP 取舍**：沿用 QD 行为。对已声明且可优化的数值参数，缺少完整范围时可使用明确标注的推导允许域执行。显式边界或离散选项不被推导放宽；推荐子范围单独展示。预检冻结有效允许域和推导规则版本；不推导未声明参数，不引入 QD 机器人特例。

## 已核实：策略指标不是同名即等价

QD 普通路径见 `backend_api_python/app/services/strategy_v2/runtime.py::_result`，进化分段见 `services/strategy_evolution/evaluator.py` 和 `statistics.py::metric_snapshot`。TSP 见 `packages/tivelo-backtest/src/tivelo_backtest/legacy/simulator.py::_calc_portfolio_stats_from_values`、`_calc_independent_candidate_result`，以及 `docs/backtest-evidence.md`。对照的是账户路径与明确标注的候选路径，不把任意 TSP 后端的统计默认视为相同。

| 指标 | QD 口径 | TSP 口径 / 禁止的等价映射 |
|---|---|---|
| 总收益、最大回撤、胜率 | `totalReturn`、`maxDrawdown`、`winRate` 是百分数；原始回撤带负号。普通收益按期末权益/初始现金，进化切片按分段基线重算；部分排名函数用回撤绝对值。 | `total_return`、`max_drawdown`、`win_rate` 是小数比例；原始回撤带负号。只有样本及净值定义一致时才可作比例换算，例如原生 `0.12` 为 `12%`，基线差 `0.02` 为 `2` 个百分点。 |
| 收益序列 | QD 普通策略是账户权益；进化分段使用窗前权益（缺少时用第一项）作为基线。 | 仓位路径是账户权益；`full_kind=candidate_execution` 是按退出日聚合的独立候选样本收益，不是账户权益，不得混排或改标签伪作账户净值。 |
| 夏普与年化 | 夏普用权益收益、`ddof=0`、按市场和驱动频率确定年化因子；普通结果的年化收益使用实际经过天数。 | 所核对的账户路径对日权益收益用 `ddof=1`、`√252`；收益年化用 `252 / 权益观察数`。全量独立候选路径用退出日样本序列。不能只靠单位变换得出等价夏普或年化收益。 |
| 盈利因子 | `profitFactor` 有亏损时为总盈利金额/总亏损金额绝对值；无亏损时实现回退至正总盈利或零。平均金额盈亏比是另一个指标。 | `profit_factor` 是平均盈利交易收益比例/平均非正交易收益比例绝对值（分母为零时 `null`）。不能用同名字段代替 QD 盈利因子。 |
| 交易量证据 | `totalTrades` 为闭合交易，`totalExecutions` 为执行记录；`activity=max(两者)`。 | `n_trades` 为该路径的交易记录数，不等价于订单执行次数。零交易、无执行和无法取得字段不是同一个状态。 |

## 已核实：候选评分、筛选与压力测试

- QD `services/strategy_evolution/{search,models,statistics,engine}.py`：排序目标有 `return`、`drawdown`、`balanced`。`return` 使用整段或验证收益；`drawdown` 对正收益候选使用负回撤绝对值，对非正收益候选用 `-1000 + return`；`balanced` 用质量分，合成收益、夏普、回撤、稳定性和衰减，并由活动量及有活动的折占比折减。训练搜索分单独计算；默认权重为 `0.25/0.30/0.20/0.15/0.10`，并非可直接接收 TSP 比例的无量纲公式，例如用 `return/12` 与 `drawdown/50`。直接套用到 TSP 原始比例会改变排序。
- QD 分段模式按训练分形成候选短名单、按验证目标及回撤/活动量排序，锁定优胜者后才读最终留出。当前 `EvolutionConfig` 的分段 `folds=1`，不是 TSP 多折 walk-forward 的同义词。训练无活动可触发可选剪枝；无验证活动不能进入验证短名单。推荐标志还要求有足够试验与验证区分度、相对基线改善、验证活动至少 5、验证收益正、盲测改善且为正、盲测活动至少 3、最高费用压力档收益仍为正。不能把统计诊断字段或未接入排序的辅助函数视为生效淘汰规则。
- QD `_cost_stress` 倍乘佣金与滑点，默认 `1/1.5/2/3`，按序对照第一档；`statistics.py` 有 PBO、DSR 等诊断，非本变更已确认的首版必选项。QD `service.py::estimate` 返回 `isUpperBound=false`，不能把该估算原样当作 TSP 强制执行上限。
- TSP `backend/app/backtest/{guards,optimizer,robust_optimizer,walkforward}.py`：有主目标白名单及最少交易数护栏；带符号回撤按值最大化，不等同于 QD 的正收益惩罚策略。现有稳健优化缺省多段合计交易门槛 30，walk-forward 缺省每折样本外门槛 10；它们是现有入口默认值，不是 QD 活动门槛的替代。TSP 每折选参再测试，与 QD 的训练短名单、验证排序、盲测流程不等同。

**已确认的评分取舍**：保留 TSP 原生指标；进化沿用 QD 目标，由同一次 TSP 账户权益回测构造 QD 口径输入，原生指标与评分输入分列。百分数输入先确认等义再换算；夏普按 QD 的 `ddof=0` 和市场/频率年化因子；活动量按闭合交易数和实际成交执行数取最大值，不能用 `n_trades` 替代执行数。缺少目标必需数据则该目标不可评估，不补零，不额外回测。该决定不承诺跨撮合引擎数值一致。

## 已确认：单面板查看与外部主体隔离

QD 按 `user_id` 归属研究；TSP `docs/open-platform-plan.md` 明确采用单用户、多 Token 与 scope，`backend/app/main.py` 区分面板会话与开放 Token。首版不引入 QD 的账户体系：面板管理者可以查看本实例任务和报告，外部 Agent 凭据绑定稳定研究主体且主体间隔离；面板取消独立授权及审计，不改变任务归属。现有会话及 Token 网关是复用基础，不等于已具有研究任务归属能力。

## 需求待确认（未关闭，不进入实施规划）

| 顺序 | 需要确认的产品口径 | 建议 / 关闭证据 |
|---|---|---|
| 1 | 参数域已确认允许执行明确标注的推导范围。尚待核对策略/因子的单位、非等距集合及组合约束的权威来源与公开方式。 | 用显式边界、缺范围、非等距、非法组合、比例百分数混用的示例验证。 |
| 2（产品口径已确认） | 首版只用 TSP 账户权益回测排名；保留原生指标，进化评分采用 QD 目标及 QD 口径输入。 | 成交记录缺口及取证边界已静态核实，仍待实际验收；另待核对分段权益起点及市场年化；验收使用共享输入样例核对单位、夏普、活动量、无数据、基线差和排序。 |
| 3 | 分段方式已按 QD 源码收敛到单次顺序切分；成交证据口径已确认；TSP 分段权益、严格边界以及零成交与缺证场景待实证；费用压力和 QD 推荐已纳入首版，待验证 TSP 证据等价性。 | 核对跨窗持仓、区间首末执行、正负收益、零交易、最终留出与费率压力样例。 |
| 4 | 因子标签、组内权重和组合已有源码对照；已确认 QD 原口径与显式 A 股卖出印花税调整净收益分列；首版因子只评估 Agent 提交的明确候选，自动搜索延期；已确认单因子与组合纳入同一批预先锁定的 BY 检验；已确认采用 QD 双侧 Student t，先检查可检验性再同批 BY；样本外覆盖已确认用冻结应评估观测作端到端分母、至少 50%，并另列价格标签和条件因子覆盖；最少有效 Rank IC 截面默认 12 个，独立于覆盖门槛。 | 查目标部署数据证据与已有费用契约；对照缺口、隔离区、组合、成本和共同切点的样例。 |

## 复用优先级与审查证据

每个能力落到代码前须有来源记录：QD 文件/符号及提交、对应 TSP 文件/符号、输入输出与边界差异、结论（复用 TSP / 按 QD 移植 / 薄适配 / 例外重写）、验证样例。优先复用语义相同的 TSP 实现；TSP 缺失且 QD 逻辑适用时优先移植或薄适配，不建并行实现。例外需说明语义、依赖、安全边界或许可不适用之处。直接移植需核对目标文件适用许可、归属和通知；此处仅记录根许可 QD 为 Apache-2.0、TSP 为 MIT，未进行移植或逐文件许可审核。

## 源码核对补充：策略分段和执行证据

- QD `backend_api_python/app/services/strategy_evolution/{models,walk_forward}.py`：整段默认，分段固定一组训练/验证；默认训练占完整观测 55%，盲测占 20%，默认 embargo 为 0。切点按有效时间观测计算，不是自然日比例。训练最低 `max(40,min(120,lookback))`、验证最低 30 根，启用盲测时最低按 20 根预算，再计隔离间隔。QD 可设 `blindRatio=0`；该研究不等于有最终独立验证。首版沿用单次切分设计，TSP 既有多折优化入口不变；涉及实际日历、预热与缺数据的边界要在验收样例中核对。
- QD `evaluator.py::evaluate_plan/_slice_result`：预准备路径每候选连续跑训练起点至验证终点，再按窗前权益切片，持仓可跨切点、交易按退出时间归窗、执行按事件发生时间归窗。`engine.py` 在开发期选定优胜者后，才对该候选和原策略分别进行盲测；成本压力用盲测窗口（无盲测则整段）。**连续切片不等于每窗空仓重跑**；既有 TSP walk-forward 分折重跑不能当等价实现。QD 的 embargo 和 TSP 目标中的标签/数据可知时间隔离也不是一回事。
- TSP `packages/tivelo-backtest/src/tivelo_backtest/legacy/simulator.py` 的 `SimResult/TradeRecord` 可返回日期权益、初始资金以及交易进出日期/金额、`pnl_amount`；优化轻量输出可关闭曲线或交易详表，现有公开结果契约没有单独的逐笔成交执行列表。`stats.execution` 所核对的仓位路径是买卖受阻和风控计数，**不是** QD `executions`。严格记录同次回放的成功成交事件是证据缺口；不能从闭合交易数乘二还原期内执行数（期初继承、期末未平仓等反例），也不为填证据重复跑回测。

**已确认：同次回测的成交证据。** 普通 Matrix 的 `legacy/simulator.py::_simulate_portfolio_matrix` 在通过买入检查后扣现金并建仓，常规卖出由 `_try_sell` 确认后进入 `_sell`；期末兜底可绕过 `_try_sell` 而直接复用 `_sell`，故退出原因和原生闭合记录不足以区分。`backend/app/backtest/engine.py` 自定义路径有自己的记账点；中枢路径还可能按市值保留开放持仓。`strategy.py` 的结果转换与 `backtest_job_store.py::write_result` 不会恢复未传出的成交事件。部分专用路径 `scaled_execution.py`、`base_t_execution.py` 有 `stats.fills`，只能在语义和覆盖相符时复用，不代表普通路径已有通用账本。QD `evaluator.py::_slice_result` 按成交时点及交易退出时点分别切片，`statistics.py::metric_snapshot` 取两者计数的较大值。TSP 只在研究口径分离兜底结算和撮合成交，保留原生权益和交易统计。此为静态源码结论，并非已验证实际输出。

**已确认：移植推荐与费用压力。** `models.py::EvolutionConfig` 默认四档 `1、1.5、2、3`；`engine.py::_cost_stress` 只乘佣金、滑点，`service.py` 的预算估算在同输入时扣除可复用的 `1×` 运行。`engine.py::_minimum_recommended_trials/_rank_validation_candidates/_improves_baseline` 提供试验数量、验证区分度与基线改善规则；分段结果中的 `blindPassed`、盲测基线改善和 `recommended` 不同，整段结果无同等推荐标签。TSP 优先移植适用判断，复用同次仓位回测证据；不把缺少成功成交或成本档视为零，不以分区研究标签冒充推荐，不额外引入与推荐门槛无关的诊断作为首版要求。

## 源码核对补充：QD 因子实验室 vs TSP 原生因子回测

QD 的调用链为 `backend_api_python/app/routes/agent_v1/research.py` → `app/services/factor_research_jobs.py` → `app/services/strategy_v2/{service,factor_research,factor_portfolio,factor_benchmark}.py`；下表 TSP 路径均指 `backend/app/backtest/factor.py`。这不是跨引擎实测。

| 环节 | QD 源码行为 | TSP 复用或差异 |
|---|---|---|
| 请求与持有期 | 普通研究默认整段，可单项或多项；单项不走分段基准。独立基准至少两个因子；QD Agent 上限 40 个不重复因子 ID，方向为 ±1、权重为有限正数；默认 5 组、持有 5 个观测周期，QD 薄样本可下调实际组数。 | 可复用因子目录、DSL、数据加载与准备；QD 限额不自动照抄为 TSP 资源上限。显式研究选择必须冻结。 |
| 标签与切点 | `FactorResearchEngine.run` 在请求区间按 `holding_period` 抽取信号观测，标签为 `open[t+h+1]/open[t+1]-1`；`h=5` 的信号在观测 `t+1` 入、`t+6` 出。按共同观测索引移位，缺价格不产生样本。 | TSP `_attach_shared_next_return/_calc_period_return` 用收盘到收盘，日频主标签为下一交易日，周/月为下一调仓日；不能用这组标签冒充 QD 开盘标签。复用冻结交易日与价格面板，不覆盖旧接口。 |
| IC、分组与缺失 | 横截面因子及收益的平均秩做相关（Rank IC），不是直接对原始因子和收益做 Pearson IC；分组用 `qcut` 和首次顺序打破秩并列，组内等权。可选行业去均值；无行业或稀疏组处理受 QD 具体逻辑约束。`coverage` 分母为进入统计且有未来收益的有效成员观测，另有请求数据覆盖。 | 可复用 Rank IC 数学过程，前提是使用等义的有效观测。TSP `_add_groups` 的分组、权重（可策略因子加权）和低样本规则不直接作为 QD 分组；覆盖分子分母和样本数必须可见，Pearson IC 若提供应单列。行业中性化尚未定为首版必选。 |
| 换手及成本 | `_weight_turnover` 初始建仓取 1，随后取权重变化 L1 的一半；成本为初始 `1 × (commission + slippage)`、后续 `2 × turnover × (commission + slippage)`；单组/有效池基准均有毛、净口径。 | TSP `_calc_group_nav` 每期扣固定往返成本 `2×佣金+印花税+2×滑点`；`_calc_turnover` 另行统计，不能直接拿原生净值代替 QD 风格净值。TSP 因子内部配置可表示印花税，但所核对的单项/批量 API 不传它；TSP 策略仓位路径则对显式印花税仅在卖出腿扣费。已确认只在显式配置时另报 A 股调整净收益，按适用标的卖出换手计税，不改 QD 原口径。 |
| 权重组合 | `combine_rank_panels` 在同时间有效池上计算每个方向校正成分的平均秩百分位，按正权重归一，缺任一成分即缺合成值。组合可调用相同因子研究引擎评估。 | 可薄适配 QD 组合公式，不能拿某一因子的组内权重替代多因子组合权重。只评估 Agent 显式提交的固定权重，归一后等价候选去重，零权重不能移除成分。 |
| 分段基准与分类 | `FactorBenchmarkEngine` 根据每项有效 IC 序列顺序分割，非共同冻结切点；以训练 IC 符号确定研究方向，样本外计算显著性，经 BY 多重调整并按有效观测、覆盖、方向稳定、强度及显著性分类 `alive/reversed/candidate/decaying/dead/insufficient`。源码默认训练 60%、FDR 0.1、样本外 12、`|Rank IC|` 0.02、覆盖 0.5。 | 可复用 BY、分类与报告部分，但源码分割点建立在已生成的 IC 序列上，不能用它直接证明训练标签未跨界。TSP 分段确认需要冻结共同时间边界并清除跨界训练标签；探索、可见验证和最终独立证据须区分。QD 的训练方向同时影响其样本外方向校正收益；TSP 只复用方向诊断，实际分组、组合及主扣费曲线坚持显式冻结方向，不直接复用诊断方向下的收益作为主结果。探索试验不能假称已被因子级 FDR 覆盖。 |

**已确认的首版边界**：QD MCP `submit_evolution` 对应 `services/strategy_evolution/{engine,search,models}.py` 的有界策略搜索；`submit_factor_study` / `submit_factor_benchmark` 对应 `services/strategy_v2/service.py` 的来参评估及 `combine_rank_panels` 固定权重合成。`FactorBenchmarkEngine._score` 用于分段统计与评价，不是参数、方向或权重搜索循环。首版保留策略自动搜索和 Agent 驱动的因子提案评估；此前讨论的因子自动搜索默认目标（训练段方向校正平均 Rank IC）、默认门槛（12 个有效截面、50% 覆盖率，可在预检显式调整）和显式权重搜索域均延期，不是因子探索准入或首版验收要求。训练覆盖率分母不在本轮定案。

**已确认的检验边界**：QD `strategy_v2/service.py` 将单因子 `results` 交给 `FactorBenchmarkEngine.run`，`combinedResult` 单列，不进入其 BY 家族。TSP 扩展确认批次预先锁定单因子与组合，按同一批校正可检验项，单列计划数、实际数及不可检验原因。QD `_mean_p_value` 对少于两条或近零方差观测可能返回零；TSP 不以该回退代替可检验证据。

**已确认的 p 值口径**：`FactorBenchmarkEngine._mean_p_value` 正常路径使用样本标准差、自由度 `n−1` 的双侧 Student t；移植正常路径，不移植少量/退化观测返回 `p=0` 的分支。TSP `backend/app/backtest/{factor,stats_v2}.py` 的原批量路径先尝试 Newey–West `lag=1`、用双侧正态近似，亦可回退普通 t 统计量再以正态近似求 p；清理函数过滤无效值后按数组位置算滞后，两边均不等于按带缺口的交易日距离校正。首版因子确认不调用这条替代路径，原批量接口保持不变。

**已确认的样本外覆盖口径**：QD `factor_research.py` 的 `coverage` 使用整段有效因子与价格标签数 / 有价格标签数，并先跳过部分过薄截面；`factor_benchmark.py::_summarize` 直接复用该值，不按样本外窗口重算。TSP `backend/app/backtest/factor.py::_evaluate_panel` 的原生分母是有有效当日收盘的行，分子是有限因子行，不要求未来标签。两者不等价于本变更的样本外端到端覆盖。TSP 新研究以冻结应评估观测为分母，单列有效价格标签和因子与标签均有效数；50% 门槛作用于端到端比率，边界剔除与实际缺口分别记账。

**已确认的样本外截面门槛**：沿用 `factor_benchmark.py::FactorBenchmarkEngine.run` 的 `minimum_oos_observations=12` 默认值。TSP 按预先冻结的独立时间窗统计每项候选的有效 Rank IC 截面，覆盖率分开判断。仅复用默认门槛，不用 QD 按候选的有效 IC 序列分割来替代共同切点。

## 源码核对补充：样本外日期轴、冻结快照与历史资格

- TSP `backend/app/backtest/factor.py::_global_trading_dates` 从已存在的增强日线分区取日期，`_attach_shared_next_return` 在给定日期轴上连接价格，原生标签为收盘对收盘。可复用按日期连接的思路，不用分区或现存行推导完整日历，不用原生标签替代 QD 开盘标签。`backend/app/services/signal_forward_jobs.py::_calendar/_snapshot` 可参考其持久化日历及输入冻结；严格确认不沿用缺日历时回退到行情分区的做法。
- TSP `backend/app/services/engine_jobs/daily_snapshot.py::daily_snapshot_scope` 核查已发布的原始日线与累计前复权因子快照的标的、来源和区间，可作为冻结行情基础。快照标的范围及数据集覆盖状态不能证明信号日成员资格或逐项有效开盘价。核对的 TSP 因子链路未发现可独立证明逐日资格的输入；当前自选和已出现行情不是时点资格。QD `services/universe.py::candidate_members` 的历史生效区间及 `strategy_v2/factor_research.py::_membership_panel` 可供适配参考，但不能替代缺失的数据事实。
- 本机只读存在性抽查：`data/trading_calendar.json` 在 2026-07-22 至 2026-11-18 列出 80 个交易日，`kline_daily` 和 `kline_daily_enriched` 各有 80 个对应分区。未核验逐标的开盘价、历史资格、因子值或样本外统计；不作为独立确认通过证据。
- 已确认：无法核查日历或历史资格时，预检拒绝独立确认，探索须显式另提；分母可核查而行情缺失时按计划保留缺口，仍按已确认的 50% 端到端覆盖与默认 12 个有效 Rank IC 截面分别检查。不新增数据采集范围，不改变 TSP 原生因子评估。
