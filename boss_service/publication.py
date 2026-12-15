"""Fail-closed BOSS form workflow over the session's browser adapter."""
import hashlib
import json
import secrets
import time

from .protocol import AgentError
from .publication_details import validate_details, expected_fields

RECRUITMENT = {"social_full_time": "社招全职", "campus_graduate": "应届校园招聘",
               "internship": "实习生招聘", "part_time": "兼职招聘"}
EDUCATION = {"any": "不限", "junior_secondary": "初中及以下", "senior_secondary": "高中",
             "associate": "大专", "bachelor": "本科", "master": "硕士", "doctorate": "博士"}
EXPERIENCE = {"any": "不限", "graduate": "在校/应届", "under_1": "1年以内", "1_3": "1-3年",
              "3_5": "3-5年", "5_10": "5-10年", "over_10": "10年以上"}
EMPLOYMENT = {"social_full_time": "full_time", "campus_graduate": "full_time",
              "internship": "internship", "part_time": "part_time"}


class PublicationPause(Exception):
    def __init__(self, reason):
        self.reason = reason


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode()).hexdigest()


def validate_content(value):
    keys = {"title", "description", "location", "salaryMin", "salaryMax", "salaryMonths",
            "education", "experience", "employmentType", "recruitmentType", "phoneExchangeAssistant"}
    if not isinstance(value, dict) or not keys.issubset(value) or set(value) - keys - {"details"}:
        raise AgentError("PUBLICATION_CONTENT_INVALID")
    for key, maximum in (("title", 100), ("description", 5000), ("location", 500)):
        text = value[key]
        if not isinstance(text, str) or len(text) > maximum or any(ord(c) < 32 and c not in "\n\t" for c in text):
            raise AgentError("PUBLICATION_CONTENT_INVALID")
    if (any(not isinstance(value[key], str) for key in
            ("recruitmentType", "education", "experience", "phoneExchangeAssistant", "employmentType"))
            or not value["title"].strip() or not value["description"].strip()
            or value["recruitmentType"] not in RECRUITMENT or value["education"] not in EDUCATION
            or value["experience"] not in EXPERIENCE or value["phoneExchangeAssistant"] not in ("disabled", "requested")
            or value["employmentType"] not in ("full_time", "part_time", "internship")):
        raise AgentError("PUBLICATION_CONTENT_INVALID")
    if value["employmentType"] != EMPLOYMENT[value["recruitmentType"]]:
        raise AgentError("PUBLICATION_CONTENT_INVALID")
    lo, hi, months = value["salaryMin"], value["salaryMax"], value["salaryMonths"]
    if (type(lo) is not int or type(hi) is not int or not 1 <= lo <= hi <= 10_000_000
            or ((value["recruitmentType"] in ("social_full_time", "campus_graduate")
                 and (type(months) is not int or not 12 <= months <= 24))
                or (value["recruitmentType"] in ("internship", "part_time") and months is not None))):
        raise AgentError("PUBLICATION_CONTENT_INVALID")
    # Never silently round an unsupported salary option to another range.
    if value["recruitmentType"] not in ("internship", "part_time") and (lo % 1000 or hi % 1000):
        raise PublicationPause("当前薪资不是整千元选项，请按平台下拉选项调整草稿")
    validate_details(value)
    fixed = value["recruitmentType"] in ("campus_graduate", "internship")
    if (value["experience"] == "graduate") != fixed:
        raise AgentError("PUBLICATION_CONTENT_INVALID")
    return value.copy()


class BossPublication:
    def __init__(self, ui, binding, clock=time.monotonic, *, expected_identity=None):
        self.ui = ui
        self.binding = binding.copy()
        self.clock = clock
        self.pending = None
        self.consumed = False
        self.content = None
        self.expected_identity = None if expected_identity is None else expected_identity.copy()

    def trace(self, stage, **detail):
        try:
            callback = getattr(self.ui, "publication_trace", None)
            if callback:
                callback(stage, **detail)
        except Exception:
            pass

    def invalidate(self):
        self.pending = None

    def guard(self):
        self.ui.assert_origin()
        if self.ui.has_verification():
            raise PublicationPause("请先在平台画面完成登录或验证，再继续填表")

    def readback(self):
        self.guard()
        # All required values, account/company and optional address belong to the same document.
        return {"identity": self.ui.identity(), "fields": self.ui.read_fields(),
                "assistant": self.ui.assistant_state()}

    def prepare(self, content):
        if self.consumed:
            raise AgentError("PUBLICATION_ALREADY_SUBMITTED")
        self.invalidate()
        self.trace("prepare_started")
        try:
            content = validate_content(content)
            self.trace("prepare_validated")
            self.guard()
            self.trace("prepare_origin_checked")
            self.ui.open_publication()
            self.trace("prepare_form_opened")
            self.guard()
            original_identity = self.ui.identity()
            if self.expected_identity is not None and original_identity != self.expected_identity:
                raise PublicationPause('平台招聘者或公司与本次人工核对不一致，未填写职位表单')
            self.ui.select("招聘类型", RECRUITMENT[content["recruitmentType"]])
            self.ui.fill("职位名称", content["title"])
            self.ui.fill("职位描述", content["description"])
            self.ui.select("经验", EXPERIENCE[content["experience"]])
            self.ui.select("学历", EDUCATION[content["education"]])
            details = content.get("details") or {}
            if content["recruitmentType"] == "social_full_time":
                self.ui.salary(content["salaryMin"] // 1000, content["salaryMax"] // 1000, content["salaryMonths"])
            elif content["recruitmentType"] == "campus_graduate":
                self.ui.select_inner("毕业时间", 0, "不限" if details["graduationYear"] == "any" else str(details["graduationYear"]))
                self.ui.date("招聘截止时间[选填]", details.get("deadline"), optional=True)
                self.ui.salary(content["salaryMin"] // 1000, content["salaryMax"] // 1000, content["salaryMonths"])
            elif content["recruitmentType"] == "internship":
                self.ui.select_inner("实习要求", 0, f'{details["minimumMonths"]}个月')
                self.ui.select_inner("实习要求", 1, f'{details["daysPerWeek"]}天')
                self.ui.internship_salary(content["salaryMin"], content["salaryMax"])
            else:
                self.ui.part_time({**details, "salaryMin": content["salaryMin"], "salaryMax": content["salaryMax"]})
            if content["location"]:
                self.ui.address(content["location"])
            warnings = []
            if content["phoneExchangeAssistant"] == "requested":
                state = self.ui.enable_assistant()
                if state != "enabled":
                    warnings.append("电话交换助手未开启：平台无可用权益或提示付费，已跳过，未购买")
            else:
                # An existing default-on platform checkbox must not override user opt-out.
                self.ui.disable_assistant()
            actual = self.readback()
            if actual["identity"] != original_identity:
                raise PublicationPause("填表期间平台账号或公司发生变化，请重新核对")
            expected = {"招聘类型": RECRUITMENT[content["recruitmentType"]], "职位名称": content["title"],
                        "职位描述": content["description"], "经验": EXPERIENCE[content["experience"]],
                        "学历": EDUCATION[content["education"]], **expected_fields(content)}
            for field, value in expected.items():
                if actual["fields"].get(field) != value:
                    raise PublicationPause(f"{field}回读不一致，请在平台核对后重新填表")
            if content["location"] and actual["fields"].get("工作地址") != content["location"]:
                raise PublicationPause("工作地址回读不一致，请核对平台已有地址")
            if actual["assistant"] == "unknown":
                raise PublicationPause("电话交换助手实际状态无法确认，请人工检查")
            if content["phoneExchangeAssistant"] == "disabled" and actual["assistant"] == "enabled":
                raise PublicationPause("平台仍勾选电话交换助手，未生成发布确认")
            snapshot = {**actual, "warnings": warnings}
            proof = digest({"binding": self.binding, "content": content, "snapshot": snapshot, "nonce": secrets.token_hex(16)})
            self.content = content
            self.pending = (proof, actual, self.clock() + 120)
            return {"state": "awaiting_confirmation", "digest": proof, "snapshot": snapshot}
        except PublicationPause as error:
            self.trace("prepare_paused")
            return {"state": "needs_attention", "reason": error.reason}

    def submit(self, proof, *, before_click=None):
        self.trace("submit_received")
        pending = self.pending
        self.pending = None
        if self.consumed or not pending or proof != pending[0] or self.clock() >= pending[2]:
            self.trace("confirmation_rejected")
            raise AgentError("PUBLICATION_CONFIRMATION_STALE")
        # Compare fresh platform state, not only the earlier screenshot or submitted draft.
        try:
            self.trace("readback_started")
            if self.readback() != pending[1]:
                self.trace("readback_changed")
                return {"state": "needs_attention", "reason": "账号、公司或表单已变化，请重新填表并确认"}
            self.ui.assert_submit_ready()
            self.trace("readiness_passed")
        except PublicationPause as error:
            self.trace("readiness_blocked", errorType=type(error).__name__)
            return {"state": "needs_attention", "reason": error.reason}
        if before_click is not None:
            before_click()
        self.consumed = True
        stage = 'click'
        try:
            self.trace("before_click")
            self.ui.submit_once()
            stage = 'receipt'
            self.trace("after_click")
            result = self.ui.result()
            if result == "needs_attention":
                self.trace("result", outcome=result)
                return {"state": result, "reason": getattr(self.ui, 'validation_reason', None) or "请检查平台表单校验提示"}
            if result not in ("submitted", "pending_review", "published"):
                result = "unknown"
            self.trace("result", outcome=result)
            return {"state": result, "reason": "发布动作调用已返回，但不能据此确认平台接收；等待后未识别到本次成功或审核回执，请查看原窗口，勿重复发布" if result == "unknown" else "平台已返回发布结果"}
        except Exception as error:
            self.trace("exception", phase=stage, errorType=type(error).__name__)
            if (stage == "click" and isinstance(error, PublicationPause)
                    and getattr(self.ui, "clicked", None) is False):
                return {"state": "needs_attention", "reason": error.reason}
            return {"state": "unknown", "reason": (
                "发布点击结果不确定，不能安全重试；请查看原窗口，勿重复发布" if stage == 'click' else
                "发布点击后读取平台回执中断，结果不确定；请查看原窗口，勿重复发布")}
