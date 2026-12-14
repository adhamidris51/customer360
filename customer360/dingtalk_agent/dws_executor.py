"""Execute schema-classified DWS reads using the application's verified identity."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path
from uuid import uuid4

from .dws_connections import DwsConnections, DwsError
from .workspace_files import store_attachment, workspace_directory
from .workspace_layout import dated_folder

_MANAGEMENT = frozenset({'auth', 'profile', 'config', 'skill', 'update', 'upgrade',
                         'mcp', 'api', 'completion', 'debug'})
_PRIVATE_FLAGS = frozenset({'profile', 'client-id', 'client-secret', 'token', 'yes', 'y',
                           'debug', 'verbose', 'v', 'mock', 'dry-run', 'mcp-url', 'pre-url'})
_OUTPUT_FLAGS = frozenset({'output', 'output-dir', 'output-file', 'o', 'out',
                          'download-dir', 'resource-dir', 'filename', 'transcript-output'})
_GLOBAL_FLAGS = {'format': 'string', 'f': 'string', 'jq': 'string', 'fields': 'string',
                 'timeout': 'integer', 'no-reactions': 'boolean'}


class DwsExecutor:
    def __init__(self, connections: DwsConnections):
        self.connections = connections

    def execute(self, identity: dict, command: str, args: list[str], workspace: Path) -> dict:
        if (not isinstance(command, str) or not isinstance(args, list)
                or any(not isinstance(v, str) or '\0' in v for v in args)):
            raise DwsError('Provide a command path and CLI arguments as a JSON string array.')
        principal = identity['principal_id']
        if command == 'status' and not args:
            status = self.connections.status(principal, refresh=True)
            return {k: status[k] for k in ('status', 'account') if k in status}
        if not command and args == ['--help']:
            return {'usage': 'Pass the DWS command path separately from CLI arguments. '
                     'Use command="chat", args=["--help"] to discover message commands; '
                     'command="schema", args=["--cli-path", "chat +search-msg"] for exact schema. '
                     'Read/search/download operations are available; account and write operations are not.',
                    'example_products': 'aisearch, chat, contact, doc, drive, wiki, minutes, mail, aitable, calendar'}
        path = command.split()
        if command != 'schema':
            self._path(path)
        with self.connections.lock(principal):
            config, connection = self.connections.active(principal)
            if (connection['corp_id'] != identity['corp_id'] or connection['staff_id'] != identity['staff_id']
                    or not any(p.get('profile') == connection['profile']
                        and p.get('corpId') == identity['corp_id'] and p.get('userId') == identity['staff_id']
                        for p in self.connections.profiles(config))):
                raise DwsError('The connected DingTalk identity changed. Reconnect in My connections.')
            if command == 'schema':
                if len(args) < 2 or args[0] != '--cli-path' or any(
                        v not in {'--compact', '--format', 'json'} for v in args[2:]):
                    raise DwsError('Use command="schema", args=["--cli-path", "PRODUCT COMMAND"].')
                path = args[1].split()
                self._path(path)
                return self._schema(config, connection['profile'], path)
            if args == ['--help']:
                result = self.connections.cli(config, [*path, '--help'])
                return {'help': result.stdout, 'exit_code': result.returncode}
            schema = self._schema(config, connection['profile'], path)
            if schema.get('effect') != 'read':
                raise DwsError('This connection exposes read/search/download operations only.')
            with tempfile.TemporaryDirectory(prefix='read-', dir=self.connections.root) as temporary:
                folder = Path(temporary)
                prepared = self._arguments(args, schema, workspace, folder)
                inputs = set(folder.iterdir())
                result = self.connections.cli(config,
                    [*path, *prepared, '--profile', connection['profile'], '--format', 'json'], cwd=folder)
                files = []
                for file in sorted(folder.rglob('*')):
                    if file in inputs:
                        continue
                    if file.is_symlink():
                        raise DwsError('DWS returned an unsafe downloaded path.')
                    if file.is_file():
                        with file.open('rb') as stream:
                            saved = store_attachment(root=workspace,
                                folder=dated_folder('retrievals') + ('dws',),
                                name=file.name, source=stream, max_bytes=max(file.stat().st_size, 1))
                        files.append({'dws_path': str(file.relative_to(folder)),
                                      'workspace_path': str(saved.relative_to(workspace))})
                return {'exit_code': result.returncode, 'result': parse_output(result.stdout),
                        'error': parse_output(result.stderr, error=True) if result.returncode else None,
                        'files': files}

    @staticmethod
    def _path(path):
        if (not path or path[0] in _MANAGEMENT
                or any(not re.fullmatch(r'[a-zA-Z0-9_+-]+', p) for p in path)):
            raise DwsError('Use a DWS product read command. Manage your connection in My connections.')

    def _schema(self, config, profile, path):
        result = self.connections.cli(config,
            ['schema', '--cli-path', ' '.join(path), '--compact', '--format', 'json', '--profile', profile])
        if result.returncode:
            raise DwsError('DWS could not describe this command. Use its product help.')
        return json.loads(result.stdout)

    @staticmethod
    def _arguments(args, schema, workspace, folder):
        parameters = schema.get('parameters', {})
        prepared = []
        index = 0
        while index < len(args):
            arg = args[index]
            if not arg.startswith('-'):
                # Positional arguments remain positional; @file reads only this workspace.
                prepared.append(stage_value(arg, workspace, folder))
                index += 1
                continue
            name, equals, value = arg.lstrip('-').partition('=')
            if not name or name in _PRIVATE_FLAGS:
                raise DwsError('Account/credential overrides and remote write approvals are managed by the application.')
            if name not in parameters and name not in _OUTPUT_FLAGS and name not in _GLOBAL_FLAGS:
                raise DwsError(f'DWS did not declare --{name}. Inspect the command schema/help.')
            kind = parameters.get(name, {}).get('type', _GLOBAL_FLAGS.get(name, 'string'))
            if not equals and kind != 'boolean':
                index += 1
                if index >= len(args):
                    raise DwsError(f'--{name} needs a value.')
                value = args[index]
            if name in {'format', 'f'}:
                if value != 'json':
                    raise DwsError('Use JSON output; create other report formats from the saved result.')
                index += 1
                continue
            if name in _OUTPUT_FLAGS and value:
                if Path(value).is_absolute() or '..' in Path(value).parts:
                    raise DwsError('Use a relative download path. Downloads will be copied into your workspace.')
            elif value:
                if name == 'local-folder':
                    raise DwsError('Local folder mirroring is not exposed by this connection. '
                                   'Use native workspace tools for local comparisons and DWS reads for remote files.')
                if name in {'input', 'file', 'body-file', 'input-file'}:
                    value = '@' + value.lstrip('@')
                value = stage_value(value, workspace, folder)
                if name in {'input', 'file', 'body-file', 'input-file'}:
                    value = value.removeprefix('@')
            prepared.append('--' + name + ('=' + value if equals else ''))
            if not equals and kind != 'boolean':
                prepared.append(value)
            index += 1
        return prepared


def stage_value(value, workspace, folder):
    """Resolve DWS @file syntax from employee files, never from credential storage."""
    if not value.lstrip().startswith('@'):
        return value
    path = Path(value.lstrip()[1:].strip())
    if path.is_absolute() or not path.parts or any(p in {'.', '..'} for p in path.parts):
        raise DwsError('@file inputs must be relative files in your conversation workspace.')
    destination = folder / ('input-' + uuid4().hex + path.suffix)
    try:
        with workspace_directory(workspace, tuple(path.parts[:-1])) as fd:
            source_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(source_fd, 'rb') as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise DwsError('DWS inputs must be ordinary workspace files.')
                with destination.open('xb') as output:
                    shutil.copyfileobj(source, output)
    except OSError as error:
        raise DwsError('DWS could not read the requested workspace input file.') from error
    return '@' + destination.name


def parse_output(text, *, error=False):
    if not text.strip():
        return None
    try:
        value = json.loads(text)
        return safe_error(value) if error else value
    except ValueError:
        if error:
            # CLI warnings may precede a structured error. Never return raw SDK logs.
            decoder = json.JSONDecoder()
            for index, char in enumerate(text):
                if char == '{':
                    try:
                        value, _ = decoder.raw_decode(text[index:])
                        return safe_error(value)
                    except ValueError:
                        continue
            return 'DWS could not complete the request. Check connection status and exact command help.'
        return text


def safe_error(value):
    """Keep actionable failure metadata, excluding SDK request/credential dumps."""
    if isinstance(value, dict):
        keys = {'error', 'code', 'reason', 'message', 'hint', 'retryable',
                'retry_after_seconds', 'next_retry_at', 'actions'}
        return {key: safe_error(item) for key, item in value.items() if key in keys}
    if isinstance(value, list):
        return [safe_error(item) for item in value]
    if isinstance(value, str) and re.search(
            r'access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|authorization|bearer ', value, re.I):
        return 'Authentication details omitted. Check My connections.'
    return value
