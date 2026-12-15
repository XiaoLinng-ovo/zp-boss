"""Open the fixed account profile in ordinary Chrome for human login."""
import os
from pathlib import Path

from ..protocol import AgentError


def installed_chrome():
    for variable in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
        root = os.environ.get(variable)
        if root:
            path = Path(root) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
            if path.is_absolute() and path.is_file():
                return path
    raise AgentError('BOSS_NATIVE_CHROME_NOT_FOUND')


def open_native_login(account, *, recruiter_entry=True):
    """Open a human-operated Chrome window owned by the native CDP runner.

    The account stays locked for the lifetime of the Chrome window. While it is
    open, the runner checkpoints browser-level session cookies without attaching
    page-level CDP to the BOSS login document.
    """
    from .account_store import AccountStore
    from .workbench import account_browser

    store = AccountStore()
    with account_browser(store, account) as workbench:
        runner = workbench.runner
        if not recruiter_entry:
            workbench.command('general-login')
        print(f'Chrome 已启动（账号环境：{account}）；请在窗口中操作。当前未核验登录状态。', flush=True)
        try:
            while runner.is_alive():
                runner.wait_for_input()
        except KeyboardInterrupt:
            return
    print(f'Chrome 已关闭（账号环境：{account}）。下次用同一账号别名打开原浏览器。', flush=True)
