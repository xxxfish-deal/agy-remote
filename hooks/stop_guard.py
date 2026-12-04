#!/usr/bin/env python3
"""Antigravity lifecycle hook: mobile remote emergency stop for AGY Remote.

Registered on PreInvocation, PostInvocation, and Stop (never PreToolUse, so tool
permission prompts are completely untouched). When no stop flag exists for the
current conversationId, exits immediately with `{}` in a single stat().
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
APP_DATA_DIR = Path(
    os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    or (Path.home() / ".gemini" / "antigravity")
)
def _resolve_sidecar_id() -> str:
    for i, arg in enumerate(sys.argv[1:], 1):
        if arg == "--sidecar-id" and i + 1 < len(sys.argv):
            val = sys.argv[i + 1].strip()
            if val:
                return val
        elif arg.startswith("--sidecar-id="):
            val = arg.split("=", 1)[1].strip()
            if val:
                return val
    return os.environ.get("BOARD_SIDECAR_ID", "agy-remote").strip() or "agy-remote"


SIDECAR_ID = _resolve_sidecar_id()
STOP_FLAGS_DIR = APP_DATA_DIR / "sidecar_data" / SIDECAR_ID / "data" / "stop_flags"
DEFAULT_MESSAGE = "已由手机远程急停（AGY Remote）"


def _configure_utf8_stdio() -> None:
    """在 Windows cmd/PowerShell 环境下强制标准输入输出使用 UTF-8，避免中文急停提示触发 GBK 编码错误。"""
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()


def main() -> int:
    _configure_utf8_stdio()
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        _emit({})
        return 0

    cid = str(payload.get("conversationId") or "").strip()
    if not cid or not UUID_RE.match(cid):
        _emit({})
        return 0

    flag_path = STOP_FLAGS_DIR / f"{cid}.json"
    if not flag_path.is_file():
        _emit({})
        return 0

    event = str(payload.get("hookEventName") or "").strip()
    if event == "Stop":
        try:
            flag_path.unlink(missing_ok=True)
        except OSError:
            pass
        _emit({})
        return 0

    if event not in ("PreInvocation", "PostInvocation"):
        _emit({})
        return 0

    try:
        data = json.loads(flag_path.read_text(encoding="utf-8"))
    except Exception:
        data = {}

    now = time.time()
    expires_at = float(data.get("expires_at") or 0.0)
    try:
        flag_path.unlink(missing_ok=True)
    except OSError:
        pass

    if expires_at and now > expires_at:
        _emit({})
        return 0

    user_msg = str(data.get("message") or "").strip() or DEFAULT_MESSAGE
    _emit(
        {
            "injectSteps": [
                {
                    "errorMessage": {
                        "userMessage": user_msg,
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
