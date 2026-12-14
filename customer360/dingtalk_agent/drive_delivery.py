"""Private, recipient-scoped DingTalk Drive publication before chat delivery."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
import re
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

from .dingtalk_files import FileTransferError, _NoApiRedirects, _download_url, validate_upload


class DriveJournal:
    """Shared by both workers; records survive retries and image rollback."""
    def __init__(self, database_url):
        from customer360.ledger.mysql import connection
        self.connect = lambda: connection(database_url)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS worker_drive_files (
                delivery_key VARCHAR(64) PRIMARY KEY,
                record_json LONGTEXT NOT NULL,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP) COLLATE=utf8mb4_0900_bin""")

    @contextmanager
    def locked(self, key):
        with self.connect() as db:
            lock = 'c360drive:' + key[:50]
            if db.execute('SELECT GET_LOCK(?,30)', (lock,)).fetchone()[0] != 1:
                raise FileTransferError('Drive publication is busy; no file link was sent.')
            try:
                row = db.execute('SELECT record_json FROM worker_drive_files WHERE delivery_key=?', (key,)).fetchone()
                def save(record):
                    db.execute('INSERT INTO worker_drive_files(delivery_key,record_json) VALUES (?,?) '
                               'ON DUPLICATE KEY UPDATE record_json=VALUES(record_json)',
                               (key, json.dumps(record, ensure_ascii=False)))
                    db.commit()
                yield json.loads(row[0]) if row else None, save
            finally:
                db.execute('SELECT RELEASE_LOCK(?)', (lock,)).fetchone()


class DriveDelivery:
    def __init__(self, client, *, journal, operator_staff_id, corp_id,
                 space_id, root_id, root_uuid, opener=None):
        self.client, self.journal = client, journal
        self.operator_staff_id, self.corp_id = operator_staff_id, corp_id
        self.space_id, self.root_id, self.root_uuid = space_id, root_id, root_uuid
        self.open = opener or build_opener(_NoApiRedirects()).open
        self._operator = None

    def _open_with_retry(self, request, *, timeout):
        # Retry only failures proving that no connection was established. A
        # timeout or response/read failure can follow a submitted write.
        for attempt in range(3):
            try:
                return self.open(request, timeout=timeout)
            except (URLError, OSError) as error:
                reason = error.reason if isinstance(error, URLError) else error
                if not isinstance(reason, (socket.gaierror, ConnectionRefusedError)) or attempt == 2:
                    raise
                time.sleep(2 ** (attempt + 1))

    def _request(self, request):
        try:
            with self._open_with_retry(request, timeout=60) as response:
                data = response.read(1_000_001)
                if len(data) > 1_000_000:
                    raise FileTransferError('Drive returned an oversized response.')
                result = json.loads(data)
        except HTTPError as error:
            try:
                code = str(json.loads(error.read(16000)).get('code', 'rejected'))
            except (ValueError, AttributeError):
                code = 'rejected'
            code = code if re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', code) else 'rejected'
            raise FileTransferError(f'DingTalk Drive HTTP {error.code}: {code}. No file link was sent.') from None
        except (URLError, OSError, ValueError):
            raise FileTransferError('Drive response unconfirmed; publication will reconcile before retry.') from None
        if not isinstance(result, dict) or result.get('errcode', 0) not in (0, '0'):
            raise FileTransferError('DingTalk Drive rejected the request.')
        return result

    def operator(self):
        if not self._operator:
            result = self._request(Request(
                'https://oapi.dingtalk.com/topapi/v2/user/get?' + urlencode({'access_token': self.client._token()}),
                data=json.dumps({'userid': self.operator_staff_id}).encode(),
                headers={'Content-Type': 'application/json'}))
            self._operator = result.get('result', {}).get('unionid')
            if not self._operator:
                raise FileTransferError('Drive operator identity is unavailable.')
        return self._operator

    def api(self, path, body, *, method='POST', operator=None):
        return self._request(Request('https://api.dingtalk.com' + path + '?' +
            urlencode({'unionId': operator or self.operator()}),
            data=json.dumps(body, ensure_ascii=False).encode(), method=method,
            headers={'Content-Type': 'application/json', 'x-acs-dingtalk-access-token': self.client._token()}))

    def permissions(self, uuid):
        entries, cursor, seen = [], None, set()
        while True:
            result = self.api('/v2.0/storage/spaces/dentries/' + quote(uuid, safe='') + '/permissions/query',
                              {'option': {'maxResults': 30, **({'nextToken': cursor} if cursor else {})}})
            if 'permissions' not in result:
                raise FileTransferError('Drive permission verification returned no list.')
            entries.extend(result['permissions'])
            cursor = result.get('nextToken')
            if not cursor:
                return entries
            if cursor in seen or len(entries) > 3000:
                raise FileTransferError('Drive permission verification was incomplete.')
            seen.add(cursor)

    def _private_archive(self):
        permissions = self.permissions(self.root_uuid)
        if not permissions or any(
            p.get('member', {}).get('type') != 'USER' or
            p['member'].get('id') != self.operator_staff_id
            for p in permissions
        ):
            raise FileTransferError('Drive archive has unexpected collaborators; publication stopped.')

    def _folder(self, parent, name):
        result = self.api('/v1.0/storage/spaces/' + quote(self.space_id, safe='') +
                         '/dentries/' + quote(parent, safe='') + '/folders',
                         {'name': name, 'option': {'conflictStrategy': 'RETURN_DENTRY_IF_EXISTS'}})
        folder = result.get('dentry', {})
        if folder.get('type') != 'FOLDER' or not folder.get('uuid') or folder.get('parentId') != parent:
            raise FileTransferError('Drive folder verification failed.')
        return folder

    def _download(self, entry):
        info = self.api('/v1.0/storage/spaces/' + quote(entry['spaceId'], safe='') +
                        '/dentries/' + quote(entry['id'], safe='') + '/downloadInfos/query', {})
        headers = info['headerSignatureInfo']
        try:
            with self._open_with_retry(Request(_download_url(headers['resourceUrls'][0]),
                                   headers=headers['headers']), timeout=60) as response:
                return response.read(20 * 1024 * 1024 + 1)
        except (URLError, OSError):
            raise FileTransferError('Drive content verification failed.') from None

    def publish(self, destination, *, filename, content, delivery_key, source):
        destination.payload()
        validate_upload(filename, content)
        digest = hashlib.sha256(content).hexdigest()
        member = {'type': 'USER' if destination.conversation_type == '1' else 'CONVERSATION',
                  'id': destination.staff_id if destination.conversation_type == '1' else destination.conversation_id,
                  'corpId': self.corp_id}
        key = hashlib.sha256(json.dumps([delivery_key, member, filename, digest], sort_keys=True).encode()).hexdigest()
        with self.journal.locked(key) as (record, save):
            self._private_archive()
            if record is None:
                date = datetime.now(ZoneInfo('UTC')).date().isoformat()
                record = {'publication_key': key, 'delivery_key': delivery_key, 'sha256': digest, 'filename': filename,
                          'size_bytes': len(content), 'destination': member, 'source': source,
                          'created_at': datetime.now(ZoneInfo('UTC')).isoformat(), 'date': date}
                save(record)
            if not record.get('dentry'):
                folder = self._folder(self.root_id, record['date'])
                # Readable staff identity; group IDs remain in the journal, not path syntax.
                label = ('User-' + re.sub(r'[^A-Za-z0-9_.-]', '_', member['id'])[:100]
                         if member['type'] == 'USER' else 'Group-' + hashlib.sha256(member['id'].encode()).hexdigest()[:16])
                folder = self._folder(folder['id'], label)
                folder = self._folder(folder['id'], key[:24])
                info = self.api('/v2.0/storage/spaces/files/' + folder['uuid'] + '/uploadInfos/query',
                                {'protocol': 'HEADER_SIGNATURE', 'option': {'preCheckParam': {'size': len(content)}}})
                signature = info['headerSignatureInfo']
                try:
                    with self._open_with_retry(Request(_download_url(signature['resourceUrls'][0]), data=content,
                        method='PUT', headers={'Content-Type': '', **signature['headers']}), timeout=60) as response:
                        if response.status != 200:
                            raise FileTransferError('Drive upload was not accepted.')
                except (URLError, OSError):
                    raise FileTransferError('Drive upload unconfirmed; no file link was sent.') from None
                result = self.api('/v2.0/storage/spaces/files/' + folder['uuid'] + '/commit',
                    {'uploadKey': info['uploadKey'], 'name': filename, 'option': {
                        'size': len(content), 'conflictStrategy': 'RETURN_DENTRY_IF_EXISTS',
                        'appProperties': [{'name': 'customer360.sha256', 'value': digest, 'visibility': 'PRIVATE'},
                                          {'name': 'customer360.delivery', 'value': key, 'visibility': 'PRIVATE'}]}})
                entry = result.get('dentry', {})
                if not entry.get('uuid') or entry.get('type') != 'FILE' or entry.get('size') != len(content):
                    raise FileTransferError('Drive file commit verification failed.')
                record['dentry'] = {k: entry[k] for k in ('id', 'uuid', 'spaceId', 'name', 'size')}
                save(record)
            entry = record['dentry']
            # Read back bytes even after an uncertain commit; never trust a same-name file.
            if not record.get('content_verified'):
                if hashlib.sha256(self._download(entry)).hexdigest() != digest:
                    raise FileTransferError('Drive content hash mismatch; file was not shared.')
                record['content_verified'] = True
                save(record)
            if member['type'] != 'USER' or member['id'] != self.operator_staff_id:
                result = self.api('/v2.0/storage/spaces/dentries/' + entry['uuid'] + '/permissions',
                                  {'roleId': 'DOWNLOADER', 'members': [member]})
                if result.get('success') is not True:
                    raise FileTransferError('Drive did not confirm recipient access.')
            allowed = {('USER', self.operator_staff_id), (member['type'], member['id'])}
            permissions = self.permissions(entry['uuid'])
            found = {(p.get('member', {}).get('type'), p.get('member', {}).get('id')) for p in permissions}
            if not found.issubset(allowed) or (member['type'], member['id']) not in found:
                raise FileTransferError('Drive recipient permissions did not match the delivery.')
            record['url'] = 'https://alidocs.dingtalk.com/i/nodes/' + entry['uuid']
            record['status'] = 'ready'
            save(record)
            return record

    def send(self, destination, record):
        # Stable authenticated file node, not an expiring signed preview/download URL.
        endpoint, target = destination.payload()
        member = record["destination"]
        if ((destination.conversation_type == "1" and
             (member["type"] != "USER" or member["id"] != destination.staff_id)) or
            (destination.conversation_type == "2" and
             (member["type"] != "CONVERSATION" or member["id"] != destination.conversation_id))):
            raise FileTransferError("Drive file recipient differs from its publication.")
        name = re.sub(r'[\[\]\\`*_]', '', record['filename'])
        result = self.client._json(endpoint, {**target, 'robotCode': self.client.robot_code,
            'msgKey': 'sampleMarkdown', 'msgParam': json.dumps({
                'title': record['filename'], 'text': f'[{name}]({record["url"]})'}, ensure_ascii=False)})
        if not result.get('processQueryKey') or result.get('invalidStaffIdList') or result.get('flowControlledStaffIdList'):
            raise FileTransferError('DingTalk did not confirm acceptance of the Drive file link.')
        with self.journal.locked(record["publication_key"]) as (saved, save):
            saved = saved or record
            saved["message_receipt"] = result["processQueryKey"]
            saved["message_accepted_at"] = datetime.now(ZoneInfo("UTC")).isoformat()
            save(saved)
        return result


def configured_drive(client):
    root = os.environ.get('CUSTOMER360_DRIVE_ROOT_UUID', '').strip()
    if not root:
        return None
    names = ['CUSTOMER360_DRIVE_OPERATOR_STAFF_ID', 'CUSTOMER360_DINGTALK_CORP_ID',
             'CUSTOMER360_DRIVE_SPACE_ID', 'CUSTOMER360_DRIVE_ROOT_ID', 'CUSTOMER360_WORKER_DATABASE_URL']
    if any(not os.environ.get(name, '').strip() for name in names):
        raise ValueError('Drive delivery configuration is incomplete.')
    return DriveDelivery(client, journal=DriveJournal(os.environ[names[4]]),
        operator_staff_id=os.environ[names[0]], corp_id=os.environ[names[1]],
        space_id=os.environ[names[2]], root_id=os.environ[names[3]], root_uuid=root)


def selected_drive(client):
    """Explicit manual route. Invalid/missing Drive configuration never falls back."""
    mode = os.environ.get('CUSTOMER360_FILE_DELIVERY_MODE', 'dws_native').strip()
    if mode == 'dws_native':
        return None
    if mode != 'drive_link':
        raise FileTransferError('CUSTOMER360_FILE_DELIVERY_MODE must be dws_native or drive_link.')
    drive = configured_drive(client)
    if drive is None:
        raise FileTransferError('Drive fallback is selected but its configuration is missing.')
    return drive
