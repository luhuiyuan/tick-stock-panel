"""Explicit local research bridge; the ordinary stdio bridge is unchanged."""
import asyncio
import os
import socket
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .research_tools import make_research_server


def _local_base(base: str) -> str:
    url = urlsplit(base)
    try:
        local = ip_address(url.hostname or '').is_loopback
        port = url.port
    except ValueError:
        local, port = False, None
    if (url.scheme not in {'http', 'https'} or not local or port == 0 or url.username is not None
            or url.path not in {'', '/'} or url.query or url.fragment):
        raise ValueError('TSP_RESEARCH_BASE must be a loopback HTTP(S) origin')
    return base.rstrip('/')


def _client_name() -> str:
    raw = os.environ.get('TSP_RESEARCH_CLIENT') or socket.gethostname() or 'local'
    name = ' '.join(str(raw).split())[:64]
    if not name:
        raise SystemExit('TSP_RESEARCH_CLIENT 不能为空')
    return name


async def run(base: str, token: str, client_name: str) -> None:
    headers = {'Authorization': f'Bearer {token}', 'X-Research-Client': client_name}
    async with httpx.AsyncClient(base_url=_local_base(base), trust_env=False, timeout=30,
                                 headers=headers) as client:
        async def call(_ctx, operation, **args):
            method, path, query, body = 'GET', '/tasks', None, None
            if operation == 'capabilities':
                path = '/capabilities'
            elif operation == 'data_status':
                path = '/data-status'
            elif operation == 'list_inputs':
                path, query = '/inputs', args
            elif operation == 'evolution_guide':
                path = '/evolution-guide'
            elif operation == 'strategy_parameters':
                path = f"/strategies/{args['strategy_id']}/parameters"
            elif operation == 'strategy_ranking':
                path, query = '/strategies/ranking', args
            elif operation == 'release':
                method, path = 'POST', f"/strategies/{args['strategy_id']}/release"
            elif operation == 'factor_inputs':
                method, path, body = 'POST', '/factor-inputs', args['pool_probe'] or {}
            elif operation == 'preflight':
                method, path, body = 'POST', '/preflight', args['request']
            elif operation == 'submit':
                method, body = 'POST', args
            elif operation == 'history':
                query = args
            elif operation == 'rulebook_overview':
                path = '/rulebook/overview'
            elif operation == 'rulebook_fields':
                path = '/rulebook/fields'
            elif operation == 'rulebook_portfolio':
                path = '/rulebook/portfolio'
            elif operation == 'rulebook_rules':
                path, query = '/rulebook/rules', args
            elif operation == 'rulebook_candidates':
                path, query = '/rulebook/candidates', args
            elif operation == 'rulebook_candidate':
                path = f"/rulebook/candidates/{args['candidate_id']}"
            elif operation == 'rulebook_daily':
                path, query = '/rulebook/daily', args
            elif operation == 'rulebook_submit_candidate':
                method, path, body = 'POST', '/rulebook/candidates', args
            else:
                path += '/' + args.pop('job_id')
                if operation == 'result':
                    path, query = path + '/result', args
                elif operation == 'cancel':
                    method, path = 'POST', path + '/cancel'
            try:
                response = await client.request(method, '/api/research/v1' + path, params=query, json=body)
                value = response.json()
            except (httpx.HTTPError, ValueError):
                raise ToolError('RESEARCH_UNAVAILABLE') from None
            if not response.is_success:
                detail = value.get('detail') if isinstance(value, dict) else None
                code = detail.get('code') if isinstance(detail, dict) else None
                if not isinstance(code, str) or not code.isascii() or not code.replace('_', '').isalpha() or not code.isupper() or len(code) > 64:
                    code = 'INVALID_RESEARCH_REQUEST' if response.status_code == 422 else 'RESEARCH_UNAVAILABLE'
                raise ToolError(code)
            if not isinstance(value, dict):
                raise ToolError('RESEARCH_UNAVAILABLE')
            if operation == 'capabilities':
                value['transports']['research_stdio'] = True
            return value

        await make_research_server(call).run_stdio_async()


def main() -> None:
    token = os.environ.get('TSP_RESEARCH_TOKEN', '')
    if not token.startswith('tsp_'):
        raise SystemExit('TSP_RESEARCH_TOKEN must be a local research credential')
    asyncio.run(run(os.environ.get('TSP_RESEARCH_BASE', 'http://127.0.0.1:3018'), token, _client_name()))


if __name__ == '__main__':
    main()
