"""招聘者 — 当前登录态是否在招聘者侧。"""
from typing import Any

import click

from boss_agent_cli.auth.manager import AuthManager
from boss_agent_cli.commands._platform import get_platform_instance
from boss_agent_cli.commands.recruiter._hints import hint_command
from boss_agent_cli.commands.recruiter._render import render_identity
from boss_agent_cli.display import (
	handle_auth_errors,
	handle_output,
	handle_platform_error_output,
)
from boss_agent_cli.services.recruiter_identity import interpret_recruiter_identity, recruiter_binding


@click.command("whoami")
@click.option(
	"--binding", is_flag=True, default=False,
	help="招聘者侧就绪时附上不泄漏凭据的稳定招聘者/公司绑定标识，供渠道连接自动绑定使用",
)
@click.pass_context
@handle_auth_errors("recruiter-whoami")
def whoami_cmd(ctx: click.Context, binding: bool) -> None:
	"""查看当前登录态是否处于招聘者侧，不切换身份"""
	data_dir = ctx.obj["data_dir"]
	logger = ctx.obj["logger"]

	auth = AuthManager(data_dir, logger=logger, platform=ctx.obj.get("platform", "zhipin"))
	with get_platform_instance(ctx, auth) as platform:
		result = platform.user_info()
		if not platform.is_success(result):
			handle_platform_error_output(
				ctx,
				"recruiter-whoami",
				platform,
				result,
				fallback_message="招聘者身份获取失败",
			)
			return
		payload = platform.unwrap_data(result)
		record = interpret_recruiter_identity(payload)
		if binding and record["ready"] is True:
			identity_binding = recruiter_binding(payload if isinstance(payload, dict) else None)
			if identity_binding is not None:
				record["binding"] = identity_binding
		hints = _hints(ctx, record, include_binding=binding)
		handle_output(
			ctx,
			"recruiter-whoami",
			record,
			render=lambda d: render_identity(d, title="hr whoami", next_steps=hints.get("next_actions", [])),
			hints=hints,
		)


def _hints(ctx: click.Context, record: dict[str, Any], *, include_binding: bool = False) -> dict[str, list[str]]:
	if record["ready"] is True:
		hints: dict[str, list[str]] = {
			"next_actions": [
				hint_command(ctx, "hr chat"),
				hint_command(ctx, "hr jobs list"),
			],
		}
		if include_binding and "binding" not in record:
			hints["operator_actions"] = ["BOSS 未返回可核验的招聘者或公司标识，本次不能自动建立渠道绑定"]
		return hints
	retry = hint_command(ctx, "hr whoami")
	if record["side"] == "candidate" and record["double_identity"] is True:
		return {
			"next_actions": [retry],
			"operator_actions": [
				f"当前登录态在求职者侧。到 BOSS 直聘官方页面切换到「我要招聘」，再执行 {retry}",
			],
		}
	if record["side"] == "candidate":
		return {
			"operator_actions": [
				"当前登录态在求职者侧。先在官方页面确认这个账号能否进入招聘者工作台，再执行 hr 命令",
			],
		}
	return {
		"operator_actions": [
			f"getUserInfo 的 identity 不是 0 或 1。先打开招聘者工作台，再执行 {retry}",
		],
	}
