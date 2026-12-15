"""Native Windows Chrome + CDP runner for BOSS workflows."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from html import escape
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from time import monotonic
from urllib.parse import quote, urlsplit
import urllib.request

from ..ports import LOGIN_URL, RECRUITER_URL
from ..profile import _is_reparse_point, restore_profile
from ..protocol import AgentError, WIDTH, HEIGHT
from ..session import Purpose
from .cdp import BrowserError, CdpConnection
from .cdp_locators import CdpPage, HELPER_JS
from .cdp_surface import CdpSurface
from .network_policy import allowed_resource, trusted_document

PREFIX = 'smartrecruit-boss-profile-'

LOGIN_REGION = (
    '.login-register-content,.login-entry-page,.login-phone-wrapper,.sms-form-wrapper,'
    '.login-register-container,.login-register,.login-container,.login-box,'
    '.sign-wrap,.sign-form,.verify-wrap,.geetest_panel,.geetest_holder,[data-boss-login]'
)
BLOCKED_TARGET = ('.publish-edit-form-row,.publish-form,[data-publication],'
                  'button.btn-v2.btn-sure-v2,[target=_blank],iframe')
LOGIN_PATH = r'''([region,blocked]) => {
  const visible = el => !!el?.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  if ([...document.querySelectorAll(blocked)].some(el => el.tagName !== 'IFRAME' &&
      !el.matches('[target=_blank]') && visible(el))) return false;
  const labels = [...document.querySelectorAll('a,button,[role=link],[role=button],[role=menuitem]')]
    .filter(visible).map(el => (el.innerText || '').replace(/^[\s\uE000-\uF8FF]+/, '').trim());
  return !labels.includes('职位管理') && [...document.querySelectorAll(region)].some(visible);
}'''
LOGIN_CONTROLS = r'''region => {
  const visible = el => !!el?.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  const regions = [...document.querySelectorAll(region)].filter(visible);
  return regions.some(el => {
    const text = el.innerText || '';
    const input = label => [...el.querySelectorAll('input')].some(field => visible(field) &&
      [field.placeholder, field.getAttribute('aria-label')].includes(label));
    const media = [...el.querySelectorAll('img,canvas')].some(item => {
      if (!visible(item)) return false;
      if (item.tagName === 'CANVAS') return item.width >= 80 && item.height >= 80;
      return item.complete && item.naturalWidth >= 80 && item.naturalHeight >= 80;
    });
    const qr = /扫码登录/.test(text) && media &&
      !/重新刷新二维码|二维码已失效|二维码已过期/.test(text);
    return qr || (input('手机号') && input('短信验证码') && /登录\s*[\/／]\s*注册/.test(text));
  });
}'''
JOB_LIST_PATH = '/web/chat/job/list'
JOB_ROWS_ALL = r'''() => {
  const norm = value => (value || '').replace(/\s+/g, ' ').trim();
  const visible = (win, el) => !!el?.getClientRects().length && win.getComputedStyle(el).visibility === 'visible';
  const docs = [document];
  for (let i = 0; i < docs.length; i++) {
    for (const frame of docs[i].querySelectorAll('iframe')) {
      try { if (frame.contentDocument) docs.push(frame.contentDocument); } catch (_) {}
    }
  }
  const results = [];
  for (const doc of docs) {
    let href = '', path = '';
    try { href = doc.location.href; path = new URL(href).pathname.replace(/\/$/, ''); } catch (_) {}
    if (path !== '/web/chat/job/list') continue;
    const win = doc.defaultView || window;
    const shown = (root, selector) => [...root.querySelectorAll(selector)].filter(el => visible(win, el));
    const text = (root, selector) => norm(shown(root, selector)[0]?.textContent);
    const rows = shown(doc, '.job-jobInfo-warp,[data-job-id]');
    const total = text(doc, '.total-num');
    const loading = shown(doc, '[aria-busy=true],[role=progressbar],.job-list-loading').length > 0;
    const explicitEmpty = /^(0|共\s*0\s*个职位)$/.test(total) ||
      shown(doc, '.job-list-empty,.empty-state,[role=status]').some(el =>
        /^(暂无数据|暂无职位|暂无相关职位)$/.test(norm(el.textContent)));
    const jobs = rows.map(row => {
      const nums = shown(row, '.job-about-num-wrapper .inner-box .num').map(el => norm(el.textContent));
      return {
        id: norm(row.getAttribute('data-job-id') || row.getAttribute('data-id')) || null,
        title: text(row, '.job-title a,[data-job-title]'),
        label: text(row, '.job-title .label-common') || null,
        status: text(row, '.job-status-wrapper .status-box,[data-job-status]') || null,
        meta: shown(row, '.job-main-info-wrapper .info-labels span').map(el => norm(el.textContent)).filter(Boolean),
        viewed: nums[0] || null, chatted: nums[1] || null, interested: nums[2] || null
      };
    });
    results.push({
      ready: !loading && (jobs.length ? jobs.every(job => job.title) : explicitEmpty),
      rows: jobs.length, total: total || null, jobs,
      frameUrl: href.split('#')[0].split('?')[0]
    });
  }
  return results;
}'''
ENTRY_TIMEOUT = 30
ENTRY_STABLE_FOR = 2
BLANK_GRACE = 2
COOKIE_CHECKPOINT_INTERVAL = 0.5
EMPTY_DOCUMENT = r'''() => {
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  return !document.body?.innerText.trim() &&
    ![...document.querySelectorAll('img,svg,canvas,iframe,input,button,[role=progressbar]')].some(visible);
}'''


class _RouteRequest:
    def __init__(self, url, method):
        self.url = url
        self.method = method


class _Route:
    def __init__(self, request):
        self.request = request
        self.response = None

    def fulfill(self, *, status=200, body='', content_type='text/html; charset=utf-8', headers=None):
        self.response = (int(status), str(body), str(content_type), headers or {})

    def continue_(self):
        self.response = None

    def abort(self):
        self.response = ('abort', '', '', {})


class _CdpContext:
    def __init__(self, runner):
        self.runner = runner

    @property
    def pages(self):
        return [self.runner.page]

    def cookies(self):
        try:
            if self.runner._conn is not None and not self.runner._conn._closed:
                result = self.runner._call('Network.getAllCookies')
            else:
                result = self.runner._browser_cookies_result()
        except (BrowserError, AgentError) as error:
            raise AgentError('BOSS_BROWSER_CLOSED') from error
        cookies = result.get('cookies', [])
        return cookies if isinstance(cookies, list) else []

    def add_cookies(self, cookies):
        for cookie in cookies:
            params = {key: value for key, value in cookie.items() if value is not None}
            try:
                self.runner._call('Network.setCookie', params)
            except BrowserError as error:
                raise AgentError('BOSS_BROWSER_CLOSED') from error

    def new_page(self):
        return self.runner.new_page()

    def close(self):
        self.runner.context_closed()


class WindowsCdpRunner:
    """One account-owned native Chrome process controlled only through CDP."""

    def __init__(self, profile, process, port, conn, page_target, *, purpose, persistent, fixture_html=None, browser_ws=None, browser_conn=None, lazy=False):
        self.profile = profile
        self._process = process
        self._port = port
        self._conn = conn
        self._page_target = page_target
        self._browser_ws = browser_ws
        self._browser_conn = browser_conn
        self._lazy = lazy
        self.persistent = persistent
        self.fixture_html = fixture_html
        self._page = CdpPage(self)
        self.context = _CdpContext(self)
        self.surface = CdpSurface(self)
        self.owner = threading.get_ident()
        self.purpose = Purpose(purpose)
        self.operation_active = False
        self.normal_exit = self.profile_ready = self.closed = self.shutdown_started = self.graceful = False
        self.interrupted = self._popup_seen = self._redirect_escape = False
        self._page_routes = []
        self._last_url = 'about:blank'
        self._status_url = self._status_state = None
        self._returned_to_status = False
        self._entry_in_progress = False
        self._entry_url = RECRUITER_URL
        self._blank_since = None
        self._main_frame_id = None
        self._last_document_status = None
        self._last_document_url = ''
        self._last_popup_check = 0.0
        self._last_cookie_check = 0.0
        self._last_cookie_payload = None

    @property
    def page(self):
        return self._page

    @classmethod
    def start(cls, *, purpose=Purpose.LOGIN, profile_archive=None, headless=False, channel='chromium'):
        return cls._start(purpose, profile_archive, headless, channel, fixture=None)

    @classmethod
    def start_account(cls, lease):
        if not lease.active:
            raise AgentError('BOSS_ACCOUNT_RECOVERY_REQUIRED')
        return cls._start(Purpose.LOGIN, None, False, 'chrome', fixture=None, account_path=lease.profile)

    @classmethod
    def start_fixture(cls, fixture_path, *, purpose=Purpose.LOGIN, profile_archive=None, headless=True,
                      account_path=None, channel='chrome'):
        path = Path(fixture_path).resolve(strict=True)
        if path.suffix.casefold() != '.html' or path.stat().st_size > 2 * 1024 * 1024:
            raise AgentError('BOSS_FIXTURE_INVALID')
        return cls._start(purpose, profile_archive, headless, channel, fixture=path.read_text(encoding='utf-8'),
                          account_path=account_path)

    @classmethod
    def _start(cls, purpose, profile_archive, headless, channel, *, fixture, account_path=None):
        if os.name != 'nt':
            raise AgentError('BOSS_WINDOWS_REQUIRED')
        purpose = Purpose(purpose)
        if purpose is not Purpose.LOGIN and profile_archive is None:
            raise AgentError('BOSS_PROFILE_REQUIRED')
        try:
            import psutil  # noqa: F401
        except ImportError:
            raise AgentError('BOSS_WINDOWS_DEPENDENCIES_MISSING') from None
        from .native_login import installed_chrome
        from .paths import local_data_root

        root = local_data_root()
        persistent = account_path is not None
        lazy = persistent and fixture is None
        if persistent:
            from .account_profile import PROFILE_NAME, account_key
            profile = Path(account_path)
            if (purpose is not Purpose.LOGIN or profile_archive is not None or not profile.is_dir()
                    or profile.resolve() != profile or _is_reparse_point(profile)
                    or profile.name != PROFILE_NAME or profile.parent.parent != root / 'accounts'):
                raise AgentError('BOSS_PROFILE_PATH_INVALID')
            account_key(profile.parent.name)
            if cls.profile_processes(profile):
                raise AgentError('BOSS_ACCOUNT_RECOVERY_REQUIRED')
        else:
            profile = Path(tempfile.mkdtemp(prefix=PREFIX, dir=root)).resolve()
            if profile_archive is not None:
                restore_profile(profile, profile_archive)

        chrome = installed_chrome()
        port_file = profile / 'DevToolsActivePort'
        if _is_reparse_point(port_file) or (port_file.exists() and not port_file.is_file()):
            raise AgentError('BOSS_PROFILE_PATH_INVALID')
        try:
            port_file.unlink(missing_ok=True)
        except OSError:
            pass
        initial_url = 'about:blank'
        args = [str(chrome), f'--user-data-dir={profile}', '--remote-debugging-port=0',
                '--no-first-run', '--no-default-browser-check', '--disable-background-mode',
                '--window-size=1280,800', '--new-window', initial_url]
        if fixture is not None:
            args.insert(-1, '--restore-last-session')
        if headless:
            args.insert(1, '--headless=new')
        inherited = ('SystemRoot', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'LOCALAPPDATA', 'APPDATA',
                     'USERPROFILE', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData',
                     'HOMEDRIVE', 'HOMEPATH')
        env = {name: os.environ[name] for name in inherited if name in os.environ}
        process = None
        conn = None
        browser_conn = None
        try:
            process = subprocess.Popen(args, cwd=chrome.parent, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = monotonic() + 20
            while not port_file.exists() and monotonic() < deadline:
                if process.poll() is not None:
                    raise AgentError('BOSS_BROWSER_START_FAILED')
                time.sleep(0.1)
            if not port_file.exists():
                raise AgentError('BOSS_BROWSER_START_FAILED')
            lines = port_file.read_text(encoding='ascii', errors='strict').splitlines()
            port = int(lines[0])
            browser_ws = f'ws://127.0.0.1:{port}{lines[1]}' if len(lines) > 1 else None
            if not browser_ws:
                try:
                    browser_ws = str(cls._http_json(port, '/json/version').get('webSocketDebuggerUrl') or '') or None
                except Exception:
                    browser_ws = None
            if lazy:
                browser_conn = CdpConnection(browser_ws, open_timeout=5.0) if browser_ws else None
                targets = cls._http_targets(port)
                pages = [item for item in targets if item.get('type') == 'page' and item.get('webSocketDebuggerUrl')]
                if not pages:
                    created = cls._http_json(port, '/json/new?about:blank', 'PUT')
                    pages = [created]
                chosen = next((item for item in pages if item.get('url') in ('about:blank', '')), pages[0])
                for item in pages:
                    if item.get('id') != chosen.get('id'):
                        try:
                            cls._http_json(port, f"/json/close/{item['id']}", 'GET')
                        except Exception:
                            pass
                runner = cls(profile, process, port, None, chosen, purpose=purpose, persistent=True,
                             fixture_html=None, browser_ws=browser_ws, browser_conn=browser_conn, lazy=True)
                runner._last_url = str(chosen.get('url') or 'about:blank')
                tries = 3
                while tries:
                    tries -= 1
                    try:
                        runner._load_session_cookies()
                        runner._open_url_without_cdp(RECRUITER_URL)
                        break
                    except Exception:
                        if tries == 0:
                            raise
                        time.sleep(0.25)
                return runner

            targets = cls._http_targets(port)
            pages = [item for item in targets if item.get('type') == 'page' and item.get('webSocketDebuggerUrl')]
            if not pages:
                created = cls._http_json(port, '/json/new?about:blank', 'PUT')
                pages = [created]
            chosen = next((item for item in pages if trusted_document(item.get('url', ''))), None)
            if chosen is None:
                chosen = next((item for item in pages if item.get('url') in ('about:blank', '')), pages[0])
            for item in pages:
                if item.get('id') != chosen.get('id'):
                    try:
                        cls._http_json(port, f"/json/close/{item['id']}", 'GET')
                    except Exception:
                        pass
            conn = CdpConnection(chosen['webSocketDebuggerUrl'])
            runner = cls(profile, process, port, conn, chosen, purpose=purpose, persistent=persistent,
                         fixture_html=fixture, browser_ws=browser_ws, browser_conn=browser_conn, lazy=False)
            runner._initialize_cdp()
            if not persistent:
                runner.open_login()
            elif runner.page_state() == 'page_blank':
                runner._show_status()
            return runner
        except Exception as error:
            if conn is not None:
                conn.close()
            if browser_conn is not None:
                browser_conn.close()
            if process is not None and process.poll() is None:
                cls._terminate_process_tree(process)
            if not persistent:
                try:
                    cls._remove_created_profile(profile)
                except Exception:
                    pass
            if isinstance(error, AgentError):
                raise
            raise AgentError('BOSS_BROWSER_START_FAILED') from None

    def _initialize_cdp(self):
        self._conn.on('Fetch.requestPaused', self._on_fetch_paused)
        self._conn.on('Network.responseReceived', self._on_response_received)
        self._conn.on('Network.webSocketCreated', self._on_websocket_created)
        for method in ('Page.enable', 'Runtime.enable'):
            self._call(method)
        tree = self._call('Page.getFrameTree')
        try:
            self._main_frame_id = tree['frameTree']['frame']['id']
        except (KeyError, TypeError):
            self._main_frame_id = None
        # Do not override the viewport with Emulation: BOSS's DevTools detector
        # treats a synthetic inner/outer window-size mismatch as an open inspector
        # and calls history.back(). The native window size is used instead.
        # Fetch interception is used by the offline/local-route harness. On real
        # BOSS pages leaving Fetch enabled makes the login page call history.back()
        # after a few seconds. Production access relies on URL/origin checks and
        # the CDP page state instead of request interception.
        if self.fixture_html is not None:
            self._call('Fetch.enable', {'patterns': [{'urlPattern': '*', 'requestStage': 'Request'}]})
        self._last_url = self._raw_location() or 'about:blank'
        self._ensure_helper()

    @staticmethod
    def _opener():
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def _http_json(cls, port, path, method='GET'):
        request = urllib.request.Request(f'http://127.0.0.1:{port}{path}', method=method)
        with cls._opener().open(request, timeout=5) as response:
            return json.loads(response.read().decode('utf-8'))

    @classmethod
    def _http_targets(cls, port):
        try:
            result = cls._http_json(port, '/json/list', 'GET')
        except Exception as error:
            raise AgentError('BOSS_BROWSER_START_FAILED') from error
        return result if isinstance(result, list) else []

    @staticmethod
    def profile_processes(profile):
        import psutil
        marker = ('--user-data-dir=' + str(profile)).casefold()
        result = set()
        for process in psutil.process_iter(['cmdline']):
            try:
                if any(arg.casefold() == marker for arg in (process.info['cmdline'] or [])):
                    result.add(process)
                    result.update(process.children(recursive=True))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return result

    @staticmethod
    def _terminate_process_tree(process):
        try:
            import psutil
            root = psutil.Process(process.pid)
            children = root.children(recursive=True)
            for item in children + [root]:
                try:
                    item.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            _, alive = psutil.wait_procs(children + [root], timeout=3)
            for item in alive:
                try:
                    item.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception:
            pass
        try:
            process.wait(timeout=3)
        except Exception:
            pass

    @classmethod
    def _remove_created_profile(cls, profile):
        from .paths import local_data_root
        if (profile.parent != local_data_root() or not profile.name.startswith(PREFIX)
                or _is_reparse_point(profile) or profile.resolve() != profile):
            raise AgentError('BOSS_PROFILE_PATH_INVALID')
        shutil.rmtree(profile, ignore_errors=True)

    def _check_owner(self):
        if threading.get_ident() != self.owner:
            raise AgentError('BOSS_BROWSER_WRONG_THREAD')

    def _call(self, method, params=None, *, timeout=15.0):
        self._check_owner()
        if self._conn is None:
            self._ensure_page_connection()
        return self._conn.call(method, params, timeout=timeout)

    def _browser_call(self, method, params=None, *, timeout=15.0):
        if self._browser_conn is None:
            raise BrowserError('CDP_DISCONNECTED')
        return self._browser_conn.call(method, params, timeout=timeout)

    def _browser_cookies_result(self):
        if self._browser_conn is not None:
            try:
                return self._browser_call('Storage.getCookies', timeout=3)
            except BrowserError:
                pass
        if self._browser_ws:
            conn = CdpConnection(self._browser_ws, open_timeout=1.0)
            try:
                return conn.call('Storage.getCookies', timeout=3)
            finally:
                conn.close()
        raise BrowserError('CDP_DISCONNECTED')

    @staticmethod
    def _boss_cookie(cookie):
        domain = str(cookie.get('domain') or '').lstrip('.').casefold()
        return domain == 'zhipin.com' or domain.endswith('.zhipin.com') or domain == 'bosszhipin.com' or domain.endswith('.bosszhipin.com')

    def _session_cookie_path(self):
        return self.profile.parent / 'session-cookies.dpapi'

    def _load_session_cookies(self):
        if self._browser_conn is None:
            return
        path = self._session_cookie_path()
        if _is_reparse_point(path) or not path.is_file():
            return
        try:
            from .local_profile import MAX_FILE, protect
            data = path.read_bytes()
            if not 0 < len(data) <= MAX_FILE:
                return
            raw = protect(data, decrypt=True).decode('ascii')
            cookies = json.loads(base64.b64decode(raw).decode('utf-8'))
            if not isinstance(cookies, list):
                return
            encoded = []
            for cookie in cookies:
                if not isinstance(cookie, dict) or not self._boss_cookie(cookie):
                    continue
                item = {key: cookie[key] for key in ('name', 'value', 'domain', 'path', 'secure', 'httpOnly', 'sameSite', 'priority') if key in cookie}
                expires = cookie.get('expires')
                if not cookie.get('session') and isinstance(expires, (int, float)) and expires > 0:
                    item['expires'] = expires
                if item.get('name') and item.get('domain'):
                    encoded.append(item)
            if encoded:
                self._browser_call('Storage.setCookies', {'cookies': encoded})
        except Exception:
            return

    def _save_session_cookies(self, *, force=False):
        if not self._lazy or self._browser_conn is None:
            return False
        now = monotonic()
        if not force and now - self._last_cookie_check < COOKIE_CHECKPOINT_INTERVAL:
            return False
        self._last_cookie_check = now
        try:
            cookies = self._browser_cookies_result().get('cookies', [])
            kept = [cookie for cookie in cookies if isinstance(cookie, dict) and self._boss_cookie(cookie)]
            payload = json.dumps(kept, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            if not force and payload == self._last_cookie_payload and self._session_cookie_path().is_file():
                return False
            archive = base64.b64encode(payload).decode('ascii')
            from .local_profile import save_archive
            save_archive(archive, replace=True, target=self._session_cookie_path())
            self._last_cookie_payload = payload
            return True
        except Exception:
            return False

    def _ensure_page_connection(self):
        if self._conn is not None and not self._conn._closed:
            return self._conn
        targets = self._http_targets(self._port)
        pages = [item for item in targets if item.get('type') == 'page' and item.get('webSocketDebuggerUrl')]
        if not pages:
            raise AgentError('BOSS_BROWSER_CLOSED')
        chosen = next((item for item in pages if item.get('id') == self._page_target.get('id')), None)
        if chosen is None:
            chosen = next((item for item in pages if trusted_document(item.get('url', ''))), pages[0])
        self._page_target = chosen
        self._last_url = str(chosen.get('url') or self._last_url or 'about:blank')
        conn = CdpConnection(chosen['webSocketDebuggerUrl'])
        self._conn = conn
        try:
            for method in ('Page.enable', 'Runtime.enable'):
                self._call(method)
            tree = self._call('Page.getFrameTree')
            try:
                self._main_frame_id = tree['frameTree']['frame']['id']
            except (KeyError, TypeError):
                self._main_frame_id = None
            self._ensure_helper()
            return conn
        except Exception:
            self._drop_page_connection()
            raise

    def _drop_page_connection(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()
        self._main_frame_id = None

    def _ensure_helper(self):
        try:
            self.evaluate(HELPER_JS)
        except BrowserError:
            pass

    def evaluate(self, expression, arg=None):
        self._check_owner()
        if self._conn is None:
            self._ensure_page_connection()
        source = str(expression).strip()
        function_expression = source.startswith('function') or re.match(
            r'^(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>', source
        ) is not None
        if function_expression:
            payload = f'({source})()' if arg is None else f'({source})({json.dumps(arg, ensure_ascii=False)})'
        else:
            payload = source
        try:
            result = self._conn.call('Runtime.evaluate', {
                'expression': payload, 'returnByValue': True, 'awaitPromise': True, 'userGesture': True,
            }, timeout=20)
        except BrowserError as error:
            if str(error) == 'CDP_DISCONNECTED' and not self.shutdown_started:
                self.interrupted = True
            raise
        if result.get('exceptionDetails'):
            raise BrowserError('JS_EXCEPTION')
        value = result.get('result', {})
        return value.get('value') if isinstance(value, dict) else None

    def evaluate_helper(self, method, args, *, ops=None):
        self._ensure_helper()
        values = ([ops] if ops is not None else []) + list(args)
        call = f"window.__bossCdp[{json.dumps(method)}]({','.join(json.dumps(value, ensure_ascii=False) for value in values)})"
        return self.evaluate(call)

    def sleep(self, seconds):
        if self._conn is None or self._conn._closed:
            time.sleep(max(0.0, seconds))
            return
        deadline = monotonic() + max(0.0, seconds)
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                return
            try:
                self._conn.pump(min(0.05, remaining))
            except BrowserError as error:
                if str(error) == 'CDP_DISCONNECTED':
                    self.interrupted = True
                return

    def _raw_location(self):
        try:
            result = self._call('Runtime.evaluate', {'expression': 'location.href', 'returnByValue': True}, timeout=3)
        except BrowserError:
            return None
        value = result.get('result', {})
        return value.get('value') if isinstance(value, dict) else None

    def current_url(self):
        if self._conn is not None and not self._conn._closed:
            url = self._raw_location()
        else:
            url = None
            try:
                pages = [item for item in self._http_targets(self._port) if item.get('type') == 'page']
                chosen = next((item for item in pages if item.get('id') == self._page_target.get('id')), None)
                if chosen is None and pages:
                    chosen = pages[0]
                    self._page_target = chosen
                if chosen is not None:
                    url = str(chosen.get('url') or '')
            except AgentError:
                url = None
        if url is None:
            if not self.shutdown_started and (self._process.poll() is not None or self.interrupted):
                self.interrupted = True
            return self._last_url if self._last_url else 'about:blank'
        if url != self._last_url:
            if self._last_url != self._status_url and url == self._status_url:
                self._returned_to_status = True
            self._last_url = url
        return url
    def _page_count(self):
        if monotonic() - self._last_popup_check < 0.1:
            return 1
        self._last_popup_check = monotonic()
        try:
            return len([item for item in self._http_targets(self._port) if item.get('type') == 'page'])
        except AgentError:
            return 1

    def page_state(self):
        self._check_owner()
        if not self.is_alive():
            return 'browser_closed'
        if self._page_count() > 1:
            self._popup_seen = True
        if self._popup_seen or self._redirect_escape:
            return 'page_untrusted'
        url = self.current_url()
        if self._status_url and url == self._status_url:
            return self._status_state
        if url == 'about:blank' or url.startswith('chrome-error://'):
            return 'page_blank'
        return 'trusted' if trusted_document(url) else 'page_untrusted'

    def trusted_page(self):
        state = self.page_state()
        if state != 'trusted':
            raise AgentError({'page_blank': 'BOSS_PAGE_BLANK', 'page_waiting': 'BOSS_PAGE_NOT_READY',
                              'page_retry': 'BOSS_PAGE_NOT_READY', 'page_untrusted': 'BOSS_PAGE_UNTRUSTED',
                              'browser_closed': 'BOSS_BROWSER_CLOSED'}[state])
        return self._page

    def _show_status(self, code=None):
        if self.page_state() not in ('page_blank', 'trusted', 'page_waiting', 'page_retry'):
            self.trusted_page()
        heading = '暂时无法打开 BOSS 招聘端' if code else 'BOSS 招聘工作台'
        detail = f'<p>错误码：<code>{escape(code)}</code></p>' if code else ''
        link = '重新打开登录入口' if code else '打开招聘入口'
        html = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>{heading}</title><style>
body{{margin:0;background:#fff;color:#172624;font:16px/1.6 "Microsoft YaHei",sans-serif}}
main{{max-width:640px;margin:12vh auto;padding:0 24px}}h1{{font-size:28px;margin:0 0 12px}}
a{{display:inline-block;background:#006c62;color:white;padding:8px 16px;border-radius:6px;text-decoration:none}}
</style><main><h1>{heading}</h1>{detail}<a href="{escape(self._entry_url, quote=True)}">{link}</a></main></html>'''
        url = 'data:text/html;base64,' + base64.b64encode(html.encode()).decode('ascii')
        self._status_url, self._status_state = url, 'page_retry' if code else 'page_waiting'
        try:
            self._call('Page.navigate', {'url': url}, timeout=5)
        except BrowserError:
            self._status_url = self._status_state = None
            raise AgentError('BOSS_STATUS_PAGE_UNAVAILABLE') from None
        self._last_url = url
        self._returned_to_status = False

    def _is_blank(self):
        state = self.page_state()
        if state == 'page_blank':
            return True
        if state != 'trusted':
            return False
        try:
            return self.evaluate(EMPTY_DOCUMENT) is True
        except BrowserError:
            return False

    def add_route(self, pattern, handler):
        self._page_routes.insert(0, (pattern, handler))

    def _route_for(self, url):
        for pattern, handler in self._page_routes:
            matched = (pattern.search(url) is not None) if isinstance(pattern, re.Pattern) else (pattern == url)
            if matched:
                return handler
        return None

    def _on_fetch_paused(self, params):
        request = params.get('request') or {}
        resource_type = params.get('resourceType', '')
        request_id = params.get('requestId')
        url = request.get('url', '')
        if url.startswith(('data:', 'about:', 'chrome:', 'blob:')):
            self._call('Fetch.continueRequest', {'requestId': request_id})
            return
        handler = self._route_for(url)
        if handler is not None:
            route = _Route(_RouteRequest(url, request.get('method', 'GET')))
            try:
                handler(route)
            except Exception:
                route.abort()
            if route.response is None:
                self._call('Fetch.continueRequest', {'requestId': request_id})
                return
            status, body, content_type, extra_headers = route.response
            if status == 'abort':
                self._call('Fetch.failRequest', {'requestId': request_id, 'errorReason': 'BlockedByClient'})
                return
            if resource_type == 'Document' and params.get('frameId') == self._main_frame_id:
                self._last_document_status = status
                self._last_document_url = url
            headers = [{'name': 'Content-Type', 'value': content_type}]
            for name, value in (extra_headers or {}).items():
                headers.append({'name': name, 'value': value})
            self._call('Fetch.fulfillRequest', {
                'requestId': request_id, 'responseCode': status, 'responseHeaders': headers,
                'body': base64.b64encode(body.encode('utf-8')).decode('ascii'),
            })
            return
        if self.fixture_html is not None:
            if resource_type == 'Document':
                if params.get('frameId') == self._main_frame_id:
                    self._last_document_status = 200
                    self._last_document_url = url
                self._call('Fetch.fulfillRequest', {
                    'requestId': request_id, 'responseCode': 200,
                    'responseHeaders': [{'name': 'Content-Type', 'value': 'text/html; charset=utf-8'}],
                    'body': base64.b64encode(self.fixture_html.encode('utf-8')).decode('ascii'),
                })
            else:
                self._call('Fetch.failRequest', {'requestId': request_id, 'errorReason': 'BlockedByClient'})
            return
        allowed = trusted_document(url) if resource_type == 'Document' else allowed_resource(url)
        if not allowed:
            if resource_type == 'Document' and params.get('frameId') == self._main_frame_id:
                self._redirect_escape = True
            self._call('Fetch.failRequest', {'requestId': request_id, 'errorReason': 'BlockedByClient'})
            return
        self._call('Fetch.continueRequest', {'requestId': request_id})

    def _on_response_received(self, params):
        if params.get('type') == 'Document' and params.get('frameId') == self._main_frame_id:
            response = params.get('response') or {}
            status = response.get('status')
            if isinstance(status, int):
                self._last_document_status = status
                self._last_document_url = str(response.get('url') or '')

    def _on_websocket_created(self, params):
        url = params.get('url', '')
        if url and not allowed_resource(url, websocket=True):
            self._redirect_escape = True

    def _open_url_without_cdp(self, url):
        if not trusted_document(url):
            self._redirect_escape = True
            raise BrowserError('ERR_FAILED')
        old_id = self._page_target.get('id') if isinstance(self._page_target, dict) else None
        created = self._http_json(self._port, '/json/new?' + quote(url, safe=':/?=&'), 'PUT')
        self._page_target = created
        self._last_url = str(created.get('url') or url)
        deadline = monotonic() + 8.0
        while monotonic() < deadline:
            pages = [item for item in self._http_targets(self._port) if item.get('type') == 'page']
            chosen = next((item for item in pages if item.get('id') == created.get('id')), None)
            if chosen is not None:
                self._page_target = chosen
                self._last_url = str(chosen.get('url') or self._last_url)
                if trusted_document(self._last_url):
                    break
            time.sleep(0.2)
        if old_id and old_id != created.get('id'):
            try:
                self._http_json(self._port, f'/json/close/{old_id}', 'GET')
            except Exception:
                pass
        return {'frameId': ''}

    def navigate(self, url, *, wait_until=None, timeout=30.0):
        if not (url.startswith(('about:', 'data:')) or trusted_document(url)):
            self._redirect_escape = True
            raise BrowserError('ERR_FAILED')
        if self._lazy and self._conn is None and trusted_document(url):
            return self._open_url_without_cdp(url)
        self._last_document_status = None
        self._last_document_url = ''
        try:
            result = self._call('Page.navigate', {'url': url}, timeout=min(timeout, 30.0))
        except BrowserError as error:
            raise BrowserError('ERR_FAILED') from error
        if result.get('errorText'):
            raise BrowserError('ERR_FAILED')
        if url.startswith(('about:', 'data:')):
            self._last_url = url
            return result
        # Do not enable the CDP Network domain: BOSS detects that session and
        # calls history.back() after a few seconds. Page.navigate already returns
        # after commit; route/fixture response status is finalized by a short
        # event pump without exposing the Network domain.
        deadline = monotonic() + (1.0 if (self._page_routes or self.fixture_html is not None) else 0.25)
        while monotonic() < deadline:
            self._conn.pump(0.05)
            if self._last_document_status is not None:
                break
            if self.current_url() not in ('about:blank', self._status_url or ''):
                if not self._page_routes and self.fixture_html is None:
                    break
        return result

    def _open_boss_entry(self, url, *, timeout=ENTRY_TIMEOUT, wait_until='commit'):
        if self.page_state() not in ('page_blank', 'trusted', 'page_waiting', 'page_retry'):
            self.trusted_page()
        try:
            self.navigate(url, wait_until=wait_until, timeout=timeout)
        except BrowserError:
            if self.page_state() in ('page_untrusted', 'browser_closed'):
                self.trusted_page()
            raise AgentError('BOSS_LOGIN_NAVIGATION_FAILED') from None
        if self.page_state() in ('page_untrusted', 'browser_closed'):
            self.trusted_page()
        status = self._last_document_status
        if isinstance(status, int) and status >= 500:
            raise AgentError('BOSS_LOGIN_UPSTREAM_UNAVAILABLE')
        if isinstance(status, int) and status >= 400:
            if self._is_blank():
                self._show_status('BOSS_LOGIN_HTTP_REJECTED')
            raise AgentError('BOSS_LOGIN_HTTP_REJECTED')

    def open_login_entry(self, *, recruiter=True, timeout=ENTRY_TIMEOUT, stable_for=ENTRY_STABLE_FOR):
        self._entry_url = RECRUITER_URL if recruiter else LOGIN_URL
        if self._lazy and self._conn is None:
            current = self.current_url()
            if (not trusted_document(current)
                    or (current in (LOGIN_URL, RECRUITER_URL) and current != self._entry_url)):
                self._open_url_without_cdp(self._entry_url)
                current = self.current_url()
            if not trusted_document(current):
                raise AgentError('BOSS_LOGIN_NAVIGATION_FAILED')
            path = urlsplit(current).path.rstrip('/')
            return 'authenticated' if path != '/web/user' else 'login_controls_ready'
        deadline = monotonic() + timeout
        self._entry_in_progress = True
        self._returned_to_status = False
        try:
            current = self.current_url()
            switch_entry = current in (LOGIN_URL, RECRUITER_URL) and current != self._entry_url
            if self.page_state() != 'trusted' or switch_entry:
                self._open_boss_entry(self._entry_url, timeout=timeout, wait_until='commit')
            return self.wait_for_login_entry(timeout=max(0, deadline - monotonic()), stable_for=stable_for)
        except AgentError as error:
            if self.page_state() in ('page_blank', 'page_waiting', 'page_retry'):
                self._show_status(error.code)
            raise
        finally:
            self._entry_in_progress = False

    def open_login(self):
        self._open_boss_entry(LOGIN_URL)

    def open_recruiter(self):
        self._open_boss_entry(RECRUITER_URL)

    def _job_docs_ready(self):
        try:
            result = self.evaluate(r'''() => {
              const docs=[document];
              for (let i=0;i<docs.length;i++) for (const f of docs[i].querySelectorAll('iframe'))
                try { if (f.contentDocument) docs.push(f.contentDocument); } catch(_) {}
              return docs.some(d => { try { return new URL(d.location.href).pathname.replace(/\/$/,'') === '/web/chat/job/list'; } catch(_) { return false; } });
            }''')
            return result is True
        except BrowserError:
            return False

    def open_job_management(self, *, timeout=15):
        if self._job_docs_ready():
            return
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            self.trusted_page()
            if self._job_docs_ready():
                return
            by_href = self._page.locator(f'.menu-list a[href*="{JOB_LIST_PATH}"]:visible')
            count = by_href.count()
            candidates = by_href if count else None
            if candidates is None:
                found = []
                for role in ('link', 'button', 'menuitem'):
                    locator = self._page.get_by_role(role, name='职位管理', exact=True).locator('visible=true')
                    if locator.count():
                        found.append(locator)
                total = sum(locator.count() for locator in found)
                if total > 1:
                    raise AgentError('BOSS_JOB_MANAGEMENT_MENU_NOT_UNIQUE')
                if total == 1:
                    candidates = next(locator for locator in found if locator.count())
            if candidates is not None:
                try:
                    candidates.first.click(timeout=min(5000, max(1, (deadline - monotonic()) * 1000)))
                except Exception:
                    self.trusted_page()
                    if self._job_docs_ready():
                        return
                    raise AgentError('BOSS_JOB_MANAGEMENT_MENU_CLICK_FAILED') from None
                break
            self.sleep(0.1)
        else:
            self.trusted_page()
            raise AgentError('BOSS_JOB_MANAGEMENT_MENU_NOT_FOUND')
        while monotonic() < deadline:
            self.trusted_page()
            if self._job_docs_ready():
                return
            self.sleep(0.15)
        raise AgentError('BOSS_JOB_MANAGEMENT_NAVIGATION_TIMEOUT')

    def _job_page_snapshots(self):
        try:
            snapshots = self.evaluate(JOB_ROWS_ALL)
        except BrowserError:
            return []
        return snapshots if isinstance(snapshots, list) else []

    def read_job_rows(self, *, timeout=16):
        deadline = monotonic() + timeout
        while True:
            self.trusted_page()
            snapshots = self._job_page_snapshots()
            if not snapshots and not self._job_docs_ready():
                raise AgentError('BOSS_JOB_MANAGEMENT_PAGE_REQUIRED')
            ready = [item for item in snapshots if item.get('ready')]
            if len(snapshots) > 1:
                raise AgentError('BOSS_JOB_LIST_NOT_UNIQUE')
            if ready:
                item = ready[0]
                frame_url = str(item.get('frameUrl', '') or '')
                url = urlsplit(frame_url)._replace(query='', fragment='').geturl()
                return {'url': url, **item}
            if monotonic() >= deadline:
                raise AgentError('BOSS_JOB_LIST_NOT_READY')
            self.sleep(0.25)

    def read_job_rows_stable(self, *, timeout=16, stable_for=.75):
        deadline = monotonic() + timeout
        previous = stable_since = None
        while True:
            try:
                current = self.read_job_rows(timeout=0)
            except AgentError as error:
                if error.code != 'BOSS_JOB_LIST_NOT_READY':
                    raise
                current = None
            now = monotonic()
            signature = (self.current_url(), current) if current is not None else None
            if signature != previous:
                stable_since, previous = now, signature
            if current is not None and now - stable_since >= stable_for:
                return current
            remaining = deadline - now
            if remaining <= 0:
                raise AgentError('BOSS_JOB_LIST_NOT_STABLE' if current is not None else 'BOSS_JOB_LIST_NOT_READY')
            self.sleep(min(0.25, remaining))

    def _login_page(self):
        page = self.trusted_page()
        path = urlsplit(self.current_url()).path.rstrip('/')
        try:
            allowed = path == '/web/user' and self.evaluate(LOGIN_PATH, [LOGIN_REGION, BLOCKED_TARGET]) is True
        except Exception:
            allowed = False
        if not allowed:
            raise AgentError('DESKTOP_LOGIN_INPUT_FORBIDDEN')
        return page

    def _login_feedback(self):
        if self.purpose is not Purpose.LOGIN:
            raise AgentError('DESKTOP_SESSION_PURPOSE_INVALID')
        from ..sms_login import BossSmsLogin
        feedback = BossSmsLogin(self.login_surface()).guided({'kind': 'verify_login'})
        self.trusted_page()
        return feedback

    def wait_for_login_entry(self, *, timeout=15, stable_for=6):
        deadline = monotonic() + timeout
        stable_since = candidate = None
        while True:
            state = self.page_state()
            if state in ('page_untrusted', 'browser_closed'):
                self.trusted_page()
            observed = None
            if state == 'trusted':
                try:
                    feedback = self._login_feedback()
                    if feedback['loginVerified']:
                        observed = 'authenticated'
                    elif feedback['loginFeedback']['state'] == 'needs_attention':
                        observed = 'needs_attention'
                    elif self._login_page().evaluate(LOGIN_CONTROLS, LOGIN_REGION):
                        observed = 'login_controls_ready'
                except AgentError as error:
                    if error.code not in ('DESKTOP_LOGIN_INPUT_FORBIDDEN', 'BOSS_PAGE_BLANK',
                                          'BOSS_PAGE_NOT_READY', 'DESKTOP_LOGIN_NOT_VERIFIED'):
                        raise
                except BrowserError:
                    pass
            now = monotonic()
            if self._entry_in_progress and self._returned_to_status:
                raise AgentError('BOSS_LOGIN_ENTRY_NOT_READY')
            key = (observed, self.current_url() if observed else None)
            if observed is None or key != candidate:
                stable_since, candidate = now, key
            if observed is not None and now - stable_since >= stable_for:
                return observed
            if now >= deadline:
                raise AgentError('BOSS_LOGIN_ENTRY_NOT_READY')
            self.sleep(0.2)

    @contextmanager
    def operation(self, purpose):
        self.trusted_page()
        if not self.persistent or self.operation_active:
            raise AgentError('BOSS_ACCOUNT_OPERATION_BUSY')
        was_lazy = self._lazy and self._conn is None
        if was_lazy:
            self._ensure_page_connection()
        self.purpose = Purpose(purpose)
        self.operation_active = True
        try:
            yield self
        finally:
            self.purpose = Purpose.LOGIN
            self.operation_active = False
            if was_lazy:
                self._drop_page_connection()

    def is_alive(self):
        if self.closed or self.interrupted or self.shutdown_started:
            return False
        if self._process.poll() is not None:
            return False
        return self._conn is None or not self._conn._closed

    def wait_for_input(self):
        if not self.is_alive():
            return False
        # Read only browser-level Storage cookies. Keeping this snapshot current
        # means closing the ordinary Chrome window cannot lose session-only
        # platform cookies before the worker has a chance to shut down.
        if self.persistent and self.purpose is Purpose.LOGIN:
            self._save_session_cookies()
        self.sleep(0.25)
        if not self.is_alive():
            return False
        if self.persistent and self.purpose is Purpose.LOGIN:
            self._save_session_cookies()
            if not self._entry_in_progress:
                self._maintain_visible_page()
        return self.is_alive()

    def _maintain_visible_page(self):
        if self.page_state() == 'page_waiting' and self._returned_to_status:
            try:
                self._show_status('BOSS_LOGIN_ENTRY_NOT_READY')
            except AgentError:
                pass
            return
        if self.page_state() != 'page_blank':
            self._blank_since = None
            return
        now = monotonic()
        if self._blank_since is None:
            self._blank_since = now
        elif now - self._blank_since >= BLANK_GRACE:
            self._blank_since = None
            try:
                self._show_status('BOSS_PAGE_BLANK')
            except AgentError:
                pass

    def capture(self):
        was_lazy = self._lazy and self._conn is None
        if was_lazy:
            self._ensure_page_connection()
        try:
            page = self._login_page()
            url = self.current_url()
            style_id = '__boss_capture_style'
            css = (f"* {{ visibility: hidden !important; }} "
                   f":is({LOGIN_REGION}), :is({LOGIN_REGION}) * {{ visibility: revert !important; }} "
                   f"iframe, :is({LOGIN_REGION}) iframe {{ visibility: hidden !important; }}")
            try:
                self.evaluate('''([id, css]) => { let s=document.getElementById(id); if(s) s.remove();
                  s=document.createElement('style'); s.id=id; s.textContent=css; document.documentElement.appendChild(s); return true; }''', [style_id, css])
                result = self._call('Page.captureScreenshot', {'format': 'jpeg', 'quality': 65, 'captureBeyondViewport': False})
                image = base64.b64decode(result['data'])
            finally:
                try:
                    self.evaluate('''id => { document.getElementById(id)?.remove(); return true; }''', style_id)
                except Exception:
                    pass
            if self.current_url() != url:
                raise AgentError('BOSS_PAGE_UNTRUSTED')
            if not isinstance(image, bytes) or not image.startswith(b'\xff\xd8') or not image.endswith(b'\xff\xd9'):
                raise AgentError('DESKTOP_FRAME_INVALID')
            return image, WIDTH, HEIGHT
        finally:
            if was_lazy:
                self._drop_page_connection()
    def node_allowed(self, key, nonce, node_id, operation):
        self._ensure_helper()
        purpose = self.purpose.value
        if purpose == Purpose.LOGIN.value:
            if not self._login_page_path_ok():
                return False
            return self.evaluate(
                '''([key,nonce,id,region,blocked,op]) => {
                  const state=window[key]; if(!state || state.nonce!==nonce) return false;
                  const el=state.refs.get(id)?.deref(); if(!el || !el.isConnected) return false;
                  const allowed=(element,[region,blocked,editable])=>{
                    if(!element?.isConnected || !element.closest(region) || element.closest(blocked) ||
                       !element.getClientRects().length || getComputedStyle(element).visibility!=='visible') return false;
                    if(editable) return element.matches('input:not([type=password]),textarea,[contenteditable=true]') &&
                      !element.readOnly && !element.disabled;
                    return true;
                  };
                  return allowed(el,[region,blocked,op === 'fill' || op === 'focus']) === true;
                }''', [key, nonce, node_id, LOGIN_REGION, BLOCKED_TARGET, operation]) is True
        if purpose == Purpose.INSPECTION.value:
            return self.evaluate(
                '''([key,nonce,id,operation,blocked]) => {
                  const state=window[key]; if(!state || state.nonce!==nonce) return false;
                  const el=state.refs.get(id)?.deref(); if(!el || !el.isConnected || el.closest(blocked) ||
                     !el.getClientRects().length || getComputedStyle(el).visibility!=='visible') return false;
                  if(operation==='click') return (el.innerText||'').trim()==='职位管理' && el.matches('a,[role=link]');
                  return el.matches('input,textarea') && !el.disabled && !el.readOnly &&
                    [el.placeholder,el.getAttribute('aria-label')].includes('搜索职位名称');
                }''', [key, nonce, node_id, operation, BLOCKED_TARGET]) is True
        return False

    def _login_page_path_ok(self):
        try:
            return urlsplit(self.current_url()).path.rstrip('/') == '/web/user' and self.evaluate(
                LOGIN_PATH, [LOGIN_REGION, BLOCKED_TARGET]) is True
        except Exception:
            return False

    @staticmethod
    def _node_element_js(body):
        return f'''([key,nonce,id,value]) => {{
          const state=window[key]; if(!state || state.nonce!==nonce) return null;
          const el=state.refs.get(id)?.deref(); if(!el || !el.isConnected) return null;
          {body}
        }}'''

    def node_fill(self, key, nonce, node_id, value):
        self._ensure_helper()
        body = '''el.scrollIntoView({block:'center',inline:'center',behavior:'instant'}); el.focus();
          if (el.matches('input,textarea')) {
            const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto,'value')?.set;
            if (setter) setter.call(el,String(value)); else el.value=String(value);
            el.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:String(value)}));
            el.dispatchEvent(new Event('change',{bubbles:true}));
            return true;
          }
          if (el.matches('[contenteditable=true]')) { el.textContent=String(value); el.dispatchEvent(new InputEvent('input',{bubbles:true})); return true; }
          return false;'''
        return self.evaluate(self._node_element_js(body), [key, nonce, node_id, str(value)]) is True

    def node_focus(self, key, nonce, node_id):
        body = "el.scrollIntoView({block:'center'}); el.focus(); return true;"
        return self.evaluate(self._node_element_js(body), [key, nonce, node_id]) is True

    def node_click(self, key, nonce, node_id):
        self._ensure_helper()
        body = '''el.scrollIntoView({block:'center',inline:'center',behavior:'instant'});
          const r=window.__bossCdp.viewportRect(el); const hit=window.__bossCdp.deepHit(r.x,r.y);
          if(!hit || !(hit===el || el.contains(hit))) return {ok:false};
          return {ok:true,x:Math.round(r.x),y:Math.round(r.y)};'''
        info = self.evaluate(self._node_element_js(body), [key, nonce, node_id])
        if not isinstance(info, dict) or not info.get('ok'):
            return False
        self.mouse_click(int(info['x']), int(info['y']))
        return True

    def mouse_move(self, x, y):
        self._call('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y})

    def mouse_click(self, x, y):
        self._call('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y})
        self._call('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': x, 'y': y,
                                                'button': 'left', 'buttons': 1, 'clickCount': 1})
        self._call('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': x, 'y': y,
                                                'button': 'left', 'buttons': 0, 'clickCount': 1})

    def key_press(self, key):
        mapping = {
            'Tab': ('Tab', 'Tab', 9, ''),
            'Enter': ('Enter', 'Enter', 13, '\r'),
            'Backspace': ('Backspace', 'Backspace', 8, ''),
            'Escape': ('Escape', 'Escape', 27, ''),
        }
        if key not in mapping:
            raise AgentError('DESKTOP_ACTION_UNSUPPORTED')
        key_name, code, vk, text = mapping[key]
        down = {'type': 'keyDown', 'key': key_name, 'code': code,
                'windowsVirtualKeyCode': vk, 'nativeVirtualKeyCode': vk}
        if text:
            down['text'] = text
        self._call('Input.dispatchKeyEvent', down)
        self._call('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': key_name, 'code': code,
                                              'windowsVirtualKeyCode': vk, 'nativeVirtualKeyCode': vk})

    def login_input_allowed(self, action):
        self._login_page()
        kind = action['kind']
        if kind == 'refresh' or (kind == 'pointer' and action['phase'] == 'cancel'):
            return True
        if kind in ('text', 'key'):
            if kind == 'key' and action['key'] in ('Tab', 'Escape'):
                return True
            return self.evaluate('''([region,blocked,editable]) => {
              const el=document.activeElement;
              const allowed=(element,[region,blocked,editable])=>{
                if(!element?.isConnected || !element.closest(region) || element.closest(blocked) ||
                   !element.getClientRects().length || getComputedStyle(element).visibility!=='visible') return false;
                if(editable) return element.matches('input:not([type=password]),textarea,[contenteditable=true]') &&
                  !element.readOnly && !element.disabled;
                return true;
              };
              return allowed(el,[region,blocked,editable]) === true;
            }''', [LOGIN_REGION, BLOCKED_TARGET, kind == 'text']) is True
        if kind in ('click', 'drag', 'pointer'):
            points = action.get('points', [action])
            for point in points:
                allowed = self.evaluate('''([x,y,region,blocked]) => {
                  const el=document.elementFromPoint(x,y);
                  const allowed=(element,[region,blocked])=>{
                    if(!element?.isConnected || !element.closest(region) || element.closest(blocked) ||
                       !element.getClientRects().length || getComputedStyle(element).visibility!=='visible') return false;
                    return true;
                  };
                  return allowed(el,[region,blocked]) === true;
                }''', [point['x'], point['y'], LOGIN_REGION, BLOCKED_TARGET])
                if allowed is not True:
                    return False
            return True
        return False

    def act(self, action, permitted):
        kind = action['kind']
        if kind == 'pointer' and action['phase'] == 'cancel':
            self._call('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': 0, 'y': 0,
                                                    'button': 'left', 'buttons': 0, 'clickCount': 1})
            return
        if not permitted() or not self.login_input_allowed(action):
            raise AgentError('DESKTOP_LOGIN_INPUT_FORBIDDEN')
        if kind == 'click':
            self.mouse_click(int(action['x']), int(action['y']))
        elif kind == 'key':
            self.key_press(action['key'])
        elif kind == 'text':
            self._call('Input.insertText', {'text': action['text']})
        elif kind == 'refresh':
            self._call('Page.reload')
        elif kind == 'pointer':
            event = {'down': 'mousePressed', 'move': 'mouseMoved', 'up': 'mouseReleased'}[action['phase']]
            params = {'type': event, 'x': int(action['x']), 'y': int(action['y'])}
            if event == 'mousePressed':
                params.update(button='left', buttons=1, clickCount=1)
            elif event == 'mouseReleased':
                params.update(button='left', buttons=0, clickCount=1)
            self._call('Input.dispatchMouseEvent', params)
        elif kind == 'drag':
            points = action['points']
            start = points[0]
            self._call('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': int(start['x']), 'y': int(start['y'])})
            self._call('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': int(start['x']), 'y': int(start['y']),
                                                    'button': 'left', 'buttons': 1, 'clickCount': 1})
            try:
                for point in points[1:]:
                    if not permitted() or not self.login_input_allowed({'kind': 'click', **point}):
                        raise AgentError('DESKTOP_LOGIN_INPUT_FORBIDDEN')
                    self._call('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': int(point['x']), 'y': int(point['y'])})
            finally:
                self._call('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': int(points[-1]['x']),
                                                        'y': int(points[-1]['y']), 'button': 'left',
                                                        'buttons': 0, 'clickCount': 1})

    def paste_text(self, text, permitted):
        if not permitted() or self.purpose is not Purpose.LOGIN or not self.login_input_allowed({'kind': 'text'}):
            raise AgentError('DESKTOP_LOGIN_INPUT_FORBIDDEN')
        self._call('Input.insertText', {'text': text})

    def _surface_for(self, purpose):
        if self.purpose is not purpose:
            raise AgentError('DESKTOP_SESSION_PURPOSE_INVALID')
        self.trusted_page()
        return self.surface

    def login_surface(self):
        return self._surface_for(Purpose.LOGIN)

    def inspection_surface(self):
        return self._surface_for(Purpose.INSPECTION)

    def publication_context(self):
        if self.purpose is not Purpose.PUBLICATION:
            raise AgentError('DESKTOP_SESSION_PURPOSE_INVALID')
        self.trusted_page()
        return self.context

    def publication_permitted(self):
        self.trusted_page()
        return True

    def verify_login(self):
        was_lazy = self._lazy and self._conn is None
        if was_lazy:
            try:
                cookies = self._browser_cookies_result().get('cookies', [])
            except Exception:
                cookies = []
            if not any(cookie.get('name') == 'wt2' and 'zhipin' in str(cookie.get('domain', ''))
                       for cookie in cookies if isinstance(cookie, dict)):
                raise AgentError('DESKTOP_LOGIN_NOT_VERIFIED')
            self._ensure_page_connection()
        try:
            feedback = self._login_feedback()
            if feedback.get('loginVerified') is not True:
                raise AgentError('DESKTOP_LOGIN_NOT_VERIFIED')
            return feedback
        finally:
            if was_lazy:
                self._drop_page_connection()

    def new_page(self):
        created = self._http_json(self._port, '/json/new?about:blank', 'PUT')
        self._popup_seen = True
        return created

    def set_document_content(self, html):
        self._check_owner()
        if self._main_frame_id is None:
            tree = self._call('Page.getFrameTree')
            self._main_frame_id = tree['frameTree']['frame']['id']
        self._call('Page.setDocumentContent', {'frameId': self._main_frame_id, 'html': html})

    def context_closed(self):
        self._popup_seen = True
        self.interrupted = True
        try:
            self._close_browser_gracefully()
        except Exception:
            pass

    def _close_browser_gracefully(self):
        self.shutdown_started = True
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass
        self._conn = None
        if self._process.poll() is None:
            browser = None
            close_browser = False
            try:
                if self._browser_conn is not None:
                    browser = self._browser_conn
                elif self._browser_ws:
                    browser = CdpConnection(self._browser_ws, open_timeout=1.0)
                    close_browser = True
                if browser is not None:
                    browser.call('Browser.close', timeout=2)
            except Exception:
                pass
            finally:
                if browser is not None and close_browser:
                    browser.close()
                self._browser_conn = None
        if self._process.poll() is None:
            try:
                self._process.wait(timeout=5)
            except Exception:
                self._terminate_process_tree(self._process)

    def close(self):
        self._check_owner()
        if self.closed:
            return True
        normal = self.is_alive() and bool(self.profile_processes(self.profile))
        alive = self.page_state() == 'trusted' and bool(self.profile_processes(self.profile))
        self.profile_ready = False
        if not self.shutdown_started:
            if normal:
                self._save_session_cookies(force=True)
            self._close_browser_gracefully()
            self.graceful = alive
            self.normal_exit = normal
        if self.profile_processes(self.profile):
            self.graceful = False
            self.normal_exit = False
            return False
        self.closed = True
        self.profile_ready = self.graceful
        return True

    def cleanup(self):
        self._check_owner()
        if not self.closed or self.profile_processes(self.profile):
            raise AgentError('BOSS_BROWSER_TERMINATION_UNCONFIRMED')
        if not self.persistent:
            self._remove_created_profile(self.profile)