"""Personal-bank package checks and publication after ordinary authorization."""
import json
from urllib.parse import quote

from .card_bank import PersonalBank, TeamBank, BankFile
from .models import StrictModel
from pydantic import Field


class PublishedBankFile(BankFile):
    path: str
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class BankFilesRequest(StrictModel):
    claim_token: str
    files: list[PublishedBankFile]


def register_bank_files(service, job_id, value):
    """Trusted delivery worker supplies already verified, recipient-scoped Drive links."""
    job = service.claimed(job_id, value.claim_token)
    data = service.delivery(job_id, value.claim_token)  # recheck current recipient scope
    report = data['report']
    if not (report.get('personal_bank') or report.get('team_bank')):
        raise ValueError('This package does not use the daily Bank.')
    expected = [(f['path'], f['sha256']) for f in report['files']]
    actual = [(f.path, f.sha256) for f in value.files]
    if actual != expected:
        raise ValueError('Published Bank files must match every frozen report file in order.')
    links = [BankFile(name=f.name, url=f.url).model_dump() for f in value.files]
    with service.db.connection() as c:
        row = c.execute('SELECT payload FROM automation_jobs WHERE job_id=%s FOR UPDATE', (job_id,)).fetchone()
        payload = json.loads(row['payload']) if isinstance(row['payload'], str) else dict(row['payload'])
        saved = payload['authored_report'].get('bank_files')
        if saved is not None and saved != links:
            raise ValueError('Frozen Bank file links changed; reconcile the original publication.')
        if saved is None:
            payload['authored_report']['bank_files'] = links
            c.execute('UPDATE automation_jobs SET payload=%s WHERE job_id=%s', (payload, job_id))
    return service.delivery(job_id, value.claim_token)


def require_bank_authoring(service, owner_id, bank, destination):
    if bank is None:
        return
    service.grant(owner_id).require('automations.schedule')
    if not getattr(service.db.settings, 'card_bank_template_id', None):
        raise ValueError('Personal Card Bank delivery is not configured yet; preserve the draft for review.')
    if not getattr(service.db.settings, 'detail_views_base_url', None):
        raise ValueError('Personal Card Bank detail views are not configured.')
    value = bank if isinstance(bank, (PersonalBank, TeamBank)) else (PersonalBank if 'cases' in bank else TeamBank).model_validate(bank)
    if destination['kind'] != 'employee':
        raise ValueError('Personal banks require an employee destination.')
    if value.preview and destination['id'] != owner_id:
        raise PermissionError('Bank previews are private to the author; do not route them to employees.')


def materialize_bank(service, job, data):
    report = data['report']
    if not report.get('personal_bank') and not report.get('team_bank'):
        return data
    # Do not publish an incomplete section and subsequently mutate frozen content.
    if report['files'] and 'bank_files' not in report:
        return data
    from .card_bank_store import BankAppend, CardBankStore
    from .detail_views import validate_base_url
    destination = job['payload']['destination']
    sections = []
    if report.get('personal_bank'):
        content = PersonalBank.model_validate(report['personal_bank'])
        require_bank_authoring(service, job['owner_id'], content, destination)
        sections.append((content, {'key': job['job_id'], **content.model_dump(mode='json', exclude={'business_date', 'preview'}),
                                  'files': report.get('bank_files', []) if content.topic == 'reports' or not report.get('team_bank') else []}))
    if report.get('team_bank'):
        content = TeamBank.model_validate(report['team_bank'])
        require_bank_authoring(service, job['owner_id'], content, destination)
        text = report['markdown']
        document = {'language': 'en', 'direction': 'ltr', 'heading': {'title': content.title},
                    'components': [{'type': 'markdown', 'text': text[start:start + 60000]}
                                   for start in range(0, len(text), 60000)]}
        sections.append((content, {'key': job['job_id'] + '_team', 'topic': 'other', 'title': content.title, 'report_type': content.report_type,
                                  'files': report.get('bank_files', []),
                                  'cases': [{'key': 'report', 'record_ids': report['record_ids'], 'document': document}]}))
    for content, section in sections:
        saved = CardBankStore(service.db).append(BankAppend(
            corp_id=job['corp_id'], recipient_id=destination['id'],
            business_date=content.business_date, preview=content.preview, section=section))
    origin = validate_base_url(service.db.settings.detail_views_base_url)
    url = origin + '/daily-bank/' + saved['capability_token']
    bank = {'bank_id': saved['bank_id'], 'url': url,
            'dingtalk_url': 'dingtalk://dingtalkclient/page/link?url=' + quote(url, safe='') + '&pc_slide=true'}
    with service.db.connection() as c:
        row = c.execute('SELECT payload FROM automation_jobs WHERE job_id=%s FOR UPDATE', (job['job_id'],)).fetchone()
        payload = json.loads(row['payload']) if isinstance(row['payload'], str) else dict(row['payload'])
        previous = payload['authored_report'].get('bank_delivery')
        if previous is not None and previous != bank:
            raise ValueError('The frozen bank destination changed; inspect the existing delivery.')
        if previous is None:
            payload['authored_report']['bank_delivery'] = bank
            c.execute('UPDATE automation_jobs SET payload=%s WHERE job_id=%s', (payload, job['job_id']))
    return {**data, 'report': {**report, 'bank_delivery': bank}}
