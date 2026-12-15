import unittest
from types import SimpleNamespace
from unittest.mock import patch

from boss_service.protocol import AgentError, action
from boss_service.sms_login import BossSmsLogin
from boss_service.publication import PublicationPause
from test_boss_form import node


class SmsLoginTests(unittest.TestCase):
    def ui(self, workflow=BossSmsLogin):
        ui = object.__new__(workflow)
        ui.phone = None
        ui.next_send = 0
        ui.login_attempted = False
        ui.check = lambda: None
        ui.assert_origin = lambda: None
        ui.a = SimpleNamespace(STATE_CHECKED="checked", STATE_ENABLED="enabled", STATE_SHOWING="showing")
        self.checked = True
        self.phone = node("entry", "手机号")
        self.code = node("entry", "短信验证码")
        self.policy = node("check box", css="agree-policy")
        self.policy.getState = lambda: SimpleNamespace(contains=lambda _: self.checked)
        self.send_text = node("static", "发送验证码")
        self.send = node(css="btn-sms", children=[self.send_text])
        self.login = node("push button", "登录/注册")
        self.recruiter = node("static", "我要招聘")
        self.roots = [self.phone, self.code, self.policy, self.send, self.login, self.recruiter]
        ui.nodes = lambda: [n for root in self.roots for n in ui.walk(root)]
        self.values = {self.phone: "", self.code: ""}
        ui.value = lambda n: self.values[n]
        ui.fill = lambda label, value: self.values.update({self.phone if label == "手机号" else self.code: value})
        self.clicked = []
        def click(n):
            self.clicked.append(n)
            if n is self.policy:
                self.checked = True
            if n is self.send:
                self.send_text.name = "60s"
        ui.observed_click = click
        ui.click = click
        return ui

    def test_strict_phone_code_and_policy_validation(self):
        for value in ({"kind": "sms_request", "phone": "13800000000", "acceptPolicy": False},
                      {"kind": "sms_request", "phone": "123", "acceptPolicy": True},
                      {"kind": "sms_login", "code": "12345"},
                      {"kind": "sms_login", "code": "１２３４５６"},
                      {"kind": "sms_login", "code": "123456", "extra": True}):
            with self.assertRaises(AgentError):
                action(value)
        self.assertEqual(action({"kind": "sms_login", "code": "123456"})["code"], "123456")

    def test_explicit_send_fills_phone_checks_policy_and_sends_once(self):
        ui = self.ui()
        self.checked = False
        self.assertEqual(ui.send("13800000000")["state"], "awaiting_code")
        self.assertEqual(self.values[self.phone], "13800000000")
        self.assertEqual(self.clicked, [self.recruiter, self.policy, self.send])
        with self.assertRaises(PublicationPause):
            ui.send("13800000000")
        self.assertEqual(self.clicked.count(self.send), 1)

    def test_send_relocates_controls_after_form_rerender(self):
        ui = self.ui()
        original_fill = ui.fill
        original_send = self.send
        def fill(label, value):
            original_fill(label, value)
            self.send_text = node("static", "发送验证码")
            self.send = node(css="btn-sms", children=[self.send_text])
            self.roots[self.roots.index(original_send)] = self.send
        ui.fill = fill
        self.assertEqual(ui.send("13800000000")["state"], "awaiting_code")
        self.assertNotIn(original_send, self.clicked)
        self.assertIn(self.send, self.clicked)

    def test_uncertain_send_does_not_report_success_or_retry(self):
        ui = self.ui()
        ui.observed_click = self.clicked.append
        with patch("boss_service.sms_login.time.sleep"):
            result = ui.execute({"kind": "sms_request", "phone": "13800000000"})
        self.assertEqual(result["state"], "needs_attention")
        self.assertEqual(self.clicked.count(self.send), 1)
        self.assertGreater(ui.next_send, 0)

    def test_code_login_is_single_shot_and_phone_bound(self):
        ui = self.ui()
        ui.send("13800000000")
        self.assertEqual(ui.login("123456")["state"], "login_clicked")
        self.assertEqual(self.values[self.code], "123456")
        with self.assertRaises(PublicationPause):
            ui.login("123456")
        self.assertEqual(self.clicked.count(self.login), 1)

    def test_changed_phone_blocks_login(self):
        ui = self.ui()
        ui.send("13800000000")
        self.values[self.phone] = "13900000000"
        with self.assertRaises(PublicationPause):
            ui.login("123456")
        self.assertNotIn(self.login, self.clicked)

    def test_challenge_is_not_bypassed(self):
        ui = self.ui()
        self.roots.append(node("static", "安全验证"))
        result = ui.execute({"kind": "sms_request", "phone": "13800000000"})
        self.assertEqual(result["state"], "needs_attention")
        self.assertEqual(self.clicked, [])

    def test_ambiguous_phone_never_sends(self):
        ui = self.ui()
        self.roots.append(node("entry", "手机号"))
        result = ui.execute({"kind": "sms_request", "phone": "13800000000"})
        self.assertEqual(result["state"], "needs_attention")
        self.assertEqual(self.clicked, [])

    def test_send_node_supports_only_one_observed_action(self):
        ui = self.ui()
        performed = []
        self.send.queryAction = lambda: SimpleNamespace(nActions=2,
            getName=lambda i: ("clickAncestor", "showContextMenu")[i], doAction=lambda i: performed.append(i) or True)
        BossSmsLogin.observed_click(ui, self.send)
        self.assertEqual(performed, [0])

    def auth_ui(self, url="https://www.zhipin.com/web/chat/index"):
        ui = self.ui()
        ui.document = lambda: SimpleNamespace(queryDocument=lambda: SimpleNamespace(getAttributeValue=lambda _: url))
        self.roots = [node("link", "职位管理"), node("link", "沟通")]
        return ui

    def test_dashboard_navigation_verifies_even_when_spa_keeps_login_route(self):
        ui = self.auth_ui()
        result = ui.guided({"kind": "verify_login"})
        self.assertTrue(result["loginVerified"])
        self.roots.pop()
        self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])
        ui = self.auth_ui("https://www.zhipin.com/web/user/")
        self.assertTrue(ui.guided({"kind": "verify_login"})["loginVerified"])
        self.roots.pop()
        self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])

    def test_remaining_login_form_or_challenge_never_verifies(self):
        for extra in (node("entry", "手机号"), node("static", "安全验证"), node("static", "验证码错误，请重试")):
            ui = self.auth_ui()
            self.roots.append(extra)
            self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])

    def test_untrusted_or_unreadable_page_never_verifies(self):
        ui = self.auth_ui()
        ui.document = lambda: (_ for _ in ()).throw(PublicationPause("非受信任页面"))
        self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])

    def test_current_recruiter_message_navigation_verifies_without_clicking(self):
        ui = self.auth_ui("https://www.zhipin.com/web/frame/recommend")
        self.roots = [node("link", "职位管理"), node("link", "推荐牛人"), node("link", "消息")]
        self.assertTrue(ui.guided({"kind": "verify_login"})["loginVerified"])
        self.assertEqual(self.clicked, [])
        self.roots.append(node("static", "安全验证"))
        self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])

    def test_mode_selection_never_counts_as_verified_even_on_authenticated_page(self):
        ui = self.auth_ui()
        result = ui.guided({"kind": "login_mode", "mode": "qr"})
        self.assertFalse(result["loginVerified"])
        self.assertEqual(result["loginFeedback"]["stage"], "authenticated")

    def test_qr_requires_visible_image_and_title_and_never_verifies_scan(self):
        ui = self.auth_ui("https://www.zhipin.com/web/user/")
        image = node("image")
        image.getAttributes = lambda: ["src:blob:https://www.zhipin.com/synthetic"]
        title = node("static", "BOSS直聘APP扫码登录")
        self.roots = [title, image]
        result = ui.guided({"kind": "login_mode", "mode": "qr"})
        self.assertEqual(result["loginFeedback"]["stage"], "qr_ready")
        self.assertFalse(result["loginVerified"])
        self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])
        image.getState = lambda: SimpleNamespace(contains=lambda _: False)
        result = ui.guided({"kind": "login_mode", "mode": "qr"})
        self.assertEqual(result["loginFeedback"]["state"], "needs_attention")
        self.assertNotIn("stage", result["loginFeedback"])
        self.assertEqual(self.clicked, [])

    def test_qr_switch_waits_for_visible_image_after_one_click(self):
        ui = self.auth_ui("https://www.zhipin.com/web/user/")
        switch = node("link", "APP扫码登录")
        image = node("image")
        image.getAttributes = lambda: ["src:blob:https://www.zhipin.com/synthetic"]
        self.roots = [switch]
        def ready_after_click(n):
            self.clicked.append(n)
            self.roots = [node("static", "BOSS直聘APP扫码登录"), image]
        ui.observed_click = ready_after_click
        with patch("boss_service.sms_login.time.sleep"):
            result = ui.guided({"kind": "login_mode", "mode": "qr"})
        self.assertEqual(result["loginFeedback"]["stage"], "qr_ready")
        self.assertEqual(self.clicked, [switch])

    def test_message_label_inside_sidebar_link_verifies_recruiter_workspace(self):
        ui = self.auth_ui("https://www.zhipin.com/web/frame/recommend")
        label = node("static", "消息")
        link = node("link", children=[label])
        self.roots = [node("link", "职位管理"), node("link", "推荐牛人"), link]
        self.assertTrue(ui.guided({"kind": "verify_login"})["loginVerified"])
        self.assertEqual(self.clicked, [])
        for blocker in (node("static", "安全验证"), node("entry", "手机号")):
            self.roots.append(blocker)
            self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])
            self.roots.pop()
        label.getState = lambda: SimpleNamespace(contains=lambda _: False)
        self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])
        self.roots[-1] = node("static", "消息")
        self.assertFalse(ui.guided({"kind": "verify_login"})["loginVerified"])

    def test_guided_commands_are_strict(self):
        for value in ({"kind": "login_mode", "mode": "password"}, {"kind": "verify_login", "loginVerified": True}):
            with self.assertRaises(AgentError):
                action(value)
        self.assertEqual(action({"kind": "verify_login"}), {"kind": "verify_login"})
