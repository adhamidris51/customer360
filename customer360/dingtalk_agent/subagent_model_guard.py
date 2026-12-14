"""Native pre-tool cost policy, scoped to explicitly configured workspaces.

No scheduler or inference: reject unsupported model overrides and retired child
targets before native delegation. Policy is deployment-owned, not model-written.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys


def denial(event: dict, policies: dict) -> str | None:
    policy = policies.get(str(Path(str(event.get('cwd') or '/')).resolve()))
    if not policy:
        return None
    name = str(event.get('tool_name') or '')
    if not name.endswith(('spawn_agent', 'followup_task', 'send_message', 'resume_agent')):
        return None
    arguments = event.get('tool_input')
    if not isinstance(arguments, dict):
        return 'Delegation arguments could not be checked against the configured model policy.'
    model = policy['model']
    if event.get('model') != model:
        return f'This workflow permits delegation only from {model}. Stop and report the configuration mismatch.'
    retired = {str(value).casefold() for value in policy.get('retired_targets', [])}
    target = str(arguments.get('target') or arguments.get('id') or '').casefold()
    if target in retired or target.rsplit('/', 1)[-1] in retired:
        return (f'That child is retired for cost reasons. Do not resume or message it. '
                f'Spawn a fresh {model} child under a new name and reuse saved evidence files.')
    if name.endswith('spawn_agent'):
        if arguments.get('model') not in (None, model):
            return f'Only {model} is approved for this workflow; do not select another model.'
        if arguments.get('reasoning_effort') not in (None, policy['effort']):
            return f'Only {policy["effort"]} reasoning is approved for this workflow.'
        if arguments.get('agent_type') not in (None, 'default'):
            return 'Use the default agent role so the approved parent model is inherited.'
        task = str(arguments.get('task_name') or '').casefold()
        if task in retired or task.rsplit('/', 1)[-1] in retired:
            return 'Use a new child name; that name belongs to a retired child.'
    return None


def main() -> None:
    try:
        event = json.load(sys.stdin)
        policies = json.loads(Path(sys.argv[1]).read_text())
        reason = denial(event, policies)
    except Exception:
        # Supported PreToolUse denial, rather than a failing/fail-open hook.
        reason = 'The deployment model policy could not be checked. Stop delegation and report this error.'
    if reason:
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
            'permissionDecision': 'deny', 'permissionDecisionReason': reason}}))


if __name__ == '__main__':
    main()
