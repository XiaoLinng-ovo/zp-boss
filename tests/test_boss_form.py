import unittest
from types import SimpleNamespace
from unittest.mock import patch

from boss_service.boss_form import BossFormAccessibility
from boss_service.publication import PublicationPause
from test_accessibility import Node


def node(role="section", name="", css="", children=()):
    value = Node(role, name, children)
    value.getAttributes = lambda: ["class:" + css]
    return value


def row(label, children):
    return node(css="publish-edit-form-row", children=[
        node(css="publish-title", children=[node("static", label)]),
        node(css="publish-content", children=children)])


def select(text):
    return node(css="ui-select-inner", children=[node("static", text),
        node(css="ui-icon-arrow-down", children=[node("static", "\ue603")])])


class BossFormTests(unittest.TestCase):
    def ui(self, roots):
        ui = object.__new__(BossFormAccessibility)
        ui.a = SimpleNamespace(STATE_ENABLED="enabled", STATE_SHOWING="showing")
        ui.nodes = lambda: [n for root in roots for n in ui.walk(root)]
        ui.check = lambda: None
        ui.document = lambda: None
        ui.a.STATE_VISIBLE = 'visible'
        ui.a.DESKTOP_COORDS = 0
        ui.pointer_click = lambda x, y, validate: validate()
        ui.pointer_target = lambda: (10, 20, 0, 0, 20, 40)
        for root in roots:
            root.queryComponent = lambda: None
        return ui

    def test_publish_button_matches_observed_classes_not_other_publish_actions(self):
        target = node("push button", "发布", "extra btn-sure-v2 btn-v2")
        ui = self.ui([node("push button", "发布"), target,
                      node("push button", "保存", "btn-v2 btn-sure-v2"),
                      node("static", "发布", "btn-v2 btn-sure-v2")])
        self.assertIs(ui.publish_button(), target)

    def test_publish_button_supports_unnamed_button_with_exact_child_text(self):
        target = node("push button", css="btn-v2 btn-sure-v2",
                      children=[node("static", "发布")])
        self.assertIs(self.ui([target]).publish_button(), target)

    def test_publish_button_does_not_accept_partial_classes_or_text(self):
        for css, text in (("btn-sure-v2", "发布"), ("btn-v2", "发布"),
                          ("btn-v2 btn-sure-v2", "取消发布"),
                          ("btn-v2 btn-sure-v2", "确认发布")):
            with self.subTest(css=css, text=text):
                ui = self.ui([node("push button", text, css)])
                with self.assertRaises(PublicationPause):
                    ui.publish_button()

    def test_missing_or_duplicate_observed_publish_buttons_block_click(self):
        for buttons in ([], [node("push button", "发布", "btn-v2 btn-sure-v2")
                             for _ in range(2)]):
            ui = self.ui(buttons)
            clicked = []
            ui.click = clicked.append
            with self.assertRaises(PublicationPause):
                ui.submit_once()
            self.assertEqual(clicked, [])

    def test_submit_readiness_and_click_use_the_observed_button(self):
        target = node("push button", "发布", "btn-v2 btn-sure-v2")
        ui = self.ui([node("push button", "发布"), target])
        ui.has_verification = lambda: False
        clicked = []
        ui.pointer_click = lambda x, y, validate: (validate(), clicked.append(ui.publish_button()))
        ui.assert_submit_ready()
        ui.submit_once()
        self.assertEqual(clicked, [target])

    def test_disabled_observed_publish_button_blocks_readiness(self):
        target = node("push button", "发布", "btn-v2 btn-sure-v2")
        target.enabled = False
        ui = self.ui([target])
        ui.has_verification = lambda: False
        with self.assertRaisesRegex(PublicationPause, "不可用"):
            ui.assert_submit_ready()

    def test_submit_resolves_replaced_button_instead_of_reusing_stale_node(self):
        original = node("push button", "发布", "btn-v2 btn-sure-v2")
        replacement = node("push button", "发布", "btn-v2 btn-sure-v2")
        replacement.queryComponent = lambda: None
        roots = [original]
        ui = self.ui(roots)
        ui.has_verification = lambda: False
        ui.assert_submit_ready()
        roots[:] = [replacement]
        clicked = []
        ui.pointer_click = lambda x, y, validate: (validate(), clicked.append(ui.publish_button()))
        ui.submit_once()
        self.assertEqual(clicked, [replacement])

    def test_placeholder_input_is_scoped_to_exact_form_row(self):
        title = node("entry", "请填写职位名称，如销售专员")
        description = node("entry", "请勿填写联系方式")
        ui = self.ui([row("职位名称", [title]), row("职位描述", [description])])
        self.assertIs(ui.field("职位名称"), title)
        self.assertIs(ui.field("职位描述"), description)

    def test_duplicate_form_rows_never_select_first(self):
        ui = self.ui([row("职位名称", []), row("职位名称", [])])
        with self.assertRaises(PublicationPause):
            ui.field("职位名称")

    def test_company_spacing_is_normalized_only_in_label(self):
        ui = self.ui([row("公\u00a0\u00a0司", [node("static", "平台·公司")]),
            node(css="user-name", children=[node("static", "招聘者")])])
        self.assertEqual(ui.identity(), {"招聘者": "招聘者", "公司名称": "平台·公司"})

    def test_custom_select_ignores_icon_but_preserves_selected_text(self):
        ui = self.ui([])
        self.assertEqual(ui.value(select("1-3年")), "1-3年")

    def test_unnamed_options_are_matched_inside_unique_dropdown(self):
        option = node("list item", css="ui-select-item", children=[node("static", "本科")])
        control = select("请选择最低学历")
        ui = self.ui([node(css="ui-select-dropdown", children=[option])])
        clicked = []
        ui.click = clicked.append
        ui.choose(control, "本科", "学历")
        self.assertEqual(clicked, [control, option])

    def test_unsupported_graduate_experience_is_not_substituted(self):
        options = [node("list item", css="ui-select-item", children=[node("static", value)])
            for value in ("不限", "1年以内", "1-3年")]
        ui = self.ui([node(css="ui-select-dropdown", children=options)])
        clicked = []
        ui.click = clicked.append
        with self.assertRaisesRegex(PublicationPause, "不支持.*应届生"):
            ui.choose(select("请选择经验要求"), "应届生", "经验")
        self.assertEqual(len(clicked), 1)

    def test_duplicate_dropdowns_block_option_selection(self):
        ui = self.ui([node(css="ui-select-dropdown"), node(css="ui-select-dropdown")])
        ui.click = lambda _: None
        with self.assertRaises(PublicationPause):
            ui.choose(select("最低月薪"), "6k", "最低薪资")

    def test_salary_rechecks_dynamic_controls_after_each_selection(self):
        controls = [select("最低月薪")]
        ui = self.ui([])
        ui.salary_controls = lambda: controls
        choices = []
        def choose(control, expected, label):
            choices.append((expected, label))
            control.children[0].name = expected
            if len(controls) == 1:
                controls.extend([select("7k"), select("12个月")])
        ui.choose = choose
        ui.salary(6, 9, 13)
        self.assertEqual(choices, [("6k", "最低薪资"), ("9k", "最高薪资"), ("13个月", "薪资月数")])

    def test_salary_structure_changes_are_rejected(self):
        for values in (("6k", "12个月"), ("6k", "9k", "12薪"), ("6k", "面议", "12个月")):
            ui = self.ui([row("薪资范围", [select(value) for value in values])])
            with self.assertRaises(PublicationPause):
                ui.salary_controls()

    def test_address_city_is_not_claimed_as_exact_existing_address(self):
        ui = self.ui([])
        ui.field = lambda _: node("entry")
        ui.value = lambda _: "杭州余杭区平台已有地址"
        with self.assertRaisesRegex(PublicationPause, "工作地址需核对"):
            ui.address("杭州")
        ui.address("杭州余杭区平台已有地址")

    def test_assistant_requires_its_observed_explanatory_region(self):
        checkbox = node("check box")
        ui = self.ui([node(css="vip-phone-assistant", children=[checkbox,
            node("static", "电话交换助手：平台号码")])])
        self.assertIs(ui.assistant(), checkbox)

    def test_unknown_unlabeled_checkbox_is_not_accepted_as_assistant(self):
        ui = self.ui([node(css="vip-phone-assistant", children=[node("check box")])])
        with self.assertRaises(PublicationPause):
            ui.assistant()

    def test_unknown_form_row_blocks_snapshot(self):
        ui = self.ui([row("招聘类型", [node(css="job-type-item", children=[node("static", "社招全职")])]), row("新增收费选项", [])])
        with self.assertRaisesRegex(PublicationPause, "尚未适配的表单行"):
            ui.read_fields()

    def test_value_wait_times_out_without_claiming_success(self):
        ui = self.ui([])
        with patch("boss_service.boss_form.time.monotonic", side_effect=[0, 6]):
            with self.assertRaisesRegex(PublicationPause, "回读未生效"):
                ui.wait_value(lambda: select("6k"), "9k", "薪资")
