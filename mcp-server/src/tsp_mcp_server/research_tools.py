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
Section = Literal['summary', 'equity', 'trades', 'per_symbol', 'candidates', 'validation']


def make_research_server(call: Operation) -> MCPServer:
    server = MCPServer('tsp-research-v1', instructions=(
        'Strategy research runs on the workspace daily data through the normal strategy backtest queue. '
        'Evolution workflow: call research_data_status, then research_strategy_ranking to choose a target strategy '
        '(pass ensure_baseline=true to queue missing baselines, then poll those jobs and rank again), '
        'then research_strategy_parameters for the parameter domain. Each round propose up to 8 candidate parameter '
        'overrides (set include_baseline=true; optionally set validation {start,end,top_k} on a non-overlapping '
        'holdout window), call research_preflight {strategy_id,start,end,candidates,objective,...}, submit the plan_id '
        'with an idempotency_key, poll research_status, and read research_result: section=candidates gives the '
        'comparison table and rank, section=validation gives holdout metrics, summary carries the recommendation. '
        'Iterate from the best candidate, stop when improvements stall or after about three rounds, and report the '
        'recommended parameters with baseline comparison and overfitting caveats. Omit symbols for the whole market. '
        'Factor research keeps the existing snapshot-based flow (snapshot_ref required). '
        'Strategy results are read by section: summary/equity/trades/per_symbol/candidates/validation. '
        'If research_status reports state=failed, read its error summary for the concrete reason '
        '(for example \"在指定区间内未产生买入信号\" means the strategy produced no entry signal for those '
        'symbols/window: change symbols, window or parameters and retry instead of re-running the same request); '
        'research_result on a failed task also returns state/stop_reason/error without sections.'
    ))

    @server.tool(structured_output=True)
    async def research_capabilities(ctx: Context) -> dict[str, Any]:
        """Read permitted operations, available transports and current limits."""
        return await call(ctx, 'capabilities')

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
        objective: Literal['sharpe', 'total_return', 'annual_return', 'max_drawdown', 'calmar', 'sortino'] = 'sharpe',
    ) -> dict[str, Any]:
        """Rank strategies by uniform whole-market baseline metrics for a window (default: latest 365 days). Set ensure_baseline=true to queue missing baseline jobs and return their pending job ids."""
        args: dict[str, Any] = {'limit': limit, 'ensure': ensure_baseline, 'objective': objective}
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
        """Validate and freeze a v1 research request without executing. Strategy requests use strategy_id/start/end with either one params dict or candidates (up to 8) plus optional include_baseline/objective/validation over workspace data; factor requests keep snapshot_ref. Read request_schemas and examples from research_capabilities first."""
        return await call(ctx, 'preflight', request=request)

    @server.tool(structured_output=True)
    async def research_submit(
        plan_id: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')],
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128, pattern=r'\S')],
        ctx: Context,
    ) -> dict[str, Any]:
        """Enqueue a frozen plan; identical retries return the existing task."""
        return await call(ctx, 'submit', plan_id=plan_id, idempotency_key=idempotency_key)

    @server.tool(structured_output=True)
    async def research_status(job_id: JobID, ctx: Context) -> dict[str, Any]:
        """Read status of your research task. Failed tasks include a stable stop_reason and an error summary."""
        return await call(ctx, 'status', job_id=job_id)

    @server.tool(structured_output=True)
    async def research_history(ctx: Context, offset: Offset = 0, limit: Limit = 50) -> dict[str, Any]:
        """Page through your research tasks."""
        return await call(ctx, 'history', offset=offset, limit=limit)

    @server.tool(structured_output=True)
    async def research_result(job_id: JobID, ctx: Context, section: Section = 'summary',
                              offset: Offset = 0, limit: ResultLimit = 50) -> dict[str, Any]:
        """Read an existing result page without starting a new evaluation. Strategy results: section summary/equity/trades/per_symbol/candidates/validation. For a failed task returns state/stop_reason/error instead of a section."""
        return await call(ctx, 'result', job_id=job_id, section=section, offset=offset, limit=limit)

    @server.tool(structured_output=True)
    async def research_cancel(job_id: JobID, ctx: Context) -> dict[str, Any]:
        """Request cancellation of your research task, subject to its state and your scope."""
        return await call(ctx, 'cancel', job_id=job_id)

    return server
