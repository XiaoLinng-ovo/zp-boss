"""Bounded DOM snapshots implementing the extracted accessibility port.

Reads are batched; only the exact mutation target gets a short-lived handle.
"""
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

from ..ports import SurfaceChanged
from ..publication import PublicationPause
from .network_policy import trusted_document

STATES = SimpleNamespace(STATE_SHOWING="showing", STATE_VISIBLE="visible", STATE_ENABLED="enabled",
                         STATE_CHECKED="checked", STATE_EDITABLE="editable", STATE_SELECTED="selected")

SNAPSHOT = r"""([key, nonce]) => {
  const state = window[key] ??= {nonce, ids: new WeakMap(), refs: new Map(), next: 0};
  for (const [id, ref] of state.refs) if (!ref.deref()?.isConnected) state.refs.delete(id);
  const nodes = [];
  function visit(el, parent, depth) {
    if (nodes.length >= 6000 || depth > 45) throw new Error('surface limit');
    if (['SCRIPT','STYLE','NOSCRIPT','TEMPLATE'].includes(el.tagName)) return;
    const visible = !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    if (!visible && getComputedStyle(el).display === 'none') return;
    const index = nodes.length, tag = el.tagName.toLowerCase();
    const declared = el.getAttribute('role');
    const roles = {button:'push button', checkbox:'check box', tab:'page tab', textbox:'entry',
                   row:'table row', listitem:'list item', menuitem:'menu item', status:'status bar',
                   dialog:'dialog', alert:'alert', link:'link'};
    let role = roles[declared] || ({a:'link',button:'push button',textarea:'entry',img:'image',
                                  tr:'table row',li:'list item',select:'combo box'})[tag] || 'static';
    if (tag === 'input') role = el.type === 'checkbox' ? 'check box' : 'entry';
    if (el === document.body) role = 'document web';
    let name = el.getAttribute('aria-label') || (el.getAttribute('aria-labelledby') || '').split(/\s+/)
      .map(id => document.getElementById(id)?.textContent || '').join(' ').trim();
    if (!name && role === 'entry') name = el.labels?.[0]?.innerText || el.getAttribute('placeholder') || '';
    if (!name && tag === 'img') name = el.getAttribute('alt') || '';
    if (!name && ['link','push button','menu item','page tab','check box'].includes(role)) name = el.innerText || '';
    if (!name && role === 'static') name = [...el.childNodes].filter(n => n.nodeType === Node.TEXT_NODE).map(n => n.textContent).join(' ');
    name = name.trim().replace(/\s+/g, ' ').slice(0, 1024);
    const flags = visible ? ['visible','showing'] : [];
    if (!el.matches(':disabled') && el.getAttribute('aria-disabled') !== 'true') flags.push('enabled');
    if (el.matches('input:not([type=checkbox]),textarea,[contenteditable=true]') && !el.readOnly) flags.push('editable');
    if (el.checked || el.getAttribute('aria-checked') === 'true') flags.push('checked');
    if (el.selected || el.getAttribute('aria-selected') === 'true') flags.push('selected');
    const attrs = ['class','src'].flatMap(k => el.getAttribute(k) ? [k + ':' + el.getAttribute(k).slice(0, 1024)] : []);
    const value = el.matches('input,textarea,select,[contenteditable=true]') ? (el.value ?? el.textContent).slice(0, 8192) : name;
    if (!state.ids.has(el)) state.ids.set(el, ++state.next);
    const id = state.ids.get(el);
    state.refs.set(id, new WeakRef(el));
    nodes.push({id,parent,role,name,flags,attrs,value,children:[]});
    if (parent !== null) nodes[parent].children.push(index);
    for (const child of el.children) visit(child, index, depth + 1);
  }
  visit(document.body, null, 0);
  return {nodes, nonce: state.nonce};
}"""


class State:
    def __init__(self, flags):
        self.flags = flags

    def contains(self, flag):
        return flag in self.flags


class Node:
    def __init__(self, surface, frame, nonce, data):
        self.surface, self.frame, self.nonce, self.data = surface, frame, nonce, data
        self.url = frame.url
        self.children = []
        self.parent = None
        self.name = data['name']

    def __iter__(self):
        return iter(self.children)

    def getRoleName(self):
        return self.data['role']

    def getState(self):
        return State(self.data['flags'])

    def getAttributes(self):
        return self.data['attrs']

    def queryDocument(self):
        return SimpleNamespace(getAttributeValue=lambda key: self.url if key == 'URI' else '')

    def queryText(self):
        return SimpleNamespace(getText=lambda start, end: self.data['value'])

    def querySelection(self):
        return SimpleNamespace(nSelectedChildren=0)

    def getRelationSet(self):
        return []

    def queryEditableText(self):
        def fill(value):
            with self.surface.target(self, 'fill') as element:
                element.fill(value, timeout=2000)
            return True
        return SimpleNamespace(setTextContents=fill)

    def queryComponent(self):
        def focus():
            with self.surface.target(self, 'focus') as element:
                element.focus()
            return True
        return SimpleNamespace(grabFocus=focus)

    def queryAction(self):
        def click(index):
            if index != 0:
                return False
            with self.surface.target(self, 'click') as element:
                element.click(timeout=2000)
            return True
        return SimpleNamespace(nActions=1, getName=lambda index: 'click', doAction=click)


class PlaywrightSurface:
    def __init__(self, page, target_allowed):
        self.page, self.target_allowed = page, target_allowed
        self.states = STATES
        self.key = '__boss_' + uuid4().hex

    def check(self):
        return self.page()

    @contextmanager
    def target(self, node, operation):
        page = self.check()
        frame = node.frame
        if frame not in page.frames or frame.url != node.url or not trusted_document(frame.url):
            raise SurfaceChanged()
        handle = frame.evaluate_handle('''([key,nonce,id]) => {
          const state = window[key];
          return state?.nonce === nonce ? state.refs.get(id)?.deref() ?? null : null;
        }''', [self.key, node.nonce, node.data['id']])
        try:
            element = handle.as_element()
            if (element is None or self.check() != page or frame.url != node.url
                    or not self.target_allowed(element, frame, operation)):
                raise PublicationPause('平台页面控件已变化或不属于当前操作范围')
            yield element
        finally:
            handle.dispose()

    def documents(self):
        page = self.check()
        roots = []
        for frame in page.frames:
            if not trusted_document(frame.url):
                continue
            try:
                snapshot = frame.evaluate(SNAPSHOT, [self.key, uuid4().hex])
                nodes = [Node(self, frame, snapshot['nonce'], item) for item in snapshot['nodes']]
                for node in nodes:
                    node.children = [nodes[index] for index in node.data['children']]
                    parent = node.data['parent']
                    node.parent = nodes[parent] if parent is not None else None
                if nodes:
                    if frame == page.main_frame:
                        roots.insert(0, nodes[0])
                    else:
                        roots.append(nodes[0])
            except Exception:
                raise SurfaceChanged() from None
        if roots:
            for root in roots[1:]:
                roots[0].children.append(root)
                root.parent = roots[0]
            return roots[:1]
        return []

    def submit_search(self, search_input):
        with self.target(search_input, 'search') as element:
            element.press('Enter', timeout=2000)
