"""Employee-owned DingTalk connection management in the existing authenticated portal."""
import os

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel

from customer360.dingtalk_agent.dws_connections import DwsConnections, DwsError


def dws_available() -> bool:
    return os.environ.get('CUSTOMER360_DWS_ENABLED', 'false').lower() == 'true'


def public_status(value):
    result = {k: value[k] for k in ('status', 'account') if k in value}
    login = value.get('login', value)
    result['login'] = {k: login[k] for k in ('status', 'authorization_url', 'verification_code', 'error') if k in login}
    return result


def register_dws_portal(app, store, browser_identity, resolve):
    if not dws_available():
        return
    connections = DwsConnections()
    def actor(request):
        identity = browser_identity(request)
        resolved = resolve(identity)
        if resolved.get('status') != 'active':
            raise HTTPException(403, 'Active Customer360 access is required.')
        principal = resolved['principal_id']
        try:
            store.principal_access(principal).require('customers.read')
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        return principal, identity

    @app.get('/access/api/dws', include_in_schema=False)
    def dws_status(request: Request):
        principal, _ = actor(request)
        try:
            return public_status(connections.status(principal, recover_pending=True))
        except (DwsError, OSError):
            return {'status': 'unavailable', 'error': 'DingTalk connections are temporarily unavailable.'}

    @app.post('/access/api/dws/connect', include_in_schema=False)
    def dws_connect(request: Request, value: dict):
        principal, identity = actor(request)
        try:
            return public_status({'status': 'connecting', 'login': connections.connect(
                principal, identity.corp_id, identity.staff_id)})
        except (DwsError, OSError) as error:
            raise HTTPException(503, 'DingTalk sign-in could not start. Please try again.') from error

    @app.delete('/access/api/dws', include_in_schema=False)
    def dws_disconnect(request: Request):
        principal, _ = actor(request)
        return connections.disconnect(principal)


class DwsIdentityRequest(BaseModel):
    principal_id: str
    requester_staff_id: str = ''


def register_dws_access(app, store, service_access):
    if not dws_available():
        return
    @app.post('/internal/v1/dws/identity', dependencies=[Depends(service_access)],
              include_in_schema=False)
    def dws_identity(value: DwsIdentityRequest):
        try:
            access = store.principal_access(value.principal_id)
            access.require('customers.read')
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        if access.role == 'automation':
            raise HTTPException(403, 'Automation workers do not receive personal DWS connections.')
        # Group principals are persisted with role "other"; "group" is the
        # worker's retrieval-session role. Resolve their registered scope below.
        is_group = access.principal_id.startswith('group:') or access.role == 'group'
        group = None
        with store.connection() as connection:
            if is_group:
                if not value.requester_staff_id:
                    raise HTTPException(403, 'A current requesting employee is required for group history.')
                group = connection.execute(
                    'SELECT corp_id,conversation_id FROM approved_groups WHERE principal_id=%s',
                    (access.principal_id,),
                ).fetchone()
                if group is None:
                    raise HTTPException(403, 'This group is no longer approved.')
                identity = connection.execute(
                    'SELECT principal_id,corp_id,staff_id FROM dingtalk_identities WHERE corp_id=%s AND staff_id=%s',
                    (group['corp_id'], value.requester_staff_id),
                ).fetchone()
            else:
                identity = connection.execute(
                    'SELECT corp_id,staff_id FROM dingtalk_identities WHERE principal_id=%s',
                    (access.principal_id,),
                ).fetchone()
        if identity is None:
            raise HTTPException(403, 'The requesting employee must connect DingTalk in My connections in private chat.')
        if group is not None:
            try:
                employee = store.principal_access(identity['principal_id'])
                employee.require('customers.read')
                if employee.role in {'group', 'automation'} or employee.principal_id.startswith('group:'):
                    raise PermissionError('An active employee connection is required.')
            except PermissionError as error:
                raise HTTPException(403, str(error)) from error
            return {**identity, 'conversation_id': group['conversation_id'],
                    'group_principal_id': access.principal_id}
        return {'principal_id': access.principal_id, **identity}
