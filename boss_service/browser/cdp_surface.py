"""CDP-backed accessible surface with the same node contract as the legacy adapter."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

from ..ports import SurfaceChanged
from ..publication import PublicationPause
from .cdp import BrowserError
from .dom_surface import SNAPSHOT, STATES, State
from .network_policy import trusted_document


class CdpNode:
    def __init__(self, surface, nonce, data):
        self.surface = surface
        self.nonce = nonce
        self.data = data
        self.url = surface.runner.current_url()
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


class CdpElement:
    def __init__(self, runner, key, nonce, node_id, operation, url):
        self.runner = runner
        self.key = key
        self.nonce = nonce
        self.node_id = node_id
        self.operation = operation
        self.url = url

    def _guard(self):
        if self.runner.page_state() != 'trusted' or self.runner.current_url() != self.url:
            raise SurfaceChanged()

    def fill(self, value, *, timeout=2000):
        self._guard()
        if not self.runner.node_fill(self.key, self.nonce, self.node_id, value):
            raise PublicationPause('平台控件已变化，无法填写')

    def focus(self):
        self._guard()
        if not self.runner.node_focus(self.key, self.nonce, self.node_id):
            raise PublicationPause('平台控件已变化，无法聚焦')

    def click(self, *, timeout=2000):
        self._guard()
        if not self.runner.node_click(self.key, self.nonce, self.node_id):
            raise PublicationPause('平台控件已变化或不可点击')

    def press(self, key, *, timeout=2000):
        self._guard()
        if not self.runner.node_focus(self.key, self.nonce, self.node_id):
            raise PublicationPause('平台控件已变化，无法聚焦')
        self.runner.key_press(key)


class CdpSurface:
    def __init__(self, runner):
        self.runner = runner
        self.states = STATES
        self.key = '__boss_' + uuid4().hex

    def check(self):
        return self.runner.trusted_page()

    @contextmanager
    def target(self, node, operation):
        self.check()
        if trusted_document(node.url) is False or node.url != self.runner.current_url():
            raise SurfaceChanged()
        if not self.runner.node_allowed(self.key, node.nonce, node.data['id'], operation):
            raise PublicationPause('平台页面控件已变化或不属于当前操作范围')
        yield CdpElement(self.runner, self.key, node.nonce, node.data['id'], operation, node.url)

    def documents(self):
        self.check()
        try:
            snapshot = self.runner.evaluate(SNAPSHOT, [self.key, uuid4().hex])
        except BrowserError as error:
            raise SurfaceChanged() from error
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('nodes'), list):
            return []
        nodes = [CdpNode(self, snapshot['nonce'], item) for item in snapshot['nodes']]
        for node in nodes:
            node.children = [nodes[index] for index in node.data['children']]
            parent = node.data['parent']
            node.parent = nodes[parent] if parent is not None else None
        return [nodes[0]] if nodes else []

    def submit_search(self, search_input):
        with self.target(search_input, 'search') as element:
            element.press('Enter', timeout=2000)