"""Adapter for the observed BOSS publish form, using AT-SPI structure only."""
import re
import time

from .accessibility import BossAccessibility, clean, control_name
from .publication import PublicationPause


def classes(node):
    return set(dict(item.split(":", 1) for item in node.getAttributes() if ":" in item).get("class", "").split())


class BossFormAccessibility(BossAccessibility):
    def publish_button(self):
        # Match the observed final button, not another same-name page action.
        matches = [n for n in self.nodes()
                   if n.getRoleName() == "push button"
                   and {"btn-v2", "btn-sure-v2"}.issubset(classes(n))
                   and (control_name(n.name) == "发布"
                        or (not clean(n.name) and self.text(n) == "发布"))]
        return self.unique(matches, "发布按钮（btn-v2 btn-sure-v2）")

    def unique(self, nodes, label):
        if len(nodes) != 1:
            raise PublicationPause("平台控件未找到或不唯一：" + label)
        return nodes[0]

    def marked(self, root, token):
        return [n for n in self.walk(root) if token in classes(n)]

    def text(self, root):
        return clean("".join(n.name or "" for n in self.walk(root) if n.getRoleName() == "static"))

    def rows(self):
        return [n for n in self.nodes() if "publish-edit-form-row" in classes(n)]

    def row_label(self, row):
        title = self.unique(self.marked(row, "publish-title"), "表单行标题")
        return re.sub(r"\s+", "", self.text(title)).rstrip("：:*")

    def row(self, label):
        return self.unique([n for n in self.rows() if self.row_label(n) == label], label)

    def content(self, label):
        return self.unique(self.marked(self.row(label), "publish-content"), label)

    def field(self, label):
        if label in ("职位名称", "职位描述", "职位类型", "工作地址", "招聘截止时间[选填]", "招聘截止时间"):
            return self.unique([n for n in self.walk(self.content(label)) if n.getRoleName() == "entry"], label)
        if label in ("经验", "学历", "毕业时间", "结算方式"):
            return self.unique(self.marked(self.content(label), "ui-select-inner"), label)
        if label == "招聘类型":
            return self.unique([n for n in self.marked(self.content(label), "job-type-item") if "active" in classes(n)], label)
        return super().field(label)

    def value(self, node):
        if "ui-select-inner" in classes(node):
            # The arrow icon is a separate sibling of the rendered selection.
            values = [clean(n.name) for n in node if n and n.getRoleName() == "static" and clean(n.name)]
            return clean("".join(values))
        if "job-type-item" in classes(node):
            return self.text(node)
        return super().value(node)

    def choose(self, node, text, label):
        if self.value(node) == text:
            return
        self.click(node)
        deadline = time.monotonic() + 5
        while True:
            self.check()
            dropdowns = [n for n in self.nodes() if "ui-select-dropdown" in classes(n)]
            if dropdowns:
                break
            if time.monotonic() >= deadline:
                raise PublicationPause("等待平台下拉框超时：" + label)
            time.sleep(.2)
        dropdown = self.unique(dropdowns, label + "下拉框")
        options = self.marked(dropdown, "ui-select-item")
        matches = [n for n in options if self.text(n) == text]
        if not matches:
            available = "、".join(self.text(n) for n in options)
            raise PublicationPause(f"平台{label}不支持“{text}”，可选：{available[:500]}。请修改发布草稿，不会自动替换。")
        self.click(self.unique(matches, label + "选项"))

    def select(self, label, text):
        if label == "招聘类型":
            if self.value(self.field(label)) == text:
                return
            node = self.unique([n for n in self.marked(self.content(label), "job-type-item") if self.text(n) == text], label)
            self.click(node)
        elif label in ("经验", "学历"):
            self.choose(self.field(label), text, label)
        else:
            return super().select(label, text)
        self.wait_value(lambda: self.field(label), text, label)

    def select_inner(self, label, index, text):
        controls = self.marked(self.content(label), "ui-select-inner")
        if index >= len(controls):
            raise PublicationPause(f"平台{label}控件未找到：{index + 1}")
        self.choose(controls[index], text, f"{label}{index + 1}")
        self.wait_value(lambda: self.marked(self.content(label), "ui-select-inner")[index], text, f"{label}{index + 1}")

    def row_entry(self, label):
        return self.unique([n for n in self.walk(self.content(label)) if n.getRoleName() == "entry"], label)

    def date(self, label, value, optional=False):
        if not value and optional:
            return
        node = self.row_entry(label)
        # BOSS renders these as readonly Element-UI date inputs. Select through
        # the exposed calendar, never by injecting text into the DOM.
        self.activate(node)
        picker = self.unique([n for n in self.nodes() if "el-date-picker" in classes(n) or "el-date-range-picker" in classes(n)], label + "日期选择器")
        self.pick_date(picker, value, label)
        self.wait_value(lambda: self.row_entry(label), value, label)

    def activate(self, node):
        self.document()
        if not node.getState().contains(self.a.STATE_ENABLED):
            raise PublicationPause("平台控件当前不可用")
        try:
            actions = node.queryAction()
            choices = [i for i in range(actions.nActions) if actions.getName(i).lower() in ("activate", "click", "open", "select")]
            if len(choices) != 1 or not actions.doAction(choices[0]):
                raise ValueError()
        except Exception:
            raise PublicationPause("平台控件不支持安全操作，请人工处理") from None
        time.sleep(.25)

    def pick_date(self, picker, value, label):
        year, month, day = map(int, value.split("-"))
        deadline = time.monotonic() + 8
        while True:
            headers = [self.text(n) for n in self.marked(picker, "el-date-picker__header") + self.marked(picker, "el-date-range-picker__header")]
            if any(f"{year} 年 {month} 月" in header for header in headers):
                break
            buttons = self.marked(picker, "el-picker-panel__icon-btn")
            direction = "el-icon-d-arrow-left" if any(f"{int(h.split(' 年 ')[0])} 年 {int(h.split(' 年 ')[1].split(' 月')[0])} 月" > f"{year} 年 {month} 月" for h in headers if " 年 " in h) else "el-icon-d-arrow-right"
            matches = [n for n in buttons if direction in classes(n)]
            if not matches or time.monotonic() >= deadline:
                raise PublicationPause("平台日期选择器无法定位目标日期：" + label)
            self.activate(self.unique(matches, label + "月份导航"))
        cells = [n for n in self.marked(picker, "el-date-table") for n in self.walk(n)
                 if n.getRoleName() == "table cell" and n.name == str(day) and "available" in classes(n)
                 and "prev-month" not in classes(n) and "next-month" not in classes(n)]
        if len(cells) != 1:
            raise PublicationPause("平台日期选项不唯一：" + label)
        self.activate(cells[0])

    def _open_part_time_dialog(self):
        entry = self.unique([n for n in self.walk(self.content("兼职时间")) if n.getRoleName() == "entry"], "兼职时间")
        self.activate(entry)
        return self.unique([n for n in self.nodes() if "parttime-time-select-dialog" in classes(n)], "兼职时间弹窗")

    def detail(self, label, value, optional=False):
        if not value and optional:
            return
        controls = self.marked(self.content(label), "ui-select-inner")
        if not controls:
            raise PublicationPause("平台字段未找到：" + label)
        self.select_inner(label, 0, value)

    def part_time(self, details):
        self.detail("结算方式", details["settlement"])
        self.select_inner("薪资范围", 0, str(details["salaryMin"]))
        self.select_inner("薪资范围", 1, str(details["salaryMax"]))
        self.select_inner("薪资范围", 2, details["salaryUnit"])
        self._part_time_dialog(details)
        self.date("招聘截止时间", details["deadline"])

    def _part_time_dialog(self, details):
        popup = self._open_part_time_dialog()
        def choose(token, value):
            matches = [n for n in self.marked(popup, token) if self.text(n) == value]
            self.activate(self.unique(matches, value))
        if details["duration"] != "自定义": choose("chose-item", details["duration"])
        else:
            date_range = self.unique(self.marked(popup, "duration-time-select"), "自定义日期")
            self.activate(date_range)
            picker = self.unique([n for n in self.nodes() if "el-date-range-picker" in classes(n)], "自定义日期选择器")
            self.pick_date(picker, details["startDate"], "开始日期")
            picker = self.unique([n for n in self.nodes() if "el-date-range-picker" in classes(n)], "自定义日期选择器")
            self.pick_date(picker, details["endDate"], "结束日期")
        if details["period"]: choose("chose-item", details["period"])
        if details["daysPerWeek"]: choose("chose-item", details["daysPerWeek"])
        mode = details["timeMode"]
        choose("chose-type-item", mode)
        if mode == "按班次":
            for shift in details["shifts"]: choose("chose-item", shift)
        if mode == "自定义":
            node = self.unique(self.marked(popup, "parttime-select"), "自定义时间")
            self.activate(node)
            popup = self.unique([n for n in self.nodes() if "parttime-time-select-dialog" in classes(n)], "兼职时间弹窗")
            start = self.unique(self.marked(popup, "start-time"), "开始时间")
            end = self.unique(self.marked(popup, "end-time"), "结束时间")
            self.activate(self.unique([n for n in self.marked(start, "time-item") if self.text(n) == details["startTime"]], "开始时间选项"))
            self.activate(self.unique([n for n in self.marked(end, "time-item") if self.text(n) == details["endTime"]], "结束时间选项"))
        self.activate(self.unique(self.marked(popup, "boss-dialog__button"), "兼职时间确认"))

    def wait_value(self, get_node, expected, label):
        deadline = time.monotonic() + 5
        while True:
            self.check()
            if self.value(get_node()) == expected:
                return
            if time.monotonic() >= deadline:
                raise PublicationPause("平台字段回读未生效：" + label)
            time.sleep(.2)

    def salary_controls(self):
        controls = self.marked(self.content("薪资范围"), "ui-select-inner")
        if len(controls) not in (1, 3):
            raise PublicationPause("平台薪资控件结构已变化，停止自动选择")
        for index, node in enumerate(controls):
            value = self.value(node)
            pattern = r"(?:最低月薪|\d+k)" if index == 0 else r"\d+k" if index == 1 else r"\d+个月"
            if not re.fullmatch(pattern, value):
                raise PublicationPause("平台薪资控件含未知单位或结构，停止自动选择")
        return controls

    def salary_controls_for(self, kind):
        controls = self.marked(self.content("薪资范围"), "ui-select-inner")
        expected = 2 if kind == "internship" else 3
        if len(controls) != expected:
            raise PublicationPause("平台薪资控件结构已变化，停止自动选择")
        return controls

    def salary(self, minimum, maximum, months):
        for index, expected in enumerate((f"{minimum}k", f"{maximum}k", f"{months}个月")):
            controls = self.salary_controls()
            if len(controls) <= index:
                raise PublicationPause("平台尚未显示完整薪资控件")
            label = ("最低薪资", "最高薪资", "薪资月数")[index]
            self.choose(controls[index], expected, label)
            self.wait_value(lambda: self.salary_controls()[index], expected, label)

    def internship_salary(self, minimum, maximum):
        controls = self.marked(self.content("薪资范围"), "ui-select-inner")
        if len(controls) != 2:
            raise PublicationPause("实习薪资控件结构已变化，停止自动选择")
        for index, value in enumerate((str(minimum), str(maximum))):
            self.choose(controls[index], value, ("最低日薪", "最高日薪")[index])
            self.wait_value(lambda: self.marked(self.content("薪资范围"), "ui-select-inner")[index], value, ("最低日薪", "最高日薪")[index])

    def address(self, text):
        actual = self.value(self.field("工作地址"))
        if actual == text:
            return
        raise PublicationPause(f"工作地址需核对：平台当前地址为“{actual or '尚未加载'}”，草稿为“{text}”。可留空沿用平台地址，或填写平台已有的完整地址；未创建新地址。")

    def identity(self):
        names = [n for n in self.nodes() if "user-name" in classes(n)]
        recruiter = self.text(self.unique(names, "平台招聘者"))
        company = self.text(self.content("公司"))
        if not recruiter or not company:
            raise PublicationPause("平台账号或公司无法回读")
        return {"招聘者": recruiter, "公司名称": company}

    def assistant(self):
        groups = [n for n in self.nodes() if "vip-phone-assistant" in classes(n)]
        if not groups:
            return None
        group = self.unique(groups, "电话交换助手")
        if not any((n.name or "").startswith("电话交换助手") for n in self.walk(group)):
            raise PublicationPause("电话交换助手区域缺少平台说明")
        return self.unique([n for n in self.walk(group) if n.getRoleName() == "check box"], "电话交换助手复选框")

    def read_fields(self):
        known = {"公司", "招聘类型", "职位名称", "职位描述", "职位类型", "经验", "学历", "薪资范围", "工作地址", "毕业时间", "招聘截止时间[选填]", "实习要求", "结算方式", "兼职时间", "招聘截止时间", "职位关键词"}
        rows = self.rows()
        if any(self.row_label(n) not in known for n in rows):
            raise PublicationPause("平台存在尚未适配的表单行，停止生成确认")
        kind = {"社招全职": "social_full_time", "应届校园招聘": "campus_graduate", "实习生招聘": "internship", "兼职招聘": "part_time"}.get(self.value(self.field("招聘类型")))
        if kind is None:
            raise PublicationPause("平台招聘类型无法识别，停止生成确认")
        inputs = [self.field(label) for label in ("职位名称", "职位描述", "职位类型", "工作地址")]
        for label in (("招聘截止时间[选填]",) if kind == "campus_graduate" else ("招聘截止时间",) if kind == "part_time" else ()):
            inputs.append(self.field(label))
        if kind == "part_time":
            inputs.append(self.unique([n for n in self.walk(self.content("兼职时间")) if n.getRoleName() == "entry"], "兼职时间"))
        assistant = self.assistant()
        if assistant is not None:
            inputs.append(assistant)
        for node in self.nodes():
            if (node.getRoleName() in ("entry", "combo box", "list box", "spin button", "check box", "radio button")
                    or node.getState().contains(self.a.STATE_EDITABLE)) and node not in inputs:
                raise PublicationPause("平台存在尚未适配的输入项，停止生成确认")
        result = {label: self.value(self.field(label)) for label in ("招聘类型", "职位名称", "职位描述", "经验", "学历", "工作地址", "职位类型")}
        salary = self.salary_controls_for(kind)
        values = [self.value(n) for n in salary]
        if kind in ("social_full_time", "campus_graduate"):
            result.update({"最低薪资": values[0][:-1] + "K", "最高薪资": values[1][:-1] + "K", "薪资月数": values[2][:-2] + "薪"})
        elif kind == "internship":
            result.update({"最低薪资": values[0], "最高薪资": values[1], "薪资单位": "元/天"})
            requirements = self.marked(self.content("实习要求"), "ui-select-inner")
            if len(requirements) != 2:
                raise PublicationPause("平台实习要求结构已变化，停止生成确认")
            result.update({"最少实习月数": self.value(requirements[0]), "最少周到岗天数": self.value(requirements[1])})
        else:
            result.update({"最低薪资": values[0], "最高薪资": values[1], "薪资单位": values[2]})
            result["结算方式"] = self.value(self.field("结算方式"))
            result["招聘截止时间"] = self.value(self.field("招聘截止时间"))
            result["兼职时间"] = self.value(self.unique([n for n in self.walk(self.content("兼职时间")) if n.getRoleName() == "entry"], "兼职时间"))
            dialog = self._open_part_time_dialog()
            options = self.marked(dialog, "chose-item")
            groups = (options[:6], options[6:11], options[11:16])
            result.update({"工作日期": self.text(self.unique([n for n in groups[0] if "active" in classes(n)], "工作日期")),
                           "工作时间段": self.text(self.unique([n for n in groups[1] if "active" in classes(n)], "工作时间段")),
                           "每周工作天数": self.text(self.unique([n for n in groups[2] if "active" in classes(n)], "每周工作天数"))})
            modes = self.marked(dialog, "chose-type-item")
            mode_node = self.unique([n for n in modes if "active" in classes(n)], "工作时间")
            result["工作时间"] = self.text(mode_node).replace("\ue6dc", "").replace("\ue6db", "").strip()
            if result["工作时间"] == "按班次":
                result["班次"] = "、".join(self.text(n) for n in options if "active" in classes(n) and self.text(n) in ("早班", "午班", "晚班", "夜班"))
            elif result["工作时间"] == "自定义":
                inputs = self.marked(dialog, "time-item")
                result["开始时间"] = self.value(self.unique(self.marked(dialog, "start-time"), "开始时间"))
                result["结束时间"] = self.value(self.unique(self.marked(dialog, "end-time"), "结束时间"))
            self.activate(self.unique(self.marked(dialog, "boss-popup__close"), "关闭兼职时间弹窗"))
        if kind == "campus_graduate":
            result["毕业时间"] = self.value(self.field("毕业时间"))
            result["招聘截止时间"] = self.value(self.field("招聘截止时间[选填]"))
        if not result["工作地址"] or result["工作地址"] == "选择工作地点":
            raise PublicationPause("平台工作地址尚未就绪，未生成发布确认")
        return result
