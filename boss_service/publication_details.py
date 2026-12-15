"""Strict recruitment-specific draft validation shared by desktop preparation/readback."""
import datetime
import re

from .protocol import AgentError

SETTLEMENTS = ("日结", "周结", "月结", "完工结")
UNITS = ("元/时", "元/天", "元/周", "元/月")
DURATIONS = ("1个月", "2个月", "3个月", "6个月", "长期兼职", "自定义")
PERIODS = ("工作日", "周末节假日", "全周轮班", "按单安排时间", "不限时间")
DAYS = ("5天及以上", "3-4天", "2-3天", "1-2天", "无要求")
SHIFTS = ("早班", "午班", "晚班", "夜班")


def validate_details(content):
    def fail():
        raise AgentError("PUBLICATION_CONTENT_INVALID")
    kind, value = content["recruitmentType"], content.get("details")
    if kind == "social_full_time":
        if value is not None: fail()
        return
    templates = {
        "campus_graduate": {"kind", "graduationYear", "deadline"},
        "internship": {"kind", "minimumMonths", "daysPerWeek"},
        "part_time": {"kind", "settlement", "salaryUnit", "deadline", "duration", "startDate", "endDate", "period", "daysPerWeek", "timeMode", "shifts", "startTime", "endTime"},
    }
    if not isinstance(value, dict) or set(value) != templates[kind] or value["kind"] != kind: fail()
    def date(key, required=False):
        val = value[key]
        if val is None and not required: return
        try:
            if not isinstance(val, str) or datetime.date.fromisoformat(val).isoformat() != val: fail()
        except (TypeError, ValueError): fail()
        if datetime.date.fromisoformat(val) < datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date(): fail()
    def integer(key, lo, hi):
        if type(value[key]) is not int or not lo <= value[key] <= hi: fail()
    if kind == "campus_graduate":
        if value["graduationYear"] != "any": integer("graduationYear", 2000, 2100)
        date("deadline")
    elif kind == "internship":
        integer("minimumMonths", 1, 12); integer("daysPerWeek", 1, 7)
    else:
        for key, choices in (("settlement", SETTLEMENTS), ("salaryUnit", UNITS), ("duration", DURATIONS), ("period", PERIODS), ("daysPerWeek", DAYS), ("timeMode", ("不限时间", "按班次", "自定义"))):
            if value[key] not in choices: fail()
        date("deadline", True)
        date("startDate", value["duration"] == "自定义"); date("endDate", value["duration"] == "自定义")
        if value["duration"] == "自定义" and value["startDate"] > value["endDate"]: fail()
        if not isinstance(value["shifts"], list) or any(s not in SHIFTS for s in value["shifts"]) or len(set(value["shifts"])) != len(value["shifts"]): fail()
        if value["timeMode"] == "按班次" and not value["shifts"]: fail()
        if value["timeMode"] == "自定义":
            if any(not isinstance(value[k], str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):(?:00|15|30|45)", value[k]) for k in ("startTime", "endTime")): fail()
            if value["startTime"] >= value["endTime"]: fail()


def expected_fields(content):
    kind, details = content["recruitmentType"], content.get("details") or {}
    lo, hi = content["salaryMin"], content["salaryMax"]
    if kind in ("social_full_time", "campus_graduate"):
        result = {"最低薪资": f"{lo // 1000}K", "最高薪资": f"{hi // 1000}K", "薪资月数": f'{content["salaryMonths"]}薪'}
        if kind == "campus_graduate":
            result.update({"毕业时间": "不限" if details["graduationYear"] == "any" else str(details["graduationYear"]), "招聘截止时间": details["deadline"] or ""})
        return result
    if kind == "internship":
        return {"最低薪资": str(lo), "最高薪资": str(hi), "薪资单位": "元/天", "最少实习月数": f'{details["minimumMonths"]}个月', "最少周到岗天数": f'{details["daysPerWeek"]}天'}
    result = {"最低薪资": str(lo), "最高薪资": str(hi), "薪资单位": details["salaryUnit"], "结算方式": details["settlement"], "招聘截止时间": details["deadline"],
        "工作日期": details["duration"], "工作时间段": details["period"], "每周工作天数": details["daysPerWeek"], "工作时间": details["timeMode"]}
    if details["duration"] == "自定义": result.update({"开始日期": details["startDate"], "结束日期": details["endDate"]})
    if details["timeMode"] == "自定义": result.update({"开始时间": details["startTime"], "结束时间": details["endTime"]})
    if details["timeMode"] == "按班次": result["班次"] = "、".join(s for s in SHIFTS if s in details["shifts"])
    return result
