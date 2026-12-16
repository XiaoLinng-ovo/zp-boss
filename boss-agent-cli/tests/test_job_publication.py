import json
import uuid

import pytest

from boss_agent_cli.services.job_publication import (
	JobPublicationError,
	JobPublicationStore,
	JobPublicationWorkflow,
	JobPublicationWriteUnknown,
	validate_content,
)


class FakeAuth:
	def __init__(self, account="a" * 16):
		self.account = account

	def account_fingerprint(self):
		return self.account


class FakePlatform:
	def __init__(self):
		self.edit = edit_data()
		self.address_list = {
			"code": 0,
			"zpData": {
				"list": [
					{"encRelationId": "addr-1", "relationName": "深圳总部", "city": "深圳", "address": "南山区科技园"},
					{"encRelationId": "addr-2", "relationName": "广州分部", "city": "广州", "address": "天河区"},
				]
			},
		}
		self.save_response = {"code": 0, "zpData": {"jobId": "job-123"}}
		self.save_calls = []

	def is_success(self, response):
		return isinstance(response, dict) and response.get("code") == 0

	def unwrap_data(self, response):
		return response.get("zpData") or {}

	def job_edit_context(self):
		return {"code": 0, "zpData": self.edit}

	def job_position_suggest(self, position, job_type):
		return {"code": 0, "zpData": {"positionList": [{"position": "C01", "positionName": "后端开发"}]}}

	def job_address_list(self, **params):
		return self.address_list

	def job_part_time_options(self):
		return {"code": 0, "zpData": {"partTimeOptions": part_time_options()}}

	def job_save(self, payload):
		self.save_calls.append(payload)
		if isinstance(self.save_response, BaseException):
			raise self.save_response
		return self.save_response


def edit_data():
	relation = [{"encRelationId": "addr-1", "relationName": "深圳总部"}]
	return {
		"needProxyCom": False,
		"comId": "com-1",
		"brandId": "brand-1",
		"skillList": [],
		"vipPhoneAssistant": {"phoneAssistantStatus": 0},
		"preferredInfo": {"showPreferredBind": False},
		"puffinSelectInfo": {"canBind": False},
		"job": {
			"jobName": "",
			"positionName": "后端开发",
			"position": "C01",
			"jobType": 0,
			"experience": "",
			"degree": "",
			"lowSalary": 0,
			"highSalary": 0,
			"salaryMonth": 12,
			"postDescription": "",
			"encryptId": "",
			"relationIdJson": json.dumps(relation, ensure_ascii=False, separators=(",", ":")),
			"workType": 1,
			"workArea": "",
		},
	}


def part_time_options():
	return [
		{
			"optionName": "workDateType",
			"name": "工作日期",
			"itemList": [{"code": 1, "name": "自定义"}, {"code": 3, "name": "长期兼职"}],
		},
		{
			"optionName": "workDay",
			"name": "工作日",
			"itemList": [{"code": 0, "name": "不限"}, {"code": 1, "name": "周一"}],
		},
		{
			"optionName": "weekly",
			"name": "每周工作天数",
			"itemList": [{"code": 1, "name": "1天"}, {"code": 3, "name": "3天"}],
		},
		{
			"optionName": "periodType",
			"name": "工作时间",
			"itemList": [
				{"code": 1, "name": "自定义时间段"},
				{"code": 2, "name": "不限时间"},
				{
					"code": 3,
					"name": "按班次",
					"itemList": [
						{"code": 1, "name": "早班"},
						{"code": 2, "name": "晚班"},
					],
				},
			],
		},
	]


def base_content(recruitment_type="social_full_time"):
	content = {
		"title": "高级后端工程师",
		"description": "负责核心服务设计与研发。",
		"location": "",
		"salaryMin": 30000,
		"salaryMax": 50000,
		"education": "bachelor",
		"experience": "3_5",
		"employmentType": "full_time",
		"recruitmentType": recruitment_type,
		"phoneExchangeAssistant": "requested",
	}
	if recruitment_type in ("social_full_time", "campus_graduate"):
		content["salaryMonths"] = 13
	return content


def make_workflow(tmp_path, *, now=None):
	platform = FakePlatform()
	auth = FakeAuth()
	clock = [1000.0 if now is None else now]
	workflow = JobPublicationWorkflow(platform, auth, tmp_path, clock=lambda: clock[0])
	return workflow, platform, auth, clock


def test_social_full_time_prepare_builds_payload(tmp_path):
	workflow, platform, _auth, _clock = make_workflow(tmp_path)
	pub_id = str(uuid.uuid4())
	result = workflow.prepare(pub_id, base_content())
	assert result["state"] == "awaiting_confirmation"
	assert len(result["digest"]) == 64
	record = JobPublicationStore(tmp_path).load(pub_id)
	assert record is not None
	payload = record["payload"]
	assert payload["jobType"] == 0
	assert payload["positionName"] == "高级后端工程师"
	assert payload["description"] == "负责核心服务设计与研发。"
	assert payload["experience"] == "105"
	assert payload["degree"] == "203"
	assert payload["lowSalary"] == 30
	assert payload["highSalary"] == 50
	assert payload["salaryMonth"] == 13
	assert payload["phoneAssistantStatus"] == 1
	assert payload["relationIdJson"]
	assert "locationCode" not in payload
	assert "locationName" not in payload


def test_campus_and_internship_mapping(tmp_path):
	workflow, _platform, _auth, _clock = make_workflow(tmp_path)
	campus = base_content("campus_graduate")
	campus["experience"] = "graduate"
	campus["details"] = {"kind": "campus_graduate", "graduationYear": 2027, "deadline": "2027-06-30"}
	pub_id = str(uuid.uuid4())
	workflow.prepare(pub_id, campus)
	payload = workflow.store.load(pub_id)["payload"]
	assert payload["jobType"] == 5
	assert payload["experience"] == "109"
	assert payload["graduateYear"] == "2027"
	assert payload["lowGraduateYear"] == "2027"
	assert payload["recruitEndTime"] == "2027-06-30"

	intern = base_content("internship")
	intern.update({
		"salaryMin": 200,
		"salaryMax": 250,
		"experience": "graduate",
		"employmentType": "internship",
		"details": {"kind": "internship", "minimumMonths": 3, "daysPerWeek": 5},
	})
	pub_id2 = str(uuid.uuid4())
	workflow.prepare(pub_id2, intern)
	payload2 = workflow.store.load(pub_id2)["payload"]
	assert payload2["jobType"] == 4
	assert payload2["lowSalary"] == 200
	assert payload2["highSalary"] == 250
	assert payload2["leastMonth"] == 3
	assert payload2["daysPerWeek"] == 5


def test_part_time_mapping_uses_dynamic_options(tmp_path):
	workflow, _platform, _auth, _clock = make_workflow(tmp_path)
	content = base_content("part_time")
	content.update({
		"salaryMin": 50,
		"salaryMax": 80,
		"experience": "any",
		"employmentType": "part_time",
		"details": {
			"kind": "part_time",
			"settlement": "月结",
			"salaryUnit": "元/时",
			"deadline": "2027-01-31",
			"duration": "长期兼职",
			"workDay": "周一",
			"daysPerWeek": 3,
			"timeMode": "按班次",
			"shifts": ["早班", "晚班"],
		},
	})
	pub_id = str(uuid.uuid4())
	result = workflow.prepare(pub_id, content)
	assert result["state"] == "awaiting_confirmation"
	payload = workflow.store.load(pub_id)["payload"]
	assert payload["jobType"] == 6
	assert payload["partTimeSalaryType"] == 1
	assert payload["acType"] == 2503
	assert payload["partTimeLowSalary"] == 50
	assert payload["partTimeHighSalary"] == 80
	internal = json.loads(payload["partTimeJobJson"])
	assert internal == {
		"classes": "1,2",
		"period": "",
		"periodType": 3,
		"weekly": 3,
		"workDate": "",
		"workDateType": 3,
		"workDay": 1,
	}


def test_confirm_is_single_submit_and_idempotent(tmp_path):
	workflow, platform, _auth, _clock = make_workflow(tmp_path)
	pub_id = str(uuid.uuid4())
	prepared = workflow.prepare(pub_id, base_content())
	with pytest.raises(JobPublicationError):
		workflow.confirm(pub_id, "0" * 64)
	assert platform.save_calls == []
	result = workflow.confirm(pub_id, prepared["digest"])
	assert result["state"] == "submitted"
	assert result["jobId"] == "job-123"
	assert len(platform.save_calls) == 1
	again = workflow.confirm(pub_id, prepared["digest"])
	assert again["state"] == "submitted"
	assert again["idempotent"] is True
	assert len(platform.save_calls) == 1


def test_unknown_save_is_not_retried(tmp_path):
	workflow, platform, _auth, _clock = make_workflow(tmp_path)
	platform.save_response = TimeoutError("lost response")
	pub_id = str(uuid.uuid4())
	prepared = workflow.prepare(pub_id, base_content())
	with pytest.raises(JobPublicationWriteUnknown):
		workflow.confirm(pub_id, prepared["digest"])
	assert len(platform.save_calls) == 1
	record = workflow.store.load(pub_id)
	assert record["state"] == "unknown"
	with pytest.raises(JobPublicationWriteUnknown):
		workflow.confirm(pub_id, prepared["digest"])
	assert len(platform.save_calls) == 1


def test_expired_confirmation_does_not_submit(tmp_path):
	workflow, platform, _auth, clock = make_workflow(tmp_path)
	pub_id = str(uuid.uuid4())
	prepared = workflow.prepare(pub_id, base_content())
	clock[0] = 1121.0
	result = workflow.confirm(pub_id, prepared["digest"])
	assert result["state"] == "expired"
	assert platform.save_calls == []


def test_changed_baseline_requires_new_prepare(tmp_path):
	workflow, platform, _auth, _clock = make_workflow(tmp_path)
	pub_id = str(uuid.uuid4())
	prepared = workflow.prepare(pub_id, base_content())
	platform.edit["job"]["relationIdJson"] = json.dumps([{"encRelationId": "addr-2"}])
	result = workflow.confirm(pub_id, prepared["digest"])
	assert result["state"] == "needs_attention"
	assert platform.save_calls == []


def test_location_matches_existing_address(tmp_path):
	workflow, _platform, _auth, _clock = make_workflow(tmp_path)
	content = base_content()
	content["location"] = "南山区科技园"
	pub_id = str(uuid.uuid4())
	result = workflow.prepare(pub_id, content)
	assert result["state"] == "awaiting_confirmation"
	payload = workflow.store.load(pub_id)["payload"]
	assert "addr-1" in payload["relationIdJson"]
	assert "addr-2" not in payload["relationIdJson"]


def test_validate_rejects_non_integer_salary_and_wrong_type_fields(tmp_path):
	content = base_content()
	content["salaryMin"] = 30001
	with pytest.raises(JobPublicationError):
		validate_content(content)
	content = base_content("internship")
	content["experience"] = "3_5"
	with pytest.raises(JobPublicationError):
		validate_content(content)


def test_mcp_jobs_publish_mapping_and_catalog():
	from boss_agent_cli.mcp_args import _build_args
	from boss_agent_cli.schema.tool_catalog import build_tool_catalog

	content = base_content()
	args = _build_args("boss_hr_jobs_publish", {"action": "prepare", "content": content})
	assert args[:5] == ["hr", "jobs", "publish", "prepare", "--content-json"]
	assert json.loads(args[5]) == {"content": content}

	pub_id = str(uuid.uuid4())
	digest = "a" * 64
	args = _build_args(
		"boss_hr_jobs_publish",
		{"action": "confirm", "publication_id": pub_id, "digest": digest, "yes": True},
	)
	assert args == ["hr", "jobs", "publish", "confirm", pub_id, "--digest", digest, "--yes"]
	tool = next(item for item in build_tool_catalog() if item.name == "boss_hr_jobs_publish")
	assert tool.input_schema["properties"]["action"]["enum"] == ["prepare", "confirm", "status", "cancel"]


def test_cli_status_and_cancel_are_local_only(tmp_path):
	from click.testing import CliRunner
	from boss_agent_cli.main import cli

	pub_id = str(uuid.uuid4())
	store = JobPublicationStore(tmp_path)
	store.save({
		"schemaVersion": 1,
		"publicationId": pub_id,
		"account": "a" * 16,
		"state": "awaiting_confirmation",
		"createdAt": 1000.0,
		"expiresAt": 1120.0,
		"digest": "b" * 64,
		"snapshot": {"title": "测试职位"},
		"warnings": [],
	})
	runner = CliRunner()
	status = runner.invoke(cli, ["--json", "--data-dir", str(tmp_path), "hr", "jobs", "publish", "status", pub_id])
	assert status.exit_code == 0, status.output
	payload = json.loads(status.output)
	assert payload["ok"] is True
	assert payload["data"]["state"] == "awaiting_confirmation"

	cancel = runner.invoke(cli, ["--json", "--data-dir", str(tmp_path), "hr", "jobs", "publish", "cancel", pub_id])
	assert cancel.exit_code == 0, cancel.output
	payload = json.loads(cancel.output)
	assert payload["ok"] is True
	assert payload["data"]["state"] == "cancelled"
	assert not payload["data"].get("result")


def test_cli_prepare_confirm_roundtrip(tmp_path, monkeypatch):
	from click.testing import CliRunner
	import boss_agent_cli.commands.recruiter.job_publish as jp
	from boss_agent_cli.main import cli

	class ContextPlatform:
		def __init__(self, platform):
			self.platform = platform

		def __enter__(self):
			return self.platform

		def __exit__(self, *args):
			return False

	platform = FakePlatform()
	monkeypatch.setattr(jp, "AuthManager", lambda *args, **kwargs: FakeAuth())
	monkeypatch.setattr(jp, "get_recruiter_platform_instance", lambda ctx, auth: ContextPlatform(platform))
	runner = CliRunner()
	prepared = runner.invoke(
		cli,
		[
			"--json", "--data-dir", str(tmp_path), "hr", "jobs", "publish", "prepare",
			"--content-json", json.dumps(base_content(), ensure_ascii=False),
		],
	)
	assert prepared.exit_code == 0, prepared.output
	prepare_payload = json.loads(prepared.output)
	assert prepare_payload["ok"] is True
	assert prepare_payload["data"]["state"] == "awaiting_confirmation"
	pub_id = prepare_payload["data"]["publicationId"]
	digest = prepare_payload["data"]["digest"]

	confirmed = runner.invoke(
		cli,
		[
			"--json", "--data-dir", str(tmp_path), "hr", "jobs", "publish", "confirm",
			pub_id, "--digest", digest, "--yes",
		],
	)
	assert confirmed.exit_code == 0, confirmed.output
	confirm_payload = json.loads(confirmed.output)
	assert confirm_payload["ok"] is True
	assert confirm_payload["data"]["state"] == "submitted"
	assert confirm_payload["data"]["jobId"] == "job-123"
	assert len(platform.save_calls) == 1

def test_longdao_part_time_draft_returns_review_snapshot_contract(tmp_path):
	workflow, _platform, _auth, _clock = make_workflow(tmp_path)
	content = base_content("part_time")
	content.update({
		"salaryMin": 50,
		"salaryMax": 80,
		"experience": "any",
		"employmentType": "part_time",
		"phoneExchangeAssistant": "disabled",
		"details": {
			"kind": "part_time",
			"settlement": "月结",
			"salaryUnit": "元/时",
			"deadline": "2027-01-31",
			"duration": "长期兼职",
			"startDate": None,
			"endDate": None,
			"period": "不限时间",
			"daysPerWeek": "3-4天",
			"timeMode": "不限时间",
			"shifts": [],
			"startTime": None,
			"endTime": None,
		},
	})
	# longdao-zp translates its UI field name before invoking the CLI.
	content["details"]["workPeriod"] = content["details"].pop("period")
	result = workflow.prepare(str(uuid.uuid4()), content)
	assert result["state"] == "awaiting_confirmation"
	snapshot = result["snapshot"]
	assert snapshot["title"] == content["title"]
	assert snapshot["salaryUnit"] == "元/时"
	assert snapshot["addressLabel"] == "深圳总部"
	assert snapshot["positionCategory"]
	assert snapshot["hasRelationIdJson"] is True
	assert snapshot["phoneAssistantStatus"] == 0
	assert snapshot["details"]["workPeriod"] == "不限时间"
