import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from boss_service.accessibility import BossAccessibility, control_name
from boss_service.publication import PublicationPause


class Node:
    def __init__(self, role, name="", children=(), enabled=True):
        self.role, self.name, self.children, self.enabled = role, name, list(children), enabled

    def getRoleName(self):
        return self.role

    def getState(self):
        return SimpleNamespace(contains=lambda state: state in ("showing", "visible") or (state == "enabled" and self.enabled))

    def getRelationSet(self):
        return []

    def __iter__(self):
        return iter(self.children)


class AccessibilityTests(unittest.TestCase):
    def test_actual_boss_login_page_is_detected_with_multiple_markers(self):
        ui = self.ui([Node("static", "验证码登录/注册"), Node("link", "APP扫码登录"),
                      Node("push button", "登录/注册")])
        self.assertTrue(BossAccessibility.has_verification(ui))

    def test_each_login_and_challenge_marker_is_detected(self):
        for label in ("手机号登录", "扫码登录", "验证码登录/注册", "APP扫码登录", "登录/注册",
                      "微信登录/注册", "安全验证", "请完成安全验证", "滑动验证"):
            with self.subTest(label=label):
                self.assertTrue(BossAccessibility.has_verification(self.ui([Node("static", label)])))

    def test_authenticated_navigation_and_partial_text_are_not_login_markers(self):
        ui = self.ui([Node("link", "职位管理"), Node("link", "推荐牛人"),
                      Node("static", "负责登录/注册流程的开发")])
        self.assertFalse(BossAccessibility.has_verification(ui))

    def test_non_showing_login_marker_is_ignored(self):
        node = Node("static", "验证码登录/注册")
        node.getState = lambda: SimpleNamespace(contains=lambda state: state == "visible")
        self.assertFalse(BossAccessibility.has_verification(self.ui([node])))

    def test_login_page_pauses_before_waiting_or_using_underlying_navigation(self):
        for nodes in ([Node("static", "验证码登录/注册")],
                      [Node("static", "验证码登录/注册"), Node("link", "职位管理")]):
            ui = self.ui(nodes)
            ui.check = lambda: None
            ui.has_verification = lambda: BossAccessibility.has_verification(ui)
            with patch("boss_service.accessibility.time.sleep") as sleep:
                with self.assertRaisesRegex(PublicationPause, "完成登录或验证"):
                    ui.wait_control(("职位管理",), ("link",))
                sleep.assert_not_called()

    def test_icon_font_prefix_is_removed_only_for_control_matching(self):
        self.assertEqual(control_name("\ue161 发布职位"), "发布职位")
        self.assertEqual(control_name("取消发布职位"), "取消发布职位")
        ui = self.ui([Node("push button", "\ue161 发布职位")])
        self.assertEqual(ui.one(("发布职位",), ("push button",)).name, "\ue161 发布职位")

    def test_real_chromium_link_jump_is_a_unique_navigation_action(self):
        ui = self.ui([])
        ui.document = lambda: None
        performed = []
        node = Node("link", "职位管理")
        node.queryAction = lambda: SimpleNamespace(nActions=2, getName=lambda i: ("jump", "showContextMenu")[i],
            doAction=lambda i: performed.append(i) or True)
        with patch("boss_service.accessibility.time.sleep"):
            ui.click(node)
        self.assertEqual(performed, [0])

    def test_publication_action_is_traced_once_without_inferred_success(self):
        for accepted in (True, False):
            ui = self.ui([])
            ui.document = lambda: None
            events, calls = [], []
            ui.diagnostics = lambda stage, **detail: events.append((stage, detail))
            node = Node("push button", "publish")
            node.queryAction = lambda: SimpleNamespace(nActions=1, getName=lambda i: "click",
                doAction=lambda i: calls.append(i) or accepted)
            ui.publish_button = lambda: node
            ui._publication_click = True
            with patch("boss_service.accessibility.time.sleep"):
                if accepted:
                    ui.click(node)
                else:
                    with self.assertRaises(PublicationPause):
                        ui.click(node)
            self.assertEqual(calls, [0])
            self.assertEqual(events[-1], ("action_returned", {"accepted": accepted}))
            self.assertTrue(ui._publication_click)

    def test_evidence_captures_button_bounds_but_excludes_editable_feedback(self):
        button = Node("push button", "发布")
        button.getAttributes = lambda: ["class:btn-v2 btn-sure-v2"]
        button.queryComponent = lambda: SimpleNamespace(getExtents=lambda coords: SimpleNamespace(x=10, y=900, width=100, height=40))
        feedback = Node("alert", children=[Node("static", "validation message"), Node("entry", "private job description")])
        feedback.getAttributes = lambda: []
        ui = self.ui([button, feedback])
        ui.a.DESKTOP_COORDS = 0
        evidence = ui.publication_evidence()
        self.assertEqual(evidence["publishButtons"][0]["bounds"]["y"], 900)
        self.assertTrue(evidence["publishButtons"][0]["enabled"])
        self.assertEqual(evidence["feedback"], [{"role": "alert", "text": ["validation message"]}])
        self.assertNotIn("private job description", str(evidence))

    def test_empty_initial_accessibility_tree_is_waited_for_without_clicking(self):
        ui = self.ui([])
        ui.check = lambda: None
        document = Node("document web")
        app = Node("application", children=[document])
        ui.surface = SimpleNamespace(documents=Mock(side_effect=[[], [], [app]]))
        with patch("boss_service.accessibility.time.sleep") as sleep:
            self.assertIs(ui.document_node(), document)
        self.assertEqual(sleep.call_count, 2)

    def test_initial_accessibility_wait_is_bounded(self):
        ui = self.ui([])
        ui.check = lambda: None
        ui.surface = SimpleNamespace(documents=lambda: [])
        with patch("boss_service.accessibility.time.sleep"), patch("boss_service.accessibility.time.monotonic", side_effect=[0, 21]):
            with self.assertRaisesRegex(PublicationPause, "加载超时"):
                ui.document_node()

    def test_nested_documents_are_not_counted_as_extra_windows(self):
        ui = self.ui([])
        frame = Node("document frame")
        document = Node("document web", children=[frame])
        self.assertEqual(ui.document_roots([Node("application", children=[document])]), [document])

    def test_separate_windows_remain_ambiguous(self):
        ui = self.ui([])
        documents = [Node("document web"), Node("document web")]
        self.assertEqual(ui.document_roots([Node("application", children=documents)]), documents)

    def test_foreign_iframe_controls_are_not_used(self):
        ui = self.ui([])
        foreign = Node("document frame", children=[Node("push button", "发布")])
        same = Node("document frame", children=[Node("entry", "职位名称")])
        document = Node("document web", children=[same, foreign])
        ui.document = lambda: document
        def trusted(node):
            if node is foreign:
                raise PublicationPause("untrusted")
            return node
        ui.trusted_document = trusted
        nodes = BossAccessibility.nodes(ui)
        self.assertIn(same.children[0], nodes)
        self.assertNotIn(foreign.children[0], nodes)

    def test_navigation_waits_for_each_screen_without_repeating_clicks(self):
        ui = self.ui([])
        ui.check = lambda: None
        navigation = Node("link", "职位管理")
        publish = Node("push button", "发布岗位")
        title = Node("entry", "职位名称")
        clicked = []
        attempts = {}
        def find(values, roles, optional=False):
            label = values[0]
            attempts[label] = attempts.get(label, 0) + 1
            if label == "职位名称":
                return title if len(clicked) == 2 else None
            node = navigation if label == "职位管理" else publish
            return node if attempts[label] > 1 else None
        ui.one = find
        ui.click = clicked.append
        with patch("boss_service.accessibility.time.sleep"):
            ui.open_publication()
        self.assertEqual(clicked, [navigation, publish])

    def test_labeled_entry_and_its_static_label_do_not_count_as_two_form_fields(self):
        ui = self.ui([Node("entry", "职位名称"), Node("static", "职位名称")])
        ui.open_publication()

    def ui(self, nodes):
        ui = object.__new__(BossAccessibility)
        ui.a = SimpleNamespace(STATE_SHOWING="showing", STATE_VISIBLE="visible", STATE_ENABLED="enabled", STATE_EDITABLE="editable")
        ui.nodes = lambda: nodes
        ui.assert_origin = lambda: None
        ui.has_verification = lambda: False
        return ui

    def test_only_exact_https_platform_origin_is_accepted(self):
        for url, allowed in (("https://www.zhipin.com/web/boss/", True), ("http://www.zhipin.com/", False),
                             ("https://www.zhipin.com.evil.invalid/", False), ("https://evil.invalid/?www.zhipin.com", False),
                             ("file:///tmp/form.html", False), ("https://www.zhipin.com:444/", False)):
            ui = object.__new__(BossAccessibility)
            ui.check = lambda: None
            doc = SimpleNamespace(queryDocument=lambda: SimpleNamespace(getAttributeValue=lambda _: url))
            ui.document_node = lambda: doc
            if allowed:
                self.assertIs(BossAccessibility.document(ui), doc)
            else:
                with self.assertRaises(PublicationPause):
                    BossAccessibility.document(ui)

    def test_trusted_document_refreshes_accessibility_cache_before_reading_uri(self):
        ui = object.__new__(BossAccessibility)
        ui.check = lambda: None
        state = {"uri": "about:blank"}
        refreshes = 0

        def clear_cache():
            nonlocal refreshes
            refreshes += 1
            if refreshes == 2:
                state["uri"] = "https://www.zhipin.com/web/boss/"

        doc = SimpleNamespace(clear_cache=clear_cache,
                              queryDocument=lambda: SimpleNamespace(getAttributeValue=lambda _: state["uri"]))
        with patch("boss_service.accessibility.time.sleep"):
            self.assertIs(ui.trusted_document(doc), doc)
        self.assertEqual(refreshes, 2)

    def test_persistent_blank_document_times_out_without_trusting_it(self):
        ui = object.__new__(BossAccessibility)
        ui.check = lambda: None
        doc = SimpleNamespace(clear_cache=lambda: None,
                              queryDocument=lambda: SimpleNamespace(getAttributeValue=lambda _: "about:blank"))
        with patch("boss_service.accessibility.time.monotonic", side_effect=(0, 6)), \
                patch("boss_service.accessibility.time.sleep"):
            with self.assertRaises(PublicationPause):
                ui.trusted_document(doc)

    def test_duplicate_control_labels_fail_instead_of_selecting_first(self):
        ui = self.ui([Node("push button", "发布"), Node("push button", "发布")])
        with self.assertRaises(PublicationPause):
            ui.one(("发布",), ("push button",))

    def test_unknown_platform_input_blocks_readback(self):
        ui = self.ui([Node("entry", "新增必填字段")])
        with self.assertRaisesRegex(PublicationPause, "尚未适配"):
            ui.read_fields()

    def test_unknown_checkbox_blocks_readback(self):
        ui = self.ui([Node("check box", "同意付费")])
        with self.assertRaises(PublicationPause):
            ui.read_fields()

    def test_preexisting_optional_job_type_is_part_of_the_confirmation_snapshot(self):
        nodes = [Node("combo box", "职位类型")]
        ui = self.ui(nodes)
        ui.field = lambda label: Node("entry", label)
        ui.value = lambda node: "实际职位类型" if node.name == "职位类型" else "actual"
        self.assertEqual(ui.read_fields()["职位类型"], "实际职位类型")

    def test_inline_assistant_entitlement_denial_does_not_block_job_submission(self):
        ui = self.ui([Node("static", "暂无权限"), Node("push button", "发布")])
        ui.assert_submit_ready()

    def test_visible_purchase_or_unknown_modal_blocks_the_final_click(self):
        for role in ("dialog", "alert"):
            ui = self.ui([Node(role, "开通权益"), Node("push button", "发布")])
            with self.assertRaises(PublicationPause):
                ui.assert_submit_ready()

    def test_disabled_publish_button_requires_attention_without_a_click(self):
        ui = self.ui([Node("push button", "发布", enabled=False)])
        with self.assertRaises(PublicationPause):
            ui.assert_submit_ready()

    def test_success_words_inside_jd_never_count_as_a_platform_receipt(self):
        ui = self.ui([Node("text", "发布成功")])
        self.assertIsNone(ui.result_marker())
        ui = self.ui([Node("status bar", children=[Node("static", "发布成功")])])
        self.assertEqual(ui.result_marker(), "submitted")

    def test_an_already_visible_platform_receipt_blocks_reposting(self):
        ui = self.ui([Node("push button", "发布"), Node("status bar", children=[Node("static", "发布成功")])])
        with self.assertRaises(PublicationPause):
            ui.assert_submit_ready()

    def test_offscreen_receipt_is_currently_not_detected(self):
        receipt = Node("status bar", children=[Node("static", "发布成功")])
        receipt.getState = lambda: SimpleNamespace(contains=lambda state: state == "visible")
        self.assertIsNone(self.ui([receipt]).result_marker())

    def test_inline_validation_is_not_a_success_receipt(self):
        error = Node("section", children=[Node("static", "请选择职位类型")])
        self.assertIsNone(self.ui([error]).result_marker())

    def test_delayed_receipt_is_read_without_repeating_submit(self):
        ui = self.ui([])
        ui.result_marker = Mock(side_effect=[None] * 15 + ['submitted'])
        with patch('boss_service.accessibility.time.sleep'):
            self.assertEqual(ui.result(), 'submitted')
        self.assertEqual(ui.result_marker.call_count, 16)

    def test_receipt_wait_is_bounded_and_does_not_infer_success(self):
        ui = self.ui([])
        ui.result_marker = Mock(return_value=None)
        with patch('boss_service.accessibility.time.sleep'):
            self.assertEqual(ui.result(), 'unknown')
        self.assertEqual(ui.result_marker.call_count, 40)
