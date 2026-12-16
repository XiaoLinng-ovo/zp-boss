"""把 getUserInfo 的身份字段收成招聘者就绪判断。

2026-10-23 在已登录的招聘者沟通页 ``m.zhipin.com/web/chat/index`` 上读到：
``identity`` 为 1，``doubleIdentity`` 为 true，``recruit`` 为 false，页面导航是职位管理、
推荐牛人、沟通、牛人管理和招聘数据。因此 ``recruit`` 只是账号资料字段，不能当作
当前是否停在招聘者工作台。``identity`` 为 1 才表示这次登录态在招聘者侧。
``identity`` 为 0 视为同一字段的另一侧（求职者）。其他取值保持未知，不猜测。
"""

from __future__ import annotations

import hashlib
from typing import Any


def interpret_recruiter_identity(zp_data: dict[str, Any] | None) -> dict[str, Any]:
	"""Return a recruiter-readiness record. Does not include profile PII."""
	payload = zp_data if isinstance(zp_data, dict) else {}
	identity = _identity_side(payload.get("identity"))
	if identity == 1:
		side = "recruiter"
	elif identity == 0:
		side = "candidate"
	else:
		side = "unknown"
	return {
		"identity": identity,
		"side": side,
		"double_identity": _optional_bool(payload.get("doubleIdentity")),
		"profile_recruit": _optional_bool(payload.get("recruit")),
		"ready": side == "recruiter",
		"basis": "user_info.identity",
	}


def recruiter_binding(zp_data: dict[str, Any] | None) -> dict[str, str] | None:
	"""Return an opaque, stable recruiter/company binding for a recruiter session.

	The raw platform ids never leave this function. Callers only receive SHA-256
	derived identifiers plus the displayed names, so persisted bindings cannot
	leak account ids or be confused with nickname-only matches.
	"""
	payload = zp_data if isinstance(zp_data, dict) else {}
	if _identity_side(payload.get("identity")) != 1:
		return None
	recruiter_source = _stable_identifier(payload.get("userId")) or _stable_identifier(payload.get("encryptUserId"))
	company_source = (
		_stable_identifier(payload.get("encryptComId"))
		or _stable_identifier(payload.get("companyId"))
		or _stable_identifier(payload.get("encryptBrandId"))
	)
	recruiter_name = _display_label(payload.get("showName")) or _display_label(payload.get("name"))
	company_name = _display_label(payload.get("brandName")) or _display_label(payload.get("companyName"))
	if not recruiter_source or not company_source or not recruiter_name or not company_name:
		return None
	def digest(value: str) -> str:
		return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]
	return {
		"recruiterId": f"r_{digest('recruiter:' + recruiter_source)}",
		"companyId": f"c_{digest('company:' + company_source)}",
		"recruiterName": recruiter_name,
		"companyName": company_name,
	}


def _stable_identifier(value: Any) -> str | None:
	if isinstance(value, bool):
		return None
	if isinstance(value, int):
		return str(value) if value > 0 else None
	if isinstance(value, str):
		text = value.strip()
		if text and text != "0" and len(text) <= 512 and not any(ord(char) < 32 or ord(char) == 127 for char in text):
			return text
	return None


def _display_label(value: Any) -> str | None:
	if not isinstance(value, str):
		return None
	text = value.strip()
	if not text or len(text) > 140 or any(ord(char) < 32 or ord(char) == 127 for char in text):
		return None
	return text


def _identity_side(value: Any) -> int | None:
	if isinstance(value, bool):
		return None
	if isinstance(value, int) and value in (0, 1):
		return value
	if isinstance(value, str) and value in {"0", "1"}:
		return int(value)
	return None


def _optional_bool(value: Any) -> bool | None:
	if isinstance(value, bool):
		return value
	if isinstance(value, int) and value in (0, 1):
		return bool(value)
	if isinstance(value, str) and value in {"0", "1", "true", "false"}:
		return value in {"1", "true"}
	return None
