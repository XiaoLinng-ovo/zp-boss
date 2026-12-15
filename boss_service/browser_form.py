"""Live DOM locators for the observed BOSS form. No forced or scripted clicks."""
import re
import time
from urllib.parse import urlparse

from .accessibility import clean
from .publication import PublicationPause

ERRORS = '.error-message,.ui-form-item-error,.el-form-item__error,.form-error,.error-tip,[role=alert]'
RECEIPTS = '[role=status],[role=alert],[role=dialog],output,.ui-message,.toast'


class BossBrowserForm:
    def __init__(self, context, permitted=lambda: True):
        self.context, self.permitted = context, permitted
        self.diagnostics = None
        self.clicked = False
        self.validation_reason = None

    def check(self):
        if not self.permitted():
            raise PublicationPause('桌面会话已到期')

    def trusted_url(self, url):
        try:
            parsed = urlparse(url)
            return (parsed.scheme == 'https' and parsed.hostname in ('www.zhipin.com', 'zhipin.com')
                    and parsed.port in (None, 443) and not parsed.username and not parsed.password)
        except ValueError:
            return False

    def document(self):
        self.check()
        pages = [page for page in self.context.pages if not page.is_closed()]
        if len(pages) != 1 or not self.trusted_url(pages[0].url):
            raise PublicationPause('无法唯一识别可信的平台页面，请检查多余窗口或页面来源')
        forms = [frame for frame in pages[0].frames if self.trusted_url(frame.url)
                 and frame.locator('.publish-edit-form-row:visible').count()]
        if len(forms) > 1:
            raise PublicationPause('平台存在多个发布表单，停止自动操作')
        return forms[0] if forms else pages[0].main_frame

    def assert_origin(self):
        self.document()

    def unique(self, locator, label, optional=False):
        count = locator.count()
        if count == 0 and optional:
            return None
        if count != 1:
            raise PublicationPause('平台控件未找到或不唯一：' + label)
        return locator

    def text(self, locator):
        return clean(locator.inner_text())

    def exact(self, locator, text):
        return locator.filter(has_text=re.compile(r'^\s*' + re.escape(text) + r'\s*$'))

    def rows(self):
        return self.document().locator('.publish-edit-form-row:visible')

    def row_label(self, row):
        return re.sub(r'\s+', '', self.text(self.unique(row.locator('.publish-title'), '表单行标题'))).rstrip('：:*')

    def content(self, label):
        rows = [row for row in self.rows().all() if self.row_label(row) == label]
        if len(rows) != 1:
            raise PublicationPause('平台控件未找到或不唯一：' + label)
        return self.unique(rows[0].locator('.publish-content'), label)

    def field(self, label):
        if label == '招聘类型':
            selector = '.job-type-item.active:visible'
        elif label in ('经验', '学历', '毕业时间', '结算方式'):
            selector = '.ui-select-inner:visible'
        else:
            selector = 'input:visible,textarea:visible,[contenteditable=true]:visible'
        return self.unique(self.content(label).locator(selector), label)

    def value(self, locator):
        # Read values without mutating DOM properties or calling page handlers.
        return clean(locator.evaluate('el => { if (el.matches("input,textarea,select")) return el.value; '
            'if (el.matches(".ui-select-inner")) return [...el.childNodes]'
            '.filter(n => n.nodeType === Node.TEXT_NODE || !n.matches?.("[class*=icon],[class*=arrow]"))'
            '.map(n => n.textContent).join(""); return el.innerText; }'))

    def click(self, locator):
        self.document()
        try:
            locator.click(timeout=5000)
        except Exception:
            raise PublicationPause('平台控件不可点击：可能被遮挡、禁用或页面已变化') from None

    def fill(self, label, value):
        self.document()
        self.field(label).fill(value, timeout=5000)
        self.wait_value(lambda: self.field(label), value, label)

    def wait_value(self, getter, expected, label):
        deadline = time.monotonic() + 5
        while True:
            self.check()
            if self.value(getter()) == expected:
                return
            if time.monotonic() >= deadline:
                raise PublicationPause('平台字段回读未生效：' + label)
            self.context.pages[0].wait_for_timeout(100)

    def has_verification(self):
        self.document()
        markers = ('手机号登录', '扫码登录', '验证码登录/注册', 'APP扫码登录', '登录/注册',
                   '微信登录/注册', '安全验证', '请完成安全验证', '滑动验证')
        return any(frame.get_by_text(marker, exact=True).locator('visible=true').count()
                   for frame in self.context.pages[0].frames if self.trusted_url(frame.url) for marker in markers)

    def open_publication(self):
        if self.document().locator('.publish-edit-form-row:visible').count():
            return
        for labels in (('职位管理',), ('发布岗位', '发布职位')):
            pattern = re.compile('^(?:' + '|'.join(map(re.escape, labels)) + ')$')
            target = self.wait_for_publication_stage(
                '/'.join(labels), lambda doc: doc.get_by_text(pattern).locator('visible=true'), unique=True)
            self.click(target)
        self.wait_for_publication_stage('发布表单', lambda doc: doc.locator('.publish-edit-form-row:visible'))

    def wait_for_publication_stage(self, label, find, *, unique=False):
        from .browser.cdp import BrowserError as Error

        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                document = self.document()
                if self.has_verification():
                    raise PublicationPause('平台要求登录或安全验证，已停止打开发布表单')
                target = find(document)
                count = target.count()
                if unique and count > 1:
                    raise PublicationPause('平台控件不唯一：' + label)
                if count:
                    return target
                document.page.wait_for_timeout(150)
            except Error:
                raise PublicationPause('等待平台控件时页面中断：' + label) from None
        raise PublicationPause('等待平台控件超时：' + label)

    def choose(self, locator, value, label):
        if self.value(locator) == value:
            return
        self.click(locator)
        dropdown = self.document().locator('.ui-select-dropdown:visible')
        dropdown.first.wait_for(state='visible', timeout=5000)
        option = self.exact(self.unique(dropdown, label + '下拉框').locator('.ui-select-item'), value)
        self.click(self.unique(option, label + '选项：' + value))

    def select(self, label, value):
        if label == '招聘类型':
            if self.value(self.field(label)) != value:
                self.click(self.unique(self.exact(self.content(label).locator('.job-type-item'), value), label))
        elif label in ('经验', '学历'):
            self.choose(self.field(label), value, label)
        else:
            raise PublicationPause('尚未适配的平台下拉字段：' + label)
        self.wait_value(lambda: self.field(label), value, label)

    def select_inner(self, label, index, value):
        controls = self.content(label).locator('.ui-select-inner:visible')
        if index >= controls.count():
            raise PublicationPause('平台控件结构已变化：' + label)
        self.choose(controls.nth(index), value, label)
        self.wait_value(lambda: self.content(label).locator('.ui-select-inner:visible').nth(index), value, label)

    def salary(self, minimum, maximum, months):
        for index, value in enumerate((f'{minimum}k', f'{maximum}k', f'{months}个月')):
            self.select_inner('薪资范围', index, value)

    def internship_salary(self, minimum, maximum):
        if self.content('薪资范围').locator('.ui-select-inner:visible').count() != 2:
            raise PublicationPause('实习薪资控件结构已变化')
        for index, value in enumerate((str(minimum), str(maximum))):
            self.select_inner('薪资范围', index, value)

    def address(self, value):
        if self.value(self.field('工作地址')) != value:
            raise PublicationPause('工作地址与平台当前地址不一致，请核对平台已有地址')

    def identity(self):
        recruiter = self.text(self.unique(self.document().locator('.user-name:visible'), '平台招聘者'))
        company = self.text(self.content('公司'))
        if not recruiter or not company:
            raise PublicationPause('平台账号或公司无法回读')
        return {'招聘者': recruiter, '公司名称': company}

    def assistant(self):
        group = self.unique(self.document().locator('.vip-phone-assistant:visible'), '电话交换助手', optional=True)
        if group is None:
            return None
        if '电话交换助手' not in self.text(group):
            raise PublicationPause('电话交换助手区域缺少平台说明')
        return self.unique(group.locator('input[type=checkbox],[role=checkbox]'), '电话交换助手复选框')

    def denial(self):
        return bool(self.document().get_by_text(re.compile('^(暂无权限|无权限|开通权益|开通VIP|立即购买|立即开通)$'))
                    .locator('visible=true').count())

    def assistant_state(self):
        node = self.assistant()
        if node is None:
            return 'unavailable' if self.denial() else 'unknown'
        return 'enabled' if node.is_checked() else 'disabled'

    def disable_assistant(self):
        if self.assistant_state() == 'enabled':
            self.click(self.assistant())
        if self.assistant_state() == 'enabled':
            raise PublicationPause('无法取消电话交换助手')

    def enable_assistant(self):
        if self.assistant_state() == 'enabled':
            return 'enabled'
        node = self.assistant()
        if self.denial() or (node is not None and not node.is_enabled()):
            return 'unavailable'
        if node is None:
            raise PublicationPause('平台未显示电话交换助手及权益状态')
        self.click(node)
        if self.denial():
            cancel = self.document().get_by_text(re.compile('^(取消|暂不开通)$')).locator('visible=true')
            if cancel.count():
                self.click(self.unique(cancel, '取消权益'))
            self.disable_assistant()
            return 'unavailable'
        if self.assistant_state() != 'enabled':
            raise PublicationPause('电话交换助手勾选未生效')
        return 'enabled'

    def date(self, label, value, optional=False):
        if not value and optional:
            return
        self.click(self.field(label))
        picker = self.unique(self.document().locator('.el-date-picker:visible,.el-date-range-picker:visible'), label + '日期选择器')
        self.pick_date(picker, value, label)
        self.wait_value(lambda: self.field(label), value, label)

    def pick_date(self, picker, value, label):
        year, month, day = map(int, value.split('-'))
        deadline = time.monotonic() + 8
        while True:
            self.check()
            dates = [tuple(map(int, match)) for text in picker.locator('.el-date-picker__header,.el-date-range-picker__header').all_inner_texts()
                     for match in re.findall(r'(\d+)\s*年\s*(\d+)\s*月', text)]
            if (year, month) in dates:
                break
            if len(dates) != 1 or time.monotonic() >= deadline:
                raise PublicationPause('平台日期选择器无法定位目标日期：' + label)
            direction = 'left' if dates[0] > (year, month) else 'right'
            step = 'd-arrow-' if abs(dates[0][0] * 12 + dates[0][1] - year * 12 - month) >= 12 else 'arrow-'
            self.click(self.unique(picker.locator('.el-picker-panel__icon-btn.el-icon-' + step + direction + ':visible'), '日期导航'))
        cell = self.exact(picker.locator('.el-date-table td.available:not(.prev-month):not(.next-month)'), str(day))
        self.click(self.unique(cell, label + '日期选项'))

    def part_time_dialog(self):
        self.click(self.field('兼职时间'))
        return self.unique(self.document().locator('.parttime-time-select-dialog:visible'), '兼职时间弹窗')

    def part_time(self, details):
        self.select_inner('结算方式', 0, details['settlement'])
        for index, value in enumerate((str(details['salaryMin']), str(details['salaryMax']), details['salaryUnit'])):
            self.select_inner('薪资范围', index, value)
        popup = self.part_time_dialog()
        def choose(token, value):
            self.click(self.unique(self.exact(popup.locator('.' + token + ':visible'), value), value))
        if details['duration'] != '自定义':
            choose('chose-item', details['duration'])
        else:
            self.click(self.unique(popup.locator('.duration-time-select'), '自定义日期'))
            for key in ('startDate', 'endDate'):
                picker = self.unique(self.document().locator('.el-date-range-picker:visible'), '自定义日期选择器')
                self.pick_date(picker, details[key], key)
        for key in ('period', 'daysPerWeek'):
            if details[key]:
                choose('chose-item', details[key])
        choose('chose-type-item', details['timeMode'])
        if details['timeMode'] == '按班次':
            for shift in details['shifts']:
                choose('chose-item', shift)
        if details['timeMode'] == '自定义':
            self.click(self.unique(popup.locator('.parttime-select'), '自定义时间'))
            for token, key in (('start-time', 'startTime'), ('end-time', 'endTime')):
                self.click(self.unique(self.exact(popup.locator('.' + token + ' .time-item:visible'), details[key]), key))
        self.click(self.unique(popup.locator('.boss-dialog__button:visible'), '兼职时间确认'))
        self.date('招聘截止时间', details['deadline'])

    def read_fields(self):
        known = {'公司', '招聘类型', '职位名称', '职位描述', '职位类型', '经验', '学历', '薪资范围', '工作地址',
                 '毕业时间', '招聘截止时间[选填]', '实习要求', '结算方式', '兼职时间', '招聘截止时间', '职位关键词'}
        if any(self.row_label(row) not in known for row in self.rows().all()):
            raise PublicationPause('平台存在尚未适配的表单行，停止生成确认')
        result = {label: self.value(self.field(label)) for label in ('招聘类型', '职位名称', '职位描述', '职位类型', '经验', '学历', '工作地址')}
        kind = result['招聘类型']
        inputs = [self.field(label) for label in ('职位名称', '职位描述', '职位类型', '工作地址')]
        if kind == '应届校园招聘':
            inputs.append(self.field('招聘截止时间[选填]'))
        if kind == '兼职招聘':
            inputs.extend((self.field('兼职时间'), self.field('招聘截止时间')))
        assistant = self.assistant()
        if assistant is not None:
            inputs.append(assistant)
        for locator in inputs:
            locator.evaluate('el => { el.setAttribute("data-boss-allowed", "1"); return true; }')
        controls = self.document().locator('input:visible,textarea:visible,select:visible,[contenteditable=true]:visible,[role=checkbox]:visible,[role=radio]:visible')
        try:
            for control in controls.all():
                if not control.evaluate('el => el.getAttribute("data-boss-allowed") === "1"'):
                    raise PublicationPause('平台存在尚未适配的输入项，停止生成确认')
        finally:
            for locator in inputs:
                try:
                    locator.evaluate('el => { el.removeAttribute("data-boss-allowed"); return true; }')
                except Exception:
                    pass
        salary = self.content('薪资范围').locator('.ui-select-inner:visible')
        if salary.count() != (2 if kind == '实习生招聘' else 3):
            raise PublicationPause('平台薪资控件结构已变化')
        values = [self.value(control) for control in salary.all()]
        if kind in ('社招全职', '应届校园招聘'):
            if not all(re.fullmatch(r'\d+k', value) for value in values[:2]) or not re.fullmatch(r'\d+个月', values[2]):
                raise PublicationPause('平台薪资控件含未知单位或结构')
            result.update({'最低薪资': values[0][:-1] + 'K', '最高薪资': values[1][:-1] + 'K', '薪资月数': values[2][:-2] + '薪'})
        elif kind in ('实习生招聘', '兼职招聘'):
            result.update({'最低薪资': values[0], '最高薪资': values[1], '薪资单位': '元/天' if kind == '实习生招聘' else values[2]})
        else:
            raise PublicationPause('平台招聘类型无法识别')
        if kind == '实习生招聘':
            controls = self.content('实习要求').locator('.ui-select-inner:visible')
            if controls.count() != 2:
                raise PublicationPause('平台实习要求结构已变化')
            result.update({'最少实习月数': self.value(controls.nth(0)), '最少周到岗天数': self.value(controls.nth(1))})
        if kind == '应届校园招聘':
            result.update({'毕业时间': self.value(self.field('毕业时间')), '招聘截止时间': self.value(self.field('招聘截止时间[选填]'))})
        if kind == '兼职招聘':
            result.update({label: self.value(self.field(label)) for label in ('结算方式', '招聘截止时间', '兼职时间')})
            popup = self.part_time_dialog()
            options = popup.locator('.chose-item')
            for label, start, end in (('工作日期', 0, 6), ('工作时间段', 6, 11), ('每周工作天数', 11, 16)):
                selected = [node for node in options.all()[start:end] if 'active' in (node.get_attribute('class') or '').split()]
                if len(selected) != 1:
                    raise PublicationPause('平台兼职选项无法回读：' + label)
                result[label] = self.text(selected[0])
            mode = self.text(self.unique(popup.locator('.chose-type-item.active'), '工作时间')).replace('\ue6dc', '').replace('\ue6db', '').strip()
            result['工作时间'] = mode
            if mode == '按班次':
                result['班次'] = '、'.join(self.text(node) for node in popup.locator('.chose-item.active').all() if self.text(node) in ('早班', '午班', '晚班', '夜班'))
            if mode == '自定义':
                for label, token in (('开始时间', 'start-time'), ('结束时间', 'end-time')):
                    result[label] = self.value(self.unique(popup.locator('.' + token), label))
            self.click(self.unique(popup.locator('.boss-popup__close'), '关闭兼职时间弹窗'))
        if not result['工作地址'] or result['工作地址'] == '选择工作地点':
            raise PublicationPause('平台工作地址尚未就绪，未生成发布确认')
        return result

    def publish_button(self):
        return self.unique(self.exact(self.document().locator('button.btn-v2.btn-sure-v2'), '发布'), '发布按钮')

    def assert_submit_ready(self):
        doc = self.document()
        if self.has_verification() or doc.locator('[role=dialog]:visible,[role=alert]:visible').count():
            raise PublicationPause('平台存在权益、付费或验证提示，已停止发布')
        button = self.publish_button()
        if not button.is_visible() or not button.is_enabled():
            raise PublicationPause('平台发布按钮不可见或不可用，请检查必填项')
        if self.result_marker() is not None:
            raise PublicationPause('平台已显示发布结果，请先核对，勿重复提交')

    def publication_trace(self, stage, **detail):
        if self.diagnostics:
            self.diagnostics(stage, **detail)

    def submit_once(self):
        if self.clicked:
            raise PublicationPause('本次发布点击已消耗，请核对平台结果，勿重复发布')
        self.assert_submit_ready()
        try:
            self.publish_button().click(trial=True, timeout=5000)
            self.publish_button().hover(timeout=5000)
            self.assert_submit_ready()
            self.publish_button().click(trial=True, timeout=5000)
        except Exception:
            raise PublicationPause('发布按钮被遮挡、位置不稳定或不可用，未执行发布') from None
        self.publication_trace('target_verified')
        self.clicked = True
        self.publish_button().click(timeout=5000, no_wait_after=True)
        self.publication_trace('click_returned')

    def result_marker(self):
        for region in self.document().locator(RECEIPTS).all():
            if not region.is_visible():
                continue
            if region.get_by_text('发布成功', exact=True).locator('visible=true').count() or self.text(region) == '发布成功':
                return 'submitted'
            if region.get_by_text('职位审核中', exact=True).locator('visible=true').count() or self.text(region) == '职位审核中':
                return 'pending_review'
        return None

    def result(self):
        for _ in range(40):
            marker = self.result_marker()
            if marker:
                return marker
            errors = [self.text(node) for node in self.document().locator(ERRORS).all() if node.is_visible() and self.text(node)]
            invalid = self.document().locator('input:invalid:visible,textarea:invalid:visible,select:invalid:visible')
            if errors or invalid.count():
                self.validation_reason = '平台表单校验未通过：' + ('；'.join(errors)[:500] if errors else '请检查必填项或输入格式')
                return 'needs_attention'
            self.context.pages[0].wait_for_timeout(400)
        return 'unknown'

    def publication_evidence(self):
        doc = self.document()
        buttons = [{'name': self.text(node)[:100], 'visible': node.is_visible(),
                    'enabled': node.is_enabled(), 'bounds': node.bounding_box()}
                   for node in doc.locator('button.btn-v2.btn-sure-v2').all()[:5]]
        feedback = [self.text(node)[:1000] for node in doc.locator(RECEIPTS + ',' + ERRORS).all() if node.is_visible()][:20]
        return {'engine': 'cdp', 'publishButtons': buttons, 'feedback': feedback}
