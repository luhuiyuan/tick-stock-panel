"""Shared v1 tool surface; the caller supplies the transport, not tool arguments."""
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

Operation = Callable[..., Awaitable[dict[str, Any]]]
Identifier = Annotated[str, Field(pattern=r'^[A-Za-z0-9_.-]{1,128}$')]
JobID = Annotated[str, Field(pattern=r'^[a-f0-9]{20}$')]
Offset = Annotated[int, Field(strict=True, ge=0)]
Limit = Annotated[int, Field(strict=True, ge=1, le=100)]
ResultLimit = Annotated[int, Field(strict=True, ge=1, le=1000)]
Section = Literal['summary', 'equity', 'trades', 'per_symbol']
EVOLUTION_GUIDE_HINT = (
    'For a strategy parameter evolution run, call research_evolution_guide first and follow its structured '
    'evolution-v1 workflow (steps, tools, constraints, failure_policy, stop_conditions, report_fields, limits). '
)


def make_research_server(call: Operation) -> MCPServer:
    server = MCPServer('tsp-research-v1', instructions=EVOLUTION_GUIDE_HINT + (
        'Strategy research runs on the workspace daily data through the normal strategy backtest queue. '
        'Evolution workflow: call research_data_status, then research_strategy_ranking to choose a target strategy '
        '(pass ensure_baseline=true to queue missing baselines, then poll those jobs and rank again), '
        'then research_strategy_parameters for the parameter domain. Each preflight/submit request evaluates '
        'exactly one parameter set: omit params for the baseline run, or pass one params dict for one candidate. '
        'Batch fields (candidates/include_baseline/objective/validation) are rejected; submit one request per '
        'candidate with a fresh idempotency_key, poll research_status to a terminal state, and read '
        'research_result summary.metrics to compare against the baseline yourself. For holdout validation, '
        'submit separate single-parameter requests on a non-overlapping window (same params and a no-params '
        'baseline). Iterate from the best candidate, stop when improvements stall or after about three rounds, '
        'and report the recommended parameters with baseline comparison and overfitting caveats. '
        'Strategy research is locked per strategy for one client (this machine name, sent in the X-Research-Client '
        'header or the client argument of research_submit/research_release). The first submit acquires the lock; '
        'another machine submitting the same strategy gets STRATEGY_BUSY, a manually locked strategy gets '
        'STRATEGY_LOCKED (stop and report, do not retry), and ranking items expose research_state and studied '
        '(use exclude_studied=true to skip strategies already researched). Always call research_release when the '
        'run ends, including failures and early stops. '
        'Omit symbols for the whole market. Factor research keeps the existing snapshot-based flow '
        '(snapshot_ref required). Strategy results are read by section: summary/equity/trades/per_symbol. '
        'If research_status reports state=failed, read its error summary for the concrete reason '
        '(for example \"在指定区间内未产生买入信号\" means the strategy produced no entry signal for those '
        'symbols/window: change symbols, window or parameters and retry instead of re-running the same request); '
        'research_result on a failed task also returns state/stop_reason/error without sections.'
        ' Global rulebook (rulebook_*) tools: read the rule/signal library, field whitelist, daily pool and '
        'simulated portfolio, submit a candidate rule/signal and poll its evaluation result. MCP can only read '
        'and submit candidates (source is forced to MCP); it cannot activate, change weights, disable or delete '
        'rules — a candidate only becomes active after the user confirms it in the panel. Call '
        'research_rulebook_fields first to see allowed fields, operators and the rule definition schema. '
        'Every submission counts toward multiple-testing attempts and is written to the audit log.'
    ))

    @server.tool(structured_output=True)
    async def research_capabilities(ctx: Context) -> dict[str, Any]:
        """Read permitted operations, available transports and current limits."""
        return await call(ctx, 'capabilities')

    @server.tool(structured_output=True)
    async def research_evolution_guide(ctx: Context) -> dict[str, Any]:
        """Return the structured strategy parameter evolution workflow (version evolution-v1): steps, tools, constraints, failure_policy, stop_conditions, report_fields and current limits. Call this before starting an evolution run."""
        return await call(ctx, 'evolution_guide')

    @server.tool(structured_output=True)
    async def research_data_status(ctx: Context) -> dict[str, Any]:
        """Read workspace daily data status: earliest/latest trading day, symbol count and data revisions."""
        return await call(ctx, 'data_status')

    @server.tool(structured_output=True)
    async def research_list_inputs(kind: Literal['strategy', 'snapshot'], ctx: Context,
                                   offset: Offset = 0, limit: Limit = 50) -> dict[str, Any]:
        """Page through eligible strategy definitions or subject-approved daily snapshot references (snapshot is used by factor research)."""
        return await call(ctx, 'list_inputs', kind=kind, offset=offset, limit=limit)

    @server.tool(structured_output=True)
    async def research_strategy_parameters(strategy_id: Identifier, ctx: Context) -> dict[str, Any]:
        """Read the version and optimizable parameter domain of an existing strategy."""
        return await call(ctx, 'strategy_parameters', strategy_id=strategy_id)

    @server.tool(structured_output=True)
    async def research_strategy_ranking(
        ctx: Context,
        start: str | None = None,
        end: str | None = None,
        limit: Limit = 20,
        ensure_baseline: bool = False,
        exclude_studied: bool = False,
        objective: Literal['sharpe', 'total_return', 'annual_return', 'max_drawdown', 'calmar', 'sortino'] = 'sharpe',
    ) -> dict[str, Any]:
        """Rank strategies by uniform whole-market baseline metrics for a window (default: latest 365 days). Each item carries research_state (idle/queued/running/studying/locked) and studied. Set ensure_baseline=true to queue missing baseline jobs; exclude_studied=true skips strategies this credential already researched."""
        args: dict[str, Any] = {'limit': limit, 'ensure': ensure_baseline, 'objective': objective,
                                'exclude_studied': exclude_studied}
        if start is not None:
            args['start'] = start
        if end is not None:
            args['end'] = end
        return await call(ctx, 'strategy_ranking', **args)

    @server.tool(structured_output=True)
    async def research_factor_inputs(ctx: Context, pool_probe: dict[str, Any] | None = None) -> dict[str, Any]:
        """Discover reopenable factor definitions. Optionally verify a historical pool for an explicit series, date window, signal dates and snapshot symbols."""
        return await call(ctx, 'factor_inputs', pool_probe=pool_probe)

    @server.tool(structured_output=True)
    async def research_preflight(request: dict[str, Any], ctx: Context) -> dict[str, Any]:
        """Validate and freeze a v1 research request without executing. Strategy requests use strategy_id/start/end with one optional params dict (single parameter set; omit params for defaults) over workspace data and reject batch fields; factor requests keep snapshot_ref. Read request_schemas and examples from research_capabilities first."""
        return await call(ctx, 'preflight', request=request)

    @server.tool(structured_output=True)
    async def research_submit(
        plan_id: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')],
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r'\S')],
        ctx: Context,
        client: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
    ) -> dict[str, Any]:
        """Enqueue a frozen plan; identical retries return the existing task. The first submit takes the per-strategy research lock for this machine (client, or the X-Research-Client header configured on the MCP connection); submitting a strategy held by another machine returns STRATEGY_BUSY."""
        args: dict[str, Any] = {'plan_id': plan_id, 'idempotency_key': idempotency_key}
        if client is not None:
            args['client'] = client
        return await call(ctx, 'submit', **args)

    @server.tool(structured_output=True)
    async def research_status(job_id: JobID, ctx: Context) -> dict[str, Any]:
        """Read status of your research task. Failed tasks include a stable stop_reason and an error summary."""
        return await call(ctx, 'status', job_id=job_id)

    @server.tool(structured_output=True)
    async def research_history(ctx: Context, offset: Offset = 0, limit: Limit = 50,
                               strategy_id: Identifier | None = None) -> dict[str, Any]:
        """Page through your research tasks, optionally filtered by strategy_id. Each strategy task includes its strategy_id, window, params and is_baseline flag."""
        args: dict[str, Any] = {'offset': offset, 'limit': limit}
        if strategy_id is not None:
            args['strategy_id'] = strategy_id
        return await call(ctx, 'history', **args)

    @server.tool(structured_output=True)
    async def research_result(job_id: JobID, ctx: Context, section: Section = 'summary',
                              offset: Offset = 0, limit: ResultLimit = 50) -> dict[str, Any]:
        """Read an existing result page without starting a new evaluation. Strategy results: section summary/equity/trades/per_symbol. For a failed task returns state/stop_reason/error instead of a section."""
        return await call(ctx, 'result', job_id=job_id, section=section, offset=offset, limit=limit)

    @server.tool(structured_output=True)
    async def research_cancel(job_id: JobID, ctx: Context) -> dict[str, Any]:
        """Request cancellation of your research task, subject to its state and your scope."""
        return await call(ctx, 'cancel', job_id=job_id)

    @server.tool(structured_output=True)
    async def research_release(strategy_id: Identifier, ctx: Context,
                               client: Annotated[str, Field(min_length=1, max_length=64)] | None = None) -> dict[str, Any]:
        """Release the per-strategy research lock held by this machine. Call it when a research run ends (including failures and early stops); releasing a lock you do not hold returns released=false with the current holder."""
        args: dict[str, Any] = {'strategy_id': strategy_id}
        if client is not None:
            args['client'] = client
        return await call(ctx, 'release', **args)

    @server.tool(structured_output=True)
    async def research_rulebook_overview(ctx: Context) -> dict[str, Any]:
        """Read rulebook summary: rule/candidate counts, latest daily date, latest weight version, portfolio summary and local data status."""
        return await call(ctx, 'rulebook_overview')

    @server.tool(structured_output=True)
    async def research_rulebook_fields(ctx: Context) -> dict[str, Any]:
        """Read allowed feature fields, unsupported fields, operators, rule types and the candidate definition schema. Call this before submitting a candidate."""
        return await call(ctx, 'rulebook_fields')

    @server.tool(structured_output=True)
    async def research_rulebook_rules(ctx: Context, status: Literal['active', 'disabled'] | None = None,
                                      type: Literal['hard_rule', 'soft_rule', 'buy_signal', 'sell_signal', 'risk_sell'] | None = None) -> dict[str, Any]:
        """List rulebook rules/signals with type, status, weight, source and conditions."""
        args: dict[str, Any] = {}
        if status is not None:
            args['status'] = status
        if type is not None:
            args['type'] = type
        return await call(ctx, 'rulebook_rules', **args)

    @server.tool(structured_output=True)
    async def research_rulebook_candidates(ctx: Context, status: str | None = None, source: str | None = None) -> dict[str, Any]:
        """List submitted candidates with status, metrics, holdout validation and rejection reasons. Filter by status (pending_eval/pending_confirm/rejected/active/rejected_by_user) or source (MCP/面板录入/对话转写/种子规则)."""
        args: dict[str, Any] = {}
        if status is not None:
            args['status'] = status
        if source is not None:
            args['source'] = source
        return await call(ctx, 'rulebook_candidates', **args)

    @server.tool(structured_output=True)
    async def research_rulebook_candidate(candidate_id: Identifier, ctx: Context) -> dict[str, Any]:
        """Read one candidate's evaluation status and full result: metrics, holdout metrics, evaluation window, thresholds, correlation and rejection reasons."""
        return await call(ctx, 'rulebook_candidate', candidate_id=candidate_id)

    @server.tool(structured_output=True)
    async def research_rulebook_submit_candidate(rule: dict[str, Any], ctx: Context) -> dict[str, Any]:
        """Submit one rule/signal candidate for evaluation (single-rule statistics + holdout + multiple-testing + correlation). Returns immediately with status pending_eval; evaluation runs in the background (may take minutes on full market data). Poll research_rulebook_candidate with the returned candidate_id until status becomes pending_confirm or rejected. Source is forced to MCP; status/weight/locked/source fields are ignored. This NEVER activates the rule: if it passes it becomes pending_confirm and waits for the user in the panel. Call research_rulebook_fields first. Each call creates a new candidate and increments the attempt counter."""
        return await call(ctx, 'rulebook_submit_candidate', rule=rule)

    @server.tool(structured_output=True)
    async def research_rulebook_daily(ctx: Context, date: str | None = None,
                                      sort_by: Literal['fwd_1', 'fwd_5', 'fwd_10', 'fwd_20'] | None = None,
                                      reason: Literal['hard_rule', 'soft_threshold', 'top_n'] | None = None) -> dict[str, Any]:
        """Read the daily rulebook pool: selected stocks with soft-rule scores, buy signals and suggested weights, plus not-in-pool stocks with reasons and forward 1/5/10/20-day absolute returns. Optionally pass a daily date and sort/filter the not-in-pool list."""
        args: dict[str, Any] = {}
        if date is not None:
            args['date'] = date
        if sort_by is not None:
            args['sort_by'] = sort_by
        if reason is not None:
            args['reason'] = reason
        return await call(ctx, 'rulebook_daily', **args)

    @server.tool(structured_output=True)
    async def research_rulebook_portfolio(ctx: Context) -> dict[str, Any]:
        """Read the simulated portfolio maintained by the rulebook: cash, positions, nav, trades, metrics and monthly slices."""
        return await call(ctx, 'rulebook_portfolio')

    return server
