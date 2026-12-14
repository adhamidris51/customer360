"""Configure the native MCP connection without changing the dynamic tool contract."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .dws_connections import save_json


def enabled(access) -> bool:
    return (os.environ.get('CUSTOMER360_DWS_ENABLED', '').lower() == 'true'
            and access is not None and access.role != 'automation')


def guidance(access):
    return ""

def configure(client, access, workspace: Path, private_root: Path, *, requester_staff_id: str = '') -> dict:
    private_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = hashlib.sha256((access.principal_id + '\0' + str(workspace)).encode()).hexdigest()
    context = private_root / (digest + '.json')
    # MCP starts outside the native shell sandbox. Only the trusted subprocess
    # can read this file; no credentials appear in thread config or instructions.
    save_json(context, {'principal_id': access.principal_id, 'workspace': str(workspace),
                        'group': getattr(access, 'role', '') == 'group',
                        'requester_staff_id': requester_staff_id,
                        'base_url': client.base_url, 'service_token': client._service_token})
    return {'mcp_servers.customer360_dws': {
        'command': 'python3', 'args': ['-P', '-m', 'customer360.dingtalk_agent.dws_mcp',
                                     '--context', str(context)],
        'cwd': '/app', 'env': {},
        'enabled': True, 'default_tools_approval_mode': 'approve',
        # DWS HTTP requests retain their CLI deadline. Allow long paginated
        # reads without imposing any deadline on the surrounding Codex turn.
        'startup_timeout_sec': 10, 'tool_timeout_sec': 3600,
        'tools': {'execute': {'output_token_limit': 50000}},
    }}
