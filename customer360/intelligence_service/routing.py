from __future__ import annotations

import hashlib
import json

from pydantic import Field, field_validator
from .models import StrictModel, valid_record_id

FIELD = 'delivery_route'
DESCRIPTION = 'Optional delivery route.'

def responsibility_sql(alias='e'):
    return ("COALESCE((SELECT rr.value_text FROM entity_dimensions rr "
            "WHERE rr.entity_type='customers' AND rr.entity_id=" + alias + ".record_id "
            "AND rr.field_key='delivery_route'),'default')")


def fingerprint(ids):
    return hashlib.sha256(json.dumps(sorted(ids), separators=(',', ':')).encode()).hexdigest()


class RoutingListUpdate(StrictModel):
    actor_principal_id: str = Field(min_length=1)
    record_ids: list[str] = Field(min_length=1, max_length=100_000)
    source_name: str = Field(min_length=1, max_length=255)
    source_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    expected_revision: str = Field(pattern=r'^[a-f0-9]{64}$')

    @field_validator('record_ids')
    @classmethod
    def valid_ids(cls, values):
        if len(values) != len(set(values)) or any(not valid_record_id(v) for v in values):
            raise ValueError('Use unique valid Record IDs from the approved list.')
        return values


def current_members(c):
    return {r['entity_id'] for r in c.execute(
        "SELECT entity_id FROM entity_dimensions WHERE entity_type='customers' "
        "AND field_key=%s AND value_text='alternate'", (FIELD,)).fetchall()}


def read_list(db, actor):
    from .database import _require_permission
    with db.connection() as c:
        _require_permission(c, actor, 'access.manage')
        ids = current_members(c)
        return {'record_ids': sorted(ids), 'count': len(ids), 'revision': fingerprint(ids)}


def replace_list(db, value):
    from .database import _audit, _require_permission
    with db.connection() as c:
        _require_permission(c, value.actor_principal_id, 'access.manage')
        if not c.execute("SELECT field_key FROM dimension_definitions WHERE entity_type='customers' "
                         "AND field_key=%s FOR UPDATE", (FIELD,)).fetchone():
            raise ValueError('Routing field migration is required.')
        before = current_members(c)
        if fingerprint(before) != value.expected_revision:
            raise ValueError('Delivery route list changed; read the current revision before replacing it.')
        ids = set(value.record_ids)
        found = set()
        ordered = sorted(ids)
        for start in range(0, len(ordered), 500):
            batch = ordered[start:start + 500]
            found.update(r['record_id'] for r in c.execute(
                'SELECT record_id FROM customers WHERE record_id IN (' + ','.join(['%s'] * len(batch)) + ')',
                tuple(batch)).fetchall())
        if found != ids:
            raise ValueError('List contains customers absent from published data: ' + ', '.join(sorted(ids - found)[:20]))
        if before != ids:
            c.execute("DELETE FROM entity_dimensions WHERE entity_type='customers' AND field_key=%s", (FIELD,))
            c.executemany("INSERT INTO entity_dimensions(entity_type,entity_id,field_key,value_text,as_of_date) "
                          "VALUES ('customers',%s,%s,'alternate',UTC_DATE())", [(sid, FIELD) for sid in ordered])
            _audit(c, actor_principal_id=value.actor_principal_id, target_principal_id=value.actor_principal_id,
                   event_type='route_updated', details={
                       'source_name': value.source_name, 'source_sha256': value.source_sha256,
                       'previous_revision': fingerprint(before), 'revision': fingerprint(ids),
                       'added': sorted(ids - before), 'removed': sorted(before - ids), 'count': len(ids)})
        return {'count': len(ids), 'revision': fingerprint(ids), 'changed': before != ids}


def require_delivery_responsibility(c, automation_id, record_ids):
    """Current opt-in setting also protects saved, unsent packages. Never filter silently."""
    if not record_ids:
        return
    row = c.execute('SELECT definition FROM automations WHERE automation_id=%s', (automation_id,)).fetchone()
    expected = (row['definition'] if row else {}).get('delivery_route')
    if expected is None:
        return
    if expected not in ('default', 'alternate'):
        raise ValueError('Unknown delivery route setting; ask the owner to correct it.')
    ids = sorted(set(record_ids))
    conflicts = []
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        rows = c.execute('SELECT e.record_id,' + responsibility_sql() + ' responsibility FROM customers e '
                         'WHERE e.record_id IN (' + ','.join(['%s'] * len(batch)) + ')', tuple(batch)).fetchall()
        found = {r['record_id']: r['responsibility'] for r in rows}
        conflicts.extend(sid for sid in batch if found.get(sid) != expected)
    if conflicts:
        raise ValueError('Delivery route conflict: this automation delivers for ' + expected +
                         '; these Record IDs belong elsewhere or are unavailable: ' + ', '.join(conflicts[:20]) +
                         '. Read delivery_route, correct the affected selection and saved package, '
                         'then retry. No customer was silently removed; do not change membership to force delivery.')


def register(app, db, service_access):
    from fastapi import Depends, HTTPException

    @app.get('/internal/v1/delivery-route', dependencies=[Depends(service_access)])
    def get_list(actor_principal_id: str):
        try:
            return read_list(db, actor_principal_id)
        except PermissionError as error:
            raise HTTPException(403, detail=str(error)) from error

    @app.put('/internal/v1/delivery-route', dependencies=[Depends(service_access)])
    def put_list(value: RoutingListUpdate):
        try:
            return replace_list(db, value)
        except PermissionError as error:
            raise HTTPException(403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(409, detail=str(error)) from error
