"""招聘者 — 职位发布：prepare / confirm / status / cancel。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import click

from boss_agent_cli.auth.manager import AuthManager
from boss_agent_cli.commands._recruiter_platform import get_recruiter_platform_instance
from boss_agent_cli.commands.recruiter._hints import hint_command
from boss_agent_cli.commands.recruiter._stop_latch import blocked_by_recruiter_stop
from boss_agent_cli.compliance import require_compliance_allowed
from boss_agent_cli.display import (
	error_contract_for_code,
	handle_auth_errors,
	handle_error_output,
	handle_output,
	handle_platform_error_output,
	render_action_result,
)
from boss_agent_cli.services.job_publication import (
	JobPublicationError,
	JobPublicationPlatformError,
	JobPublicationWorkflow,
	JobPublicationWriteUnknown,
)


def _load_draft(input_path: str | None, content_json: str | None) -> dict[str, Any]:
	if bool(input_path) == bool(content_json):
		raise JobPublicationError("必须且只能提供 --input 或 --content-json 之一")
	try:
		if content_json is not None:
			raw = content_json
		elif input_path == "-":
			import sys

			raw = sys.stdin.read()
		else:
			assert input_path is not None
			raw = Path(input_path).read_text(encoding="utf-8")
		value = json.loads(raw)
	except (OSError, UnicodeError, ValueError) as exc:
		raise JobPublicationError("无法读取职位发布 JSON；请确认文件存在、编码为 UTF-8 且 JSON 合法") from exc
	if not isinstance(value, dict):
		raise JobPublicationError("职位发布 JSON 顶层必须是对象")
	if "content" in value:
		unknown = set(value) - {"publicationId", "content"}
		if unknown:
			raise JobPublicationError(f"Draft 文件包含不支持的顶层字段: {', '.join(sorted(unknown))}")
		if not isinstance(value.get("content"), dict):
			raise JobPublicationError("Draft.content 必须是对象")
		return value
	return {"content": value}


def _publication_id(option_value: str | None, embedded: Any) -> str:
	values = [value for value in (option_value, embedded) if value not in (None, "")]
	if len(values) == 2 and values[0] != values[1]:
		raise JobPublicationError("--publication-id 与 Draft.publicationId 不一致")
	value = values[0] if values else str(uuid.uuid4())
	try:
		if not isinstance(value, str) or str(uuid.UUID(value)) != value:
			raise ValueError()
	except (ValueError, AttributeError) as exc:
		raise JobPublicationError("publicationId 必须是标准小写 UUID") from exc
	return value


def _emit_service_error(ctx: click.Context, command: str, exc: JobPublicationError) -> None:
	handle_error_output(
		ctx,
		command,
		code=exc.code,
		message=exc.message,
		details=exc.details or None,
	)


def _handle_platform_exception(ctx: click.Context, command: str, platform: Any, exc: JobPublicationPlatformError) -> None:
	handle_platform_error_output(
		ctx,
		command,
		platform,
		exc.response,
		fallback_message=exc.fallback_message,
		read_only_operation=not exc.write_response,
		write_response=exc.write_response,
	)


@click.group("publish", help="职位发布：两阶段 prepare / confirm，不自动提交。")
def publish_group() -> None:
	pass


@publish_group.command("prepare")
@click.option("--input", "input_path", type=str, help="职位 Draft JSON 文件路径；使用 - 从标准输入读取")
@click.option("--content-json", type=str, help="职位 Draft JSON 字符串；与 --input 二选一")
@click.option("--publication-id", type=str, help="客户端生成的幂等 UUID；省略则自动生成")
@click.pass_context
@handle_auth_errors("recruiter-jobs-publish-prepare")
def prepare_cmd(
	ctx: click.Context,
	input_path: str | None,
	content_json: str | None,
	publication_id: str | None,
) -> None:
	"""校验草稿、读取平台默认值，并返回需要人工确认的快照与 digest。"""
	command = "recruiter-jobs-publish-prepare"
	if not require_compliance_allowed(ctx, command):
		return
	try:
		draft = _load_draft(input_path, content_json)
		pub_id = _publication_id(publication_id, draft.get("publicationId"))
	except JobPublicationError as exc:
		_emit_service_error(ctx, command, exc)
		return
	data_dir = ctx.obj["data_dir"]
	logger = ctx.obj["logger"]
	auth = AuthManager(data_dir, logger=logger, platform=ctx.obj.get("platform", "zhipin"))
	with get_recruiter_platform_instance(ctx, auth) as platform:
		workflow = JobPublicationWorkflow(platform=platform, auth=auth, data_dir=data_dir)
		try:
			data = workflow.prepare(pub_id, draft["content"])
		except JobPublicationPlatformError as exc:
			_handle_platform_exception(ctx, command, platform, exc)
			return
		except JobPublicationError as exc:
			_emit_service_error(ctx, command, exc)
			return
	if data.get("state") == "awaiting_confirmation":
		status_cmd = hint_command(ctx, f"hr jobs publish status {pub_id}")
		confirm_cmd = hint_command(ctx, f"hr jobs publish confirm {pub_id} --digest {data['digest']} --yes")
		handle_output(
			ctx,
			command,
			data,
			render=lambda d: render_action_result(d, title="hr jobs publish prepare", next_steps=[status_cmd]),
			hints={
				"next_actions": [status_cmd],
				"operator_actions": [
					"请先复核 snapshot 中的招聘类型、职位、薪资、地址、电话交换助手及 details",
					f"确认无误后由操作者明确执行：{confirm_cmd}",
				],
			},
		)
		return
	reason = str(data.get("reason") or "平台默认值不足，未生成可确认的发布内容")
	handle_output(
		ctx,
		command,
		data,
		render=lambda d: render_action_result(d, title="hr jobs publish prepare", next_steps=[]),
		hints={"operator_actions": [reason, "根据返回的候选项补齐 positionCode/positionCategory 或 location 后重新 prepare"]},
	)


@publish_group.command("confirm")
@click.argument("publication_id")
@click.option("--digest", required=True, type=str, help="prepare 返回的 64 位确认摘要")
@click.option("--yes", is_flag=True, help="操作者已核对快照并明确批准发布")
@click.option("--dry-run", is_flag=True, help="只预览确认目标，不重新读取平台、不提交")
@click.pass_context
@handle_auth_errors("recruiter-jobs-publish-confirm")
def confirm_cmd(ctx: click.Context, publication_id: str, digest: str, yes: bool, dry_run: bool) -> None:
	"""对已 prepare 的发布单执行单次提交。"""
	command = "recruiter-jobs-publish-confirm"
	if not require_compliance_allowed(ctx, command):
		return
	if blocked_by_recruiter_stop(
		ctx,
		command,
		action="本次不会提交职位发布",
		operator_note="停止开关打开时不要提交职位发布",
		details={"publication_id": publication_id},
	):
		return
	if dry_run:
		handle_output(
			ctx,
			command,
			{"publication_id": publication_id, "digest": digest, "dry_run": True, "submitted": False},
			render=lambda d: render_action_result(d, title="hr jobs publish confirm", next_steps=[]),
			hints={"operator_actions": ["dry-run 未访问平台；确认快照无误后需去掉 --dry-run 并加 --yes"]},
		)
		return
	if not yes:
		recoverable, recovery_action = error_contract_for_code("CONFIRMATION_REQUIRED")
		handle_error_output(
			ctx,
			command,
			code="CONFIRMATION_REQUIRED",
			message="尚未获得操作者对本次职位发布的明确批准",
			recoverable=recoverable,
			recovery_action=recovery_action,
			details={"publication_id": publication_id},
		)
		return
	data_dir = ctx.obj["data_dir"]
	logger = ctx.obj["logger"]
	auth = AuthManager(data_dir, logger=logger, platform=ctx.obj.get("platform", "zhipin"))
	with get_recruiter_platform_instance(ctx, auth) as platform:
		workflow = JobPublicationWorkflow(platform=platform, auth=auth, data_dir=data_dir)
		try:
			data = workflow.confirm(publication_id, digest)
		except JobPublicationPlatformError as exc:
			_handle_platform_exception(ctx, command, platform, exc)
			return
		except JobPublicationWriteUnknown as exc:
			recoverable, _ = error_contract_for_code("ACTION_UNCONFIRMED")
			status_cmd = hint_command(ctx, f"hr jobs publish status {publication_id}")
			list_cmd = hint_command(ctx, "hr jobs list")
			handle_error_output(
				ctx,
				command,
				code="ACTION_UNCONFIRMED",
				message="职位发布结果未确认；请求可能已经生效，请先核对，勿直接重试",
				recoverable=recoverable,
				recovery_action=f"动作可能已生效：先用 {status_cmd} 查看本地记录，并用 {list_cmd} 核对平台职位；不要自动重试",
				details={
					"publication_id": publication_id,
					"outcome_unknown": True,
					"replay_safe": False,
					"state": (exc.record or {}).get("state"),
				},
				hints={
					"next_actions": [status_cmd, list_cmd],
					"operator_actions": ["先在 BOSS 直聘职位管理中核对本次发布结果；不要直接重复 confirm"],
				},
			)
			return
		except JobPublicationError as exc:
			_emit_service_error(ctx, command, exc)
			return
	status_cmd = hint_command(ctx, f"hr jobs publish status {publication_id}")
	list_cmd = hint_command(ctx, "hr jobs list")
	if data.get("state") == "submitted":
		next_actions = [status_cmd, list_cmd]
		operator_actions = ["发布已返回 jobId；请在 BOSS 职位管理中核对审核状态"]
	elif data.get("state") == "cancelled":
		next_actions = [status_cmd]
		operator_actions = ["本地确认已取消，未提交"]
	else:
		next_actions = [status_cmd, list_cmd]
		operator_actions = [str(data.get("reason") or "发布结果需要人工核对")]
	handle_output(
		ctx,
		command,
		data,
		render=lambda d: render_action_result(d, title="hr jobs publish confirm", next_steps=next_actions),
		hints={"next_actions": next_actions, "operator_actions": operator_actions},
	)


@publish_group.command("status")
@click.argument("publication_id")
@click.pass_context
def status_cmd(ctx: click.Context, publication_id: str) -> None:
	"""查看本地发布单状态；不访问平台。"""
	command = "recruiter-jobs-publish-status"
	workflow = JobPublicationWorkflow(platform=None, auth=None, data_dir=ctx.obj["data_dir"])
	try:
		data = workflow.status(publication_id)
	except JobPublicationError as exc:
		_emit_service_error(ctx, command, exc)
		return
	handle_output(
		ctx,
		command,
		data,
		render=lambda d: render_action_result(d, title="hr jobs publish status", next_steps=[]),
	)


@publish_group.command("cancel")
@click.argument("publication_id")
@click.pass_context
def cancel_cmd(ctx: click.Context, publication_id: str) -> None:
	"""取消本地待确认发布单；不访问平台、不会撤销已提交职位。"""
	command = "recruiter-jobs-publish-cancel"
	workflow = JobPublicationWorkflow(platform=None, auth=None, data_dir=ctx.obj["data_dir"])
	try:
		data = workflow.cancel(publication_id)
	except JobPublicationError as exc:
		_emit_service_error(ctx, command, exc)
		return
	handle_output(
		ctx,
		command,
		data,
		render=lambda d: render_action_result(d, title="hr jobs publish cancel", next_steps=[]),
	)
