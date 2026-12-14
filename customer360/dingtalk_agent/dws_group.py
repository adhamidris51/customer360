"""Current-group-only DWS message reads; the model never selects the account or group."""
from .dws_connections import DwsError


COMMANDS = {'chat +chat-messages', 'chat +search-msg'}
# These filters affect messages within the fixed group. Target selectors, raw
# request bodies, @file inputs and arbitrary commands are deliberately absent.
VALUES = frozenset({'start', 'end', 'start-time', 'end-time', 'time', 'direction',
    'order', 'sort', 'limit', 'page-size', 'page-limit', 'max-items', 'max-results',
    'page-delay', 'cursor', 'page-token', 'days', 'query', 'senders', 'sender',
    'at-ids', 'message-type', 'output', 'output-dir', 'format', 'timeout'})
BOOLEANS = frozenset({'page-all', 'download-resources', 'no-reactions', 'no-enrich',
    'at-me', 'is-at-me', 'only-robot', 'overwrite'})


def prepare(command, args, conversation_id):
    """Return constrained CLI args, or local help; never parse model-supplied scope."""
    if not isinstance(args, list) or any(not isinstance(a, str) or '\0' in a for a in args):
        raise DwsError('Provide CLI args as a JSON string array.')
    if (not command or command in COMMANDS) and args == ['--help']:
        return {'commands': sorted(COMMANDS), 'scope': 'Current group only; target is application-managed.',
            'value_flags': sorted(VALUES), 'boolean_flags': sorted(BOOLEANS),
            'usage': 'Use chat +chat-messages for history or chat +search-msg with --query for search. '
                     'Select dates and follow pagination/partial results. --download-resources retrieves '
                     'resources from the returned group messages. Do not pass group/account selectors.'}
    if command == 'status' and not args:
        return args
    if command not in COMMANDS:
        raise DwsError('Group DWS exposes chat +chat-messages and chat +search-msg for this group only. Use --help.')
    index = 0
    while index < len(args):
        flag = args[index]
        if not flag.startswith('--'):
            raise DwsError('Use named group-message filters; positional inputs are not supported.')
        name, equals, value = flag[2:].partition('=')
        if name not in VALUES | BOOLEANS:
            raise DwsError(f'--{name} is unavailable in group history. The group/account are fixed by the application.')
        if name in VALUES and not equals:
            index += 1
            if index >= len(args):
                raise DwsError(f'--{name} needs a value.')
            value = args[index]
        if value.lstrip().startswith('@'):
            raise DwsError('Group message filters must be literal values, not @file inputs.')
        if name in BOOLEANS and equals and value not in {'true', 'false'}:
            raise DwsError(f'--{name} expects true or false.')
        index += 1
    return [*args, '--group', conversation_id]
