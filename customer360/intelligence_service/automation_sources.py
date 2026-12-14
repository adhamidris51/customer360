"""Read explicitly connected automation outputs without sharing workspaces."""
from datetime import timezone

from .query import _customer_scope


def _authorize(store, c, job, source_id):
    current = c.execute('SELECT definition FROM automations WHERE automation_id=%s',
                        (job['automation_id'],)).fetchone()
    if (source_id not in job['definition'].get('source_automation_ids', [])
            or not current or source_id not in current['definition'].get('source_automation_ids', [])):
        raise PermissionError('This source is not connected to the current automation.')
    source = store.get(job['owner_id'], source_id)
    if source['corp_id'] != job['corp_id']:
        raise PermissionError('Source belongs to another organization.')
    return source


def _covered(c, access, record_ids):
    if not record_ids:
        return True
    scope, params = _customer_scope(access, alias='c')
    ids = sorted(set(record_ids))
    slots = ','.join('%s' for _ in ids)
    count = c.execute(f'SELECT COUNT(*) n FROM customers c WHERE c.record_id IN ({slots}) AND ({scope})',
                      (*ids, *params)).fetchone()['n']
    return count == len(ids)


def _summary(row):
    report = row['data_payload'] or {}
    return {'delivery_id': row['job_id'], 'source_run_id': row['run_id'],
            'run_created_at': row['run_created_at'], 'destination': report.get('destination'),
            'recipient': {'name': row['display_name'], 'crm_username': row['crm_username'],
                          'directory_is_current': True},
            'record_ids': report.get('record_ids') or [],
            'receipt_status': row['receipt_status'], 'accepted_at': row['accepted_at'],
            'attempted_at': row['attempted_at'], 'has_card': bool(row['has_card']),
            'file_count': row['file_count'] or 0}


def read_deliveries(store, c, job, access, value):
    source = _authorize(store, c, job, value.source_automation_id)
    filters = ['r.automation_id=%s', "j.phase='deliver'", 'd.job_id IS NOT NULL']
    params = [value.source_automation_id]
    if value.source_delivery_id:
        filters.append('j.job_id=%s')
        params.append(value.source_delivery_id)
    else:
        if value.after:
            filters.append('j.job_id>%s')
            params.append(value.after)
        if value.sent_after:
            filters.append('COALESCE(d.accepted_at,d.created_at)>=%s')
            params.append(value.sent_after.astimezone(timezone.utc).replace(tzinfo=None))
        if value.sent_before:
            filters.append('COALESCE(d.accepted_at,d.created_at)<%s')
            params.append(value.sent_before.astimezone(timezone.utc).replace(tzinfo=None))
    rows = c.execute('''SELECT j.job_id,j.run_id,r.created_at run_created_at,
        JSON_OBJECT('destination',JSON_EXTRACT(j.payload,'$.destination'),
                    'record_ids',JSON_EXTRACT(j.payload,'$.authored_report.record_ids')) data_payload,
        LENGTH(JSON_UNQUOTE(JSON_EXTRACT(j.payload,'$.authored_report.markdown'))) has_card,
        JSON_LENGTH(JSON_EXTRACT(j.payload,'$.authored_report.files')) file_count,
        d.status receipt_status,d.created_at attempted_at,d.accepted_at,
        i.display_name,i.crm_username
        FROM automation_jobs j JOIN automation_runs r ON r.run_id=j.run_id
        LEFT JOIN automation_deliveries d ON d.job_id=j.job_id AND d.part_key='markdown'
        LEFT JOIN dingtalk_identities i ON CAST(i.principal_id AS BINARY)=CAST(JSON_UNQUOTE(JSON_EXTRACT(j.payload,'$.destination.id')) AS BINARY)
        WHERE ''' + ' AND '.join(filters) + ' ORDER BY j.job_id LIMIT 26', params).fetchall()
    if value.source_delivery_id and not rows:
        raise KeyError('No attempted card delivery with this ID in the connected source.')
    packages = []
    restricted = 0
    for row in rows[:25]:
        result = _summary(row)
        if not _covered(c, access, result['record_ids']):
            if value.source_delivery_id:
                raise PermissionError('Current customer access does not cover this source package.')
            restricted += 1
            continue
        if value.source_delivery_id:
            detail = c.execute('SELECT payload FROM automation_jobs WHERE job_id=%s',
                               (row['job_id'],)).fetchone()['payload']
            result['original_card'] = (detail.get('authored_report') or {}).get('markdown', '')
            ids = result['record_ids']
            result['findings'] = []
            result['corrections'] = []
            if ids:
                slots = ','.join('%s' for _ in ids)
                result['findings'] = c.execute(f'''SELECT finding_id,record_id,payload,created_at
                    FROM automation_findings WHERE run_id=%s AND record_id IN ({slots})
                    ORDER BY record_id,finding_id''', (row['run_id'], *ids)).fetchall()
                result['corrections'] = c.execute(f'''SELECT finding_id,record_id,
                    previous_payload AS payload,replacement_id,reason,created_at
                    FROM automation_finding_changes WHERE run_id=%s AND record_id IN ({slots})
                    ORDER BY created_at,finding_id''', (row['run_id'], *ids)).fetchall()
        packages.append(result)
    return {'source_automation': {'automation_id': source['automation_id'], 'name': source['name']},
            'source_deliveries': packages, 'restricted_packages': restricted,
            'next_cursor': rows[24]['job_id'] if len(rows) > 25 else None,
            'notes': 'accepted confirms message transport, not reading. sending is unconfirmed. '
                     'Report date and purpose come from the original card, not run/delivery time. '
                     'Findings are current; corrections retain changes, including withdrawals. '
                     'Management copies are not separate advisor assignments. Restricted packages are not absent deliveries.'}
