"""Guided QR and one-shot SMS login over trusted accessibility controls."""
import re
import time
from urllib.parse import urlparse

from .accessibility import BossAccessibility, clean, control_name
from .boss_form import classes
from .publication import PublicationPause


class BossSmsLogin(BossAccessibility):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.phone = None
        self.next_send = 0
        self.login_attempted = False

    def verification(self):
        self.check()
        doc = self.document()
        uri = urlparse(doc.queryDocument().getAttributeValue("URI"))
        nodes = self.nodes()
        if self.challenge(nodes):
            return {"state": "needs_attention", "reason": "请在下方 BOSS 画面中完成安全验证，然后继续核验登录。"}
        errors = ("验证码错误", "验证码已过期", "验证码不正确", "验证码失效", "账号异常")
        if any(any(marker in clean(n.name) for marker in errors) for n in nodes):
            return {"state": "needs_attention", "reason": "平台未接受本次登录，请核对验证码、有效期及账号状态后重试。"}
        login_visible = any(n.getRoleName() == "entry" and clean(n.name) in ("手机号", "短信验证码") for n in nodes)
        controls = {control_name(n.name) for n in nodes if n.getRoleName() in ("link", "push button", "menu item")}
        # Some sidebar links expose the message label only as a static child.
        has_messages = bool(controls.intersection(("沟通", "消息"))) or (
            "推荐牛人" in controls and any(
                child is not None and child.getRoleName() == "static"
                and control_name(child.name) in ("沟通", "消息")
                and child.getState().contains(self.a.STATE_SHOWING)
                for link in nodes if link.getRoleName() == "link" and link.getState().contains(self.a.STATE_SHOWING)
                for child in link
            )
        )
        # A URL, cookie, QR scan, or click alone never establishes recruiter login.
        # The SPA may keep /web/user/ in the address bar after rendering the recruiter workspace.
        # Require the distinctive dashboard navigation pair and no login form instead of trusting a route.
        if not login_visible and "职位管理" in controls and has_messages:
            return {"state": "ready", "stage": "authenticated", "reason": "已识别到 BOSS 招聘端登录状态。"}
        return {"state": "verifying", "reason": "正在等待 BOSS 确认登录状态，请稍候。"}

    def select_mode(self, mode):
        self.check()
        self.assert_origin()
        evidence = self.verification()
        if evidence["state"] == "ready":
            return {"state": "ready", "stage": "authenticated", "reason": "已存在平台会话，请核验并保存。"}
        if evidence["state"] == "needs_attention":
            return evidence
        if mode == "qr" and self.qr_visible():
            return {"state": "ready", "stage": "qr_ready", "reason": "请使用 BOSS App 扫码，完成后点击已扫码并确认。"}
        labels = ("扫码登录", "APP扫码登录") if mode == "qr" else ("手机号登录", "验证码登录/注册")
        candidates = [n for n in self.nodes() if clean(n.name) in labels]
        if candidates:
            self.observed_click(self.unique(candidates, "登录方式切换"))
            time.sleep(.25)
        elif mode == "qr":
            raise PublicationPause("未找到可确认的扫码切换控件，请在下方 BOSS 画面中切换到二维码登录。")
        if mode == "sms":
            self.assert_login()
        else:
            for _ in range(12):
                self.check()
                if self.qr_visible():
                    break
                time.sleep(.25)
            else:
                raise PublicationPause("尚未识别到完整二维码，请查看下方 BOSS 画面并刷新二维码。")
        return {"state": "ready", "stage": "qr_ready" if mode == "qr" else "sms_ready", "reason": "请使用 BOSS App 扫码，完成后点击已扫码并确认。" if mode == "qr" else "请输入手机号并确认协议。"}

    def qr_visible(self):
        nodes = self.nodes()
        return (any(clean(n.name) == "BOSS直聘APP扫码登录" and n.getState().contains(self.a.STATE_SHOWING) for n in nodes)
                and any(n.getRoleName() == "image" and n.getState().contains(self.a.STATE_SHOWING) and any(a.startswith("src:blob:https://www.zhipin.com/") for a in n.getAttributes()) for n in nodes))

    def guided(self, command):
        try:
            feedback = self.select_mode(command["mode"]) if command["kind"] == "login_mode" else self.verification()
            return {"loginFeedback": feedback, "loginVerified": command["kind"] == "verify_login" and feedback["state"] == "ready"}
        except PublicationPause as error:
            return {"loginFeedback": {"state": "needs_attention", "reason": error.reason}, "loginVerified": False}
        except Exception:
            return {"loginFeedback": {"state": "needs_attention", "reason": "暂时无法核验平台登录状态，请查看 BOSS 画面后重试；尚未保存。"}, "loginVerified": False}

    def unique(self, nodes, label):
        if len(nodes) != 1:
            raise PublicationPause("登录控件未找到或不唯一：" + label)
        return nodes[0]

    def challenge(self, nodes=None):
        return any(clean(n.name) in ("安全验证", "请完成安全验证", "滑动验证", "请完成下方验证")
                   for n in (self.nodes() if nodes is None else nodes))

    def assert_login(self):
        self.check()
        self.assert_origin()
        self.one(("手机号",), ("entry",))
        self.one(("短信验证码",), ("entry",))
        self.one(("登录/注册",), ("push button",))
        if self.challenge():
            raise PublicationPause("请先在下方 BOSS 画面中完成安全验证，再继续。")

    def observed_click(self, node):
        # BOSS exposes its send-code text as static/clickAncestor, not a button.
        self.check()
        self.assert_origin()
        if not node.getState().contains(self.a.STATE_ENABLED):
            raise PublicationPause("登录控件当前不可用，请检查平台提示。")
        actions = node.queryAction()
        matches = [i for i in range(actions.nActions) if actions.getName(i).lower() in ("click", "press", "activate", "check", "clickancestor", "jump")]
        if len(matches) != 1 or not actions.doAction(matches[0]):
            raise PublicationPause("登录控件操作结果不明，请查看平台画面，勿重复点击。")

    def send(self, phone):
        self.assert_login()
        if time.monotonic() < self.next_send:
            raise PublicationPause("验证码请求间隔不足 60 秒，请查看手机或完成平台安全验证，勿重复发送。")
        self.observed_click(self.one(("我要招聘",), ("static",)))
        send = self.unique([n for n in self.nodes() if "btn-sms" in classes(n)], "发送验证码")
        if not any(clean(n.name) == "发送验证码" for n in self.walk(send)):
            raise PublicationPause("平台验证码正在倒计时，请勿重复发送。")
        self.fill("手机号", phone)
        policy = self.unique([n for n in self.nodes() if n.getRoleName() == "check box" and "agree-policy" in classes(n)], "BOSS 用户协议")
        if not policy.getState().contains(self.a.STATE_CHECKED):
            self.observed_click(policy)
        policy = self.unique([n for n in self.nodes() if n.getRoleName() == "check box" and "agree-policy" in classes(n)], "BOSS 用户协议")
        if not policy.getState().contains(self.a.STATE_CHECKED):
            raise PublicationPause("平台协议勾选未生效，请在 BOSS 页面核对。")
        self.assert_login()
        if self.value(self.one(("手机号",), ("entry",))) != phone:
            raise PublicationPause("手机号填写未生效，请在 BOSS 页面核对。")
        send = self.unique([n for n in self.nodes() if "btn-sms" in classes(n)], "发送验证码")
        if not any(clean(n.name) == "发送验证码" for n in self.walk(send)):
            raise PublicationPause("平台验证码正在倒计时，请勿重复发送。")
        self.phone = phone
        self.login_attempted = False
        # Consume before an external side effect. Never resend on an uncertain reply.
        self.next_send = time.monotonic() + 60
        self.observed_click(send)
        for _ in range(12):
            self.check()
            if self.challenge():
                raise PublicationPause("验证码请求需要安全验证，请在下方 BOSS 画面完成；不要重复发送。")
            regions = [n for n in self.nodes() if "btn-sms" in classes(n)]
            if len(regions) == 1 and any(re.search(r"[0-9]+\s*[sS秒]", clean(n.name)) for n in self.walk(regions[0])):
                return {"state": "awaiting_code", "reason": "平台已进入验证码等待状态，请查看手机短信。"}
            time.sleep(.25)
        raise PublicationPause("已点击发送验证码，尚未识别到平台确认。请查看手机和平台提示，勿连续重发。")

    def login(self, code):
        self.assert_login()
        if not self.phone or self.value(self.one(("手机号",), ("entry",))) != self.phone:
            raise PublicationPause("手机号已变化或尚未请求验证码，请重新核对手机号。")
        if self.login_attempted:
            raise PublicationPause("已提交过本次登录，请先查看平台结果；需要重试时请重新请求验证码。")
        policy = self.unique([n for n in self.nodes() if n.getRoleName() == "check box" and "agree-policy" in classes(n)], "BOSS 用户协议")
        if not policy.getState().contains(self.a.STATE_CHECKED):
            raise PublicationPause("请先确认 BOSS 用户协议。")
        self.fill("短信验证码", code)
        self.login_attempted = True
        self.click(self.one(("登录/注册",), ("push button",)))
        return {"state": "login_clicked", "reason": "已提交验证码，正在等待平台确认登录。"}

    def execute(self, command):
        try:
            return self.send(command["phone"]) if command["kind"] == "sms_request" else self.login(command["code"])
        except PublicationPause as error:
            return {"state": "needs_attention", "reason": error.reason}
        except Exception:
            return {"state": "needs_attention", "reason": "平台登录操作结果不明，请查看平台画面；不会自动重试或重复发送。"}
