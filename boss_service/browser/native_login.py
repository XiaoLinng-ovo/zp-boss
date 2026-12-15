"""Open a regular Windows Chrome window for a human-operated login."""
import os
from pathlib import Path
import subprocess
from time import monotonic, sleep

from ..ports import LOGIN_URL, RECRUITER_URL
from ..protocol import AgentError
from .account_profile import account_profile
from .account_store import AccountStore


def _confirm_shutdown(lease):
    deadline = monotonic() + 5
    while True:
        try:
            lease.confirm_stopped()
            return
        except AgentError as error:
            if error.code != 'BOSS_ACCOUNT_RECOVERY_REQUIRED' or monotonic() >= deadline:
                raise
            sleep(0.2)


def installed_chrome():
    for variable in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
        root = os.environ.get(variable)
        if root:
            path = Path(root) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
            if path.is_absolute() and path.is_file():
                return path
    raise AgentError('BOSS_NATIVE_CHROME_NOT_FOUND')


def open_native_login(account, *, recruiter_entry=True):
    if os.name != 'nt':
        raise AgentError('BOSS_WINDOWS_REQUIRED')
    executable = installed_chrome()
    store = AccountStore()
    with account_profile(account, authorize=store.require_enabled) as lease:
        # Use the account's existing on-disk environment, never the user's default Chrome profile.
        args = [str(executable), f'--user-data-dir={lease.profile}', '--no-first-run',
                '--no-default-browser-check', '--disable-background-mode', '--new-window',
                RECRUITER_URL if recruiter_entry else LOGIN_URL]
        inherited = ('SystemRoot', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'LOCALAPPDATA',
                     'APPDATA', 'USERPROFILE', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData',
                     'HOMEDRIVE', 'HOMEPATH')
        env = {name: os.environ[name] for name in inherited if name in os.environ}
        try:
            browser = subprocess.Popen(args, cwd=executable.parent, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            lease.confirm_stopped()
            raise AgentError('BOSS_NATIVE_BROWSER_START_FAILED') from None
        try:
            store.mark_used(account)
            print(f'Chrome 已启动（账号环境：{account}）；请在窗口中操作。当前未核验登录状态。', flush=True)
        finally:
            # Keep the lease even if updating the index fails. Never kill the user's browser.
            exit_code = browser.wait()
            _confirm_shutdown(lease)
        if exit_code != 0:
            raise AgentError('BOSS_NATIVE_BROWSER_EXIT_FAILED')
        print(f'Chrome 已关闭（账号环境：{account}）。下次用同一账号别名打开原浏览器。', flush=True)
