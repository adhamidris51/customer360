"""Private, per-employee DWS profiles; never mounted into model workspaces."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4


class DwsError(ValueError):
    pass


def save_json(path: Path, value: object) -> None:
    temporary = path.with_name(path.name + '.' + uuid4().hex)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(json.dumps(value, ensure_ascii=False))
    temporary.replace(path)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text()) if path.is_file() else {}


def process_identity(pid) -> str | None:
    """Distinguish dead/reused container PIDs without inspecting command secrets."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip() + ':' + fields[19]
    except (OSError, IndexError):
        return None


def stop_login(state):
    pid = state.get('pid')
    if state.get('process_identity') and process_identity(pid) == state['process_identity']:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


class DwsConnections:
    def __init__(self, root: Path | None = None, binary: str | None = None):
        self.root = root or Path(os.environ.get('CUSTOMER360_DWS_STATE_DIR', '/var/lib/customer360-dws'))
        self.binary = binary or os.environ.get('CUSTOMER360_DWS_BINARY', '/opt/dws/dws')

    def directory(self, principal: str) -> Path:
        if not principal:
            raise DwsError('A verified employee identity is required.')
        path = self.root / hashlib.sha256(principal.encode()).hexdigest()
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        return path

    @contextmanager
    def lock(self, principal: str, *, timeout_seconds=None):
        path = self.directory(principal) / 'connection.lock'
        with path.open('a') as stream:
            path.chmod(0o600)
            deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | (fcntl.LOCK_NB if deadline is not None else 0))
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise DwsError('Publisher connection is busy; try later.') from None
                    time.sleep(0.1)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def environment(self, config: Path) -> dict[str, str]:
        # Do not pass bot/API/DB credentials or the host user's DWS login to the CLI.
        return {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
                'DWS_CONFIG_DIR': str(config),
                # DWS_CONFIG_DIR does not select the Linux credential store.
                # With HOME absent its fallback is relative to cwd; explicitly
                # retain the store created by existing logins in this generation.
                'DWS_KEYCHAIN_DIR': str(config / '.dws' / 'keychain'),
                'NO_COLOR': '1', 'TERM': 'dumb'}

    def cli(self, config: Path, args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([self.binary, *args], env=self.environment(config),
                              cwd=cwd or config, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def profiles(self, config: Path) -> list[dict]:
        result = self.cli(config, ['profile', 'list', '--format', 'json'])
        if result.returncode:
            raise DwsError('DWS could not verify the connected account. Reconnect in My connections.')
        return json.loads(result.stdout).get('profiles', [])

    def active(self, principal: str) -> tuple[Path, dict]:
        directory = self.directory(principal)
        value = load_json(directory / 'active.json')
        generation = value.get('generation', '')
        if not re.fullmatch(r'[a-f0-9]{32}', generation):
            raise DwsError('Connect your DingTalk account in My connections first.')
        return directory / generation, value

    def status(self, principal: str, *, refresh: bool = False, recover_pending: bool = False) -> dict:
        directory = self.directory(principal)
        with self.lock(principal):
            pending = self._pending(directory) if recover_pending else load_json(directory / 'login.json')
            result = {'status': 'disconnected', 'login': pending}
            try:
                config, value = self.active(principal)
            except DwsError:
                return result
            if refresh:
                check = self.cli(config, ['auth', 'status', '--profile', value['profile'], '--format', 'json'])
                if check.returncode or json.loads(check.stdout).get('authenticated') is not True:
                    return {**result, 'status': 'reconnect_required'}
            profiles = self.profiles(config)
            profile = next((p for p in profiles if p.get('profile') == value['profile']), None)
            if profile is None:
                return {**result, 'status': 'reconnect_required'}
            public = {k: profile.get(k) for k in ('corpName', 'userName', 'expiresAt', 'refreshExpAt')}
            expiry = profile.get('refreshExpAt')
            if expiry and datetime.fromisoformat(expiry.replace('Z', '+00:00')) <= datetime.now(timezone.utc):
                return {**result, 'status': 'reconnect_required', 'account': public}
            return {**result, 'status': 'connected', 'account': public}

    def _pending(self, directory):
        pending = load_json(directory / 'login.json')
        if (pending.get('status') in {'starting', 'awaiting_authorization'}
                and (not pending.get('owner_identity') or
                     process_identity(pending.get('owner_pid')) != pending['owner_identity'])):
            stop_login(pending)
            pending = {'status': 'expired', 'error': 'Sign-in stopped. Start connecting again.'}
            save_json(directory / 'login.json', pending)
        return pending

    def connect(self, principal: str, corp_id: str, staff_id: str) -> dict:
        directory = self.directory(principal)
        with self.lock(principal):
            previous = self._pending(directory)
            if previous.get('status') in {'starting', 'awaiting_authorization'}:
                return previous
            generation = uuid4().hex
            config = directory / generation
            config.mkdir(mode=0o700)
            state = {'generation': generation, 'status': 'starting',
                     'owner_pid': os.getpid(), 'owner_identity': process_identity(os.getpid())}
            save_json(directory / 'login.json', state)
            # DWS owns device-code expiration and token refresh; there is no model-turn deadline.
            try:
                process = subprocess.Popen(
                    [self.binary, 'auth', 'login', '--device', '--no-browser', '--format', 'json'],
                    env=self.environment(config), cwd=config, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
            except OSError:
                save_json(directory / 'login.json', {'status': 'failed', 'error': 'DWS sign-in is unavailable.'})
                shutil.rmtree(config)
                raise
            state['pid'] = process.pid
            state['process_identity'] = process_identity(process.pid)
            save_json(directory / 'login.json', state)
            threading.Thread(target=self._finish_login,
                args=(principal, corp_id, staff_id, config, process, state), daemon=True).start()
            return state

    def _finish_login(self, principal, corp_id, staff_id, config, process, state):
        directory = self.directory(principal)
        # Drain both pipes without recording raw authentication output.
        def drain():
            while process.stdout.read(8192):
                pass
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            for line in process.stderr:
                clean = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()
                before = dict(state)
                code = re.search(r'(?:authorization code|device code|授权码)\s*[:：]\s*([A-Za-z0-9-]{4,32})',
                                 clean, re.IGNORECASE)
                if code:
                    state['verification_code'] = code.group(1)
                for url in re.findall(r'https://[^\s<>│┃║|]+', clean):
                    parsed = urlparse(url)
                    host = parsed.hostname or ''
                    if (host == 'login.dingtalk.com' and
                            len(url) > len(state.get('authorization_url', ''))):
                        state.update(status='awaiting_authorization', authorization_url=url)
                if state != before:
                    with self.lock(principal):
                        if load_json(directory / 'login.json').get('generation') == state['generation']:
                            save_json(directory / 'login.json', state)
            process.wait()
            reader.join()
            if process.returncode:
                raise DwsError('DingTalk sign-in was not completed. Please connect again.')
            profiles = self.profiles(config)
            profile = next((p for p in profiles if p.get('corpId') == corp_id
                            and p.get('userId') == staff_id), None)
            if profile is None:
                raise DwsError('Sign in with the same employee and organization used in Customer360.')
            with self.lock(principal):
                if load_json(directory / 'login.json').get('generation') != state['generation']:
                    return
                save_json(directory / 'active.json', {
                    'generation': state['generation'], 'profile': profile['profile'],
                    'corp_id': corp_id, 'staff_id': staff_id,
                })
                save_json(directory / 'login.json', {'status': 'connected'})
                for old in directory.iterdir():
                    if old != config and old.is_dir() and re.fullmatch(r'[a-f0-9]{32}', old.name):
                        shutil.rmtree(old)
        except Exception as error:
            with self.lock(principal):
                if load_json(directory / 'login.json').get('generation') == state['generation']:
                    save_json(directory / 'login.json', {'status': 'failed',
                        'error': str(error) if isinstance(error, DwsError) else 'DWS sign-in could not be completed.'})
        finally:
            # A rejected/abandoned sign-in must never remain usable as a connection.
            if load_json(directory / 'active.json').get('generation') != state['generation']:
                shutil.rmtree(config, ignore_errors=True)

    def disconnect(self, principal: str) -> dict:
        with self.lock(principal):
            directory = self.directory(principal)
            stop_login(load_json(directory / 'login.json'))
            save_json(directory / 'login.json', {'status': 'disconnected'})
            (directory / 'active.json').unlink(missing_ok=True)
            for path in directory.iterdir():
                if path.is_dir() and re.fullmatch(r'[a-f0-9]{32}', path.name):
                    shutil.rmtree(path)
        return {'status': 'disconnected'}
