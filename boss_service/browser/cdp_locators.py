"""Small DOM locator facade over CDP for the existing BOSS form rules."""
from __future__ import annotations

import re
import time
from typing import Any

from .cdp import BrowserError


HELPER_JS = r'''(() => {
  if (window.__bossCdp?.version === 1) return true;
  const api = {
    version: 1,
    norm(value) { return String(value ?? '').replace(/\s+/g, ' ').trim(); },
    docs() {
      const out = [document];
      for (let i = 0; i < out.length; i++) {
        for (const frame of out[i].querySelectorAll('iframe')) {
          try { if (frame.contentDocument) out.push(frame.contentDocument); } catch (_) {}
        }
      }
      return out;
    },
    all() {
      const out = [];
      for (const doc of this.docs()) if (doc.documentElement) out.push(doc.documentElement, ...doc.querySelectorAll('*'));
      return out;
    },
    visible(el) {
      if (!el || !el.isConnected || !el.getClientRects().length) return false;
      const style = getComputedStyle(el);
      return style.visibility !== 'hidden' && style.display !== 'none';
    },
    textMatch(el, step) {
      const text = this.norm(el.innerText ?? el.textContent ?? '');
      if (step.exact) return text === this.norm(step.value);
      if (step.regex) return new RegExp(step.regex, step.flags || '').test(text);
      return text.includes(this.norm(step.value));
    },
    resolve(steps) {
      let current = null;
      for (const step of steps || []) {
        if (step.type === 'css') {
          if (step.value === 'visible=true') {
            current = (current === null ? this.all() : current).filter(el => this.visible(el));
            continue;
          }
          const hadVisible = step.value.includes(':visible');
          const selectors = step.value.split(',').map(part => part.replace(/:visible/g, '').trim()).filter(Boolean);
          const roots = current === null ? this.docs() : current;
          const next = [];
          for (const root of roots) {
            for (const selector of selectors) {
              try {
                const found = root.querySelectorAll ? root.querySelectorAll(selector) : [];
                for (const el of found) {
                  if (current !== null && !current.some(parent => parent !== el && parent.contains(el))) continue;
                  next.push(el);
                }
              } catch (_) {}
            }
          }
          current = [...new Set(next)];
          if (hadVisible) current = current.filter(el => this.visible(el));
        } else if (step.type === 'text') {
          const roots = current === null ? this.all() : current;
          const candidates = [];
          for (const root of roots) {
            if (current === null) candidates.push(root);
            if (root.querySelectorAll) candidates.push(...root.querySelectorAll('*'));
          }
          let matched = [...new Set(candidates.filter(el => this.textMatch(el, step)))];
          matched = matched.filter(el => !matched.some(other => other !== el && el.contains(other)));
          current = matched;
        } else if (step.type === 'filter_text') {
          const roots = current === null ? this.all() : current;
          const regex = new RegExp(step.pattern, step.flags || '');
          current = roots.filter(el => regex.test(this.norm(el.innerText ?? el.textContent ?? '')));
        } else if (step.type === 'nth') {
          current = current === null ? [] : (current[step.index] ? [current[step.index]] : []);
        }
      }
      return current === null ? this.all() : current;
    },
    unique(steps, visibleOnly = false) {
      let elements = this.resolve(steps);
      if (visibleOnly) elements = elements.filter(el => this.visible(el));
      if (elements.length !== 1) throw new Error('locator is not unique: ' + elements.length);
      return elements[0];
    },
    viewportRect(el) {
      let rect = el.getBoundingClientRect();
      let win = el.ownerDocument?.defaultView;
      let left = rect.left, top = rect.top, width = rect.width, height = rect.height;
      while (win && win !== window) {
        let frame = null;
        try { frame = win.frameElement; } catch (_) { break; }
        if (!frame) break;
        const fr = frame.getBoundingClientRect();
        left += fr.left; top += fr.top;
        win = win.parent;
      }
      return {left, top, width, height, x: left + width / 2, y: top + height / 2};
    },
    deepHit(x, y) {
      let doc = document, ox = 0, oy = 0;
      for (let i = 0; i < 12; i++) {
        const hit = doc.elementFromPoint(x - ox, y - oy);
        if (!hit) return null;
        if (hit.tagName === 'IFRAME') {
          try {
            const r = hit.getBoundingClientRect();
            const inner = hit.contentDocument;
            if (inner) { doc = inner; ox += r.left; oy += r.top; continue; }
          } catch (_) {}
        }
        return hit;
      }
      return null;
    },
    clickInfo(steps, requireEnabled) {
      const el = this.unique(steps, true);
      if (requireEnabled && (el.disabled || el.getAttribute('aria-disabled') === 'true')) return {ok: false, reason: 'disabled'};
      el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
      const r = this.viewportRect(el);
      const hit = this.deepHit(r.x, r.y);
      if (!hit || !(hit === el || el.contains(hit))) return {ok: false, reason: 'covered'};
      return {ok: true, x: Math.round(r.x), y: Math.round(r.y), width: r.width, height: r.height};
    },
    fill(steps, value) {
      const el = this.unique(steps, true);
      if (el.disabled || el.readOnly || el.getAttribute('aria-disabled') === 'true') return false;
      el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
      el.focus();
      if (el.matches('input,textarea')) {
        const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
        if (setter) setter.call(el, String(value)); else el.value = String(value);
        el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: String(value)}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
      } else if (el.matches('[contenteditable=true]')) {
        el.textContent = String(value);
        el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: String(value)}));
      } else return false;
      return true;
    },
    focus(steps) {
      const el = this.unique(steps, true);
      el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
      el.focus();
      return document.activeElement === el || el.ownerDocument.activeElement === el;
    },
    stats(steps) {
      const elements = this.resolve(steps);
      const el = elements[0];
      if (!el) return {count: 0};
      const r = this.viewportRect(el);
      return {
        count: elements.length,
        visible: this.visible(el),
        enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
        checked: !!(el.checked || el.getAttribute('aria-checked') === 'true'),
        text: String(el.innerText ?? el.textContent ?? ''),
        value: el.matches?.('input,textarea,select') ? String(el.value ?? '') : null,
        rect: {x: r.left, y: r.top, width: r.width, height: r.height},
      };
    },
    invoke(steps, source, arg) {
      const el = this.unique(steps, false);
      const fn = (0, eval)('(' + source + ')');
      return fn(el, arg);
    },
  };
  window.__bossCdp = api;
  return true;
})()'''


class CdpPage:
    """CDP page facade used by the existing form and session rules."""

    def __init__(self, runner):
        self.runner = runner
        self.main_frame = CdpFrame(self, [])

    @property
    def context(self):
        return self.runner.context

    @property
    def url(self) -> str:
        return self.runner.current_url()

    @property
    def frames(self):
        return [self.main_frame]

    def is_closed(self) -> bool:
        return not self.runner.is_alive()

    def locator(self, selector: str) -> "CdpLocator":
        return CdpLocator(self, [{'type': 'css', 'value': selector}])

    def get_by_text(self, text, *, exact: bool = False) -> "CdpLocator":
        if isinstance(text, re.Pattern):
            step = {'type': 'text', 'value': '', 'regex': text.pattern,
                    'flags': _regex_flags(text), 'exact': exact}
        else:
            step = {'type': 'text', 'value': str(text), 'regex': '', 'flags': '', 'exact': exact}
        return CdpLocator(self, [step])

    def get_by_role(self, role: str, name: str | None = None, *, exact: bool = False) -> "CdpLocator":
        selectors = {
            'link': 'a,[role=link]',
            'button': 'button,[role=button]',
            'heading': 'h1,h2,h3,h4,h5,h6,[role=heading]',
            'menuitem': '[role=menuitem]',
            'tab': '[role=tab]',
            'checkbox': 'input[type=checkbox],[role=checkbox]',
            'textbox': 'input,textarea,[role=textbox]',
        }
        selector = selectors.get(role, f'[role={role}]')
        ops = [{'type': 'css', 'value': selector}]
        if name is not None:
            pattern = r'^\s*' + re.escape(name) + r'\s*$' if exact else re.escape(name)
            ops.append({'type': 'filter_text', 'pattern': pattern, 'flags': ''})
        return CdpLocator(self, ops)

    def get_by_placeholder(self, placeholder: str, *, exact: bool = False) -> "CdpLocator":
        escaped = re.escape(placeholder)
        op = '=' if exact else '*='
        return CdpLocator(self, [{'type': 'css', 'value': f'input[placeholder{op}"{placeholder}"],textarea[placeholder{op}"{placeholder}"],input[aria-label{op}"{placeholder}"],textarea[aria-label{op}"{placeholder}"]'}])

    def route(self, pattern, handler) -> None:
        self.runner.add_route(pattern, handler)

    def goto(self, url: str, *, wait_until: str | None = None, timeout: float | None = None):
        return self.runner.navigate(url, wait_until=wait_until, timeout=(timeout or 30000) / 1000.0)

    def set_content(self, html: str, *, wait_until: str | None = None) -> None:
        self.runner.set_document_content(html)

    def evaluate(self, expression: str, arg: Any = None):
        return self.runner.evaluate(expression, arg)

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.runner.sleep(milliseconds / 1000.0)


class CdpFrame:
    def __init__(self, page: CdpPage, ops: list[dict[str, Any]]):
        self.page = page
        self.ops = list(ops)

    @property
    def url(self) -> str:
        return self.page.url

    def locator(self, selector: str) -> "CdpLocator":
        return CdpLocator(self.page, [*self.ops, {'type': 'css', 'value': selector}])

    def get_by_text(self, text, *, exact: bool = False) -> "CdpLocator":
        base = self.page.get_by_text(text, exact=exact)
        return CdpLocator(self.page, [*self.ops, *base.ops])


class CdpLocator:
    def __init__(self, page: CdpPage, ops: list[dict[str, Any]]):
        self.page = page
        self.ops = list(ops)

    def locator(self, selector: str) -> "CdpLocator":
        return CdpLocator(self.page, [*self.ops, {'type': 'css', 'value': selector}])

    def get_by_text(self, text, *, exact: bool = False) -> "CdpLocator":
        base = self.page.get_by_text(text, exact=exact)
        return CdpLocator(self.page, [*self.ops, *base.ops])

    def filter(self, *, has_text: re.Pattern | str) -> "CdpLocator":
        if isinstance(has_text, re.Pattern):
            step = {'type': 'filter_text', 'pattern': has_text.pattern, 'flags': _regex_flags(has_text)}
        else:
            step = {'type': 'filter_text', 'pattern': re.escape(str(has_text)), 'flags': ''}
        return CdpLocator(self.page, [*self.ops, step])

    @property
    def first(self) -> "CdpLocator":
        return self.nth(0)

    def nth(self, index: int) -> "CdpLocator":
        return CdpLocator(self.page, [*self.ops, {'type': 'nth', 'index': index}])

    def _eval_helper(self, method: str, *args):
        return self.page.runner.evaluate_helper(method, args)

    def count(self) -> int:
        return int(self._eval_helper('stats', self.ops).get('count', 0))

    def all(self) -> list["CdpLocator"]:
        return [self.nth(index) for index in range(self.count())]

    def inner_text(self) -> str:
        return str(self._eval_helper('stats', self.ops).get('text', ''))

    def all_inner_texts(self) -> list[str]:
        return [locator.inner_text() for locator in self.all()]

    def get_attribute(self, name: str) -> str | None:
        self.page.runner._ensure_helper()
        return self.page.runner.evaluate(
            '''([steps, name]) => { const el = window.__bossCdp?.resolve(steps)?.[0]; return el ? el.getAttribute(name) : null; }''',
            [self.ops, name],
        )

    def is_visible(self) -> bool:
        return bool(self._eval_helper('stats', self.ops).get('visible', False))

    def is_enabled(self) -> bool:
        return bool(self._eval_helper('stats', self.ops).get('enabled', False))

    def is_checked(self) -> bool:
        return bool(self._eval_helper('stats', self.ops).get('checked', False))

    def input_value(self, *, timeout: float = 5.0) -> str:
        return str(self._eval_helper('stats', self.ops).get('value') or '')

    def bounding_box(self):
        stats = self._eval_helper('stats', self.ops)
        if not stats.get('count') or not stats.get('rect'):
            return None
        rect = stats['rect']
        return {'x': rect['x'], 'y': rect['y'], 'width': rect['width'], 'height': rect['height']}

    def wait_for(self, *, state: str = 'visible', timeout: int = 5000) -> None:
        deadline = time.monotonic() + max(0.0, timeout / 1000.0)
        while True:
            stats = self._eval_helper('stats', self.ops)
            count = int(stats.get('count', 0))
            if state == 'attached' and count:
                return
            if state == 'hidden' and (not count or not stats.get('visible')):
                return
            if state == 'visible' and count and stats.get('visible'):
                return
            if time.monotonic() >= deadline:
                raise BrowserError('LOCATOR_WAIT_TIMEOUT')
            self.page.runner.sleep(0.1)

    def click(self, *, timeout: int = 5000, trial: bool = False, no_wait_after: bool = False) -> None:
        deadline = time.monotonic() + max(0.0, timeout / 1000.0)
        previous = None
        while True:
            info = self._eval_helper('clickInfo', self.ops, True)
            if info.get('ok'):
                current = (info.get('x'), info.get('y'), info.get('width'), info.get('height'))
                if trial:
                    return
                if current == previous:
                    self.page.runner.mouse_click(current[0], current[1])
                    return
                previous = current
            if time.monotonic() >= deadline:
                raise BrowserError('LOCATOR_CLICK_FAILED')
            self.page.runner.sleep(0.05)

    def hover(self, *, timeout: int = 5000) -> None:
        info = self._eval_helper('clickInfo', self.ops, False)
        if not info.get('ok'):
            raise BrowserError('LOCATOR_HOVER_FAILED')
        self.page.runner.mouse_move(int(info['x']), int(info['y']))

    def fill(self, value: str, *, timeout: int = 5000) -> None:
        deadline = time.monotonic() + max(0.0, timeout / 1000.0)
        while True:
            if self._eval_helper('fill', self.ops, str(value)):
                return
            if time.monotonic() >= deadline:
                raise BrowserError('LOCATOR_FILL_FAILED')
            self.page.runner.sleep(0.1)

    def evaluate(self, expression: str, arg: Any = None):
        source = expression.strip()
        if not (source.startswith('(') or '=>' in source or source.startswith('function')):
            source = 'function(el, arg) { return (' + source + '); }'
        return self._eval_helper('invoke', self.ops, source, arg)


def _regex_flags(pattern: re.Pattern) -> str:
    flags = ''
    if pattern.flags & re.IGNORECASE:
        flags += 'i'
    if pattern.flags & re.MULTILINE:
        flags += 'm'
    if pattern.flags & re.DOTALL:
        flags += 's'
    return flags