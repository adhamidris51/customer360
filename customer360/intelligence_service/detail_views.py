"""Service-authored read-only pages; capability URLs require no employee login.

Initial operator-only foundation. This is deliberately NOT exposed as an AI tool
until scoped delivery integration and its compatibility checks are complete.
"""
from __future__ import annotations

from datetime import timezone
import hashlib
import json
import logging
import re
import secrets
from typing import Callable
from urllib.parse import quote, urlsplit
import uuid

from fastapi import Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import AwareDatetime, Field

from .detail_documents import DetailDocument, render_document
from .models import StrictModel


class DetailViewCreate(StrictModel):
    request_key: str = Field(min_length=1, max_length=255)
    source_reference: str = Field(min_length=1, max_length=255)
    document: DetailDocument
    # Required, even when null: operators must explicitly choose a lifetime.
    expires_at: AwareDatetime | None


def validate_base_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
        raise ValueError('Detail-view base URL must be an HTTPS origin without credentials, path or query.')
    return value.rstrip('/')


class DetailViewStore:
    def __init__(self, database):
        self.database = database

    def create(self, value: DetailViewCreate):
        document = value.document.model_dump(mode='json')
        encoded = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        if len(encoded.encode('utf-8')) > 512 * 1024:
            raise ValueError('Detail document exceeds the 512 KiB transport limit.')
        expires = value.expires_at.astimezone(timezone.utc).replace(tzinfo=None) if value.expires_at else None
        digest = hashlib.sha256(json.dumps(
            [document, value.source_reference, expires.isoformat() if expires else None],
            ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self.database.connection() as connection:
            # Serialize duplicate publications through the unique request key.
            connection.execute(
                'INSERT INTO detail_views '
                '(view_id,request_key,content_hash,capability_token,document_json,source_reference,expires_at) '
                'VALUES (%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE request_key=request_key',
                (uuid.uuid4().hex, value.request_key, digest, secrets.token_hex(32), encoded,
                 value.source_reference, expires))
            row = connection.execute('SELECT view_id,content_hash,capability_token,revoked_at,expires_at '
                                     'FROM detail_views WHERE request_key=%s', (value.request_key,)).fetchone()
        if row['content_hash'] != digest:
            raise ValueError('Request key already belongs to different content; use a new request key.')
        if row['revoked_at']:
            raise ValueError('This request was revoked; it cannot be republished by retrying.')
        return row

    def document(self, token: str) -> DetailDocument | None:
        with self.database.connection() as connection:
            row = connection.execute(
                'SELECT document_json FROM detail_views WHERE capability_token=%s AND revoked_at IS NULL '
                'AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP(6))', (token,)).fetchone()
        if row is None:
            return None
        data = row['document_json']
        return DetailDocument.model_validate(json.loads(data) if isinstance(data, str) else data)

    def revoke(self, view_id: str) -> bool:
        with self.database.connection() as connection:
            row = connection.execute('SELECT view_id FROM detail_views WHERE view_id=%s', (view_id,)).fetchone()
            if not row:
                return False
            connection.execute('UPDATE detail_views SET revoked_at=COALESCE(revoked_at,CURRENT_TIMESTAMP(6)) '
                               'WHERE view_id=%s', (view_id,))
        return True


HEADERS = {
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    'X-Robots-Tag': 'noindex, nofollow, noarchive',
    'Content-Security-Policy': "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
}


class DetailAccessLogFilter(logging.Filter):
    """Do not persist the bearer URL in the standard HTTP access log."""
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            args = list(record.args)
            if isinstance(args[2], str):
                args[2] = re.sub(r'(/(?:details|daily-bank)/)[^\s/?]+', r'\1[redacted]', args[2])
            record.args = tuple(args)
        return True


def register(app, database, service_access: Callable, base_url: str | None):
    if not base_url:
        return
    origin = validate_base_url(base_url)
    store = DetailViewStore(database)
    logger = logging.getLogger('uvicorn.access')
    if not any(isinstance(item, DetailAccessLogFilter) for item in logger.filters):
        logger.addFilter(DetailAccessLogFilter())

    @app.post('/internal/v1/detail-views', dependencies=[Depends(service_access)], include_in_schema=False)
    def publish(value: DetailViewCreate):
        try:
            row = store.create(value)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        url = origin + '/details/' + row['capability_token']
        return {'view_id': row['view_id'], 'url': url,
                'dingtalk_url': 'dingtalk://dingtalkclient/page/link?url=' + quote(url, safe='') + '&pc_slide=true',
                'expires_at': row['expires_at'], 'published': True}

    @app.delete('/internal/v1/detail-views/{view_id}', dependencies=[Depends(service_access)], include_in_schema=False)
    def revoke(view_id: str):
        if not store.revoke(view_id):
            raise HTTPException(status_code=404, detail='View not found.')
        return {'revoked': True}

    @app.get('/details/{token}', response_class=HTMLResponse, include_in_schema=False)
    def detail(token: str):
        document = store.document(token) if re.fullmatch('[a-f0-9]{64}', token) else None
        if document is None:
            return HTMLResponse('<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">'
                                '<title>Report unavailable</title></head><body><p>This report link is unavailable.</p></body></html>',
                                status_code=404, headers=HEADERS)
        return HTMLResponse(render_document(document), headers=HEADERS)
