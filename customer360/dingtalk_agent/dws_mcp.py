"""Small stdio MCP adapter for the existing DWS CLI and employee authorization."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .dws_connections import DwsConnections, DwsError, load_json
from .dws_executor import DwsExecutor
from .intelligence_client import IntelligenceClient, IntelligenceClientError
from .retrieval_workspace import RetrievalArtifact

INLINE_CHARACTERS = 8000


TOOL = {
    'name': 'execute',
    'description': 'Search/read the connected employee DingTalk messages, documents and files. '
                   'Use command="status" for connection status, command="" with args=["--help"] '
                   'for discovery, a product/command with args=["--help"] for exact help, or '
                   'command="schema", args=["--cli-path", "chat +search-msg"] for its schema. '
                   'Pass the command path separately from its CLI arguments; no dws prefix. '
                   'Complete results and original downloads remain in the employee workspace.',
    'inputSchema': {'type': 'object', 'properties': {
        'command': {'type': 'string'},
        'args': {'type': 'array', 'items': {'type': 'string'}, 'default': []}},
        'required': ['command'], 'additionalProperties': False},
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': True},
}


class DwsMcp:
    def __init__(self, context: Path):
        self.context = context

    def execute(self, arguments):
        if (not isinstance(arguments, dict) or set(arguments) - {'command', 'args'}
                or not isinstance(arguments.get('command'), str)):
            raise DwsError('Provide command and optional CLI args.')
        # Reload on use: deployments can update service credentials without
        # exposing them in Codex config, tool parameters, or native shell env.
        value = load_json(self.context)
        client = IntelligenceClient(base_url=value['base_url'], service_token=value['service_token'])
        group = value.get('group', False)
        identity = (client.dws_identity(value['principal_id'],
                      requester_staff_id=value.get('requester_staff_id', '')) if group
                    else client.dws_identity(value['principal_id']))
        if identity.get('group_principal_id' if group else 'principal_id') != value['principal_id']:
            raise DwsError('DWS identity no longer matches this conversation.')
        args = arguments.get('args', [])
        if group:
            from .dws_group import prepare
            args = prepare(arguments['command'], args, identity['conversation_id'])
        result = (args if isinstance(args, dict) else DwsExecutor(DwsConnections()).execute(
            identity, arguments['command'], args, Path(value['workspace'])))
        artifact = RetrievalArtifact(Path(value['workspace']), 'dws')
        with artifact.write():
            artifact.append(result)
        if len(json.dumps(result, ensure_ascii=False)) > INLINE_CHARACTERS:
            result = {'exit_code': result.get('exit_code'), 'has_error': bool(result.get('error')),
                      'downloaded_files': len(result.get('files', [])),
                      'delivery': 'Complete result, errors, pagination and file paths are in the JSONL file. '
                                  'Read it before conclusions.'}
        return {'complete_result_file': artifact.manifest(), **result}

    def handle(self, message):
        method = message.get('method')
        if method == 'initialize':
            return {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                    'serverInfo': {'name': 'customer360-dws', 'version': '1'}}
        if method == 'ping':
            return {}
        if method == 'tools/list':
            tool = TOOL
            if load_json(self.context).get('group'):
                tool = {**TOOL, 'description': 'Read/search messages of this current DingTalk group only '
                    'using the requesting employee connection. Use command="status" or command="" '
                    'with args=["--help"]. Commands: chat +chat-messages, chat +search-msg. '
                    'The application fixes the group/account; do not supply target selectors. '
                    'Complete results and message resources are saved to this group workspace.'}
            return {'tools': [tool]}
        if method == 'tools/call':
            params = message.get('params', {})
            try:
                if params.get('name') != TOOL['name']:
                    raise DwsError('Unknown DWS tool.')
                result = self.execute(params.get('arguments', {}))
                return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}],
                        'isError': bool(result.get('exit_code'))}
            except (DwsError, IntelligenceClientError) as error:
                return {'content': [{'type': 'text', 'text': str(error)}], 'isError': True}
            except Exception:
                return {'content': [{'type': 'text', 'text':
                    'DWS is temporarily unavailable. Check My connections or contact support.'}], 'isError': True}
        raise ValueError('Unknown MCP method.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context', type=Path, required=True)
    server = DwsMcp(parser.parse_args().context)
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or 'id' not in message:
            continue
        response = {'jsonrpc': '2.0', 'id': message['id']}
        try:
            response['result'] = server.handle(message)
        except ValueError:
            response['error'] = {'code': -32601, 'message': 'Unknown MCP method.'}
        print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
