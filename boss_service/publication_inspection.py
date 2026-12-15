"""Read-only job-list reconciliation. Never opens a publish/edit form."""
import time

from .accessibility import BossAccessibility, clean
from .ports import SurfaceChanged
from .publication import PublicationPause


class BossPublicationInspection(BossAccessibility):
    def row_conclusion(self, matches):
        if len(matches) != 1:
            return 'unknown', []
        node = matches[0].parent
        for _ in range(6):
            if node is None:
                break
            attrs = dict(item.split(':', 1) for item in node.getAttributes() if ':' in item)
            classes = set(attrs.get('class', '').split())
            if node.getRoleName() in ('list item', 'table row') or classes.intersection({'job-card', 'job-item', 'job-list-item'}):
                nodes = list(self.walk(node))
                titles = [n for n in nodes if n.getRoleName() == 'static' and clean(n.name).casefold() == clean(matches[0].name).casefold()]
                if len(titles) != 1:
                    return 'unknown', []
                labels = {clean(n.name) for n in nodes if n.getRoleName() == 'static'}
                states = labels.intersection({'开放中', '审核中', '审核未通过', '已关闭', '待开放'})
                if len(states) != 1:
                    return 'unknown', []
                state = states.pop()
                # A row status is evidence about a candidate, not this submission.
                return 'unknown', ['同名候选职位行状态：' + state]
            if node.getRoleName() in ('document web', 'document frame'):
                break
            node = node.parent
        return 'unknown', []

    def check(self):
        super().check()
        if time.monotonic() >= getattr(self, '_inspection_deadline', float('inf')):
            raise PublicationPause('平台核对等待超时，请稍后重新核对；未执行发布。')

    def inspect(self, title):
        if not isinstance(title, str) or not title.strip() or len(title) > 100 or any(ord(c) < 32 for c in title):
            raise PublicationPause('核对岗位名称无效')
        title = title.strip()
        self._inspection_deadline = time.monotonic() + 75
        # Do not cache the restored SPA tree while Chromium is still initializing it.
        for _ in range(20):
            self.check()
            time.sleep(.5)
        for attempt in range(3):
            self.check()
            try:
                return self._inspect(title)
            except SurfaceChanged:
                # Navigation can invalidate an accessible node during readback.
                # Repeating only this read-only job search cannot submit or edit a position.
                if attempt == 2:
                    raise
                time.sleep(1)

    def _inspect(self, title):
        # A restored browser can expose about:blank before its first navigation.
        deadline = time.monotonic() + 35
        while True:
            try:
                self.assert_origin()
                break
            except PublicationPause:
                self.check()
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.5)
        if self.has_verification():
            return {'state': 'login_required', 'conclusion': 'unknown', 'title': title, 'reason': '保存的登录态已失效，请先重新登录该渠道账号后再核对。', 'evidence': []}
        self.click(self.wait_control(('职位管理',), ('link', 'push button', 'menu item'), timeout=25))
        search = self.wait_control(('搜索职位名称',), ('entry',), timeout=25)
        # The platform's default list must be explicitly scoped to all statuses.
        all_tab = self.wait_control(('全部',), ('static', 'page tab', 'text'))
        parent = all_tab
        selected = False
        for _ in range(3):
            if parent is None:
                break
            attrs = dict(item.split(':', 1) for item in parent.getAttributes() if ':' in item)
            if 'active' in attrs.get('class', '').split() or parent.getState().contains(self.a.STATE_SELECTED):
                selected = True
                break
            parent = parent.parent
        if not selected:
            raise PublicationPause('无法确认职位列表处于全部状态，未采信查询结果')
        self.wait_control(('搜索职位名称',), ('entry',))
        self.fill('搜索职位名称', title)
        self.assert_origin()
        search = self.one(('搜索职位名称',), ('entry',))
        if not search.queryComponent().grabFocus():
            raise PublicationPause('无法聚焦职位搜索框，未执行查询')
        self.assert_origin()
        self.surface.submit_search(search)
        # Wait past the search debounce and require a stable, non-loading list.
        time.sleep(3)
        deadline = time.monotonic() + 18
        previous = None
        while True:
            self.check()
            try:
                if self.value(self.one(('搜索职位名称',), ('entry',))) != title:
                    raise PublicationPause('平台搜索条件已变化，未采信查询结果')
                nodes = self.nodes()
                labels = [clean(n.name) for n in nodes if n.getRoleName() == 'static' and clean(n.name)]
                loading = any('正在加载' in name for name in labels)
                empty = '暂无数据' in labels
                matches = [n for n in nodes if n.getRoleName() == 'static' and clean(n.name).casefold() == title.casefold()]
                signature = (empty, len(matches), tuple(labels))
                if not loading and signature == previous and (empty or matches):
                    if empty and not matches:
                        return {'state': 'not_found', 'conclusion': 'unknown', 'title': title, 'reason': '本次名称查询未查到职位；可能尚未同步或搜索条件不匹配，不能据此判定本次提交失败。请勿重复发布。',
                                'evidence': ['职位管理', '全部', '搜索职位名称：' + title, '暂无数据']}
                    conclusion, evidence = self.row_conclusion(matches)
                    reason = '仅查到同名候选职位，尚未关联本次提交。即使薪资等字段一致，也可能是历史职位；不能据此判定本次发布结果。'
                    return {'state': 'candidates_found', 'conclusion': conclusion, 'title': title,
                            'reason': reason + ' 同名查询结论不回写原提交审计记录。',
                            'evidence': ['职位管理', '全部', '搜索职位名称：' + title, '同名结果：' + str(len(matches))] + evidence}
                previous = None if loading else signature
            except PublicationPause:
                raise
            except Exception:
                previous = None
            if time.monotonic() >= deadline:
                raise PublicationPause('BOSS 职位列表未返回稳定结果，本次核对未完成；未执行发布。')
            time.sleep(1)
