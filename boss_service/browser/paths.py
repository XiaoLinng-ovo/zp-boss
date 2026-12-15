"""Shared account storage root; the browser runtime lives in cdp_runner."""
from __future__ import annotations

import os
from pathlib import Path

from ..profile import _is_reparse_point
from ..protocol import AgentError


def local_data_root():
    configured = os.environ.get('BOSS_LOCAL_DATA_ROOT')
    root = (Path(configured) if configured else
            Path(os.environ['LOCALAPPDATA']) / 'SmartRecruit-Boss-Standalone' / 'SmartRecruit-Boss')
    if not root.is_absolute():
        raise AgentError('BOSS_PROFILE_PATH_INVALID')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if _is_reparse_point(root) or not root.is_dir():
        raise AgentError('BOSS_PROFILE_PATH_INVALID')
    return root.resolve()