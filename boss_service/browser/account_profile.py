"""The local account directory and its cross-process Windows lease."""
from contextlib import contextmanager
import os
import re

from ..profile import _is_reparse_point, _safe_windows_component
from ..protocol import AgentError

PROFILE_NAME = 'browser-profile'


def account_key(value):
    if (not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', value)
            or not _safe_windows_component(value)):
        raise AgentError('BOSS_ACCOUNT_KEY_INVALID')
    return value


def private_directory(parent, name):
    directory = parent / name
    if _is_reparse_point(directory):
        raise AgentError('BOSS_PROFILE_PATH_INVALID')
    directory.mkdir(exist_ok=True, mode=0o700)
    if _is_reparse_point(directory) or directory.resolve() != directory or not directory.is_dir():
        raise AgentError('BOSS_PROFILE_PATH_INVALID')
    return directory


class AccountLease:
    def __init__(self, profile, dirty):
        self.profile = profile
        self._dirty = dirty
        self.active = True

    def confirm_stopped(self):
        from .windows_runner import WindowsPlaywrightRunner
        if not self.active or WindowsPlaywrightRunner.profile_processes(self.profile):
            raise AgentError('BOSS_ACCOUNT_RECOVERY_REQUIRED')
        self._dirty.unlink()
        self.active = False


@contextmanager
def account_lock(key, *, existing_only=False):
    key = account_key(key)
    if os.name != 'nt':
        raise AgentError('BOSS_WINDOWS_REQUIRED')
    import msvcrt
    from .windows_runner import local_data_root

    root = local_data_root()
    accounts = root / 'accounts'
    account = accounts / key
    if existing_only:
        if _is_reparse_point(accounts) or _is_reparse_point(account):
            raise AgentError('BOSS_PROFILE_PATH_INVALID')
        if not account.exists():
            yield None
            return
    account = private_directory(private_directory(root, 'accounts'), key)
    lock = account / 'worker.lock'
    if _is_reparse_point(lock) or (lock.exists() and not lock.is_file()):
        raise AgentError('BOSS_PROFILE_PATH_INVALID')
    # Keep the lock file: deleting it would permit two workers to lock different files.
    with lock.open('a+b') as lease:
        lease.seek(0)
        try:
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if getattr(error, 'winerror', None) in (33, 36) or error.errno in (11, 13, 36):
                raise AgentError('BOSS_ACCOUNT_IN_USE') from None
            raise
        yield account


def worker_state(key):
    """Snapshot of the local lease, not current platform authentication."""
    try:
        with account_lock(key, existing_only=True) as account:
            if account is None:
                return 'not_started'
            dirty, profile = account / 'worker.dirty', account / PROFILE_NAME
            if _is_reparse_point(dirty) or _is_reparse_point(profile):
                raise AgentError('BOSS_PROFILE_PATH_INVALID')
            if dirty.exists():
                return 'recovery_required'
            return 'idle' if profile.is_dir() else 'not_started'
    except AgentError as error:
        if error.code == 'BOSS_ACCOUNT_IN_USE':
            return 'in_use'
        raise


@contextmanager
def account_profile(key, *, recover=False, authorize=None):
    from .windows_runner import WindowsPlaywrightRunner

    with account_lock(key) as account:
        if authorize is not None:
            authorize(key)
        profile = private_directory(account, PROFILE_NAME)
        if WindowsPlaywrightRunner.profile_processes(profile):
            raise AgentError('BOSS_ACCOUNT_RECOVERY_REQUIRED')
        dirty = account / 'worker.dirty'
        if _is_reparse_point(dirty) or (dirty.exists() and not dirty.is_file()):
            raise AgentError('BOSS_PROFILE_PATH_INVALID')
        # The OS lease is exclusive and profile processes have exited. Reuse the
        # existing profile even after an interrupted worker, without importing data.
        with dirty.open('ab'):
            pass
        owner = AccountLease(profile, dirty)
        try:
            yield owner
        finally:
            owner.active = False
