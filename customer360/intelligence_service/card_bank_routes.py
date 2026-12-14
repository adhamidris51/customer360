"""Trusted publication and read-only personal bank navigation.

No employee/retrieval key can append. Normal delivery must authorize the package
before invoking the store; the operator route is for approved private previews.
"""
import re
from urllib.parse import quote

from fastapi import Depends, HTTPException
from fastapi.responses import HTMLResponse

from .card_bank import render_bank
from .card_bank_store import BankAppend, CardBankStore
from .detail_views import HEADERS, validate_base_url


UNAVAILABLE = ('<!doctype html><html><head><meta name="viewport" '
               'content="width=device-width,initial-scale=1"><title>Report unavailable</title>'
               '</head><body><p>This report link is unavailable.</p></body></html>')


def register(app, database, service_access, base_url):
    if not base_url:
        return
    origin = validate_base_url(base_url)
    store = CardBankStore(database)

    @app.post('/internal/v1/card-banks', dependencies=[Depends(service_access)], include_in_schema=False)
    def append(value: BankAppend):
        try:
            saved = store.append(value)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        url = origin + '/daily-bank/' + saved.pop('capability_token')
        return {**saved, 'url': url,
                'dingtalk_url': 'dingtalk://dingtalkclient/page/link?url=' + quote(url, safe='') + '&pc_slide=true',
                'published': True, 'native_card_sent': False}

    @app.delete('/internal/v1/card-banks/{bank_id}', dependencies=[Depends(service_access)], include_in_schema=False)
    def revoke(bank_id: str):
        if not store.revoke(bank_id):
            raise HTTPException(404, 'Bank not found.')
        return {'revoked': True}

    @app.get('/daily-bank/{token}', response_class=HTMLResponse, include_in_schema=False)
    def view(token: str, topic: str | None = None, section: str | None = None, case: str | None = None):
        document = store.document(token) if re.fullmatch('[a-f0-9]{64}', token) else None
        if document is not None:
            try:
                html = render_bank(document, topic=topic, section=section, case=case)
            except ValueError:
                pass
            else:
                return HTMLResponse(html, headers=HEADERS)
        return HTMLResponse(UNAVAILABLE, status_code=404, headers=HEADERS)
