"""Recipient view of existing delivery jobs/receipts; no separate inbox or sender."""
from datetime import datetime, timezone
from pathlib import PurePosixPath
import re


def utc(value=None):
    value = value or datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def title_of(report, fallback):
    """Use delivered words, never invent a report subject or date."""
    for line in report.get('markdown', '').splitlines():
        line = re.sub(r'^[\s#>*_\-]+', '', line).strip()
        if line:
            return line[:180]
    if report.get('personal_bank'):
        return report['personal_bank']['title'][:180]
    files = report.get('files', [])
    return PurePosixPath(files[0]['path']).name if files else fallback


def received_deliveries(service, corp_id, destination, *, as_of=None, before=None,
                        before_id='', delivery_id=None, source=None):
    target = service.destination(corp_id, destination)
    service.grant(target['principal_id']).require('customers.read')
    cutoff = utc(as_of)
    filters = ["COALESCE(a.corp_id,b.corp_id)=%s", "j.phase='deliver'",
               "CAST(JSON_UNQUOTE(JSON_EXTRACT(j.payload,'$.destination.kind')) AS BINARY)=%s",
               "CAST(JSON_UNQUOTE(JSON_EXTRACT(j.payload,'$.destination.id')) AS BINARY)=%s"]
    params = [corp_id, destination['kind'], destination['id']]
    if delivery_id:
        filters.append('j.job_id=%s')
        params.append(delivery_id)
    if source:
        filters.append('j.batch_id IS ' + ('NOT NULL' if source == 'chat' else 'NULL'))
    if before:
        filters.append('(d.first_received<%s OR (d.first_received=%s AND j.job_id<%s))')
        params.extend([utc(before), utc(before), before_id])
    with service.db.connection() as c:
        jobs = c.execute('''SELECT j.job_id,j.run_id,j.batch_id,j.status,j.payload,
            a.name,COALESCE(a.owner_id,b.owner_id) owner_id,i.display_name sender_name,
            r.since_at,r.through_at,d.first_received
            FROM automation_jobs j
            JOIN (SELECT job_id,MIN(accepted_at) first_received FROM automation_deliveries
                  WHERE status='accepted' AND accepted_at<=%s GROUP BY job_id) d ON d.job_id=j.job_id
            LEFT JOIN automation_runs r ON r.run_id=j.run_id
            LEFT JOIN automations a ON a.automation_id=r.automation_id
            LEFT JOIN chat_delivery_batches b ON b.batch_id=j.batch_id
            LEFT JOIN dingtalk_identities i ON i.principal_id=COALESCE(a.owner_id,b.owner_id)
                  AND i.corp_id=COALESCE(a.corp_id,b.corp_id)
            WHERE ''' + ' AND '.join(filters) +
            ' ORDER BY d.first_received DESC,j.job_id DESC LIMIT 21', (cutoff, *params)).fetchall()
        results = []
        for job in jobs[:20]:
            report = job['payload'].get('authored_report')
            if not report:
                continue  # Legacy row-based packages have no stored original card.
            if job['batch_id']:
                from .chat_delivery import check_scope
                try:
                    check_scope(service, c, job['owner_id'], corp_id, destination, report['record_ids'])
                except PermissionError:
                    continue
            receipts = c.execute('''SELECT part_key,status,accepted_at FROM automation_deliveries
                WHERE job_id=%s AND created_at<=%s ORDER BY part_key''', (job['job_id'], cutoff)).fetchall()
            accepted = {p['part_key']: p for p in receipts if p['status'] == 'accepted'
                        and p['accepted_at'] and utc(p['accepted_at']) <= cutoff}
            markdown = report.get('markdown', '') if 'markdown' in accepted else ''
            files = [f for n, f in enumerate(report.get('files', [])) if str(n) in accepted]
            bank = (report.get('personal_bank') or report.get('team_bank')) if 'bank' in accepted else None
            if not markdown.strip() and not files and not bank:
                continue
            delivered = {**report, 'markdown': markdown, 'files': files}
            if not bank:
                delivered.pop('personal_bank', None)
                delivered.pop('team_bank', None)
                delivered.pop('bank_files', None)
                delivered.pop('bank_delivery', None)
            parts = (['markdown'] if report.get('markdown', '').strip() else []) + [
                str(n) for n in range(len(report.get('files', [])))]
            if report.get('personal_bank') or report.get('team_bank'):
                parts.append('bank')
            pending = [p for p in parts if p not in accepted]
            results.append({
                'job_id': job['job_id'], 'run_id': job['run_id'], 'batch_id': job['batch_id'],
                'source': 'chat' if job['batch_id'] else 'automation',
                'sender': {'principal_id': job['owner_id'], 'name': job['sender_name'] or job['owner_id']},
                'name': job['name'] or 'Direct message', 'title': title_of(delivered, job['name'] or 'Received file'),
                'received_at': job['first_received'], 'updated_at': max(p['accepted_at'] for p in accepted.values()),
                'run_window': {'since': job['since_at'], 'through': job['through_at']} if job['run_id'] else None,
                'status': 'partial' if pending else 'accepted', 'pending_parts': pending,
                'report': delivered,
            })
    if delivery_id and not results:
        raise ValueError('No accessible accepted delivery with this ID in this conversation.')
    last = jobs[19] if len(jobs) > 20 else None
    return {'received_reports': results, 'as_of': cutoff,
            'next_received_cursor': {'before': last['first_received'], 'before_id': last['job_id']} if last else None}
