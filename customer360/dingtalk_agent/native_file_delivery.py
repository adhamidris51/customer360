"""Native bot attachments through authenticated DWS; no credentials reach models."""
from dataclasses import dataclass
from contextlib import nullcontext
import hashlib
import json
import os
import random
import subprocess
import time
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from .dingtalk_files import FileTransferError, FileNotSentError, validate_upload, _download_url, _NoApiRedirects
from .dws_connections import DwsConnections, DwsError


@dataclass(frozen=True)
class PreparedFile:
    filename: str
    content: bytes


class Rejected(FileNotSentError):
    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def payload(value):
    """Unwrap the published-invoke MCP envelope without exposing raw output."""
    if not isinstance(value, dict):
        raise FileTransferError('DWS returned an invalid receipt.')
    result = value.get('result')
    if isinstance(result, dict) and 'content' in result:
        if result.get('isError'):
            raise FileTransferError('DWS tool result is unconfirmed.')
        texts = [v.get('text') for v in result['content'] if v.get('type') == 'text']
        if len(texts) != 1:
            raise FileTransferError('DWS returned an ambiguous receipt.')
        value = json.loads(texts[0])
    if not isinstance(value, dict):
        raise FileTransferError('DWS returned an invalid receipt.')
    code = value.get('errorCode', value.get('code', 0))
    if value.get('success') is False or code not in (0, '0', None):
        throttled = str(code) in {'429', 'send.too.fast', 'send.byToken.tooFast', 'too.many.group', 'too.many.people'}
        raise Rejected('DWS rejected the operation' + (' due to throttling.' if throttled else '; check authorization, recipient and file.'), retryable=throttled)
    result = value.get('result', value)
    if not isinstance(result, dict):
        raise FileTransferError('DWS returned an invalid result.')
    return result


class NativeFileDelivery:
    def __init__(self, robot_code, *, connections=None, run=None, opener=None, sleep=None):
        self.robot_code = robot_code
        self.connections = connections or DwsConnections()
        self.run = run or subprocess.run
        self.open = opener or build_opener(_NoApiRedirects()).open
        self.sleep = sleep or time.sleep
        self.timeout = self._setting('CUSTOMER360_FILE_DELIVERY_TIMEOUT_SECONDS', 60, 10, 180)
        self.attempts = self._setting('CUSTOMER360_FILE_DELIVERY_MAX_ATTEMPTS', 3, 1, 5)

    @staticmethod
    def _setting(name, default, minimum, maximum):
        try:
            value = int(os.environ.get(name, default))
            if not minimum <= value <= maximum:
                raise ValueError()
            return value
        except ValueError:
            raise FileNotSentError('Invalid file delivery timeout/retry configuration.') from None

    def _call(self, config, profile, cwd, server, tool, args):
        # Only trusted backend code constructs these arguments. Never log stdout,
        # stderr, argv or exception text: upload keys and signed URLs are private.
        result = self.run([self.connections.binary, 'mcp', 'published', 'invoke', server, tool,
            '--params', json.dumps(args), '--yes', '--profile', profile, '--format', 'json',
            '--timeout', str(self.timeout)], env=self.connections.environment(config), cwd=cwd,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=self.timeout + 5)
        if result.returncode:
            raise FileTransferError('DWS operation failed; authorization or delivery requires inspection.')
        return payload(json.loads(result.stdout))

    def _retry(self, operation, *, sending=False):
        for attempt in range(self.attempts):
            wait = min(30, 2 ** (attempt + 1)) + random.random()
            try:
                return operation()
            except Rejected as error:
                if not error.retryable or attempt + 1 == self.attempts:
                    raise
            except (OSError, subprocess.TimeoutExpired) as error:
                # Before the bot-send stage an upload cannot create a chat message.
                if sending or attempt + 1 == self.attempts:
                    raise
                if isinstance(error, HTTPError):
                    if error.code != 429 and error.code < 500:
                        raise
                    retry_after = error.headers.get('Retry-After', '') if error.headers else ''
                    if retry_after.isdigit():
                        # Do not violate a long cooldown or occupy a worker indefinitely.
                        if int(retry_after) > 60:
                            raise
                        wait = max(wait, int(retry_after))
            self.sleep(wait)

    def send(self, destination, prepared, *, delivery_key=None, source=None):
        destination.payload()
        validate_upload(prepared.filename, prepared.content)
        principal = os.environ.get('CUSTOMER360_FILE_DELIVERY_OPERATOR_PRINCIPAL_ID', '')
        staff = os.environ.get('CUSTOMER360_FILE_DELIVERY_OPERATOR_STAFF_ID', '')
        corp = os.environ.get('CUSTOMER360_DINGTALK_CORP_ID', '')
        if not principal or not staff or not corp:
            raise FileNotSentError('Native publisher is not configured; no message was sent.')
        sending = False
        record = {'route': 'dws_native', 'filename': prepared.filename,
            'sha256': hashlib.sha256(prepared.content).hexdigest(),
            'destination': destination.payload()[1], 'source': source or {}, 'status': 'preparing'}
        journal = None
        if delivery_key and os.environ.get('CUSTOMER360_WORKER_DATABASE_URL'):
            from .drive_delivery import DriveJournal
            journal = DriveJournal(os.environ['CUSTOMER360_WORKER_DATABASE_URL'])
        key = hashlib.sha256(('native:' + str(delivery_key)).encode()).hexdigest()
        try:
            with (journal.locked(key) if journal else nullcontext((None, lambda value: None))) as (saved, save):
                if saved and (saved.get('sha256') != record['sha256'] or saved.get('destination') != record['destination']):
                    sending = True
                    raise FileTransferError('Stored delivery identity differs; inspect before sending.')
                if saved and saved.get('status') == 'accepted':
                    return {'processQueryKey': saved['receipt']}
                if saved and saved.get('status') in {'sending', 'unconfirmed'}:
                    sending = True
                    raise FileTransferError('Earlier native send is unconfirmed; do not resend.')
                save(record)
                with self.connections.lock(principal, timeout_seconds=60):
                    config, identity = self.connections.active(principal)
                    if (identity.get('staff_id') != staff or identity.get('corp_id') != corp
                            or not identity.get('profile')):
                        raise FileNotSentError('Native publisher identity does not match configuration.')
                    with TemporaryDirectory(prefix='customer360-native-file-') as temporary:
                        target = ({'userId': destination.staff_id} if destination.conversation_type == '1'
                                  else {'openConversationId': destination.conversation_id})
                        meta = {**target, 'fileName': prepared.filename, 'fileSize': len(prepared.content),
                                'md5': hashlib.md5(prepared.content).hexdigest()}
                        call = lambda server, tool, args: self._call(config, identity['profile'], temporary, server, tool, args)
                        record['stage'] = 'upload_init'; save(record)
                        info = self._retry(lambda: call('9998', 'init_conversation_file_upload', meta))
                        url = info.get('resourceUrl') or info.get('resourceURL') or info.get('url')
                        if not url and info.get('resourceUrls'):
                            url = info['resourceUrls'][0]
                        upload_key = info.get('uploadKey') or info.get('key')
                        if not url or not upload_key:
                            raise FileNotSentError('DWS did not return upload credentials; no message was sent.')
                        # OSS signs an empty content type when no header is supplied.
                        # Prevent urllib from adding application/x-www-form-urlencoded.
                        headers = {'Content-Type': '', **info.get('headers', {}), **info.get('ossHeaders', {})}
                        def upload():
                            with self.open(Request(_download_url(url), data=prepared.content,
                                           method='PUT', headers=headers), timeout=self.timeout) as response:
                                if not 200 <= response.status < 300:
                                    raise FileNotSentError('DWS upload was rejected; no message was sent.')
                        record['stage'] = 'upload_bytes'; save(record)
                        self._retry(upload)
                        record['stage'] = 'upload_commit'; save(record)
                        committed = self._retry(lambda: call('9998', 'commit_conversation_file_upload', {**meta, 'uploadKey': upload_key}))
                        file_url = committed.get('downloadUrl')
                        if not file_url:
                            raise FileNotSentError('DWS did not confirm the upload; no message was sent.')
                        args = {'robotCode': self.robot_code, 'fileUrl': file_url}
                        if destination.conversation_type == '1':
                            tool = 'batch_send_robot_msg_to_users'
                            args.update(userIds=[destination.staff_id], msgType='sampleDingtalkDriveFile')
                        else:
                            tool = 'send_robot_group_message'
                            args.update(openConversationId=destination.conversation_id, msgKey='sampleDingtalkDriveFile')
                        # Both workers share this credential lock and pacing file.
                        pace = config / 'file-publisher-last-send'
                        last = float(pace.read_text()) if pace.exists() else 0
                        self.sleep(max(0, 1 - (time.time() - last)))
                        def send_once():
                            nonlocal sending
                            record['status'] = 'sending'; record['stage'] = 'message_send'; record['attempts'] = record.get('attempts', 0) + 1; save(record)
                            sending = True
                            pace.write_text(str(time.time())); pace.chmod(0o600)
                            try:
                                receipt = call('9595', tool, args)
                            except Rejected:
                                sending = False; record['status'] = 'rejected'; save(record)
                                raise
                            if not isinstance(receipt, dict):
                                raise FileTransferError('DWS send returned an invalid receipt.')
                            rejected = receipt.get('invalidStaffIdList') or receipt.get('filteredStaffIdList')
                            throttled = receipt.get('flowControlledStaffIdList')
                            if destination.conversation_type == '1' and (rejected == [destination.staff_id] or throttled == [destination.staff_id]):
                                sending = False; record['status'] = 'rejected'; save(record)
                                raise Rejected('DWS rejected the recipient.' if rejected else 'DWS rate-limited the recipient.', retryable=not rejected)
                            if rejected or throttled or not receipt.get('processQueryKey'):
                                raise FileTransferError('Native send is unconfirmed; do not resend.')
                            record.update(status='accepted', receipt=receipt['processQueryKey']); save(record)
                            return {'processQueryKey': receipt['processQueryKey']}
                        return self._retry(send_once, sending=True)
        except Rejected:
            self._record_failure(journal, key, False)
            raise
        except (DwsError, OSError, ValueError, subprocess.SubprocessError):
            self._record_failure(journal, key, sending)
            if sending:
                raise FileTransferError('Native send is unconfirmed. Inspect delivery before retrying or switching routes.') from None
            raise FileNotSentError('Native file preparation failed; no message was sent. Check publisher authorization and upload access.') from None

    @staticmethod
    def _record_failure(journal, key, sending):
        if journal is None:
            return
        try:
            with journal.locked(key) as (record, save):
                if record and record.get('status') != 'accepted':
                    record['status'] = 'unconfirmed' if sending else 'not_sent'
                    save(record)
        except Exception:
            # Retain the original durable claim if persistence itself is unavailable.
            # No raw database/transport exception is exposed to the model.
            pass
