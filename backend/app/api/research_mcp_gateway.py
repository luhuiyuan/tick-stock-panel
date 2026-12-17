"""Share-gateway hosted research MCP (Streamable HTTP over the existing web port).

`api/research_mcp.py` is a deliberately strict direct-TLS application: it requires
an `https` scheme, an exact `Host`, an allowlisted socket peer and no forwarding
headers. A share gateway terminates TLS and re-issues the request over loopback
HTTP behind its own host name, so that boundary can never match there.

This module keeps the same tool surface and dispatch path, and only replaces the
transport boundary: the request is authenticated with a research credential and
the network gate is left to the share gateway (share code) plus that credential.

Credential carriers, in order:
  * `Authorization: Bearer <token>` - direct calls (loopback) and any client that
    can set the header itself.
  * `X-API-Token: <token>` - required in practice behind the share gateway, which
    overwrites `Authorization` with its own platform JWT but forwards custom
    headers untouched.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from typing import Any

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from app.api.research_mcp import _HttpsTasks, _dispatch
from app.services.api_tokens import verify_token
from app.services.backtest_job_store import BacktestJobError
from app.services.research_access import ResearchTasks, research_record_identity

logger = logging.getLogger(__name__)

PATH = '/mcp/research/v1'
_MAX_BODY = 128 * 1024
# The gateway authenticates every request itself; cookies are never trusted here.
_DROP_HEADERS = {b'authorization', b'cookie', b'x-api-token'}


def _carried_token(headers: Headers) -> str:
    scheme, _, value = (headers.get('authorization') or '').partition(' ')
    if scheme.lower() == 'bearer' and value.strip():
        return value.strip()
    return (headers.get('x-api-token') or '').strip()


def _error(status: int, code: str) -> JSONResponse:
    extra = {'WWW-Authenticate': 'Bearer'} if status == 401 else {}
    return JSONResponse({'detail': {'code': code}}, status_code=status,
                        headers={'Cache-Control': 'no-store', **extra})


def _tool_error_text(exc: BacktestJobError) -> str:
    """Keep the bare code first so existing clients still match on it."""
    text = exc.code
    if exc.missing:
        text += ' missing=' + ','.join(exc.missing)
    message = str(exc)
    if message and message != exc.code:
        text += ': ' + message
    return text


def _tool_surface():
    """The shared v1 tool surface lives in the standalone `mcp-server` package."""
    try:
        from tsp_mcp_server.research_tools import make_research_server
    except ImportError:  # repo checkout where the package was never installed
        import sys
        from pathlib import Path

        src = Path(__file__).resolve().parents[3] / 'mcp-server' / 'src'
        if not src.exists():
            raise
        sys.path.insert(0, str(src))
        from tsp_mcp_server.research_tools import make_research_server
    return make_research_server


class ResearchMCPGateway:
    """ASGI endpoint mounted on the panel app; builds the SDK app on first use."""

    def __init__(self, tasks: ResearchTasks, *, path: str = PATH):
        self.tasks = tasks
        self.path = path
        self._sdk = None
        self._exit_stack: AsyncExitStack | None = None
        self._start_lock = asyncio.Lock()

    # ---------------- credential + dispatch ----------------

    def _authorize(self, token: str) -> tuple[str, list[str]]:
        data_dir = self.tasks.data_dir
        record = (verify_token(data_dir, token, mcp_https=True)
                  or verify_token(data_dir, token, mcp_https=False))
        return research_record_identity(record, scope=None, charge=True)

    async def _call(self, ctx, operation: str, **args: Any) -> dict:
        from mcp.server.mcpserver.exceptions import ToolError

        request = ctx.request_context.request
        identity = getattr(request.state, 'tsp_research_identity', None) if request is not None else None
        if identity is None:
            raise ToolError('INVALID_CREDENTIAL')
        client = None
        if request is not None:
            raw_client = request.headers.get('x-research-client')
            client = raw_client.strip() if isinstance(raw_client, str) and raw_client.strip() else None
        try:
            result = await asyncio.to_thread(
                _dispatch, _HttpsTasks(self.tasks, identity), operation, args, client)
        except BacktestJobError as exc:
            logger.debug('Research MCP gateway failed %s: %s', operation, exc.code, exc_info=True)
            raise ToolError(_tool_error_text(exc)) from None
        except ValueError as exc:
            logger.warning('Research MCP gateway rejected %s: %s', operation, exc)
            raise ToolError(f'INVALID_RESEARCH_REQUEST: {exc}') from None
        except Exception:  # noqa: BLE001 - never leak adapter internals to the caller
            logger.error('Research MCP gateway operation failed: %s', operation)
            raise ToolError('RESEARCH_UNAVAILABLE') from None
        if operation == 'capabilities':
            # The direct-TLS app reports public_mcp=False; this endpoint *is* the public one.
            result['transports'] = {'local_http': True, 'research_stdio': False,
                                    'https_mcp': True, 'public_mcp': True}
        return result

    # ---------------- SDK app lifecycle ----------------

    def _build(self):
        from mcp.server.transport_security import TransportSecuritySettings

        return _tool_surface()(self._call).streamable_http_app(
            streamable_http_path=self.path, json_response=True, stateless_http=True,
            max_request_body_size=_MAX_BODY,
            # The share gateway owns the origin/host boundary; DNS rebinding checks
            # would reject the gateway host name.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )

    async def _started(self):
        if self._sdk is not None:
            return self._sdk
        async with self._start_lock:
            if self._sdk is None:
                sdk = self._build()
                stack = AsyncExitStack()
                await stack.enter_async_context(sdk.router.lifespan_context(sdk))
                self._exit_stack, self._sdk = stack, sdk
                logger.info('research MCP gateway listening at %s', self.path)
        return self._sdk

    # ---------------- ASGI ----------------

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return
        path = scope.get('path', '')
        if path not in (self.path, self.path + '/'):
            await _error(404, 'NOT_FOUND')(scope, receive, send)
            return
        headers = Headers(scope=scope)
        try:
            identity = self._authorize(_carried_token(headers))
        except BacktestJobError as exc:
            status = {'INVALID_CREDENTIAL': 401, 'RESEARCH_RATE_LIMIT': 429}.get(exc.code, 403)
            await _error(status, exc.code)(scope, receive, send)
            return
        sdk = await self._started()
        # Hand the verified identity downstream, never the entry secret.
        internal = {**scope, 'state': {**scope.get('state', {}), 'tsp_research_identity': identity},
                    'headers': [(k, v) for k, v in scope['headers'] if k.lower() not in _DROP_HEADERS]}
        await sdk(internal, receive, send)
