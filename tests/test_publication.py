import unittest

from boss_service.publication import BossPublication, EDUCATION, EXPERIENCE, RECRUITMENT, PublicationPause
from boss_service.protocol import AgentError


def content(**changes):
    return dict(title="招聘专员", description="负责招聘\n沟通协作", location="", salaryMin=8000, salaryMax=12000,
                salaryMonths=13, education="bachelor", experience="1_3", employmentType="full_time",
                recruitmentType="social_full_time", phoneExchangeAssistant="disabled", **changes)


class UI:
    def __init__(self):
        self.fields = {"工作地址": "上海现有地址"}
        self.account = {"招聘者": "平台招聘者", "公司名称": "平台公司"}
        self.assistant = "disabled"
        self.available = True
        self.verified = True
        self.origin = True
        self.clicks = 0
        self.result_state = "submitted"
        self.fail_result = False
        self.mismatch = False
        self.enables = 0

    def assert_origin(self):
        if not self.origin:
            raise PublicationPause("页面来源不符")

    def has_verification(self):
        return not self.verified

    def open_publication(self):
        pass

    def select(self, label, value):
        self.fields[label] = value

    fill = select

    def salary(self, low, high, months):
        self.fields.update({"最低薪资": f"{low}K", "最高薪资": f"{high}K", "薪资月数": f"{months}薪"})

    def select_inner(self, label, index, value):
        key = ("最少实习月数", "最少周到岗天数")[index] if label == "实习要求" else label
        self.fields[key] = value

    def date(self, label, value, optional=False):
        self.fields["招聘截止时间"] = value or ""

    def internship_salary(self, low, high):
        self.fields.update({"最低薪资": str(low), "最高薪资": str(high), "薪资单位": "元/天"})

    def part_time(self, details):
        from boss_service.publication_details import expected_fields
        self.fields.update(expected_fields({"recruitmentType": "part_time", "details": details,
            "salaryMin": details["salaryMin"], "salaryMax": details["salaryMax"]}))

    def address(self, value):
        self.fields["工作地址"] = value

    def identity(self):
        return self.account.copy()

    def read_fields(self):
        result = self.fields.copy()
        if self.mismatch:
            result["学历"] = "未知"
        return result

    def assistant_state(self):
        return self.assistant

    def enable_assistant(self):
        self.enables += 1
        if self.available:
            self.assistant = "enabled"
        return self.assistant if self.available else "unavailable"

    def disable_assistant(self):
        self.assistant = "disabled"

    def assert_submit_ready(self):
        self.assert_origin()

    def submit_once(self):
        self.clicks += 1

    def result(self):
        if self.fail_result:
            raise RuntimeError("network lost")
        return self.result_state


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.ui = UI()
        self.now = 1
        self.agent = BossPublication(self.ui, {"sessionId": "test", "generation": 2}, lambda: self.now)

    def prepare(self, **changes):
        return self.agent.prepare({**content(), **changes})

    def test_preparation_reads_actual_values_without_final_click(self):
        result = self.prepare()
        self.assertEqual(result["state"], "awaiting_confirmation")
        self.assertEqual(result["snapshot"]["fields"]["职位名称"], "招聘专员")
        self.assertEqual(result["snapshot"]["fields"]["工作地址"], "上海现有地址")
        self.assertEqual(self.ui.clicks, 0)

    def test_each_recruitment_type_is_selected_explicitly(self):
        for key, label in RECRUITMENT.items():
            details = {"kind": key, "graduationYear": "any", "deadline": None} if key == "campus_graduate" else ({"kind": key, "minimumMonths": 3, "daysPerWeek": 3} if key == "internship" else ({"kind": key, "settlement": "日结", "salaryUnit": "元/时", "deadline": "2026-12-15", "duration": "长期兼职", "startDate": None, "endDate": None, "period": "不限时间", "daysPerWeek": "无要求", "timeMode": "不限时间", "shifts": [], "startTime": None, "endTime": None} if key == "part_time" else None))
            result = self.prepare(recruitmentType=key, experience="graduate" if key in ("campus_graduate", "internship") else "1_3", details=details, employmentType="internship" if key == "internship" else "part_time" if key == "part_time" else "full_time", salaryMonths=None if key in ("internship", "part_time") else 13, salaryMin=8000 if key != "internship" else 200, salaryMax=12000 if key != "internship" else 250)
            self.assertEqual(result["state"], "awaiting_confirmation")
            self.assertEqual(self.ui.clicks, 0)
            self.assertEqual(self.ui.fields["招聘类型"], label)

    def test_education_experience_and_salary_use_selection_not_typing(self):
        for key, label in EDUCATION.items():
            self.prepare(education=key)
            self.assertEqual(self.ui.fields["学历"], label)
        for key, label in EXPERIENCE.items():
            if key == "graduate":
                with self.assertRaises(AgentError):
                    self.prepare(experience=key)
                continue
            self.prepare(experience=key)
            self.assertEqual(self.ui.fields["经验"], label)
        self.assertEqual(self.ui.fields["最低薪资"], "8K")

    def test_default_opt_out_clears_existing_platform_opt_in(self):
        self.ui.assistant = "enabled"
        self.prepare()
        self.assertEqual(self.ui.assistant, "disabled")
        self.assertEqual(self.ui.enables, 0)

    def test_requested_assistant_is_checked_and_reported(self):
        result = self.prepare(phoneExchangeAssistant="requested")
        self.assertEqual(result["snapshot"]["assistant"], "enabled")
        self.assertEqual(self.ui.enables, 1)

    def test_no_entitlement_skips_without_purchase_or_claiming_enabled(self):
        self.ui.available = False
        result = self.prepare(phoneExchangeAssistant="requested")
        self.assertEqual(result["state"], "awaiting_confirmation")
        self.assertEqual(result["snapshot"]["assistant"], "disabled")
        self.assertEqual(len(result["snapshot"]["warnings"]), 1)

    def test_optional_address_preserves_actual_and_explicit_choice_is_read_back(self):
        self.assertEqual(self.prepare()["snapshot"]["fields"]["工作地址"], "上海现有地址")
        self.assertEqual(self.prepare(location="北京现有地址")["snapshot"]["fields"]["工作地址"], "北京现有地址")

    def test_inexact_salary_pauses_without_silent_rounding(self):
        self.assertEqual(self.prepare(salaryMin=8500)["state"], "needs_attention")
        self.assertEqual(self.ui.fields, {"工作地址": "上海现有地址"})

    def test_login_or_captcha_pauses_without_handling_verification(self):
        self.ui.verified = False
        self.assertEqual(self.prepare()["state"], "needs_attention")
        self.assertEqual(self.ui.clicks, 0)

    def test_readback_mismatch_blocks_confirmation(self):
        self.ui.mismatch = True
        self.assertEqual(self.prepare()["state"], "needs_attention")
        with self.assertRaises(AgentError):
            self.agent.submit("fake")

    def test_only_exact_current_unexpired_digest_can_submit_once(self):
        result = self.prepare()
        self.assertEqual(self.agent.submit(result["digest"])["state"], "submitted")
        with self.assertRaises(AgentError):
            self.agent.submit(result["digest"])
        self.assertEqual(self.ui.clicks, 1)

    def test_wrong_digest_is_consumed_and_does_not_click(self):
        result = self.prepare()
        with self.assertRaises(AgentError):
            self.agent.submit("wrong")
        with self.assertRaises(AgentError):
            self.agent.submit(result["digest"])
        self.assertEqual(self.ui.clicks, 0)

    def test_expiry_manual_input_or_reprepare_invalidates_old_confirmation(self):
        result = self.prepare()
        self.now = 122
        with self.assertRaises(AgentError):
            self.agent.submit(result["digest"])
        first = self.prepare()
        second = self.prepare()
        self.assertNotEqual(first["digest"], second["digest"])
        with self.assertRaises(AgentError):
            self.agent.submit(first["digest"])
        result = self.prepare()
        self.agent.invalidate()
        with self.assertRaises(AgentError):
            self.agent.submit(result["digest"])

    def test_account_company_address_checkbox_changes_require_new_confirmation(self):
        for change in (lambda: self.ui.account.update({"招聘者": "other"}), lambda: self.ui.account.update({"公司名称": "other"}),
                       lambda: self.ui.fields.update({"工作地址": "changed"}), lambda: setattr(self.ui, "assistant", "enabled")):
            self.ui = UI()
            self.agent = BossPublication(self.ui, {}, lambda: self.now)
            result = self.prepare()
            change()
            self.assertEqual(self.agent.submit(result["digest"])["state"], "needs_attention")
            self.assertEqual(self.ui.clicks, 0)

    def test_uncertain_click_never_replays_and_cannot_prepare_again(self):
        self.ui.fail_result = True
        result = self.prepare()
        self.assertEqual(self.agent.submit(result["digest"])["state"], "unknown")
        with self.assertRaises(AgentError):
            self.prepare()
        self.assertEqual(self.ui.clicks, 1)

    def test_unknown_results_not_inferred_as_success(self):
        self.ui.result_state = "navigated"
        result = self.prepare()
        self.assertEqual(self.agent.submit(result["digest"])["state"], "unknown")

    def test_preclick_pause_is_not_reported_as_uncertain_click(self):
        self.ui.clicked = False
        def blocked():
            raise PublicationPause("occluded before click")
        self.ui.submit_once = blocked
        prepared = self.prepare()
        result = self.agent.submit(prepared["digest"])
        self.assertEqual(result, {"state": "needs_attention", "reason": "occluded before click"})
        self.assertEqual(self.ui.clicks, 0)

    def test_pause_after_click_remains_unknown(self):
        self.ui.clicked = True
        def interrupted():
            raise PublicationPause("page changed during click")
        self.ui.submit_once = interrupted
        prepared = self.prepare()
        self.assertEqual(self.agent.submit(prepared["digest"])["state"], "unknown")

    def test_validation_reason_is_returned_after_click(self):
        self.ui.result_state = "needs_attention"
        self.ui.validation_reason = "required category"
        prepared = self.prepare()
        result = self.agent.submit(prepared["digest"])
        self.assertEqual(result, {"state": "needs_attention", "reason": "required category"})
        self.assertEqual(self.ui.clicks, 1)

    def test_bad_origin_never_clicks(self):
        self.ui.origin = False
        self.assertEqual(self.prepare()["state"], "needs_attention")
        self.assertEqual(self.ui.clicks, 0)

    def test_diagnostic_stage_order_and_unknown_outcome(self):
        events = []
        self.ui.publication_trace = lambda stage, **detail: events.append((stage, detail))
        self.ui.result_state = "unknown"
        prepared = self.prepare()
        self.assertEqual(self.agent.submit(prepared["digest"])["state"], "unknown")
        self.assertEqual([stage for stage, _ in events], ["prepare_started", "prepare_validated",
            "prepare_origin_checked", "prepare_form_opened", "submit_received", "readback_started",
            "readiness_passed", "before_click", "after_click", "result"])
        self.assertEqual(events[-1][1], {"outcome": "unknown"})
        self.assertEqual(self.ui.clicks, 1)

    def test_broken_diagnostics_cannot_block_or_repeat_submit(self):
        def fail(*args, **kwargs):
            raise RuntimeError("diagnostics failed")
        self.ui.publication_trace = fail
        prepared = self.prepare()
        self.assertEqual(self.agent.submit(prepared["digest"])["state"], "submitted")
        self.assertEqual(self.ui.clicks, 1)

    def test_result_failure_is_distinguished_from_click_failure(self):
        events = []
        self.ui.publication_trace = lambda stage, **detail: events.append((stage, detail))
        self.ui.fail_result = True
        prepared = self.prepare()
        self.assertEqual(self.agent.submit(prepared["digest"])["state"], "unknown")
        self.assertEqual(events[-1], ("exception", {"phase": "receipt", "errorType": "RuntimeError"}))
        self.assertEqual(self.ui.clicks, 1)

    def test_invalid_content_is_rejected_before_any_platform_action(self):
        for changes in ({"phoneExchangeAssistant": "if_available"}, {"salaryMin": True}, {"recruitmentType": "full_time"},
                        {"education": "invented"}, {"description": ""}, {"script": "evil"},
                        {"employmentType": "part_time"}, {"employmentType": "internship"}):
            with self.assertRaises(AgentError):
                self.prepare(**changes)
        self.assertEqual(self.ui.clicks, 0)
