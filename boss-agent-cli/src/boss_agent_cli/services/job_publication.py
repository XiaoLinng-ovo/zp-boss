"""Standalone job publication workflow for the BOSS recruiter API."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from boss_agent_cli.services.json_files import read_bytes_if_regular, write_json_atomic

CONFIRMATION_TTL_SECONDS = 120

JOB_TYPE_CODES = {
	"social_full_time": 0,
	"campus_graduate": 5,
	"internship": 4,
	"part_time": 6,
}
EMPLOYMENT_TYPES = {
	"social_full_time": "full_time",
	"campus_graduate": "full_time",
	"internship": "internship",
	"part_time": "part_time",
}
EDUCATION_CODES = {
	"any": "201",
	"junior_secondary": "209",
	"senior_secondary": "206",
	"associate": "202",
	"bachelor": "203",
	"master": "204",
	"doctorate": "205",
}
EXPERIENCE_CODES = {
	"any": "101",
	"under_1": "103",
	"1_3": "104",
	"3_5": "105",
	"5_10": "106",
	"over_10": "107",
	"graduate": "109",
}
PART_TIME_SETTLEMENTS = {"日结": 2501, "周结": 2502, "月结": 2503, "完工结": 2504}
PART_TIME_SALARY_UNITS = {"元/时": 1, "元/天": 2, "元/周": 3, "元/月": 4}
PART_TIME_DURATIONS = ("1个月", "2个月", "3个月", "6个月", "长期兼职", "自定义")
PART_TIME_TIME_MODES = ("不限时间", "按班次", "自定义")
PART_TIME_SHIFTS = ("早班", "午班", "晚班", "夜班")
PART_TIME_PERIODS = ("工作日", "周末节假日", "全周轮班", "按单安排时间", "不限时间")
WEEKDAY_CODES = {"不限": 0, "周一": 1, "周二": 2, "周三": 3, "周四": 4, "周五": 5, "周六": 6, "周日": 7}
_DAYS_PER_WEEK_ALIASES = {"无要求": 0, "1-2天": 1, "2-3天": 2, "3-4天": 3, "5天及以上": 5}
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):(?:00|15|30|45)$")


class JobPublicationError(Exception):
	"""User-facing publication validation or state error."""

	def __init__(self, message: str, *, code: str = "INVALID_PARAM", details: dict[str, Any] | None = None) -> None:
		super().__init__(message)
		self.code = code
		self.message = message
		self.details = details or {}


class JobPublicationPlatformError(Exception):
	"""The platform returned a non-success envelope."""

	def __init__(self, response: Any, *, fallback_message: str, write_response: bool) -> None:
		super().__init__(fallback_message)
		self.response = response
		self.fallback_message = fallback_message
		self.write_response = write_response


class JobPublicationWriteUnknown(Exception):
	"""A write may have been accepted but its final outcome is unknown."""

	def __init__(self, record: dict[str, Any], *, cause: str = "") -> None:
		super().__init__("职位发布结果未确认")
		self.record = record
		self.cause = cause


def _is_int(value: Any) -> bool:
	return type(value) is int


def _has_control_chars(value: str) -> bool:
	return any(ord(ch) < 32 and ch not in "\n\t" for ch in value)


def _text(value: Any, name: str, *, maximum: int, required: bool = True) -> str:
	if not isinstance(value, str):
		raise JobPublicationError(f"{name} 必须是字符串")
	if len(value) > maximum:
		raise JobPublicationError(f"{name} 不能超过 {maximum} 个字符")
	if required and not value.strip():
		raise JobPublicationError(f"{name} 不能为空")
	if _has_control_chars(value):
		raise JobPublicationError(f"{name} 包含不支持的控制字符")
	return value


def _date_or_none(value: Any, name: str) -> str | None:
	if value in (None, ""):
		return None
	if not isinstance(value, str):
		raise JobPublicationError(f"{name} 必须是 ISO 日期或 null")
	try:
		parsed = date.fromisoformat(value)
	except ValueError as exc:
		raise JobPublicationError(f"{name} 必须是 YYYY-MM-DD 格式") from exc
	if parsed.isoformat() != value:
		raise JobPublicationError(f"{name} 必须是 YYYY-MM-DD 格式")
	return value


def _normalize_days_per_week(value: Any, *, allow_zero: bool) -> int:
	if _is_int(value):
		number = int(value)
	elif isinstance(value, str):
		text = value.strip()
		if text in _DAYS_PER_WEEK_ALIASES:
			number = _DAYS_PER_WEEK_ALIASES[text]
		elif re.fullmatch(r"[1-7]天", text):
			number = int(text[0])
		else:
			raise JobPublicationError("daysPerWeek 必须是 1-7、1天-7天，或受支持的旧别名")
	else:
		raise JobPublicationError("daysPerWeek 必须是整数或字符串")
	minimum = 0 if allow_zero else 1
	if not minimum <= number <= 7:
		raise JobPublicationError(f"daysPerWeek 必须在 {minimum}-7 之间")
	return number


def _normalize_work_day(value: Any) -> str:
	if value in (None, ""):
		return "不限"
	if _is_int(value) and 0 <= value <= 7:
		for name, code in WEEKDAY_CODES.items():
			if code == value:
				return name
	if not isinstance(value, str) or (value not in WEEKDAY_CODES and value not in PART_TIME_PERIODS):
		raise JobPublicationError("workDay 必须是 不限、周一至周日、兼职工作时间段或 0-7")
	return value


def _normalize_work_period(value: Any) -> str | None:
	if value in (None, ""):
		return None
	if not isinstance(value, str) or value.strip() not in PART_TIME_PERIODS:
		raise JobPublicationError("workPeriod 必须是 工作日/周末节假日/全周轮班/按单安排时间/不限时间")
	return value.strip()

def _validate_details(recruitment_type: str, value: Any) -> dict[str, Any] | None:
	if recruitment_type == "social_full_time":
		if value not in (None, {}):
			raise JobPublicationError("social_full_time 不需要 details")
		return None
	if not isinstance(value, dict):
		raise JobPublicationError(f"{recruitment_type} 需要 details 对象")
	kind = value.get("kind", recruitment_type)
	if kind != recruitment_type:
		raise JobPublicationError("details.kind 必须与 recruitmentType 一致")
	if recruitment_type == "campus_graduate":
		allowed = {"kind", "graduationYear", "deadline", "recruitEndTime"}
		if set(value) - allowed:
			raise JobPublicationError("campus_graduate details 只支持 kind、graduationYear、deadline")
		graduation = value.get("graduationYear", "any")
		if graduation != "any" and (not _is_int(graduation) or not 2000 <= graduation <= 2100):
			raise JobPublicationError("graduationYear 必须是 any 或 2000-2100 的整数")
		deadline_raw = value.get("deadline", value.get("recruitEndTime"))
		deadline = _date_or_none(deadline_raw, "deadline")
		return {"kind": recruitment_type, "graduationYear": graduation, "deadline": deadline}
	if recruitment_type == "internship":
		allowed = {"kind", "minimumMonths", "daysPerWeek"}
		if set(value) - allowed:
			raise JobPublicationError("internship details 只支持 kind、minimumMonths、daysPerWeek")
		minimum = value.get("minimumMonths")
		days = value.get("daysPerWeek")
		if not isinstance(minimum, int) or isinstance(minimum, bool) or not 1 <= minimum <= 12:
			raise JobPublicationError("minimumMonths 必须是 1-12 的整数")
		if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 7:
			raise JobPublicationError("daysPerWeek 必须是 1-7 的整数")
		return {"kind": recruitment_type, "minimumMonths": minimum, "daysPerWeek": days}
	if recruitment_type != "part_time":
		raise JobPublicationError("不支持的 recruitmentType")
	allowed = {
		"kind", "settlement", "salaryUnit", "deadline", "duration", "startDate", "endDate",
		"period", "workPeriod", "workDay", "daysPerWeek", "timeMode", "shifts", "startTime", "endTime",
	}
	if set(value) - allowed:
		raise JobPublicationError("part_time details 包含不支持的字段")
	settlement = value.get("settlement")
	salary_unit = value.get("salaryUnit")
	duration = value.get("duration")
	time_mode = value.get("timeMode", "不限时间")
	if settlement not in PART_TIME_SETTLEMENTS:
		raise JobPublicationError("settlement 必须是 日结/周结/月结/完工结")
	if salary_unit not in PART_TIME_SALARY_UNITS:
		raise JobPublicationError("salaryUnit 必须是 元/时/元/天/元/周/元/月")
	if duration not in PART_TIME_DURATIONS:
		raise JobPublicationError("duration 必须是 1个月/2个月/3个月/6个月/长期兼职/自定义")
	if time_mode == "自定义时间":
		time_mode = "自定义"
	if time_mode not in PART_TIME_TIME_MODES:
		raise JobPublicationError("timeMode 必须是 不限时间/按班次/自定义")
	start_date = _date_or_none(value.get("startDate"), "startDate")
	end_date = _date_or_none(value.get("endDate"), "endDate")
	if start_date and end_date and start_date > end_date:
		raise JobPublicationError("startDate 不能晚于 endDate")
	if duration == "自定义" and (not start_date or not end_date):
		raise JobPublicationError("duration=自定义 时必须同时提供 startDate 和 endDate")
	deadline = _date_or_none(value.get("deadline"), "deadline")
	work_period = _normalize_work_period(value.get("workPeriod", value.get("period")))
	work_day = _normalize_work_day(value.get("workDay", "不限"))
	if work_period is not None:
		if work_day != "不限" and work_day != work_period:
			raise JobPublicationError("workDay 与 workPeriod 不能指向不同的工作时间段")
		work_day = _normalize_work_day(work_period)
	days = _normalize_days_per_week(value.get("daysPerWeek"), allow_zero=True)
	shifts_raw = value.get("shifts", [])
	if not isinstance(shifts_raw, list) or any(not isinstance(item, str) or item not in PART_TIME_SHIFTS for item in shifts_raw):
		raise JobPublicationError("shifts 只能包含 早班/午班/晚班/夜班")
	if len(set(shifts_raw)) != len(shifts_raw):
		raise JobPublicationError("shifts 不能重复")
	shifts = list(shifts_raw)
	start_time = value.get("startTime")
	end_time = value.get("endTime")
	if time_mode == "按班次":
		if not shifts:
			raise JobPublicationError("timeMode=按班次 时 shifts 不能为空")
	else:
		shifts = []
	if time_mode == "自定义":
		if not isinstance(start_time, str) or not _TIME_RE.fullmatch(start_time):
			raise JobPublicationError("timeMode=自定义 时 startTime 必须是 HH:MM（15 分钟粒度）")
		if not isinstance(end_time, str) or not _TIME_RE.fullmatch(end_time):
			raise JobPublicationError("timeMode=自定义 时 endTime 必须是 HH:MM（15 分钟粒度）")
		if start_time >= end_time:
			raise JobPublicationError("startTime 必须早于 endTime")
	else:
		start_time = None
		end_time = None
	normalized = {
		"kind": recruitment_type,
		"settlement": settlement,
		"salaryUnit": salary_unit,
		"deadline": deadline,
		"duration": duration,
		"startDate": start_date,
		"endDate": end_date,
		"workDay": work_day,
		"daysPerWeek": days,
		"timeMode": time_mode,
		"shifts": shifts,
		"startTime": start_time,
		"endTime": end_time,
	}
	if work_period is not None:
		normalized["workPeriod"] = work_period
	return normalized


def validate_content(value: Any) -> dict[str, Any]:
	"""Validate the public publication draft and return a normalized copy."""
	if not isinstance(value, dict):
		raise JobPublicationError("职位发布内容必须是 JSON 对象")
	allowed = {
		"title", "description", "location", "salaryMin", "salaryMax", "salaryMonths",
		"education", "experience", "employmentType", "recruitmentType", "phoneExchangeAssistant",
		"positionCode", "positionCategory", "details",
	}
	unknown = set(value) - allowed
	if unknown:
		raise JobPublicationError(f"不支持的职位发布字段: {', '.join(sorted(unknown))}")
	required = {"title", "description", "salaryMin", "salaryMax", "education", "experience", "recruitmentType", "phoneExchangeAssistant"}
	missing = sorted(required - set(value))
	if missing:
		raise JobPublicationError(f"缺少职位发布字段: {', '.join(missing)}")
	recruitment_type = value.get("recruitmentType")
	if recruitment_type not in JOB_TYPE_CODES:
		raise JobPublicationError("recruitmentType 必须是 social_full_time/campus_graduate/internship/part_time")
	title = _text(value.get("title"), "title", maximum=100)
	description = _text(value.get("description"), "description", maximum=5000)
	location = _text(value.get("location", ""), "location", maximum=500, required=False)
	education = value.get("education")
	if education not in EDUCATION_CODES:
		raise JobPublicationError("education 取值不合法")
	experience = value.get("experience")
	if experience not in EXPERIENCE_CODES:
		raise JobPublicationError("experience 取值不合法")
	phone_exchange = value.get("phoneExchangeAssistant")
	if phone_exchange not in ("disabled", "requested"):
		raise JobPublicationError("phoneExchangeAssistant 必须是 disabled 或 requested")
	employment = value.get("employmentType", EMPLOYMENT_TYPES[recruitment_type])
	if employment != EMPLOYMENT_TYPES[recruitment_type]:
		raise JobPublicationError("employmentType 与 recruitmentType 不匹配")
	if recruitment_type in ("campus_graduate", "internship"):
		if experience != "graduate":
			raise JobPublicationError("校园招聘和实习生招聘的 experience 必须是 graduate")
	elif experience == "graduate":
		raise JobPublicationError("只有校园招聘和实习生招聘可以使用 experience=graduate")
	salary_min = value.get("salaryMin")
	salary_max = value.get("salaryMax")
	if (not isinstance(salary_min, int) or isinstance(salary_min, bool) or not isinstance(salary_max, int) or isinstance(salary_max, bool) or not 1 <= salary_min <= salary_max <= 10_000_000):
		raise JobPublicationError("salaryMin/salaryMax 必须满足 1 <= min <= max <= 10000000")
	salary_months = value.get("salaryMonths")
	if recruitment_type in ("social_full_time", "campus_graduate"):
		if not isinstance(salary_months, int) or isinstance(salary_months, bool) or not 12 <= salary_months <= 24:
			raise JobPublicationError("社招/校园招聘的 salaryMonths 必须是 12-24 的整数")
		if salary_min % 1000 or salary_max % 1000:
			raise JobPublicationError("社招/校园招聘的薪资必须是整千元")
	else:
		if salary_months is not None:
			raise JobPublicationError("实习/兼职招聘的 salaryMonths 必须为 null 或省略")
		salary_months = None
	details = _validate_details(recruitment_type, value.get("details"))
	position_code = _text(value.get("positionCode", ""), "positionCode", maximum=200, required=False)
	position_category = _text(value.get("positionCategory", ""), "positionCategory", maximum=200, required=False)
	return {
		"title": title,
		"description": description,
		"location": location,
		"salaryMin": salary_min,
		"salaryMax": salary_max,
		"salaryMonths": salary_months,
		"education": education,
		"experience": experience,
		"employmentType": employment,
		"recruitmentType": recruitment_type,
		"phoneExchangeAssistant": phone_exchange,
		"positionCode": position_code,
		"positionCategory": position_category,
		"details": details,
	}

def _first_nonempty(*values: Any) -> Any:
	for value in values:
		if value not in (None, ""):
			return value
	return ""


def _int_or(value: Any, default: int) -> int:
	if _is_int(value):
		return int(value)
	if isinstance(value, str) and value.isdigit():
		return int(value)
	return default


def _split_tags(value: Any) -> list[str]:
	if isinstance(value, list):
		return [str(item) for item in value if isinstance(item, str)]
	if isinstance(value, str) and value:
		return [part for part in value.split("#&#") if part]
	return []


def _period_value(value: Any) -> str:
	if not isinstance(value, str) or not value:
		return ""
	try:
		parsed = json.loads(value)
	except (TypeError, ValueError):
		return value
	if parsed == [] or (isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict) and not parsed[0].get("start")):
		return ""
	return value


def form_data_from_edit(zp_data: dict[str, Any]) -> dict[str, Any]:
	"""Map `/job/edit` response data into the form payload expected by `/job/save`."""
	job: dict[str, Any] = zp_data["job"] if isinstance(zp_data.get("job"), dict) else {}
	proxy: dict[str, Any] = zp_data["proxyRecruitData"] if isinstance(zp_data.get("proxyRecruitData"), dict) else {}
	assistant: dict[str, Any] = zp_data["vipPhoneAssistant"] if isinstance(zp_data.get("vipPhoneAssistant"), dict) else {}
	preferred: dict[str, Any] = zp_data["preferredInfo"] if isinstance(zp_data.get("preferredInfo"), dict) else {}
	puffin: dict[str, Any] = zp_data["puffinSelectInfo"] if isinstance(zp_data.get("puffinSelectInfo"), dict) else {}
	audit_status = job.get("auditStatus")
	anonymous = 0 if audit_status in (2, 5) else _int_or(job.get("anonymous"), 0)
	overseas_address = zp_data.get("overseasAddress")
	overseas_relate = json.dumps(overseas_address, ensure_ascii=False, separators=(",", ":")) if overseas_address else ""
	skill_value = zp_data.get("skillList")
	if not isinstance(skill_value, list):
		skill_value = _split_tags(job.get("skillRequire"))
	return {
		"needProxyCom": bool(zp_data.get("needProxyCom", False)),
		"comId": _first_nonempty(zp_data.get("comId"), job.get("comId"), proxy.get("comId")),
		"brandId": _first_nonempty(zp_data.get("brandId"), job.get("brandId"), proxy.get("brandId")),
		"positionName": str(job.get("jobName") or ""),
		"positionCategory": str(job.get("positionName") or ""),
		"position": str(job.get("position") or ""),
		"skill": list(skill_value),
		"jstr": str(job.get("encryptId") or ""),
		"jobType": _int_or(job.get("jobType"), 0),
		"experience": str(job.get("experience") or ""),
		"degree": str(job.get("degree") or ""),
		"lowSalary": _int_or(job.get("lowSalary"), 0),
		"highSalary": _int_or(job.get("highSalary"), 0),
		"salaryMonth": _int_or(job.get("salaryMonth"), 12),
		"leastMonth": _int_or(job.get("leastMonth"), 0),
		"daysPerWeek": job.get("daysPerWeek", ""),
		"performance": str(job.get("performance") or ""),
		"performanceExplain": str(job.get("performanceExplain") or ""),
		"description": str(job.get("postDescription") or ""),
		"graduateYear": str(job.get("graduateYear") or ""),
		"lowGraduateYear": str(job.get("lowGraduateYear") or ""),
		"recruitEndTime": str(job.get("recruitEndTime") or ""),
		"department": str(job.get("department") or ""),
		"reportObject": str(job.get("reportObject") or ""),
		"anonymous": anonymous,
		"salaryType": _int_or(job.get("salaryType"), 0),
		"acType": _int_or(job.get("acType"), 2501),
		"periodType": _int_or(job.get("periodType"), 0) or 2,
		"period": _period_value(job.get("period")),
		"workday": str(job.get("workday", "0")),
		"deadline": str(job.get("deadline") or ""),
		"trainingPlan": str(job.get("trainingPlan") or ""),
		"requireIndustries": str(job.get("requireIndustries") or ""),
		"requireIndustriesDesc": str(job.get("requireIndustriesDesc") or "不限"),
		"socialInsuranceType": _int_or(job.get("socialInsuranceType"), 0),
		"salaryDay": _int_or(job.get("salaryDay"), 0),
		"basicSalary": _int_or(job.get("basicSalary"), 0),
		"other": str(job.get("other") or ""),
		"performanceTag": _split_tags(job.get("performanceTag")),
		"otherTag": _split_tags(job.get("otherTag")),
		"probation": str(job.get("probation") or ""),
		"highBasicSalary": _int_or(job.get("highBasicSalary"), 0),
		"socialInsuranceTypeName": str(job.get("socialInsuranceTypeName") or ""),
		"proxyType": _int_or(job.get("proxyType"), 0),
		"relationIdJson": str(job.get("relationIdJson") or ""),
		"phoneAssistantStatus": _int_or(assistant.get("phoneAssistantStatus"), 0),
		"preferenceJsonStr": str(job.get("preferenceJsonStr") or ""),
		"workType": _int_or(job.get("workType"), 0),
		"workArea": str(job.get("workArea") or ""),
		"hunterPublish": _int_or(job.get("hunterPublish"), 0),
		"projectIdStr": str(job.get("encProjectId") or ""),
		"highAge": _int_or(job.get("highAge"), 0),
		"lowAge": _int_or(job.get("lowAge"), 0),
		"geekRequirement": str(job.get("geekRequirement") or ""),
		"publishScene": _int_or(job.get("publishScene"), 0),
		"acceptOverseas": _int_or(job.get("acceptOverseas"), 0),
		"overseasArea": str(job.get("overseasArea") or ""),
		"overseasLanguage": str(job.get("overseasLanguage") or ""),
		"overseasDuration": str(job.get("overseasDuration") or ""),
		"partTimeSwitchStatus": _int_or(job.get("partTimeSwitchStatus"), 0),
		"partTimeLowSalary": _int_or(job.get("partTimeLowSalary"), 0),
		"partTimeHighSalary": _int_or(job.get("partTimeHighSalary"), 0),
		"partTimeSalaryType": _int_or(job.get("partTimeSalaryType"), 0),
		"partTimeJobJson": str(job.get("partTimeJobJson") or ""),
		"direct": bool(job.get("direct", False)),
		"overseasAddrRelateIds": overseas_relate,
		"encAtsJobId": str(zp_data.get("encAtsJobId") or ""),
		"recruitmentCount": str(job.get("recruitmentCount") or ""),
		"encPuffinSelectProjectIdV2": str(puffin.get("encPuffinSelectProjectId") or ""),
		"encPreferredProjectIdV2": str(preferred.get("encPreferredProjectId") or ""),
	}


def baseline_fingerprint(form: dict[str, Any]) -> str:
	stable = {
		"needProxyCom": form.get("needProxyCom"),
		"comId": form.get("comId"),
		"brandId": form.get("brandId"),
		"jstr": form.get("jstr"),
		"position": form.get("position"),
		"positionCategory": form.get("positionCategory"),
		"relationIdJson": form.get("relationIdJson"),
		"workType": form.get("workType"),
		"workArea": form.get("workArea"),
	}
	return hashlib.sha256(json.dumps(stable, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _canonical_digest(account: str, publication_id: str, content: dict[str, Any], payload: dict[str, Any], base_fp: str) -> str:
	value = {"account": account, "publicationId": publication_id, "content": content, "payload": payload, "baseline": base_fp}
	return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _validate_uuid(value: Any, name: str = "publicationId") -> str:
	try:
		if not isinstance(value, str) or str(uuid.UUID(value)) != value:
			raise ValueError()
	except (ValueError, AttributeError) as exc:
		raise JobPublicationError(f"{name} 必须是标准小写 UUID") from exc
	return value


def _now_iso(value: float | None = None) -> str:
	return datetime.fromtimestamp(time.time() if value is None else value, timezone.utc).isoformat().replace("+00:00", "Z")


class JobPublicationStore:
	"""Private per-data-dir store for prepared publications."""

	def __init__(self, data_dir: Path) -> None:
		self.directory = Path(data_dir) / "job-publications"

	def _path(self, publication_id: str) -> Path:
		return self.directory / f"{_validate_uuid(publication_id)}.json"

	def save(self, record: dict[str, Any]) -> None:
		write_json_atomic(self._path(str(record["publicationId"])), record, indent=2, trailing_newline=True)

	def load(self, publication_id: str) -> dict[str, Any] | None:
		raw = read_bytes_if_regular(self._path(publication_id))
		if raw is None:
			return None
		try:
			value = json.loads(raw.decode("utf-8"))
		except (UnicodeDecodeError, ValueError) as exc:
			raise JobPublicationError("本地职位发布记录损坏，不能继续") from exc
		if not isinstance(value, dict) or value.get("publicationId") != publication_id:
			raise JobPublicationError("本地职位发布记录与 publicationId 不匹配")
		return value

def _group(options: Any, option_name: str) -> dict[str, Any]:
	if isinstance(options, dict):
		options = options.get("partTimeOptions") or options.get("options") or []
	for item in options if isinstance(options, list) else []:
		if isinstance(item, dict) and item.get("optionName") == option_name:
			return item
	return {}


def _items(group: dict[str, Any]) -> list[dict[str, Any]]:
	value = group.get("itemList")
	return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _item_label(item: dict[str, Any]) -> str:
	return str(item.get("name") or item.get("label") or "")


def _item_code(item: dict[str, Any]) -> Any:
	return item.get("code", item.get("value"))


def _choose_label(items: list[dict[str, Any]], desired: str, *, contains: str | None = None) -> dict[str, Any] | None:
	for item in items:
		if _item_label(item) == desired:
			return item
	if contains:
		matches = [item for item in items if contains in _item_label(item)]
		if len(matches) == 1:
			return matches[0]
	return None


def _part_time_internal(content: dict[str, Any], options: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
	details = content["details"]
	assert isinstance(details, dict)
	work_date_group = _group(options, "workDateType")
	work_day_group = _group(options, "workDay")
	weekly_group = _group(options, "weekly")
	period_group = _group(options, "periodType")
	if not work_date_group or not weekly_group or not period_group:
		return None, {"reason": "平台未返回完整兼职时间选项，不能安全生成发布内容", "partTimeOptions": options}
	work_date_items = _items(work_date_group)
	work_date_item: dict[str, Any] | None = None
	work_date_value = ""
	if details["duration"] == "自定义":
		work_date_item = next((item for item in work_date_items if str(_item_code(item)) == "1"), None)
		if work_date_item is None:
			return None, {"reason": "平台的兼职日期选项缺少日期范围选项", "workDateOptions": work_date_items}
		work_date_value = json.dumps(
			[{"start": details["startDate"], "end": details["endDate"]}],
			ensure_ascii=False,
			separators=(",", ":"),
		)
	else:
		work_date_item = _choose_label(work_date_items, details["duration"], contains="长期" if details["duration"] == "长期兼职" else None)
		if work_date_item is None:
			if details.get("startDate") and details.get("endDate"):
				work_date_item = next((item for item in work_date_items if str(_item_code(item)) == "1"), None)
				if work_date_item is not None:
					work_date_value = json.dumps(
						[{"start": details["startDate"], "end": details["endDate"]}],
						ensure_ascii=False,
						separators=(",", ":"),
					)
			if work_date_item is None:
				return None, {
					"reason": f"平台没有与 duration={details['duration']!r} 唯一匹配的工作日期选项",
					"workDateOptions": work_date_items,
				}
	work_day_items = _items(work_day_group)
	work_day_item = _choose_label(work_day_items, details["workDay"])
	weekday_code = WEEKDAY_CODES.get(details["workDay"])
	if work_day_item is None and weekday_code is not None:
		work_day_item = next((item for item in work_day_items if str(_item_code(item)) == str(weekday_code)), None)
	if work_day_item is None and details["workDay"] in ("不限", "不限时间"):
		work_day_item = next((item for item in work_day_items if "不限" in _item_label(item)), None)
	if work_day_item is None:
		return None, {"reason": "平台没有匹配的工作日选项", "workDayOptions": work_day_items}
	weekly_items = _items(weekly_group)
	weekly_item = next((item for item in weekly_items if str(_item_code(item)) == str(details["daysPerWeek"])), None)
	if weekly_item is None:
		label = "不限" if details["daysPerWeek"] == 0 else f"{details['daysPerWeek']}天"
		weekly_item = _choose_label(weekly_items, label)
	if weekly_item is None and details["daysPerWeek"] == 0:
		weekly_item = next((item for item in weekly_items if "不限" in _item_label(item) or "无要求" in _item_label(item)), None)
	if weekly_item is None:
		return None, {"reason": "平台没有匹配的每周工作天数选项", "weeklyOptions": weekly_items}
	period_items = _items(period_group)
	time_mode = details["timeMode"]
	if time_mode == "不限时间":
		period_item = next((item for item in period_items if "不限" in _item_label(item)), None)
	elif time_mode == "按班次":
		period_item = next((item for item in period_items if "班次" in _item_label(item)), None)
	else:
		period_item = next((item for item in period_items if "时间段" in _item_label(item) or "自定义" in _item_label(item)), None)
		if period_item is None:
			period_item = next((item for item in period_items if str(_item_code(item)) == "1"), None)
	if period_item is None:
		return None, {"reason": f"平台没有匹配的兼职时间模式 {time_mode!r}", "periodTypeOptions": period_items}
	period_type_code = _item_code(period_item)
	classes = ""
	period_value = ""
	if time_mode == "按班次":
		shift_items = _items(period_item)
		if not shift_items:
			shift_items = _items(_group(options, "classes"))
		codes: list[str] = []
		for shift in details["shifts"]:
			matched = _choose_label(shift_items, shift)
			if matched is None:
				return None, {"reason": f"平台没有匹配的班次 {shift!r}", "shiftOptions": shift_items}
			codes.append(str(_item_code(matched)))
		classes = ",".join(codes)
	elif time_mode == "自定义":
		period_value = json.dumps(
			[{"start": details["startTime"], "end": details["endTime"]}],
			ensure_ascii=False,
			separators=(",", ":"),
		)
	values = {
		"classes": classes,
		"period": period_value,
		"periodType": _int_or(period_type_code, 0),
		"weekly": _int_or(_item_code(weekly_item), 0),
		"workDate": work_date_value,
		"workDateType": _int_or(_item_code(work_date_item), 0),
		"workDay": _int_or(_item_code(work_day_item), 0),
	}
	return values, None

def _address_label(item: dict[str, Any]) -> str:
	preferred_keys = ("fullAddress", "showName", "relationName", "name", "address", "detailAddress", "area", "city")
	parts: list[str] = []
	for key in preferred_keys:
		value = item.get(key)
		if isinstance(value, str) and value and value not in parts:
			parts.append(value)
	if not parts:
		for key, value in item.items():
			if isinstance(value, str) and value and key not in {"encRelationId", "relationId"} and value not in parts:
				parts.append(value)
	return " ".join(parts)


def _compact_address(item: dict[str, Any]) -> dict[str, Any]:
	keys = ("encRelationId", "relationName", "name", "city", "area", "address", "fullAddress", "showName", "workType")
	return {key: item.get(key) for key in keys if item.get(key) not in (None, "")}


def _snapshot_address_label(form: dict[str, Any], content: dict[str, Any]) -> str:
	raw = form.get("relationIdJson")
	if isinstance(raw, str) and raw:
		try:
			items = json.loads(raw)
		except (TypeError, ValueError):
			items = []
		if isinstance(items, list):
			for item in items:
				if isinstance(item, dict):
					label = _address_label(item).strip()
					if label:
						return label
	return str(content.get("location") or "").strip()


def _snapshot_salary_unit(content: dict[str, Any]) -> str:
	kind = content.get("recruitmentType")
	if kind in ("social_full_time", "campus_graduate"):
		return "K/月"
	if kind == "part_time":
		details = content.get("details")
		return str(details.get("salaryUnit") or "") if isinstance(details, dict) else ""
	return "元/天"


def _form_snapshot(form: dict[str, Any], content: dict[str, Any]) -> dict[str, Any]:
	position_category = form.get("positionCategory") or form.get("positionName") or form.get("position") or ""
	return {
		"jobType": form.get("jobType"),
		"title": form.get("positionName"),
		"description": form.get("description"),
		"position": form.get("position"),
		"positionCategory": position_category,
		"addressLabel": _snapshot_address_label(form, content),
		"salaryUnit": _snapshot_salary_unit(content),
		"experience": form.get("experience"),
		"degree": form.get("degree"),
		"lowSalary": form.get("lowSalary"),
		"highSalary": form.get("highSalary"),
		"salaryMonth": form.get("salaryMonth"),
		"leastMonth": form.get("leastMonth"),
		"daysPerWeek": form.get("daysPerWeek"),
		"graduateYear": form.get("graduateYear"),
		"lowGraduateYear": form.get("lowGraduateYear"),
		"recruitEndTime": form.get("recruitEndTime"),
		"deadline": form.get("deadline"),
		"phoneAssistantStatus": form.get("phoneAssistantStatus"),
		"workType": form.get("workType"),
		"hasRelationIdJson": bool(form.get("relationIdJson")),
		"partTimeSalaryType": form.get("partTimeSalaryType"),
		"acType": form.get("acType"),
		"partTimeLowSalary": form.get("partTimeLowSalary"),
		"partTimeHighSalary": form.get("partTimeHighSalary"),
		"partTimeJobJson": form.get("partTimeJobJson"),
		"recruitmentType": content["recruitmentType"],
		"details": content.get("details"),
	}


def _clean_payload(form: dict[str, Any], zp_data: dict[str, Any]) -> dict[str, Any]:
	value = copy.deepcopy(form)
	for key in ("locationCode", "locationName"):
		value.pop(key, None)
	value["spreadCity"] = ""
	spread = zp_data.get("spreadCity")
	if zp_data.get("hasSpreadCity") and isinstance(spread, list):
		codes = [str(item.get("code")) for item in spread if isinstance(item, dict) and item.get("code") not in (None, "")]
		value["spreadCity"] = "#&#".join(codes)
	if zp_data.get("editFlag") not in (None, ""):
		value["editFlag"] = zp_data.get("editFlag")
	if zp_data.get("hideSkills"):
		value.pop("skill", None)
	if not (isinstance(zp_data.get("puffinSelectInfo"), dict) and zp_data["puffinSelectInfo"].get("canBind")):
		value.pop("encPuffinSelectProjectIdV2", None)
	if not (isinstance(zp_data.get("preferredInfo"), dict) and zp_data["preferredInfo"].get("showPreferredBind")):
		value.pop("encPreferredProjectIdV2", None)
	if value.get("acceptOverseas") not in (1, 3):
		value["overseasArea"] = ""
		value["overseasLanguage"] = ""
		value["overseasDuration"] = ""
	if value.get("acceptOverseas") != 1:
		value["overseasAddrRelateIds"] = ""
	if value.get("partTimeJobJson") in (0, False):
		value["partTimeJobJson"] = ""
	for key, item in list(value.items()):
		if item is None:
			value[key] = ""
	return value

class JobPublicationWorkflow:
	"""Prepare/confirm/cancel publication drafts using the current recruiter platform."""

	def __init__(
		self,
		platform: Any,
		auth: Any,
		data_dir: Path,
		*,
		clock: Any | None = None,
		ttl: int = CONFIRMATION_TTL_SECONDS,
	) -> None:
		self.platform = platform
		self.auth = auth
		self.store = JobPublicationStore(Path(data_dir))
		self.clock = clock or time.time
		self.ttl = ttl

	def _account(self) -> str:
		value = self.auth.account_fingerprint() if hasattr(self.auth, "account_fingerprint") else ""
		if not isinstance(value, str) or not value:
			raise JobPublicationError("当前登录态缺少可识别的账号指纹，请先完成登录", code="AUTH_REQUIRED")
		return value

	def _unwrap(self, response: Any, *, fallback: str, write_response: bool = False) -> dict[str, Any]:
		if not self.platform.is_success(response):
			raise JobPublicationPlatformError(response, fallback_message=fallback, write_response=write_response)
		data = self.platform.unwrap_data(response)
		return data if isinstance(data, dict) else {}

	def _resolve_position(self, content: dict[str, Any], form: dict[str, Any], job_type: int) -> tuple[bool, dict[str, Any] | None]:
		if content.get("positionCode"):
			form["position"] = content["positionCode"]
			if content.get("positionCategory"):
				form["positionCategory"] = content["positionCategory"]
			return True, None
		if form.get("position"):
			if content.get("positionCategory"):
				form["positionCategory"] = content["positionCategory"]
			return True, None
		response = self.platform.job_position_suggest(content["title"], job_type)
		data = self._unwrap(response, fallback="解析职位类别失败")
		rows = data.get("positionList") or data.get("positions") or []
		candidates = [
			{
				"position": str(item.get("position") or item.get("code") or ""),
				"positionName": str(item.get("positionName") or item.get("name") or ""),
			}
			for item in rows if isinstance(item, dict)
		]
		candidates = [item for item in candidates if item["position"]]
		exact = [item for item in candidates if item["positionName"] == content["title"] or item["positionName"] == content.get("positionCategory", "")]
		if len(exact) == 1:
			chosen = exact[0]
		elif len(candidates) == 1:
			chosen = candidates[0]
		else:
			return False, {"reason": "未提供 positionCode，且无法从平台唯一解析职位类别", "positionCandidates": candidates}
		form["position"] = chosen["position"]
		form["positionCategory"] = chosen["positionName"]
		return True, None

	def _resolve_address(self, content: dict[str, Any], form: dict[str, Any], warnings: list[str]) -> tuple[bool, dict[str, Any] | None]:
		requested = content.get("location", "").strip()
		if not requested:
			if form.get("relationIdJson"):
				warnings.append("未指定 location，沿用 job/edit 返回的默认工作地址")
				return True, None
			return False, {"reason": "平台未返回默认工作地址；请在 location 中指定平台已有地址名称"}
		response = self.platform.job_address_list(
			city_code=0,
			com_id=str(form.get("comId") or ""),
			enc_job_id=str(form.get("jstr") or ""),
			position_code=str(form.get("position") or ""),
			query=requested,
		)
		data = self._unwrap(response, fallback="读取工作地址列表失败")
		rows = data.get("list") or data.get("addressList") or []
		candidates = [item for item in rows if isinstance(item, dict)]
		needle = re.sub(r"\s+", "", requested).lower()
		matches = [item for item in candidates if needle and needle in re.sub(r"\s+", "", _address_label(item)).lower()]
		if len(matches) == 1:
			chosen = matches[0]
		else:
			exact = [item for item in candidates if re.sub(r"\s+", "", _address_label(item)).lower() == needle]
			if len(exact) == 1:
				chosen = exact[0]
			else:
				return False, {
					"reason": "没有找到唯一匹配的工作地址，请使用更完整或不同的 location",
					"addressCandidates": [_compact_address(item) for item in candidates[:10]],
				}
		form["relationIdJson"] = json.dumps([chosen], ensure_ascii=False, separators=(",", ":"))
		if not form.get("workType"):
			form["workType"] = 1
		return True, None

	def prepare(self, publication_id: str, raw_content: Any) -> dict[str, Any]:
		publication_id = _validate_uuid(publication_id)
		content = validate_content(raw_content)
		account = self._account()
		response = self.platform.job_edit_context()
		data = self._unwrap(response, fallback="读取职位编辑上下文失败")
		base_form = form_data_from_edit(data)
		base_fp = baseline_fingerprint(base_form)
		form = copy.deepcopy(base_form)
		warnings: list[str] = []
		job_type = JOB_TYPE_CODES[content["recruitmentType"]]
		ok, attention = self._resolve_position(content, form, job_type)
		if not ok:
			return {"state": "needs_attention", "publicationId": publication_id, **(attention or {})}
		form.update({
			"positionName": content["title"],
			"description": content["description"],
			"jobType": job_type,
			"experience": EXPERIENCE_CODES[content["experience"]],
			"degree": EDUCATION_CODES[content["education"]],
			"phoneAssistantStatus": 1 if content["phoneExchangeAssistant"] == "requested" else 0,
			"performance": "",
			"performanceExplain": "",
			"basicSalary": 0,
			"highBasicSalary": 0,
			"salaryDay": 0,
			"socialInsuranceType": 0,
			"socialInsuranceTypeName": "",
			"other": "",
			"otherTag": [],
			"performanceTag": [],
			"probation": "",
			"graduateYear": "",
			"lowGraduateYear": "",
			"recruitEndTime": "",
			"leastMonth": 0,
			"daysPerWeek": "",
			"salaryMonth": 12,
			"salaryType": 0,
			"acType": 2501,
			"partTimeLowSalary": 0,
			"partTimeHighSalary": 0,
			"partTimeSalaryType": 0,
			"partTimeJobJson": "",
			"deadline": "",
		})
		details = content.get("details")
		if content["recruitmentType"] in ("social_full_time", "campus_graduate"):
			form["lowSalary"] = content["salaryMin"] // 1000
			form["highSalary"] = content["salaryMax"] // 1000
			form["salaryMonth"] = content["salaryMonths"]
			if content["recruitmentType"] == "campus_graduate":
				assert isinstance(details, dict)
				graduation = "" if details["graduationYear"] == "any" else str(details["graduationYear"])
				form["graduateYear"] = graduation
				form["lowGraduateYear"] = graduation
				form["recruitEndTime"] = details.get("deadline") or ""
		elif content["recruitmentType"] == "internship":
			assert isinstance(details, dict)
			form["lowSalary"] = content["salaryMin"]
			form["highSalary"] = content["salaryMax"]
			form["leastMonth"] = details["minimumMonths"]
			form["daysPerWeek"] = details["daysPerWeek"]
			form["salaryMonth"] = 12
		else:
			assert isinstance(details, dict)
			options_response = self.platform.job_part_time_options()
			options_data = self._unwrap(options_response, fallback="读取兼职时间选项失败")
			options = options_data.get("partTimeOptions") or options_data.get("options") or []
			part_time, attention = _part_time_internal(content, options)
			if part_time is None:
				return {"state": "needs_attention", "publicationId": publication_id, **(attention or {})}
			form["lowSalary"] = ""
			form["highSalary"] = ""
			form["salaryType"] = 1
			form["partTimeSalaryType"] = PART_TIME_SALARY_UNITS[details["salaryUnit"]]
			form["acType"] = PART_TIME_SETTLEMENTS[details["settlement"]]
			form["partTimeLowSalary"] = content["salaryMin"]
			form["partTimeHighSalary"] = content["salaryMax"]
			form["deadline"] = details.get("deadline") or ""
			form["partTimeJobJson"] = json.dumps(part_time, ensure_ascii=False, separators=(",", ":"))
		ok, attention = self._resolve_address(content, form, warnings)
		if not ok:
			return {"state": "needs_attention", "publicationId": publication_id, **(attention or {})}
		payload = _clean_payload(form, data)
		snapshot = _form_snapshot(payload, content)
		created = float(self.clock())
		expires = created + self.ttl
		digest = _canonical_digest(account, publication_id, content, payload, base_fp)
		record = {
			"schemaVersion": 1,
			"publicationId": publication_id,
			"account": account,
			"state": "awaiting_confirmation",
			"createdAt": created,
			"expiresAt": expires,
			"digest": digest,
			"content": content,
			"payload": payload,
			"baselineFingerprint": base_fp,
			"snapshot": snapshot,
			"warnings": warnings,
		}
		self.store.save(record)
		return {
			"state": "awaiting_confirmation",
			"publicationId": publication_id,
			"digest": digest,
			"createdAt": _now_iso(created),
			"expiresAt": _now_iso(expires),
			"snapshot": snapshot,
			"warnings": warnings,
		}

	def _public(self, record: dict[str, Any]) -> dict[str, Any]:
		return {
			"publicationId": record.get("publicationId"),
			"state": record.get("state"),
			"digest": record.get("digest"),
			"createdAt": _now_iso(record.get("createdAt")) if isinstance(record.get("createdAt"), (int, float)) else None,
			"expiresAt": _now_iso(record.get("expiresAt")) if isinstance(record.get("expiresAt"), (int, float)) else None,
			"snapshot": record.get("snapshot"),
			"warnings": record.get("warnings", []),
			"result": record.get("result"),
			"reason": record.get("reason"),
		}

	def status(self, publication_id: str) -> dict[str, Any]:
		record = self.store.load(_validate_uuid(publication_id))
		if record is None:
			raise JobPublicationError("没有找到该 publicationId 的本地发布记录")
		return self._public(record)

	def cancel(self, publication_id: str) -> dict[str, Any]:
		publication_id = _validate_uuid(publication_id)
		record = self.store.load(publication_id)
		if record is None:
			raise JobPublicationError("没有找到该 publicationId 的本地发布记录")
		if record.get("state") == "submitted":
			raise JobPublicationError("该职位已经提交，不能取消；请在 BOSS 职位管理中核对")
		if record.get("state") in ("submitting", "unknown"):
			raise JobPublicationError("该发布结果尚未确认，不能本地取消；先核对 BOSS 职位管理")
		record["state"] = "cancelled"
		record["cancelledAt"] = float(self.clock())
		record["reason"] = "操作者已取消本次本地发布确认"
		self.store.save(record)
		return self._public(record)

	def confirm(self, publication_id: str, digest: str) -> dict[str, Any]:
		publication_id = _validate_uuid(publication_id)
		record = self.store.load(publication_id)
		if record is None:
			raise JobPublicationError("没有找到该 publicationId 的本地发布记录")
		if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
			raise JobPublicationError("digest 必须是 64 位小写十六进制字符串")
		account = self._account()
		if not hmac.compare_digest(str(record.get("account") or ""), account):
			raise JobPublicationError("该发布单属于另一个账号，拒绝在当前登录态提交")
		state = record.get("state")
		if state == "submitted":
			return {**self._public(record), "idempotent": True}
		if state in ("submitting", "unknown"):
			raise JobPublicationWriteUnknown(record, cause="previous_confirmation_unknown")
		if state != "awaiting_confirmation":
			raise JobPublicationError(f"当前发布单状态为 {state!r}，不能提交；请重新 prepare")
		if not hmac.compare_digest(str(record.get("digest") or ""), digest):
			raise JobPublicationError("digest 与本地 prepare 结果不一致；请重新查看 prepare 输出")
		now = float(self.clock())
		if now >= float(record.get("expiresAt", 0)):
			record["state"] = "expired"
			record["reason"] = "确认窗口已过期，请重新 prepare"
			self.store.save(record)
			return self._public(record)
		response = self.platform.job_edit_context()
		data = self._unwrap(response, fallback="提交前读取职位编辑上下文失败")
		current_fp = baseline_fingerprint(form_data_from_edit(data))
		if not hmac.compare_digest(str(record.get("baselineFingerprint") or ""), current_fp):
			record["state"] = "needs_attention"
			record["reason"] = "账号、公司或默认职位上下文已变化，请重新 prepare 并复核快照"
			self.store.save(record)
			return self._public(record)
		record["state"] = "submitting"
		record["submittingAt"] = now
		self.store.save(record)
		try:
			save_response = self.platform.job_save(record["payload"])
		except Exception as exc:
			record["state"] = "unknown"
			record["reason"] = "提交请求响应中断，发布结果未知；请在 BOSS 职位管理中核对，不要自动重试"
			record["lastErrorType"] = type(exc).__name__
			self.store.save(record)
			from boss_agent_cli.api.client import PlatformRiskError

			if isinstance(exc, PlatformRiskError):
				raise
			raise JobPublicationWriteUnknown(record, cause=type(exc).__name__) from exc
		if not self.platform.is_success(save_response):
			record["state"] = "needs_attention"
			record["reason"] = "平台未确认职位发布成功，请在 BOSS 职位管理中核对后重新 prepare"
			self.store.save(record)
			raise JobPublicationPlatformError(save_response, fallback_message="职位发布失败", write_response=True)
		zp_data = self.platform.unwrap_data(save_response)
		zp_data = zp_data if isinstance(zp_data, dict) else {}
		job_id = zp_data.get("jobId")
		attention_keys = [
			key for key in zp_data
			if key.endswith("Dialog") or key in {
				"highRiskDialog", "highRiskHighlightDialog", "failedDialog", "hunterPositionDialog",
				"blueIntermediaryTip", "proxyLimitDialog", "proxySelfDialog", "proxyRecruitCheckData",
				"firstJob", "overseasBlockReason", "overseasMaterialApplyUrl", "qualityCertHighlightDialog",
				"cityLoadBearingDialog", "proxyCertDialog", "companyNotConformance", "blockPageData",
				"materialLimitSecurityId", "itemInfo", "disabledPromoteDialog", "overseasMaterialsHunterDialog",
			}
		]
		if job_id not in (None, ""):
			result = {
				"state": "submitted",
				"publicationId": publication_id,
				"jobId": str(job_id),
				"attentionDialogs": attention_keys,
			}
			record["state"] = "submitted"
			record["result"] = result
			record["submittedAt"] = float(self.clock())
			record["reason"] = None
			self.store.save(record)
			return result
		record["state"] = "unknown" if not zp_data else "needs_attention"
		record["reason"] = "平台返回成功码但没有 jobId，不能据此确认发布完成；请在 BOSS 职位管理中核对"
		record["platformResponseKeys"] = sorted(str(key) for key in zp_data)
		self.store.save(record)
		return {**self._public(record), "attentionDialogs": attention_keys}
