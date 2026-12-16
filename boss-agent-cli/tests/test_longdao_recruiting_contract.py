"""Compatibility contract used by longdao-zp's BOSS CLI channel adapter."""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from click.testing import CliRunner

from boss_agent_cli.api.recruiter_resume import save_resume
from boss_agent_cli.auth.manager import AuthManager
from boss_agent_cli.main import cli


def _platform(factory):
	platform = factory.return_value.__enter__.return_value
	platform.is_success.return_value = True
	platform.unwrap_data.side_effect = lambda response: response.get("zpData", {})
	return platform


def test_isolated_browser_login_uses_only_browser_path(tmp_path: Path):
	with patch("boss_agent_cli.commands.login.AuthManager") as auth_cls:
		auth_cls.return_value.login.return_value = {"cookies": {}, "stoken": "s", "_method": "扫码登录"}
		result = CliRunner().invoke(
			cli,
			["--json", "--data-dir", str(tmp_path), "login", "--isolated-browser", "--timeout", "180"],
		)
	assert result.exit_code == 0, result.output
	assert json.loads(result.output)["data"]["message"] == "登录成功（扫码登录）"
	auth_cls.return_value.login.assert_called_once_with(
		timeout=180,
		cookie_source=None,
		cdp_url=None,
		force_cdp=False,
		force_relogin=False,
		ignore_risk_lock=False,
		keep_open_on_risk=0,
		isolated_browser=True,
	)


def test_isolated_browser_login_rejects_shared_session_options(tmp_path: Path):
	with patch("boss_agent_cli.commands.login.AuthManager") as auth_cls:
		result = CliRunner().invoke(
			cli,
			["--json", "--data-dir", str(tmp_path), "login", "--isolated-browser", "--force"],
		)
	payload = json.loads(result.output)
	assert payload["error"]["code"] == "INVALID_PARAM"
	assert "--isolated-browser" in payload["error"]["message"]
	auth_cls.return_value.login.assert_not_called()


def test_whoami_binding_is_stable_and_does_not_echo_platform_ids():
	payload = {
		"identity": 1,
		"doubleIdentity": True,
		"recruit": False,
		"userId": 123456789,
		"encryptUserId": "encrypted-recruiter-marker",
		"encryptComId": "encrypted-company-marker",
		"brandName": "龙道测试公司",
		"showName": "招聘者甲",
	}
	with (
		patch("boss_agent_cli.commands.recruiter.whoami.AuthManager"),
		patch("boss_agent_cli.commands.recruiter.whoami.get_platform_instance") as factory,
	):
		platform = _platform(factory)
		platform.user_info.return_value = {"code": 0, "zpData": payload}
		first = CliRunner().invoke(cli, ["--json", "hr", "whoami", "--binding"])
		second = CliRunner().invoke(cli, ["--json", "hr", "whoami", "--binding"])
		payload.pop("encryptComId")
		platform.user_info.return_value = {"code": 0, "zpData": payload}
		missing = CliRunner().invoke(cli, ["--json", "hr", "whoami", "--binding"])
	first_data = json.loads(first.output)["data"]
	second_data = json.loads(second.output)["data"]
	binding = first_data["binding"]
	assert binding == second_data["binding"]
	assert re.fullmatch(r"r_[0-9a-f]{32}", binding["recruiterId"])
	assert re.fullmatch(r"c_[0-9a-f]{32}", binding["companyId"])
	assert binding["recruiterName"] == "招聘者甲"
	assert binding["companyName"] == "龙道测试公司"
	assert "encrypted-recruiter-marker" not in first.output
	assert "encrypted-company-marker" not in first.output
	assert "binding" not in json.loads(missing.output)["data"]


def test_download_resume_output_dir_writes_detected_filename(tmp_path: Path):
	result = save_resume(httpx.Response(200, content=b"%PDF-1.7 fixture"), output_dir=tmp_path)
	assert result["format"] == "pdf"
	assert result["bytes"] == len(b"%PDF-1.7 fixture")
	assert Path(result["path"]).name == "resume.pdf"
	assert Path(result["path"]).read_bytes() == b"%PDF-1.7 fixture"


def test_download_resume_cli_accepts_output_dir(tmp_path: Path):
	outdir = tmp_path / "managed"
	outdir.mkdir()
	with (
		patch("boss_agent_cli.commands.recruiter.download_resume.AuthManager"),
		patch("boss_agent_cli.commands.recruiter.download_resume.get_recruiter_platform_instance") as factory,
	):
		platform = _platform(factory)
		platform.download_resume_by_friend.return_value = {
			"code": 0,
			"zpData": {"path": str(outdir / "resume.pdf"), "bytes": 12, "format": "pdf"},
		}
		result = CliRunner().invoke(
			cli,
			[
				"--json", "--data-dir", str(tmp_path), "hr", "download-resume", "123",
				"--message-id", "456", "--output-dir", str(outdir),
			],
		)
	assert result.exit_code == 0, result.output
	payload = json.loads(result.output)
	assert payload["data"]["downloaded"] is True
	assert payload["data"]["path"] == str(outdir / "resume.pdf")
	platform.download_resume_by_friend.assert_called_once_with(123, 456, output_dir=outdir.resolve())


def test_resume_conversation_id_reads_friend_detail_before_geek(tmp_path: Path):
	with (
		patch("boss_agent_cli.commands.recruiter.resume.AuthManager"),
		patch("boss_agent_cli.commands.recruiter.resume.get_recruiter_platform_instance") as factory,
	):
		platform = _platform(factory)
		platform.friend_detail.return_value = {
			"code": 0,
			"zpData": {"friendList": [{"uid": 123, "friendSource": 0, "encryptUid": "geek-enc", "securityId": "sec-1"}]},
		}
		platform.view_geek.return_value = {
			"code": 0,
			"zpData": {"geekDetailInfo": {"geekBaseInfo": {"name": "张三", "degreeCategory": "本科"}}},
		}
		result = CliRunner().invoke(
			cli,
			[
				"--json", "--data-dir", str(tmp_path), "hr", "resume",
				"--job-id", "job-1", "--conversation-id", "123",
			],
		)
	assert result.exit_code == 0, result.output
	payload = json.loads(result.output)
	assert payload["command"] == "hr.resume.show"
	assert payload["data"]["basic"]["name"] == "张三"
	platform.friend_detail.assert_called_once_with([123], retry=False)
	platform.view_geek.assert_called_once_with("geek-enc", "job-1", security_id="sec-1")


def test_auth_manager_isolated_browser_skips_local_extraction_and_cdp(tmp_path: Path):
	manager = AuthManager(tmp_path)
	manager._store = MagicMock()
	token = {"cookies": {"wt2": "x"}, "stoken": "s", "user_agent": "ua"}
	with (
		patch("boss_agent_cli.auth.manager.login_via_browser", return_value=token) as browser,
		patch("boss_agent_cli.auth.manager.extract_cookies") as extract,
		patch("boss_agent_cli.auth.manager.probe_cdp") as probe,
	):
		result = manager.login(isolated_browser=True, timeout=180)
	assert result == {**token, "_method": "扫码登录"}
	browser.assert_called_once_with(timeout=180, platform="zhipin", keep_open_on_risk=0)
	extract.assert_not_called()
	probe.assert_not_called()
	manager._store.save.assert_called_once_with(token)
