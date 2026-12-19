"""Opt-in, direct TLS MCP application. Never imported by the production app."""
import logging
from ipaddress import ip_address
from typing import Any

from anyio import to_thread
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from app.api.research_tasks import Submission
from app.services.api_tokens import verify_token
from app.services.backtest_job_store import BacktestJobError
from app.services.research_access import ResearchTasks, research_record_identity

logger = logging.getLogger(__name__)
_PATH = '/mcp/research/v1'
_FORWARDING = {'forwarded', 'x-real-ip', 'cf-connecting-ip', 'true-client-ip'}


class _HttpsTasks(ResearchTasks):
    def __init__(self, tasks: ResearchTasks, identity: tuple[str, list[str]]):
        super().__init__(tasks.store, tasks.data_dir, admission=tasks.admission,
                         describe_strategy=tasks.describe_strategy, describe_factors=tasks.describe_factors,
                         discover_inputs=tasks.discover_inputs, runner_ready=tasks.runner_ready,
                         backtest_admission=tasks.backtest_admission)
        self.identity = identity

    def _identity(self, token: str, client_ip: str | None, scope: str) -> tuple[str, list[str]]:
        if scope not in self.identity[1]:
            raise BacktestJobError('RESEARCH_FORBIDDEN', '凭据缺少研究权限')
        return self.identity


def _dispatch(tasks: ResearchTasks, operation: str, args: dict[str, Any], client: str | None = None) -> dict:
    args = dict(args)
    # 本机标识优先取请求头（stdio 桥/客户端配置注入），也接受工具参数兜底。
    arg_client = args.pop('client', None)
    client = client or (arg_client if isinstance(arg_client, str) and arg_client.strip() else None)
    caller = {'client_ip': None, 'client': client}
    if operation == 'capabilities':
        result = tasks.capabilities('', **caller)
        result['transports'] = {'local_http': False, 'research_stdio': False, 'https_mcp': True, 'public_mcp': False}
        return result
    if operation == 'preflight':
        plan_id, plan = tasks.preflight('', **args, **caller)
        return {'plan_id': plan_id, **plan.snapshot(), 'evaluation_calls': plan.budget.total_calls}
    if operation == 'submit':
        return tasks.submit('', **Submission.model_validate(args).model_dump(), **caller)
    if operation == 'history':
        items, total = tasks.history('', **args, **caller)
        return {'items': items, 'total': total}
    if operation == 'cancel':
        return {'accepted': tasks.cancel('', **args, **caller)}
    if operation == 'release':
        return tasks.release('', **args, **caller)
    if operation == 'rulebook_submit_candidate':
        signal_id = args.get('signal_id')
        if not signal_id and isinstance(args.get('rule'), dict):
            signal_id = args['rule'].get('signal_id')
        return tasks.rulebook_submit_candidate('', signal_id=signal_id, **caller)
    if operation in {'rulebook_enable_rule', 'rulebook_confirm_rule', 'rulebook_disable_rule',
                     'rulebook_delete_rule', 'rulebook_modify_signal'}:
        label = {'rulebook_enable_rule': '启用', 'rulebook_confirm_rule': '确认',
                 'rulebook_disable_rule': '停用', 'rulebook_delete_rule': '移除',
                 'rulebook_modify_signal': '修改信号定义'}[operation]
        return tasks.rulebook_forbidden_operation('', label, **caller)
    if operation in {
        'list_inputs', 'strategy_parameters', 'strategy_ranking', 'factor_inputs', 'status', 'result',
        'data_status', 'evolution_guide', 'rulebook_overview', 'rulebook_fields', 'rulebook_signals',
        'rulebook_rules', 'rulebook_evaluations', 'rulebook_candidates', 'rulebook_candidate',
        'rulebook_daily', 'rulebook_daily_trend',
    }:
        return getattr(tasks, operation)('', **args, **caller)
    raise RuntimeError('Unregistered research operation')


def make_research_mcp_https(
    tasks: ResearchTasks, *, enabled: bool = False, host: str = '',
    allowed_origins: frozenset[str] = frozenset(), allowed_peers: frozenset[str] = frozenset(),
):
    """Standalone ASGI application; hosting must use direct TLS and proxy_headers=False.

    No proxy mode is supported. An explicit peer allowlist applies to the actual
    ASGI socket peer. Lifespan messages are passed through to the SDK app.
    """
    if not enabled:
        return None
    if not host or not allowed_peers:
        raise ValueError('MCP HTTPS requires an exact Host and socket peer allowlist')
    peers = frozenset(ip_address(peer) for peer in allowed_peers)

    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.transport_security import TransportSecuritySettings
    from tsp_mcp_server.research_tools import make_research_server

    async def call(ctx, operation, **args):
        request = ctx.request_context.request
        identity = getattr(request.state, 'tsp_research_identity', None) if request is not None else None
        if identity is None:
            raise ToolError('INVALID_CREDENTIAL')
        client = None
        if request is not None:
            raw_client = request.headers.get('x-research-client')
            client = raw_client.strip() if isinstance(raw_client, str) and raw_client.strip() else None
        try:
            return await to_thread.run_sync(_dispatch, _HttpsTasks(tasks, identity), operation, args, client)
        except BacktestJobError as exc:
            raise ToolError(f'{exc.code}: {exc}') from None
        except ValueError:
            raise ToolError('INVALID_RESEARCH_REQUEST') from None
        except Exception:  # noqa: BLE001 - never log or return adapter exception data
            logger.error('Research MCP operation failed: %s', operation)
            raise ToolError('RESEARCH_UNAVAILABLE') from None

    sdk = make_research_server(call).streamable_http_app(
        streamable_http_path=_PATH, json_response=True, stateless_http=True, max_request_body_size=128 * 1024,
        # The outer boundary below enforces exact Host/Origin, before auth/dispatch.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    def authorize(authorization: str):
        scheme, _, token = authorization.partition(' ')
        record = verify_token(tasks.data_dir, token, mcp_https=True) if scheme.lower() == 'bearer' else None
        return research_record_identity(record, scope=None, charge=True)

    async def application(scope, receive, send):
        if scope['type'] == 'lifespan':
            await sdk(scope, receive, send)
            return
        if scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 1008})
            return
        headers = Headers(scope=scope)
        origins = headers.getlist('origin')
        try:
            peer_ok = bool(scope.get('client')) and ip_address(scope['client'][0]) in peers
        except ValueError:
            peer_ok = False
        error = None
        if scope['path'] != _PATH:
            error = (404, 'NOT_FOUND')
        elif (scope['scheme'] != 'https' or not peer_ok or headers.getlist('host') != [host]
              or len(origins) > 1 or (origins and origins[0] not in allowed_origins)
              or any(k in _FORWARDING or k.startswith('x-forwarded-') for k in headers)):
            error = (403, 'RESEARCH_NETWORK_DENIED')
        else:
            auth = headers.getlist('authorization')
            try:
                identity = await to_thread.run_sync(authorize, auth[0] if len(auth) == 1 else '')
            except BacktestJobError as exc:
                error = ({'INVALID_CREDENTIAL': 401, 'RESEARCH_RATE_LIMIT': 429}.get(exc.code, 403), exc.code)
        if error:
            status, code = error
            response_headers = {'WWW-Authenticate': 'Bearer'} if status == 401 else {}
            await JSONResponse({'detail': {'code': code}}, status_code=status,
                               headers={'Cache-Control': 'no-store', **response_headers})(scope, receive, send)
            return
        # SDK receives the verified request identity, not the entry secret.
        internal = {**scope, 'state': {**scope.get('state', {}), 'tsp_research_identity': identity},
                    'headers': [(k, v) for k, v in scope['headers'] if k.lower() not in {b'authorization', b'cookie'}]}
        await sdk(internal, receive, send)

    return application
