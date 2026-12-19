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
        ' Global filter rules (rulebook_*) tools: signals live in the signal library and are the only definition '
        'source. A global filter rule is a snapshot reference to one existing daily signal: hit = excluded; the '
        'daily pool is the whole market minus the union of all active filter rules. MCP can read signals, rules, '
        'evaluation reports and the daily pool, and submit a candidate by signal_id only; evaluation runs in the '
        'background and the candidate waits for the user to confirm in the panel. MCP cannot activate, disable, '
        'delete or modify rule/signal definitions. Call research_rulebook_signals to find a signal id, then '
        'postpone submission only when its evaluation has passed. Every submission is written to the audit log.'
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
        """Read global filter rule summary: rule/candidate counts, active rules, latest daily pool summary and local data status."""
        return await call(ctx, 'rulebook_overview')

    @server.tool(structured_output=True)
    async def research_rulebook_fields(ctx: Context) -> dict[str, Any]:
        """Read feature field whitelist and filter-rule semantics. Filter conditions must be defined in the signal library first; candidates only reference signal_id."""
        return await call(ctx, 'rulebook_fields')

    @server.tool(structured_output=True)
    async def research_rulebook_signals(ctx: Context, include_archived: bool = False) -> dict[str, Any]:
        """List signals in the signal library that can be registered as global filter rules (daily signals). Use the returned signal id for submission."""
        return await call(ctx, 'rulebook_signals', include_archived=include_archived)

    @server.tool(structured_output=True)
    async def research_rulebook_rules(ctx: Context,
                                      status: Literal['candidate', 'active', 'disabled', 'rejected'] | None = None,
                                      include_legacy: bool = False) -> dict[str, Any]:
        """List registered global filter rules with referenced signal id/version, snapshot status, validation summary and removal ratio. Legacy rules are retained read-only."""
        args: dict[str, Any] = {'include_legacy': include_legacy}
        if status is not None:
            args['status'] = status
        return await call(ctx, 'rulebook_rules', **args)

    @server.tool(structured_output=True)
    async def research_rulebook_evaluations(rule_id: Identifier, ctx: Context) -> dict[str, Any]:
        """Read evaluation history for one filter rule: pass/fail, reasons, dev and holdout metrics, false-kill cost, monthly stability, pool and redundancy checks."""
        return await call(ctx, 'rulebook_evaluations', rule_id=rule_id)

    @server.tool(structured_output=True)
    async def research_rulebook_candidates(ctx: Context, status: str | None = None, source: str | None = None) -> dict[str, Any]:
        """List candidate/rejected filter rules with evaluation_status, validation result and reasons. Filter by status (pending/pending_confirm/candidate/rejected) or source (MCP/面板录入)."""
        args: dict[str, Any] = {}
        if status is not None:
            args['status'] = status
        if source is not None:
            args['source'] = source
        return await call(ctx, 'rulebook_candidates', **args)

    @server.tool(structured_output=True)
    async def research_rulebook_candidate(candidate_id: Identifier, ctx: Context) -> dict[str, Any]:
        """Read one candidate's evaluation status and result. Poll until evaluation_status becomes done and validation.passed is true or status is rejected; passing still requires the user to confirm in the panel."""
        return await call(ctx, 'rulebook_candidate', candidate_id=candidate_id)

    @server.tool(structured_output=True)
    async def research_rulebook_submit_candidate(signal_id: Identifier, ctx: Context) -> dict[str, Any]:
        """Submit one existing signal from the signal library as a global filter rule candidate. Returns immediately with rule_id/candidate_id and evaluation_status evaluating; evaluation runs in the background and may take minutes on full-market history. Poll research_rulebook_candidate. The source is forced to MCP and the rule uses the signal's version snapshot; MCP cannot confirm/activate and duplicate submission of the same signal version is deduplicated."""
        return await call(ctx, 'rulebook_submit_candidate', signal_id=signal_id)

    @server.tool(structured_output=True)
    async def research_rulebook_daily(ctx: Context, date: str | None = None,
                                      sort_by: Literal['return_desc', 'return_asc', 'symbol'] | None = None,
                                      reason: str | None = None, symbol: str | None = None) -> dict[str, Any]:
        """Read the daily actionable pool: all market stocks minus the union of active global filter rules, with rejected list and per-stock reasons. Optionally pass date, rule_id as reason, a symbol to query all reasons, or sort rejected stocks by forward return."""
        args: dict[str, Any] = {}
        if date is not None:
            args['date'] = date
        if sort_by is not None:
            args['sort_by'] = sort_by
        if reason is not None:
            args['reason'] = reason
        if symbol is not None:
            args['symbol'] = symbol
        return await call(ctx, 'rulebook_daily', **args)

    @server.tool(structured_output=True)
    async def research_rulebook_daily_trend(ctx: Context,
                                            limit: Annotated[int, Field(strict=True, ge=1, le=500)] = 120) -> dict[str, Any]:
        """Read historical daily pool sizes and rejected-vs-pool forward return comparison."""
        return await call(ctx, 'rulebook_daily_trend', limit=limit)

    return server
