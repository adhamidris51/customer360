"""Read account telemetry on the bot's existing app-server, without starting turns."""
import asyncio
import logging

LOGGER = logging.getLogger(__name__)


def limit_window(value):
    if not isinstance(value, dict) or value.get('usedPercent') is None:
        return None
    return {'used_percent': value['usedPercent'],
            'duration_minutes': value.get('windowDurationMins'), 'resets_at': value.get('resetsAt')}


def snapshot(*, model, active_turns, account, limits, connected):
    account_known = isinstance(account, dict)
    account = account.get('account') if account_known else None
    raw = limits if isinstance(limits, dict) else {}
    # The dashboard tracks the standard Codex allowance, not separate Spark quotas.
    standard = (raw.get('rateLimitsByLimitId') or {}).get('codex') or raw.get('rateLimits')
    buckets = {'Codex': standard} if isinstance(standard, dict) and standard.get('limitId', 'codex') in (None, 'codex') else {}
    return {'connection': 'connected' if connected else 'unavailable',
            'authentication': ('signed_in' if account else 'signed_out') if connected and account_known else 'unknown',
            'limits_status': 'available' if buckets else 'unavailable',
            'model': model, 'active_turns': active_turns,
            'plan': account.get('planType') if isinstance(account, dict) else None,
            'limits': [{'name': (v.get('limitName') or k)[:128],
                        'primary': limit_window(v.get('primary')), 'secondary': limit_window(v.get('secondary'))}
                       for k, v in buckets.items() if isinstance(v, dict)]}


async def report_status(codex, intelligence):
    while True:
        try:
            value = await codex.status_snapshot()
            await asyncio.to_thread(intelligence.report_codex_status, value)
        except Exception:
            # Do not expose raw upstream errors or interrupt interactive requests.
            LOGGER.warning('Codex status refresh unavailable')
        await asyncio.sleep(30)
