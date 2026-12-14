"""Serialize native bank writes through existing job claims and part receipts.

No timed takeover: a worker with an ambiguous native response must be reconciled
before another job can replace its snapshot. All content additions remain saved.
"""
import json
from urllib.parse import quote

from .card_bank import BankDocument, topic_summaries


def _params(row, bank_url):
    sections = row['sections_json']
    sections = json.loads(sections) if isinstance(sections, str) else sections
    bank = BankDocument.model_validate({'business_date': row['business_date'],
                                       'preview': row['preview'], 'sections': list(sections.values())})
    summaries = {s['key']: s for s in topic_summaries(bank)}
    params = {'bankDate': bank.business_date.strftime('%d %b %Y'),
              'bankPreview': 'PREVIEW' if bank.preview else ''}
    for topic, key in [('tasks', 'Tasks'), ('follow_up', 'Follow-up'), ('reports', 'report'), ('other', 'Other')]:
        url = bank_url + '?topic=' + topic
        params['show' + key] = 'true' if topic in summaries else 'false'
        params[key.lower() + 'Count'] = str(summaries.get(topic, {}).get('count', 0))
        params[key.lower() + 'Url'] = ('dingtalk://dingtalkclient/page/link?url=' + quote(url, safe='') + '&pc_slide=true')
    return params


def bank_delivery(service, job_id, token, accepted=False, not_sent=False):
    if accepted and not_sent:
        raise ValueError('A delivery cannot be both accepted and not sent.')
    job = service.claimed(job_id, token)
    if job['phase'] != 'deliver':
        raise ValueError('Not a delivery job.')
    if accepted or not_sent:
        bank = job['payload'].get('authored_report', {}).get('bank_delivery')
    else:
        bank = service.delivery(job_id, token)['report'].get('bank_delivery')
    if not bank:
        raise ValueError('This job has no personal bank content.')
    with service.db.connection() as c:
        row = c.execute('SELECT * FROM card_banks WHERE bank_id=%s FOR UPDATE', (bank['bank_id'],)).fetchone()
        if row is None:
            raise ValueError('Bank unavailable.')
        receipt = c.execute("SELECT status FROM automation_deliveries WHERE job_id=%s AND part_key='bank'",
                            (job_id,)).fetchone()
        if receipt and receipt['status'] == 'accepted':
            return {'status': 'accepted'}
        if accepted or not_sent:
            if row['transport_job_id'] != job_id or not receipt or receipt['status'] != 'sending':
                raise ValueError('This job does not own the claimed bank delivery.')
            if accepted:
                c.execute("UPDATE automation_deliveries SET status='accepted',accepted_at=now(6) "
                          "WHERE job_id=%s AND part_key='bank'", (job_id,))
                c.execute('UPDATE card_banks SET native_created=TRUE,delivered_revision=transport_revision,'
                          'transport_job_id=NULL,transport_revision=NULL WHERE bank_id=%s', (bank['bank_id'],))
                # These parts were delivered inside the accepted Bank, never as
                # additional IM messages. Keep existing history/file receipts.
                report = job['payload'].get('authored_report', {})
                parts = [str(i) for i in range(len(report.get('bank_files', [])))]
                if report.get('team_bank'):
                    parts.append('markdown')
                for part in parts:
                    c.execute("INSERT INTO automation_deliveries(job_id,part_key,status,accepted_at) "
                              "VALUES (%s,%s,'accepted',now(6)) ON DUPLICATE KEY UPDATE "
                              "status='accepted',accepted_at=COALESCE(accepted_at,VALUES(accepted_at))", (job_id, part))
            else:
                c.execute("UPDATE automation_deliveries SET status='not_sent' WHERE job_id=%s AND part_key='bank'", (job_id,))
                c.execute('UPDATE card_banks SET transport_job_id=NULL,transport_revision=NULL WHERE bank_id=%s',
                          (bank['bank_id'],))
            return {'status': 'accepted' if accepted else 'not_sent'}
        if row['revoked_at']:
            raise ValueError('Bank revoked; do not deliver or recreate it.')
        if receipt and receipt['status'] != 'not_sent':
            raise ValueError('Previous bank delivery is unconfirmed; reconcile it before retrying.')
        owner = row['transport_job_id']
        if owner:
            other = c.execute('SELECT status FROM automation_jobs WHERE job_id=%s', (owner,)).fetchone()
            if other and other['status'] == 'running':
                return {'status': 'busy'}
            raise ValueError('An earlier bank update is unconfirmed; inspect that delivery before continuing.')
        if receipt:
            c.execute("UPDATE automation_deliveries SET status='sending' WHERE job_id=%s AND part_key='bank'", (job_id,))
        else:
            c.execute("INSERT INTO automation_deliveries(job_id,part_key) VALUES (%s,'bank')", (job_id,))
        c.execute('UPDATE card_banks SET transport_job_id=%s,transport_revision=revision WHERE bank_id=%s',
                  (job_id, bank['bank_id']))
        return {'status': 'claimed', 'operation': 'update' if row['native_created'] else 'create',
                'out_track_id': 'customer360_bank_' + bank['bank_id'],
                'template_id': service.db.settings.card_bank_template_id,
                'revision': row['revision'], 'params': _params(row, bank['url'])}
