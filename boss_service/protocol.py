import math
import re
from uuid import UUID

WIDTH, HEIGHT = 1280, 800
MAX_MESSAGE = 16 * 1024


class AgentError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def exact(value, names):
    if not isinstance(value, dict) or set(value) != set(names):
        raise AgentError("DESKTOP_INPUT_INVALID")


def integer(value, minimum=1):
    if type(value) is not int or value < minimum or value > 2**53 - 1:
        raise AgentError("DESKTOP_INPUT_INVALID")
    return value


def uuid_string(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError()
    except (ValueError, AttributeError):
        raise AgentError("DESKTOP_INPUT_INVALID") from None
    return value


def binding(value):
    exact(value, ("organizationId", "ownerUserId", "connectionId", "provider", "sessionId", "generation"))
    for key in ("organizationId", "ownerUserId", "connectionId", "sessionId"):
        uuid_string(value[key])
    if value["provider"] != "boss":
        raise AgentError("DESKTOP_INPUT_INVALID")
    integer(value["generation"])
    return dict(value)


def point(value):
    exact(value, ("x", "y"))
    for key, maximum in (("x", WIDTH), ("y", HEIGHT)):
        coordinate = value[key]
        if type(coordinate) not in (int, float) or not 0 <= coordinate < maximum or not math.isfinite(coordinate):
            raise AgentError("DESKTOP_INPUT_INVALID")
    return {"x": int(value["x"]), "y": int(value["y"])}


def action(value):
    if not isinstance(value, dict):
        raise AgentError("DESKTOP_INPUT_INVALID")
    kind = value.get("kind")
    if kind == "login_mode":
        exact(value, ("kind", "mode"))
        if value["mode"] not in ("qr", "sms"):
            raise AgentError("DESKTOP_INPUT_INVALID")
        return dict(value)
    if kind == "verify_login":
        exact(value, ("kind",))
        return dict(value)
    if kind == "sms_request":
        exact(value, ("kind", "phone", "acceptPolicy"))
        if not isinstance(value["phone"], str) or not re.fullmatch(r"1[3-9][0-9]{9}", value["phone"]) or value["acceptPolicy"] is not True:
            raise AgentError("DESKTOP_INPUT_INVALID")
        return dict(value)
    if kind == "sms_login":
        exact(value, ("kind", "code"))
        if not isinstance(value["code"], str) or not re.fullmatch(r"[0-9]{6}", value["code"]):
            raise AgentError("DESKTOP_INPUT_INVALID")
        return dict(value)
    if kind == "refresh":
        exact(value, ("kind",))
        return dict(value)
    if kind == "click":
        exact(value, ("kind", "x", "y"))
        return {"kind": kind, **point({"x": value["x"], "y": value["y"]})}
    if kind == "drag":
        exact(value, ("kind", "points"))
        points = value["points"]
        if not isinstance(points, list) or not 2 <= len(points) <= 80:
            raise AgentError("DESKTOP_INPUT_INVALID")
        return {"kind": kind, "points": [point(p) for p in points]}
    if kind == "pointer":
        exact(value, ("kind", "phase", "x", "y"))
        if value["phase"] not in ("down", "move", "up", "cancel"):
            raise AgentError("DESKTOP_INPUT_INVALID")
        return {"kind": kind, "phase": value["phase"], **point({"x": value["x"], "y": value["y"]})}
    if kind == "key":
        exact(value, ("kind", "key"))
        if value["key"] not in ("Tab", "Enter", "Backspace", "Escape"):
            raise AgentError("DESKTOP_INPUT_INVALID")
        return dict(value)
    if kind == "text":
        exact(value, ("kind", "text"))
        text = value["text"]
        # P0 has no clipboard/IME bridge. Unicode input must not silently corrupt.
        if not isinstance(text, str) or not 1 <= len(text) <= 256 or any(not 32 <= ord(c) <= 126 for c in text):
            raise AgentError("DESKTOP_TEXT_UNSUPPORTED")
        return dict(value)
    raise AgentError("DESKTOP_ACTION_UNSUPPORTED")
