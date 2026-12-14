"""Optional detail pages in the existing authorized, frozen delivery package."""
from __future__ import annotations

from contextlib import contextmanager
import json
import re
from urllib.parse import quote

from pydantic import Field

from .detail_documents import DetailDocument
from .models import StrictModel


REFERENCE = re.compile(r"\{\{detail:([a-zA-Z0-9_-]{1,80})\}\}")


class DetailPanel(StrictModel):
    key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    record_ids: list[str]
    document: DetailDocument


def validate_panels(markdown, panels, record_ids):
    keys = [panel.key for panel in panels]
    refs = REFERENCE.findall(markdown)
    if len(keys) != len(set(keys)):
        raise ValueError("Each detail panel needs a unique key within its recipient package.")
    if set(refs) != set(keys):
        raise ValueError("Link every detail panel using [View details]({{detail:KEY}}); references must match panel keys.")
    # Reject malformed placeholder-like text rather than sending a broken button.
    if '{{detail:' in REFERENCE.sub('', markdown):
        raise ValueError("Invalid detail reference; use {{detail:KEY}} with a panel key.")
    for panel in panels:
        if not set(panel.record_ids).issubset(set(record_ids)):
            raise ValueError("Declare all panel customers in the recipient package's authorized record_ids.")
    if len(json.dumps([p.model_dump(mode='json') for p in panels], ensure_ascii=False).encode()) > 512 * 1024:
        raise ValueError("Detail panels exceed the 512 KiB package limit.")


def require_enabled(service, panels):
    if panels and not getattr(service.db.settings, 'detail_views_base_url', None):
        raise ValueError("Detail panels are not enabled on this service; save an ordinary card instead.")


def materialize_delivery(service, job, data):
    """Call ONLY after normal delivery authorization. Publish and freeze atomically.

    Models save documents, never service keys or public links. Repeated delivery
    reads reuse the exact rendered package. Existing delivery-part receipts remain
    the authority for sending; this function never sends or retries a card.
    """
    if data['report'].get('detail_view_ids'):
        # A revoked page must not be silently restored or sent on a later retry.
        with service.db.connection() as c:
            for view_id in data['report']['detail_view_ids'].values():
                row = c.execute('SELECT view_id FROM detail_views WHERE view_id=%s AND revoked_at IS NULL '
                                'AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP(6))', (view_id,)).fetchone()
                if row is None:
                    raise ValueError('A detail link was revoked or expired; inspect this delivery before retrying.')
        return data
    if not data['report'].get('detail_panels'):
        return data
    from .detail_views import DetailViewCreate, DetailViewStore, validate_base_url
    require_enabled(service, data['report']['detail_panels'])
    origin = validate_base_url(service.db.settings.detail_views_base_url)
    with service.db.connection() as connection:
        row = connection.execute('SELECT payload FROM automation_jobs WHERE job_id=%s FOR UPDATE',
                                 (job['job_id'],)).fetchone()
        payload = row['payload']
        payload = json.loads(payload) if isinstance(payload, str) else dict(payload)
        report = dict(payload['authored_report'])
        panels = [DetailPanel.model_validate(p) for p in report.get('detail_panels', [])]
        if not panels and report.get('detail_view_ids'):
            for view_id in report['detail_view_ids'].values():
                if connection.execute('SELECT view_id FROM detail_views WHERE view_id=%s AND revoked_at IS NULL '
                                      'AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP(6))', (view_id,)).fetchone() is None:
                    raise ValueError('A detail link was revoked or expired; inspect this delivery before retrying.')
        if panels:
            validate_panels(report['markdown'], panels, report['record_ids'])

            class TransactionDatabase:
                @contextmanager
                def connection(self):
                    yield connection

            store = DetailViewStore(TransactionDatabase())
            links = {}
            identifiers = {}
            for panel in panels:
                saved = store.create(DetailViewCreate(
                    request_key=f"delivery:{job['job_id']}:{panel.key}",
                    source_reference=f"delivery:{job['job_id']}", expires_at=None,
                    document=panel.document))
                url = origin + '/details/' + saved['capability_token']
                links[panel.key] = 'dingtalk://dingtalkclient/page/link?url=' + quote(url, safe='') + '&pc_slide=true'
                identifiers[panel.key] = saved['view_id']
            # Preserve authored source for audit; history readers see the actual
            # final card, including its links, in the established markdown field.
            report['detail_source'] = {'markdown': report['markdown'], 'panels': report.pop('detail_panels')}
            report['detail_view_ids'] = identifiers
            report['markdown'] = REFERENCE.sub(lambda match: links[match[1]], report['markdown'])
            payload['authored_report'] = report
            connection.execute('UPDATE automation_jobs SET payload=%s WHERE job_id=%s',
                               (payload, job['job_id']))
    # Keep runtime mention resolution from the already-authorized delivery result.
    resolved = {**data['report'], **report}
    resolved.pop('detail_panels', None)
    return {**data, 'report': resolved}



def panel_schema():
    """Inline Pydantic references for the existing standalone MCP tool schemas."""
    schema = DetailPanel.model_json_schema()
    definitions = schema.pop('$defs', {})

    def expand(value):
        if isinstance(value, list):
            return [expand(item) for item in value]
        if isinstance(value, dict):
            if '$ref' in value:
                return expand(definitions[value['$ref'].rsplit('/', 1)[1]])
            return {key: expand(item) for key, item in value.items() if key != 'discriminator'}
        return value

    return {'type': 'array', 'maxItems': 100, 'items': expand(schema),
            'description': 'Optional explicitly requested side-panel documents; omit for ordinary cards.'}
