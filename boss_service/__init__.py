"""Standalone BOSS execution rules. No browser starts on import."""

from .protocol import AgentError
from .session import DesktopSession, Purpose

__all__ = ["AgentError", "DesktopSession", "Purpose"]
