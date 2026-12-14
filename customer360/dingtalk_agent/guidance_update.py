"""Describe published guidance changes without replacing conversation history."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from collections.abc import Mapping, Sequence


def instructions_hash(instructions: str) -> str:
    return hashlib.sha256(instructions.encode('utf-8')).hexdigest()


def asset_manifest(assets: Sequence[Mapping[str, object]]) -> dict[str, dict[str, object]]:
    return {str(a['asset_id']): {key: a[key] for key in (
        'asset_type', 'asset_path', 'display_name', 'revision_id', 'content_hash',
    )} for a in assets}


def update_notice(*, instructions: str, previous_instructions_hash: str | None,
                  previous_assets: Mapping[str, object], assets: Sequence[Mapping[str, object]],
                  shared_root: Path) -> tuple[str, dict[str, dict[str, object]]]:
    current = asset_manifest(assets)
    changed = [key for key in sorted(current) if current[key] != previous_assets.get(key)]
    removed = sorted(previous_assets.keys() - current.keys())
    core_changed = instructions_hash(instructions) != previous_instructions_hash
    if not core_changed and not changed and not removed:
        return '', current
    parts = [
        '[Customer360 guidance update — supplied by the application]',
        'Continue this conversation with its existing context. Apply the current guidance below. '
        'Do not repeat this update notice in the employee-facing answer.',
    ]
    if core_changed:
        parts.extend(['Current core guidance:', instructions])
    if changed or removed:
        parts.append('Published guidance changed. Earlier copies of these published documents '
                     'are superseded. Read the current applicable instructions and skills before '
                     'answering; choose skills by relevance to the request. A disabled document '
                     'must no longer be used as published guidance.')
        parts.append('Changed or added: ' + json.dumps(changed, ensure_ascii=False))
        parts.append('Disabled or removed: ' + json.dumps(removed, ensure_ascii=False))
    # Include the complete small index on changes so previously unknown skills can be discovered.
    if current:
        catalog = [{**value, 'asset_id': key, 'path': str(shared_root / str(value['asset_path']))}
                   for key, value in sorted(current.items())]
        parts.extend(['Current published instructions and skills:', json.dumps(catalog, ensure_ascii=False)])
    parts.append('[End Customer360 guidance update]')
    return '\n\n'.join(parts), current
