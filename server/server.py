#!/usr/bin/env python3
"""AGY Remote — Antigravity Official Sidecar Mobile & Web Dashboard.

Binds to your private overlay/LAN address (e.g. EasyTier / Tailscale / ZeroTier /
WireGuard), reads desktop Antigravity state in read-only mode, streams live
updates over SSE, and dispatches user actions exclusively through official
Sidecar interfaces (`agentapi` and `product.v1.ConversationService`).
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Paths & Runtime Configuration
# ---------------------------------------------------------------------------

SERVER_VERSION = "1.1.0"
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from cli_backend import (  # noqa: E402
    CliBackend,
    extract_workspace_path_from_project_json,
    resolve_project_cwd,
    resolve_send_backend,
)

WEB_DIR = BASE_DIR / "web"
HOME_DIR = Path.home()
GEMINI_DIR = HOME_DIR / ".gemini"
APP_DATA_DIR = Path(
    os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or (GEMINI_DIR / "antigravity")
)
CLI_DATA_DIR = Path(
    os.environ.get("ANTIGRAVITY_CLI_DATA_DIR") or (GEMINI_DIR / "antigravity-cli")
)
CONFIG_DIR = GEMINI_DIR / "config"
PROJECTS_DIR = CONFIG_DIR / "projects"
HOOKS_CONFIG_PATH = CONFIG_DIR / "hooks.json"
DB_PATH = APP_DATA_DIR / "conversation_summaries.db"
BRAIN_DIR = APP_DATA_DIR / "brain"
CLI_DB_PATH = CLI_DATA_DIR / "conversation_summaries.db"
CLI_BRAIN_DIR = CLI_DATA_DIR / "brain"
SEND_BACKEND_MODE = os.environ.get("BOARD_SEND_BACKEND", "auto").strip().lower() or "auto"
CLI_CUSTOM_BIN = os.environ.get("BOARD_CLI_BIN", "").strip()
CLI_EXEC_MODE = os.environ.get("BOARD_CLI_MODE", "").strip()
SIDECAR_ID = os.environ.get("BOARD_SIDECAR_ID", "agy-remote").strip() or "agy-remote"
DATA_DIR = APP_DATA_DIR / "sidecar_data" / SIDECAR_ID / "data"
READ_STATE_PATH = DATA_DIR / "read_state.json"
NOTIFY_CONFIG_PATH = DATA_DIR / "notify_config.json"
UPLOADS_DIR = DATA_DIR / "uploads"
STOP_FLAGS_DIR = DATA_DIR / "stop_flags"
STOP_FLAG_TTL_SEC = 180.0
MAX_UPLOAD_BYTES = 25 * 1024 * 1024

BIND_HOST = os.environ.get("BOARD_BIND_HOST", "127.0.0.1").strip()
BIND_PORT = int(os.environ.get("BOARD_PORT", "4090"))
ALLOW_ALL_INTERFACES = os.environ.get(
    "BOARD_ALLOW_ALL_INTERFACES", ""
).strip().lower() in ("1", "true", "yes")
ACCESS_TOKEN = os.environ.get("BOARD_ACCESS_TOKEN", "").strip()
AUTH_COOKIE_NAME = "agy_remote_token"
AUTH_COOKIE_MAX_AGE = 30 * 24 * 3600
EXTRA_IGNORE_PATTERNS = [
    p.strip().lower()
    for p in os.environ.get("BOARD_IGNORE_SYSTEM_PATTERNS", "").split(",")
    if p.strip()
]
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff ]+\.md$")
SAFE_UPLOAD_NAME_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]{1,140}$")
INLINE_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"}
IMAGE_EXTS = INLINE_IMAGE_EXTS | {".heic", ".heif", ".tif", ".tiff"}
MIME_EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
    "text/csv": ".csv",
    "application/zip": ".zip",
}
ATTACH_BLOCK_HEADER = "[附件列表（已保存至桌面端本机，可直接用 read_file 查看图片/文档）]"

# Lightweight in-memory caches (stale-while-revalidate per cache_key)
LS_CACHE_TTL = 15.0
_CONV_LIST_CACHE: dict[str, dict[str, Any]] = {
    "active": {"ts": 0.0, "by_id": {}, "refreshing": False},
    "archived": {"ts": 0.0, "by_id": {}, "refreshing": False},
}
_CONV_CACHE_LOCK = threading.Lock()
_READ_STATE_LOCK = threading.Lock()
_READ_STATE_CACHE: dict[str, Any] | None = None
_BOARD_STATE_VERSION = 0
_RECENT_SENT_LOCK = threading.Lock()
_RECENT_SENT: dict[str, dict[str, Any]] = {}
RECENT_SENT_GRACE_SEC = 18.0
_TRANSCRIPT_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_ACTIVITY_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}
_HANDOFF_LOCK = threading.Lock()
_HANDOFF_JOBS: dict[str, dict[str, Any]] = {}
_HANDOFF_BY_SOURCE: dict[str, str] = {}
_HANDOFF_SUPPRESSED_SOURCES: dict[str, dict[str, Any]] = {}
_HANDOFF_STANDBY_TARGETS: dict[str, float] = {}
HANDOFF_TRIGGER_PREFIX = "[手机远程-一键接力]"
HANDOFF_BEGIN_MARK = "<<<HANDOFF_BEGIN>>>"
HANDOFF_END_MARK = "<<<HANDOFF_END>>>"
HANDOFF_STANDBY_INSTRUCTION = (
    "请先完整吸收上述交接上下文，简明确认已接力就绪（暂不修改文件或执行命令），"
    "列出你理解的当前状态与下一步建议，等待我继续下达指令。"
)

# Low-overhead state watcher & notification ring buffer (Channel A foundation)
WATCHER_INTERVAL_SEC = 2.5
AUTO_WATCH_TTL_SEC = 24 * 3600.0
DEFAULT_NOTIFY_CONFIG: dict[str, Any] = {
    "enabled": True,
    "scope": "all",  # "all" | "watched"
    "notify_turn_done": True,
    "notify_waiting_input": True,
    "notify_turn_error": True,
    "notify_context_high": False,
    "context_threshold": 0.80,
    "dnd_enabled": False,
    "dnd_start": "23:00",
    "dnd_end": "08:00",
    "watched_cids": [],
}
_NOTIFY_LOCK = threading.Lock()
_NOTIFY_COND = threading.Condition(_NOTIFY_LOCK)
_NOTIFY_CONFIG_CACHE: dict[str, Any] | None = None
_NOTIFY_EVENTS: deque[dict[str, Any]] = deque(maxlen=200)
_NOTIFY_NEXT_ID = 1
_WATCH_SUMMARY: dict[str, Any] = {
    "running_count": 0,
    "waiting_count": 0,
    "running_ids": [],
    "waiting_ids": [],
    "updated_at": 0.0,
}
_AUTO_WATCHED: dict[str, float] = {}
_WATCHER_WAKE = threading.Event()
_WATCHER_STARTED = False
_WATCHER_STATS: dict[str, Any] = {
    "ticks": 0,
    "scans": 0,
    "last_scan_ms": 0.0,
    "last_tick_at": 0.0,
}


def _bump_board_state_version() -> None:
    global _BOARD_STATE_VERSION
    _BOARD_STATE_VERSION += 1


def _brain_dir_for(cid: str) -> Path:
    """定位指定会话的 brain 目录，兼容桌面端 (~/.gemini/antigravity/brain) 与 CLI (~/.gemini/antigravity-cli/brain)。"""
    desktop_dir = BRAIN_DIR / cid
    cli_dir = CLI_BRAIN_DIR / cid
    cli_exists = cli_dir.is_dir()
    desktop_exists = desktop_dir.is_dir()
    if cli_exists and not desktop_exists:
        return cli_dir
    if desktop_exists and not cli_exists:
        return desktop_dir
    if cli_exists and desktop_exists:
        cli_tp = cli_dir / ".system_generated" / "logs" / "transcript.jsonl"
        desk_tp = desktop_dir / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            cli_mt = cli_tp.stat().st_mtime_ns if cli_tp.is_file() else 0
            desk_mt = desk_tp.stat().st_mtime_ns if desk_tp.is_file() else 0
            return cli_dir if cli_mt >= desk_mt else desktop_dir
        except OSError:
            return cli_dir
    return desktop_dir


def _compact_single_line(text: str, limit: int = 90) -> str:
    if not text:
        return ""
    s = re.sub(r"```[\s\S]*?```", " [代码] ", text)
    s = re.sub(r"[#>*`_\[\]]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        return s[: max(1, limit - 1)].rstrip() + "…"
    return s


def _parse_ask_questions_raw(raw_val: Any) -> list[dict[str, Any]]:
    data: Any = raw_val
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return []
        try:
            data = json.loads(s)
        except Exception:
            return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for q in data:
        if not isinstance(q, dict):
            continue
        qtext = str(q.get("question") or "").strip()
        opts_raw = q.get("options") or []
        opts: list[str] = []
        if isinstance(opts_raw, list):
            for o in opts_raw:
                os_val = str(o or "").strip()
                if os_val:
                    opts.append(os_val)
        if not qtext and not opts:
            continue
        out.append(
            {
                "question": qtext,
                "options": opts,
                "is_multi_select": bool(q.get("is_multi_select", False)),
            }
        )
    return out


def _extract_ask_answer(raw_generic: str) -> str:
    if not raw_generic:
        return ""
    kept: list[str] = []
    for ln in raw_generic.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("Created At:") or s.startswith("Completed At:"):
            continue
        kept.append(s)
    return "\n".join(kept).strip()


def _is_ignorable_system_msg(content: str) -> bool:
    low = (content or "").lower()
    if "reminder: work efficiently" in low:
        return True
    for pat in EXTRA_IGNORE_PATTERNS:
        if pat in low:
            return True
    return False


def _get_transcript_activity(cid: str) -> dict[str, Any]:
    """Read tail of transcript.jsonl (cached by mtime_ns+size) for accurate status, ask_question, tools & context."""
    empty = {
        "exists": False,
        "last_reply_at": "",
        "last_reply_ts": 0.0,
        "last_reply_step": 0,
        "last_event_at": "",
        "last_event_ts": 0.0,
        "last_step": 0,
        "last_tool": "",
        "last_summary": "",
        "last_error": "",
        "last_error_step": 0,
        "has_recent_error": False,
        "waiting_input": False,
        "pending_question_step": 0,
        "pending_question_preview": "",
        "context_tokens": 0,
        "context_limit": 0,
        "context_ratio": None,
        "model": "",
        "last_reply_is_handoff_summary": False,
        "last_turn_prompt_kind": "",
    }
    tp = _brain_dir_for(cid) / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        st = tp.stat()
    except OSError:
        return empty
    key = (st.st_mtime_ns, st.st_size)
    with _TRANSCRIPT_CACHE_LOCK:
        cached = _TRANSCRIPT_ACTIVITY_CACHE.get(cid)
        if cached and cached[0] == key[0] and cached[1] == key[1]:
            return cached[2]

    def _scan_tail(tail_bytes: int) -> dict[str, Any]:
        last_reply_at = ""
        last_reply_ts = 0.0
        last_reply_step = 0
        any_planner_at = ""
        any_planner_ts = 0.0
        any_planner_step = 0
        last_event_at = ""
        last_event_ts = 0.0
        last_step = 0
        last_tool = ""
        last_summary = ""
        fallback_thinking = ""
        last_error = ""
        last_error_step = 0
        has_recent_error = False
        seen_turn_after_error = False
        ask_resolution_seen = False
        waiting_input = False
        pending_question_step = 0
        pending_question_preview = ""
        context_tokens = 0
        context_limit = 0
        context_ratio: float | None = None
        seen_checkpoint_before_ctx = False
        last_model = ""
        last_reply_checked = False
        last_reply_is_handoff_summary = False
        last_turn_prompt_kind = ""

        if st.st_size > 0:
            with tp.open("rb") as f:
                seek_pos = max(0, st.st_size - tail_bytes)
                f.seek(seek_pos)
                lines = f.read().decode("utf-8", errors="replace").splitlines()
            if seek_pos > 0 and lines:
                lines = lines[1:]
            for ln in reversed(lines):
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                except Exception:
                    continue
                etype = str(obj.get("type") or "")
                step_i = int(obj.get("step_index") or 0)
                if step_i > last_step:
                    last_step = step_i
                ts_str = str(obj.get("created_at") or "").strip()
                ts_val = _parse_utc_ts(ts_str) if ts_str else 0.0
                if not last_event_at and ts_val > 0:
                    last_event_at = ts_str
                    last_event_ts = ts_val

                content_str = str(obj.get("content") or "")
                if etype == "SYSTEM_MESSAGE" and _is_ignorable_system_msg(content_str):
                    continue

                if etype == "ERROR_MESSAGE":
                    ask_resolution_seen = True
                    if not last_error and not seen_turn_after_error:
                        err_txt = str(obj.get("error") or content_str or "执行出错")
                        last_error = _compact_single_line(err_txt, 110)
                        last_error_step = step_i
                        has_recent_error = True
                elif etype == "CHECKPOINT":
                    ask_resolution_seen = True
                    if context_tokens == 0:
                        seen_checkpoint_before_ctx = True
                elif etype in ("GENERIC", "USER_INPUT"):
                    ask_resolution_seen = True
                    if etype == "USER_INPUT":
                        seen_turn_after_error = True
                        if not last_turn_prompt_kind:
                            if HANDOFF_TRIGGER_PREFIX in content_str:
                                last_turn_prompt_kind = "handoff_summary_trigger"
                            elif (
                                "以下是来自上一会话的上下文接力" in content_str
                                and HANDOFF_STANDBY_INSTRUCTION in content_str
                            ):
                                last_turn_prompt_kind = "handoff_standby_init"
                            else:
                                last_turn_prompt_kind = "normal"
                elif etype == "SYSTEM_MESSAGE":
                    if "[手机远程" in content_str:
                        ask_resolution_seen = True
                        seen_turn_after_error = True
                        if not last_turn_prompt_kind:
                            if HANDOFF_TRIGGER_PREFIX in content_str:
                                last_turn_prompt_kind = "handoff_summary_trigger"
                            else:
                                last_turn_prompt_kind = "normal"
                elif etype == "PLANNER_RESPONSE":
                    seen_turn_after_error = True
                    model_name = str(obj.get("model") or "")
                    if not last_model and model_name:
                        last_model = model_name
                    if not any_planner_at and ts_val > 0:
                        any_planner_at = ts_str
                        any_planner_ts = ts_val
                        any_planner_step = step_i
                    if context_tokens == 0 and not seen_checkpoint_before_ctx:
                        inp = int(obj.get("input_tokens") or 0)
                        cr = int(obj.get("cache_read_tokens") or 0)
                        if inp + cr > 0:
                            context_tokens = inp + cr
                            context_limit = _context_limit_for_model(model_name or last_model)
                            if context_limit > 0:
                                context_ratio = round(context_tokens / context_limit, 4)

                    tcalls = obj.get("tool_calls") or []
                    has_ask_q = False
                    if isinstance(tcalls, list) and tcalls:
                        if not last_tool:
                            for tc in reversed(tcalls):
                                if isinstance(tc, dict) and tc.get("name"):
                                    last_tool = str(tc.get("name") or "")
                                    break
                        for tc in tcalls:
                            if isinstance(tc, dict) and tc.get("name") == "ask_question":
                                has_ask_q = True
                                if not ask_resolution_seen:
                                    waiting_input = True
                                    pending_question_step = step_i
                                    parsed_qs = _parse_ask_questions_raw(
                                        (tc.get("args") or {}).get("questions")
                                    )
                                    if parsed_qs:
                                        pending_question_preview = _compact_single_line(
                                            parsed_qs[0].get("question") or "", 80
                                        )
                                    else:
                                        pending_question_preview = "等待确认选项"
                                    ask_resolution_seen = True
                                break
                    if not has_ask_q:
                        ask_resolution_seen = True

                    if content_str.strip():
                        if not last_reply_checked:
                            last_reply_checked = True
                            if HANDOFF_BEGIN_MARK in content_str or HANDOFF_END_MARK in content_str:
                                last_reply_is_handoff_summary = True
                        if not last_reply_at and ts_val > 0:
                            last_reply_at = ts_str
                            last_reply_ts = ts_val
                            last_reply_step = step_i
                        if not last_summary:
                            last_summary = _compact_single_line(content_str, 90)
                    elif not fallback_thinking:
                        thk = str(obj.get("thinking") or "").strip()
                        if thk:
                            fallback_thinking = "思考：" + _compact_single_line(thk, 80)

                if (
                    last_reply_at
                    and last_event_at
                    and ask_resolution_seen
                    and last_turn_prompt_kind
                    and (context_tokens > 0 or seen_checkpoint_before_ctx)
                ):
                    break

        return {
            "exists": True,
            "last_reply_at": last_reply_at or any_planner_at,
            "last_reply_ts": last_reply_ts or any_planner_ts,
            "last_reply_step": last_reply_step or any_planner_step,
            "last_event_at": last_event_at,
            "last_event_ts": last_event_ts,
            "last_step": last_step,
            "last_tool": last_tool,
            "last_summary": last_summary or fallback_thinking,
            "last_error": last_error,
            "last_error_step": last_error_step,
            "has_recent_error": has_recent_error,
            "waiting_input": waiting_input,
            "pending_question_step": pending_question_step,
            "pending_question_preview": pending_question_preview,
            "context_tokens": context_tokens,
            "context_limit": context_limit,
            "context_ratio": context_ratio,
            "model": last_model,
            "last_reply_is_handoff_summary": last_reply_is_handoff_summary,
            "last_turn_prompt_kind": last_turn_prompt_kind,
            "_has_visible_reply": bool(last_reply_at),
        }

    try:
        res = _scan_tail(131072)
        if not res["_has_visible_reply"] and st.st_size > 131072:
            res = _scan_tail(524288)
        res.pop("_has_visible_reply", None)
    except OSError:
        return empty

    with _TRANSCRIPT_CACHE_LOCK:
        if len(_TRANSCRIPT_ACTIVITY_CACHE) > 800:
            _TRANSCRIPT_ACTIVITY_CACHE.clear()
        _TRANSCRIPT_ACTIVITY_CACHE[cid] = (key[0], key[1], res)
    return res


def _record_recent_send(cid: str, act: dict[str, Any]) -> None:
    with _RECENT_SENT_LOCK:
        _RECENT_SENT[cid] = {
            "ts": time.time(),
            "reply_ts": float(act.get("last_reply_ts") or 0.0),
            "reply_step": int(act.get("last_reply_step") or 0),
        }
    _bump_board_state_version()


def _apply_recent_send_bridge(
    cid: str, eff_status: str, status_detail: str, act: dict[str, Any]
) -> tuple[str, str]:
    """Bridge SQLite's 1-10s lag flipping IDLE -> RUNNING right after agentapi send-message."""
    now = time.time()
    with _RECENT_SENT_LOCK:
        sent = _RECENT_SENT.get(cid)
        if not sent:
            return eff_status, status_detail
        if eff_status == "running" or eff_status == "cancelling":
            _RECENT_SENT.pop(cid, None)
            return eff_status, status_detail
        if now - sent["ts"] > RECENT_SENT_GRACE_SEC:
            _RECENT_SENT.pop(cid, None)
            return eff_status, status_detail
        cur_reply_ts = float(act.get("last_reply_ts") or 0.0)
        cur_reply_step = int(act.get("last_reply_step") or 0)
        if cur_reply_step > sent["reply_step"] or cur_reply_ts > max(sent["reply_ts"], sent["ts"]) + 0.5:
            _RECENT_SENT.pop(cid, None)
            return eff_status, status_detail
    return "running", "running"


def _parse_utc_ts(raw: str) -> float:
    s = (raw or "").strip()
    if not s or s.startswith("0001-"):
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _save_read_state_locked(state: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = READ_STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, READ_STATE_PATH)


def _load_read_state() -> dict[str, Any]:
    global _READ_STATE_CACHE
    with _READ_STATE_LOCK:
        if _READ_STATE_CACHE is not None:
            return {
                "baseline_ts": float(_READ_STATE_CACHE.get("baseline_ts", 0.0)),
                "seen": dict(_READ_STATE_CACHE.get("seen", {})),
                "forced_unread": set(_READ_STATE_CACHE.get("forced_unread", [])),
            }
        if READ_STATE_PATH.exists():
            try:
                raw = json.loads(READ_STATE_PATH.read_text(encoding="utf-8"))
                state = {
                    "baseline_ts": float(raw.get("baseline_ts") or time.time()),
                    "seen": raw.get("seen") if isinstance(raw.get("seen"), dict) else {},
                    "forced_unread": list(raw.get("forced_unread") or []),
                }
                _READ_STATE_CACHE = state
                return {
                    "baseline_ts": state["baseline_ts"],
                    "seen": dict(state["seen"]),
                    "forced_unread": set(state["forced_unread"]),
                }
            except Exception:
                pass
        state = {
            "baseline_ts": time.time(),
            "seen": {},
            "forced_unread": [],
        }
        try:
            _save_read_state_locked(state)
        except Exception as exc:
            log(f"Failed to init read_state.json: {exc}")
        _READ_STATE_CACHE = state
        return {
            "baseline_ts": state["baseline_ts"],
            "seen": {},
            "forced_unread": set(),
        }


def _is_conv_unread(
    cid: str,
    status: str,
    archived: bool,
    last_mod_str: str,
    step_count: int,
    rstate: dict[str, Any],
    activity: dict[str, Any] | None = None,
) -> bool:
    if status != "idle" or archived:
        return False
    if cid in rstate["forced_unread"]:
        return True
    baseline_ts = rstate["baseline_ts"]
    entry = rstate["seen"].get(cid)

    # Prefer transcript.jsonl last reply timestamp & step (immune to SQLite's 10-68s delayed summary flush)
    if activity and activity.get("last_reply_ts", 0.0) > 0:
        reply_ts = float(activity["last_reply_ts"])
        reply_step = int(activity.get("last_reply_step") or 0)
        if isinstance(entry, dict):
            seen_reply_ts = max(
                float(entry.get("reply_ts") or entry.get("ts") or 0.0),
                baseline_ts,
            )
            if "reply_step" in entry:
                seen_reply_step = int(entry.get("reply_step") or 0)
                return (reply_ts > seen_reply_ts + 0.5) or (
                    reply_step > seen_reply_step and reply_ts > baseline_ts
                )
            return reply_ts > seen_reply_ts + 0.5
        return reply_ts > baseline_ts

    mod_ts = _parse_utc_ts(last_mod_str)
    if mod_ts <= 0:
        return False
    if isinstance(entry, dict):
        seen_ts = max(float(entry.get("ts") or 0.0), baseline_ts)
        seen_step = int(entry.get("step") or 0)
        return (mod_ts > seen_ts + 0.5) or (step_count > seen_step and mod_ts > baseline_ts)
    return mod_ts > baseline_ts


def _mark_conversation_read(
    cid: str,
    last_mod_str: str,
    step_count: int,
    activity: dict[str, Any] | None = None,
) -> None:
    global _READ_STATE_CACHE
    _load_read_state()
    if activity is None:
        activity = _get_transcript_activity(cid)
    now = time.time()
    reply_ts = float(activity.get("last_reply_ts") or 0.0)
    reply_step = int(activity.get("last_reply_step") or 0)
    mod_ts = max(_parse_utc_ts(last_mod_str), reply_ts, now)
    eff_reply_ts = max(reply_ts, now)
    with _READ_STATE_LOCK:
        st = _READ_STATE_CACHE or {"baseline_ts": now, "seen": {}, "forced_unread": []}
        seen = st.setdefault("seen", {})
        prev = seen.get(cid) if isinstance(seen.get(cid), dict) else {}
        seen[cid] = {
            "ts": max(mod_ts, float(prev.get("ts") or 0.0)),
            "step": max(int(step_count or 0), int(prev.get("step") or 0)),
            "reply_ts": max(eff_reply_ts, float(prev.get("reply_ts") or 0.0)),
            "reply_step": max(reply_step, int(prev.get("reply_step") or 0)),
        }
        fu = [x for x in (st.get("forced_unread") or []) if x != cid]
        st["forced_unread"] = fu
        _READ_STATE_CACHE = st
        try:
            _save_read_state_locked(st)
        except Exception as exc:
            log(f"Failed to save read_state.json: {exc}")
    _bump_board_state_version()


def _set_conversation_unread(cid: str) -> None:
    global _READ_STATE_CACHE
    _load_read_state()
    with _RECENT_SENT_LOCK:
        _RECENT_SENT.pop(cid, None)
    with _READ_STATE_LOCK:
        st = _READ_STATE_CACHE or {"baseline_ts": time.time(), "seen": {}, "forced_unread": []}
        fu = set(st.get("forced_unread") or [])
        fu.add(cid)
        st["forced_unread"] = sorted(fu)
        _READ_STATE_CACHE = st
        try:
            _save_read_state_locked(st)
        except Exception as exc:
            log(f"Failed to save read_state.json: {exc}")
    _bump_board_state_version()


def _mark_all_read() -> None:
    global _READ_STATE_CACHE
    _load_read_state()
    max_ts = time.time()
    if DB_PATH.exists():
        try:
            con = open_ro_db()
            r = con.execute(
                "SELECT MAX(last_modified_time) FROM conversation_summaries WHERE status = 'CASCADE_RUN_STATUS_IDLE' AND not_fully_idle = 0"
            ).fetchone()
            con.close()
            if r and r[0]:
                max_ts = max(max_ts, _parse_utc_ts(str(r[0])))
        except Exception:
            pass
    with _READ_STATE_LOCK:
        st = {
            "baseline_ts": max_ts + 0.5,
            "seen": {},
            "forced_unread": [],
        }
        _READ_STATE_CACHE = st
        try:
            _save_read_state_locked(st)
        except Exception as exc:
            log(f"Failed to save read_state.json: {exc}")
    _bump_board_state_version()


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    sys.stderr.write(f"[{SIDECAR_ID} {ts}] {msg}\n")
    sys.stderr.flush()


def _auth_enabled() -> bool:
    return bool(ACCESS_TOKEN)


def _is_token_valid(candidate: str) -> bool:
    if not _auth_enabled():
        return True
    if not candidate:
        return False
    return hmac.compare_digest(candidate.strip(), ACCESS_TOKEN)


def _has_stop_guard_entry(hooks_path: Path) -> bool:
    try:
        if not hooks_path.is_file():
            return False
        raw = json.loads(hooks_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
        for entry in raw.values():
            if not isinstance(entry, dict) or not entry.get("enabled", True):
                continue
            for phase in ("PreInvocation", "PostInvocation"):
                items = entry.get(phase)
                if not isinstance(items, list):
                    continue
                for item in items:
                    cmd = str((item or {}).get("command") or "")
                    if "stop_guard.py" in cmd or "easytier_stop_guard.py" in cmd:
                        return True
    except Exception:
        return False
    return False


def _is_plugin_enabled(plugin_dir: Path, cfg_plugins: dict[str, Any]) -> bool:
    entry = cfg_plugins.get(plugin_dir.name)
    if isinstance(entry, dict) and isinstance(entry.get("enabled"), bool):
        return bool(entry["enabled"])
    manifest_path = plugin_dir / "plugin.json"
    try:
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict) and manifest.get("disabled") is True:
                return False
    except Exception:
        pass
    return True


def _is_stop_hook_configured() -> bool:
    if _has_stop_guard_entry(HOOKS_CONFIG_PATH):
        return True
    # 兼容插件形态安装：扫描已启用插件根目录下的 hooks.json
    plugins_dir = CONFIG_DIR / "plugins"
    if not plugins_dir.is_dir():
        return False
    cfg_plugins: dict[str, Any] = {}
    try:
        cfg_path = CONFIG_DIR / "config.json"
        if cfg_path.is_file():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict) and isinstance(cfg.get("plugins"), dict):
                cfg_plugins = cfg["plugins"]
    except Exception:
        cfg_plugins = {}
    try:
        for pdir in plugins_dir.iterdir():
            if not pdir.is_dir():
                continue
            if not _is_plugin_enabled(pdir, cfg_plugins):
                continue
            if _has_stop_guard_entry(pdir / "hooks.json"):
                return True
    except Exception:
        return False
    return False


def _stop_flag_path(cid: str) -> Path:
    return STOP_FLAGS_DIR / f"{cid}.json"


def _clear_stop_flag(cid: str) -> None:
    if not UUID_RE.match(cid or ""):
        return
    try:
        _stop_flag_path(cid).unlink(missing_ok=True)
    except OSError:
        pass


def _is_stop_pending(cid: str) -> bool:
    if not UUID_RE.match(cid or ""):
        return False
    p = _stop_flag_path(cid)
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        expires_at = float(data.get("expires_at") or 0.0)
        if expires_at and time.time() > expires_at:
            p.unlink(missing_ok=True)
            return False
        return True
    except Exception:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _write_stop_flag(cid: str, message: str = "") -> dict[str, Any]:
    STOP_FLAGS_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    payload = {
        "conversation_id": cid,
        "created_at": now,
        "expires_at": now + STOP_FLAG_TTL_SEC,
        "message": (message or "已由手机远程急停（AGY 看板）").strip(),
    }
    target = _stop_flag_path(cid)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(target)
    return payload


def _get_running_subagent_ids(cid: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for db_file in (DB_PATH, CLI_DB_PATH):
        if not db_file.exists():
            continue
        try:
            conn = open_ro_db_at(db_file)
            try:
                rows = conn.execute(
                    """
                    SELECT conversation_id, status, not_fully_idle, killed
                    FROM conversation_summaries
                    WHERE parent_conversation_id = ?
                    """,
                    (cid,),
                ).fetchall()
            finally:
                conn.close()
            for r in rows:
                sa_status, _ = _normalize_status(
                    r[1] or "", "", not_fully_idle=r[2] or 0, killed=r[3] or 0
                )
                if sa_status == "running" and UUID_RE.match(r[0] or "") and r[0] not in seen:
                    seen.add(r[0])
                    out.append(r[0])
        except Exception:
            pass
    return out


def _is_valid_upload_scope(scope: str) -> bool:
    return scope == "drafts" or bool(UUID_RE.match(scope or ""))


def _format_file_size(num: int) -> str:
    n = max(0, int(num or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB".replace(".0 KB", " KB")
    return f"{n / (1024 * 1024):.1f} MB".replace(".0 MB", " MB")


def _sanitize_upload_filename(raw_name: str, mime: str) -> tuple[str, str]:
    """Return (display_name, safe_stored_filename)."""
    decoded = urllib.parse.unquote(raw_name or "").strip()
    base = Path(decoded.replace("\\", "/")).name.strip().lstrip(".")
    mime_base = (mime or "").split(";", 1)[0].strip().lower()
    inferred_ext = MIME_EXT_MAP.get(mime_base) or mimetypes.guess_extension(mime_base) or ""
    if inferred_ext == ".jpe":
        inferred_ext = ".jpg"

    if not base:
        ext = inferred_ext or ".bin"
        base = f"upload{ext}"

    stem = Path(base).stem
    ext = Path(base).suffix.lower()
    if not ext and inferred_ext:
        ext = inferred_ext
        base = f"{stem}{ext}"

    safe_stem = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", stem).strip("._-")[:60] or "file"
    safe_ext = re.sub(r"[^a-z0-9.]", "", ext)[:12]
    if safe_ext and not safe_ext.startswith("."):
        safe_ext = f".{safe_ext}"
    ts_prefix = time.strftime("%Y%m%d_%H%M%S")
    rand_hex = uuid.uuid4().hex[:6]
    stored_name = f"{ts_prefix}_{rand_hex}_{safe_stem}{safe_ext}"
    display_name = base[:120]
    return display_name, stored_name


def _resolve_upload_file(scope: str, stored_name: str) -> Path | None:
    if not _is_valid_upload_scope(scope) or not SAFE_UPLOAD_NAME_RE.match(stored_name or ""):
        return None
    root = UPLOADS_DIR.resolve()
    target = (UPLOADS_DIR / scope / stored_name).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


def _build_attachments_block(raw_attachments: Any) -> tuple[str, int, str | None]:
    """Validate uploaded attachment refs and format trusted local paths for desktop Agent."""
    if not raw_attachments:
        return "", 0, None
    if not isinstance(raw_attachments, list):
        return "", 0, "附件参数格式错误"
    if len(raw_attachments) > 12:
        return "", 0, "单次最多附带 12 个文件"

    lines: list[str] = []
    for idx, item in enumerate(raw_attachments, 1):
        if not isinstance(item, dict):
            return "", 0, "附件项格式错误"
        att_id = str(item.get("id") or "").strip()
        parts = att_id.split("/", 1)
        if len(parts) != 2:
            return "", 0, "无效的附件标识"
        scope, stored_name = parts
        fpath = _resolve_upload_file(scope, stored_name)
        if not fpath or not fpath.is_file():
            return "", 0, f"附件不存在或已被移除: {stored_name}"
        st_size = fpath.stat().st_size
        ext = fpath.suffix.lower()
        mime_guess, _ = mimetypes.guess_type(str(fpath))
        is_image = ext in IMAGE_EXTS or (mime_guess or "").startswith("image/")
        kind_tag = "图片" if is_image else "文件"
        display_name = str(item.get("name") or stored_name).replace("\n", " ").replace("\r", " ").strip()[:120]
        lines.append(
            f"{idx}. [{kind_tag}] {display_name} ({_format_file_size(st_size)}): {fpath}"
        )

    if not lines:
        return "", 0, None
    return ATTACH_BLOCK_HEADER + "\n" + "\n".join(lines), len(lines), None


# ---------------------------------------------------------------------------
# Official Sidecar APIs: ConversationService & agentapi
# ---------------------------------------------------------------------------

def _ls_address() -> str:
    return os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()


def _csrf_token() -> str:
    return os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()


def _agentapi_bin() -> str | None:
    search_names = (
        ("agentapi", "agentapi.exe", "agentapi.bat", "agentapi.cmd")
        if os.name == "nt"
        else ("agentapi",)
    )
    for name in search_names:
        found = shutil.which(name)
        if found:
            return found
    fallback_names = (
        ("agentapi.exe", "agentapi.bat", "agentapi.cmd", "agentapi")
        if os.name == "nt"
        else ("agentapi",)
    )
    for name in fallback_names:
        candidate = APP_DATA_DIR / "bin" / name
        if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
            return str(candidate)
    return None


def call_conversation_service(
    method: str, body: dict[str, Any], timeout: float = 4.0
) -> tuple[dict[str, Any] | None, str | None]:
    addr = _ls_address()
    csrf = _csrf_token()
    if not addr or not csrf:
        return None, "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not injected"

    url = f"http://{addr}/product.v1.ConversationService/{method}"
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
    )
    # Bypass system HTTP proxy for local language server calls
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return (json.loads(raw) if raw.strip() else {}), None
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:400]
        return None, f"HTTP {exc.code}: {err_body}"
    except Exception as exc:
        return None, str(exc)


def _refresh_ls_annotations_worker(include_archived: bool) -> None:
    cache_key = "archived" if include_archived else "active"
    try:
        by_id: dict[str, dict[str, Any]] = {}
        page_token = ""
        for _ in range(3):
            req_body: dict[str, Any] = {
                "pageSize": 100,
                "includeArchived": include_archived,
            }
            if page_token:
                req_body["pageToken"] = page_token
            data, err = call_conversation_service("ListConversations", req_body, timeout=4.0)
            if err or not data:
                break
            for c in data.get("conversations", []):
                cid = c.get("id")
                if cid:
                    by_id[cid] = c
            page_token = data.get("nextPageToken") or ""
            if not page_token:
                break
        with _CONV_CACHE_LOCK:
            slot = _CONV_LIST_CACHE[cache_key]
            if by_id or not slot["by_id"]:
                slot["by_id"] = by_id
            slot["ts"] = time.time()
            slot["refreshing"] = False
    except Exception:
        with _CONV_CACHE_LOCK:
            _CONV_LIST_CACHE[cache_key]["refreshing"] = False


def trigger_ls_annotations_refresh(include_archived: bool = False, force: bool = False) -> None:
    cache_key = "archived" if include_archived else "active"
    now = time.time()
    with _CONV_CACHE_LOCK:
        slot = _CONV_LIST_CACHE[cache_key]
        if slot["refreshing"]:
            return
        if not force and slot["ts"] > 0.0 and (now - slot["ts"] < LS_CACHE_TTL):
            return
        slot["refreshing"] = True
    th = threading.Thread(
        target=_refresh_ls_annotations_worker,
        args=(include_archived,),
        daemon=True,
    )
    th.start()


def _patch_ls_annotations_cache(cid: str, annotations: dict[str, Any]) -> None:
    with _CONV_CACHE_LOCK:
        for slot in _CONV_LIST_CACHE.values():
            entry = slot["by_id"].get(cid)
            if isinstance(entry, dict):
                ann = entry.setdefault("annotations", {})
                if isinstance(ann, dict):
                    ann.update(annotations)
            else:
                slot["by_id"][cid] = {"id": cid, "annotations": dict(annotations)}
    trigger_ls_annotations_refresh(False, force=True)


def fetch_ls_annotations_map(include_archived: bool = False) -> dict[str, dict[str, Any]]:
    cache_key = "archived" if include_archived else "active"
    trigger_ls_annotations_refresh(include_archived=include_archived, force=False)
    with _CONV_CACHE_LOCK:
        return dict(_CONV_LIST_CACHE[cache_key]["by_id"])


def _prepare_agentapi_args(exe: str, args: list[str], is_windows: bool | None = None) -> list[str]:
    """针对 Windows 批处理包装脚本（.bat/.cmd）处理换行与百分号，避免 cmd.exe 截断多行消息或误展开环境变量。"""
    win = (os.name == "nt") if is_windows is None else is_windows
    if not win or Path(exe).suffix.lower() not in (".bat", ".cmd"):
        return list(args)
    safe_args: list[str] = []
    for raw in args:
        s = str(raw)
        s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
        s = s.replace("%", "%%")
        safe_args.append(s)
    return safe_args


def run_agentapi(args: list[str], timeout: float = 20.0) -> tuple[bool, str, str]:
    exe = _agentapi_bin()
    if not exe:
        return False, "", "未找到官方 agentapi 可执行文件"
    cmd = [exe] + _prepare_agentapi_args(exe, args)
    child_env = os.environ.copy()
    child_env["PYTHONUTF8"] = "1"
    child_env["PYTHONIOENCODING"] = "utf-8"
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "shell": False,
        "env": child_env,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, **run_kwargs)
        return proc.returncode == 0, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "", f"agentapi 执行超时（>{int(timeout)}s）"
    except Exception as exc:
        return False, "", str(exc)


# ---------------------------------------------------------------------------
# Read-only Local Data Layer (SQLite + Projects + transcript.jsonl + Artifacts)
# ---------------------------------------------------------------------------

def _on_cli_state_change() -> None:
    _bump_board_state_version()
    _WATCHER_WAKE.set()


_CLI_BACKEND = CliBackend(
    cli_data_dir=CLI_DATA_DIR,
    custom_bin=CLI_CUSTOM_BIN,
    cli_mode=CLI_EXEC_MODE,
    on_state_change=_on_cli_state_change,
    log_fn=log,
)


def _effective_send_backend() -> str:
    return resolve_send_backend(
        SEND_BACKEND_MODE,
        ls_ready=bool(_ls_address() and _csrf_token()),
        agentapi_ready=bool(_agentapi_bin()),
        cli_ready=bool(_CLI_BACKEND.cli_bin),
    )


def open_ro_db_at(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.5)


def open_ro_db() -> sqlite3.Connection:
    return open_ro_db_at(DB_PATH)


def _query_merged_conversation_rows(limit: int = 600) -> list[tuple[Any, ...]]:
    """合并读取桌面端与 Antigravity CLI 双 SQLite 数据源，并叠加正在启动中的 CLI 会话。"""
    merged: dict[str, tuple[int, tuple[Any, ...]]] = {}
    sql = """
        SELECT conversation_id, title, preview, step_count, last_modified_time,
               workspace_uris, status, source, project_id, parent_conversation_id,
               not_fully_idle, killed, last_user_input_time
        FROM conversation_summaries
        WHERE last_modified_time NOT LIKE '0001-%'
        ORDER BY last_modified_time DESC
        LIMIT ?
    """
    for store_kind, db_file in (("desktop", DB_PATH), ("cli", CLI_DB_PATH)):
        if not db_file.exists():
            continue
        store_rows: list[tuple[Any, ...]] = []
        for attempt in range(2):
            try:
                con = open_ro_db_at(db_file)
                try:
                    store_rows = con.execute(sql, (limit,)).fetchall()
                finally:
                    con.close()
                break
            except sqlite3.OperationalError:
                if attempt == 1:
                    if store_kind == "desktop" and not CLI_DB_PATH.exists():
                        raise
                    store_rows = []
                else:
                    time.sleep(0.1)

        for r in store_rows:
            cid = str(r[0] or "")
            if not cid:
                continue
            is_cli_native = _CLI_BACKEND.is_cli_conversation(cid)
            # 原生归属库优先级最高：CLI 会话优先取 CLI 库，桌面会话优先取桌面库
            priority = 2 if ((store_kind == "cli") == is_cli_native) else 1
            row_tuple = list(r)
            if is_cli_native and not (row_tuple[7] or "").strip():
                row_tuple[7] = "cli"
            norm_row = tuple(row_tuple)
            prev = merged.get(cid)
            if prev is None:
                merged[cid] = (priority, norm_row)
            else:
                prev_pri, prev_row = prev
                if priority > prev_pri or (
                    priority == prev_pri
                    and (
                        str(norm_row[4] or "") > str(prev_row[4] or "")
                        or int(norm_row[3] or 0) > int(prev_row[3] or 0)
                    )
                ):
                    merged[cid] = (priority, norm_row)

    # 叠加尚未刷盘到 SQLite 的新建活跃 CLI 会话，确保移动端秒级可见
    for cid, st in _CLI_BACKEND.list_active_runs().items():
        if cid in merged:
            continue
        merged[cid] = (
            3,
            (
                cid,
                st.get("title") or "",
                st.get("preview") or "",
                int(st.get("last_step") or 0),
                st.get("started_iso") or "",
                json.dumps([Path(st["cwd"]).as_uri()]) if st.get("cwd") else "[]",
                "CASCADE_RUN_STATUS_RUNNING",
                "cli",
                st.get("project_id") or "default-cli-project",
                "",
                0,
                0,
                st.get("started_iso") or "",
            ),
        )

    out = [item[1] for item in merged.values()]
    out.sort(key=lambda r: str(r[4] or ""), reverse=True)
    return out[:limit]


def _query_single_conversation_row(cid: str) -> tuple[Any, ...] | None:
    """按归属库优先顺序读取单条会话摘要记录。"""
    order = (CLI_DB_PATH, DB_PATH) if _CLI_BACKEND.is_cli_conversation(cid) else (DB_PATH, CLI_DB_PATH)
    for db_file in order:
        if not db_file.exists():
            continue
        try:
            con = open_ro_db_at(db_file)
            try:
                r = con.execute(
                    """
                    SELECT conversation_id, title, preview, step_count, last_modified_time,
                           workspace_uris, status, source, project_id, parent_conversation_id,
                           last_user_input_time, not_fully_idle, killed
                    FROM conversation_summaries
                    WHERE conversation_id = ?
                    """,
                    (cid,),
                ).fetchone()
            finally:
                con.close()
            if r:
                return r
        except Exception:
            continue
    return None


def _query_subagent_rows(cid: str, limit: int = 30) -> list[tuple[Any, ...]]:
    merged: dict[str, tuple[Any, ...]] = {}
    order = (CLI_DB_PATH, DB_PATH) if _CLI_BACKEND.is_cli_conversation(cid) else (DB_PATH, CLI_DB_PATH)
    for db_file in order:
        if not db_file.exists():
            continue
        try:
            con = open_ro_db_at(db_file)
            try:
                rows = con.execute(
                    """
                    SELECT conversation_id, title, preview, status, step_count, last_modified_time,
                           not_fully_idle, killed
                    FROM conversation_summaries
                    WHERE parent_conversation_id = ?
                    ORDER BY last_modified_time DESC
                    LIMIT ?
                    """,
                    (cid, limit),
                ).fetchall()
            finally:
                con.close()
            for sr in rows:
                if sr[0] and sr[0] not in merged:
                    merged[sr[0]] = sr
        except Exception:
            continue
    out = list(merged.values())
    out.sort(key=lambda r: str(r[5] or ""), reverse=True)
    return out[:limit]


def load_projects_map() -> dict[str, dict[str, Any]]:
    projects: dict[str, dict[str, Any]] = {}
    if not PROJECTS_DIR.exists():
        return projects
    for p in PROJECTS_DIR.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            pid = d.get("id") or p.stem
            projects[pid] = {
                "id": pid,
                "name": d.get("name") or pid,
                "workspace_path": extract_workspace_path_from_project_json(d),
                "is_sidecar": bool(d.get("sidecar")),
                "is_cli": pid == "default-cli-project",
                "is_outside": pid == "outside-of-project",
            }
        except Exception:
            continue
    return projects


def _normalize_status(
    db_status: str,
    ls_run_state: str = "",
    not_fully_idle: int | bool = 0,
    killed: int | bool = 0,
    has_running_subagents: bool = False,
) -> tuple[str, str]:
    if ls_run_state == "RUN_STATE_CANCELLING":
        return "cancelling", "cancelling"
    if ls_run_state == "RUN_STATE_RUNNING" or db_status == "CASCADE_RUN_STATUS_RUNNING":
        return "running", "running"
    if has_running_subagents:
        return "running", "subagent_running"
    if bool(not_fully_idle) and not bool(killed):
        return "running", "bg_task_running"
    return "idle", "idle"


def list_projects_and_conversations(
    project_id: str = "",
    status_filter: str = "",
    query: str = "",
    include_archived: bool = False,
    include_subagents: bool = False,
    limit: int = 80,
) -> dict[str, Any]:
    projects_map = load_projects_map()
    ls_map = fetch_ls_annotations_map(include_archived=include_archived)
    rstate = _load_read_state()

    rows: list[tuple[Any, ...]] = _query_merged_conversation_rows(limit=600)
    sub_counts: dict[str, dict[str, int]] = {}

    for r in rows:
        parent_id = r[9] or ""
        if parent_id:
            entry = sub_counts.setdefault(parent_id, {"total": 0, "running": 0})
            entry["total"] += 1
            if r[6] == "CASCADE_RUN_STATUS_RUNNING" or (bool(r[10]) and not bool(r[11])):
                entry["running"] += 1

    proj_stats: dict[str, dict[str, Any]] = {}
    for pid, pinfo in projects_map.items():
        proj_stats[pid] = {
            **pinfo,
            "total": 0,
            "running": 0,
            "unread": 0,
            "last_modified": "",
        }

    conversations: list[dict[str, Any]] = []
    total_running = 0
    total_unread = 0
    q_lower = query.strip().lower()

    for r in rows:
        (
            cid,
            title,
            preview,
            step_count,
            last_mod,
            ws_uris_raw,
            db_status,
            source,
            pid,
            parent_id,
            not_fully_idle,
            killed,
            last_user_time,
        ) = r

        if parent_id and not include_subagents:
            continue

        ls_item = ls_map.get(cid)
        ann = (ls_item or {}).get("annotations") or {}
        ls_summary = ((ls_item or {}).get("state") or {}).get("summary", "")

        archived = bool(ann.get("archived", False))
        if archived and not include_archived:
            continue

        pinned = bool(ann.get("pinned", False))
        starred = bool(ann.get("starred", False))
        display_title = (
            ann.get("title") or title or ls_summary or preview or f"会话 {cid[:8]}"
        ).strip()
        sc = sub_counts.get(cid, {"total": 0, "running": 0})
        activity = _get_transcript_activity(cid)
        # Use live SQLite state directly (1ms) so stale async LS cache never masks finished runs
        eff_status, status_detail = _normalize_status(
            db_status or "",
            "",
            not_fully_idle=not_fully_idle or 0,
            killed=killed or 0,
            has_running_subagents=sc["running"] > 0,
        )
        eff_status, status_detail = _apply_recent_send_bridge(
            cid, eff_status, status_detail, activity
        )
        if _CLI_BACKEND.is_running(cid):
            eff_status, status_detail = "running", "cli_running"

        pid = pid or "outside-of-project"
        pinfo = projects_map.get(pid) or {
            "id": pid,
            "name": pid[:12],
            "is_sidecar": False,
            "is_cli": False,
            "is_outside": True,
        }

        if pid not in proj_stats:
            proj_stats[pid] = {**pinfo, "total": 0, "running": 0, "unread": 0, "last_modified": ""}
        proj_stats[pid]["total"] += 1
        is_unread = _is_conv_unread(
            cid, eff_status, archived, last_mod or "", step_count or 0, rstate, activity=activity
        )
        if eff_status == "running":
            proj_stats[pid]["running"] += 1
            total_running += 1
        elif is_unread:
            proj_stats[pid]["unread"] += 1
            total_unread += 1
        last_reply_time = activity["last_reply_at"] or activity["last_event_at"] or (last_mod or "")
        sort_ts = max(
            float(activity["last_reply_ts"] or 0.0),
            float(activity["last_event_ts"] or 0.0),
            _parse_utc_ts(last_mod or ""),
        )
        if last_mod and last_mod > proj_stats[pid]["last_modified"]:
            proj_stats[pid]["last_modified"] = last_mod

        if project_id and pid != project_id:
            continue
        if status_filter == "running" and eff_status != "running":
            continue
        if status_filter == "unread" and not is_unread:
            continue
        if q_lower:
            hay = f"{display_title} {preview or ''} {pinfo['name']} {cid}".lower()
            if q_lower not in hay:
                continue

        conversations.append(
            {
                "id": cid,
                "title": display_title,
                "preview": (preview or "").strip()[:160],
                "step_count": max(step_count or 0, int(activity["last_step"] or 0)),
                "last_modified_time": last_mod or "",
                "last_reply_time": last_reply_time,
                "last_user_input_time": last_user_time or "",
                "status": eff_status,
                "status_detail": status_detail,
                "waiting_input": bool(activity.get("waiting_input")),
                "pending_question_preview": str(activity.get("pending_question_preview") or ""),
                "has_recent_error": bool(activity.get("has_recent_error")),
                "watched": _is_cid_watched(cid),
                "unread": is_unread,
                "source": source or "app",
                "project_id": pid,
                "project_name": pinfo["name"],
                "parent_conversation_id": parent_id or "",
                "subagent_count": sc["total"],
                "running_subagent_count": sc["running"],
                "pinned": pinned,
                "starred": starred,
                "archived": archived,
                "has_transcript": bool(activity["exists"]),
                "_sort_ts": sort_ts,
            }
        )

    # Sort: pinned first, waiting_input next, running next, unread next, then most recent activity
    conversations.sort(
        key=lambda c: (
            1 if c["pinned"] else 0,
            1 if c["waiting_input"] else 0,
            1 if c["status"] == "running" else 0,
            1 if c["unread"] else 0,
            c["_sort_ts"],
        ),
        reverse=True,
    )
    for c in conversations:
        c.pop("_sort_ts", None)

    project_list = [
        p
        for p in proj_stats.values()
        if not p.get("is_sidecar") and (p["total"] > 0 or not p.get("is_outside"))
    ]
    project_list.sort(
        key=lambda p: (
            0 if p.get("is_cli") or p.get("is_outside") else 1,
            p["running"],
            p["last_modified"],
        ),
        reverse=True,
    )

    return {
        "total_running": total_running,
        "total_unread": total_unread,
        "projects": project_list,
        "conversations": conversations[: max(1, min(limit, 200))],
        "total_matched": len(conversations),
    }


def _truncate(text: str, limit: int = 2400) -> str:
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… (已截断，原长 {len(text)} 字符)"


def _clean_user_content(raw: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", raw or "")
    if m:
        return m.group(1).strip()
    return (raw or "").strip()


def _extract_board_sent_message(raw: str) -> tuple[str | None, bool]:
    """Detect messages sent from AGY Remote via agentapi send-message.
    Returns (text_or_none, is_handoff_trigger).
    """
    if not raw:
        return None, False
    m_block = re.search(r"<SYSTEM_MESSAGE>\s*([\s\S]*?)\s*</SYSTEM_MESSAGE>", raw)
    inner = m_block.group(1).strip() if m_block else raw.strip()
    m_handoff = re.search(r"\bcontent=\[手机远程-一键接力\]\s*([\s\S]+)$", inner)
    if m_handoff:
        return m_handoff.group(1).strip(), True
    m_tagged = re.search(r"\bcontent=\[手机远程\]\s*([\s\S]+)$", inner)
    if m_tagged:
        return m_tagged.group(1).strip(), False
    return None, False


def _context_limit_for_model(model: str) -> int:
    m = (model or "").lower()
    if m.startswith(("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-argon")):
        return 512000
    if m.startswith(("claude-sonnet-5-5", "claude-opus-5-5")):
        return 1000000
    return 0


def _parse_transcript_items(
    cid: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    tpath = _brain_dir_for(cid) / ".system_generated" / "logs" / "transcript.jsonl"
    empty_stats: dict[str, Any] = {
        "model": "",
        "context_tokens": 0,
        "context_limit": 0,
        "context_ratio": None,
        "last_input_tokens": 0,
        "last_cache_read_tokens": 0,
        "last_output_tokens": 0,
        "last_cache_hit_rate": None,
        "segment_cache_hit_rate": None,
        "total_cache_hit_rate": None,
        "total_input_tokens": 0,
        "total_cache_read_tokens": 0,
        "total_output_tokens": 0,
        "planner_turns": 0,
        "checkpoint_count": 0,
        "just_compacted": False,
        "last_checkpoint_at": "",
        "last_pre_compact_tokens": 0,
    }
    if not tpath.exists():
        return [], {"exists": False, "size": 0, "mtime_ns": 0}, empty_stats

    st = tpath.stat()
    raw_lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
    full_path = tpath.with_name("transcript_full.jsonl")
    full_lines: list[str] | None = None

    def _hydrate_full_record(line_idx: int, step_idx_val: int, etype_val: str) -> dict[str, Any] | None:
        nonlocal full_lines
        if not full_path.exists():
            return None
        if full_lines is None:
            try:
                full_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                full_lines = []
        if not full_lines:
            return None
        candidates = [line_idx] + [
            j for delta in range(1, 6) for j in (line_idx - delta, line_idx + delta)
        ]
        for j in candidates:
            if 0 <= j < len(full_lines):
                try:
                    fo = json.loads(full_lines[j])
                except Exception:
                    continue
                if fo.get("step_index") == step_idx_val and fo.get("type") == etype_val:
                    return fo
        return None

    def _hydrate_full_content(line_idx: int, step_idx_val: int, etype_val: str, fallback: str) -> str:
        fo = _hydrate_full_record(line_idx, step_idx_val, etype_val)
        if fo:
            full_c = fo.get("content")
            if isinstance(full_c, str) and full_c:
                return full_c[:200000]
        return fallback

    def _close_open_ask_questions(answer_text: str = "") -> None:
        if current_assistant is None:
            return
        aqs = current_assistant.get("ask_questions") or []
        for aq in reversed(aqs):
            if not aq.get("answered"):
                aq["answered"] = True
                if answer_text and not aq.get("answer_text"):
                    aq["answer_text"] = answer_text
                break

    def _close_all_open_ask_questions() -> None:
        for it in reversed(items):
            if it.get("kind") != "assistant":
                continue
            aqs = it.get("ask_questions") or []
            if not aqs:
                continue
            for aq in aqs:
                if not aq.get("answered"):
                    aq["answered"] = True
            break

    items: list[dict[str, Any]] = []
    current_assistant: dict[str, Any] | None = None

    last_model = ""
    last_in = 0
    last_cache = 0
    last_out = 0
    seg_in = 0
    seg_cache = 0
    tot_in = 0
    tot_cache = 0
    tot_out = 0
    tot_turns = 0
    checkpoint_count = 0
    just_compacted = False
    last_checkpoint_at = ""
    last_pre_compact_tokens = 0

    for line_idx, line in enumerate(raw_lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue

        etype = obj.get("type", "")
        step_idx = obj.get("step_index", 0)
        created_at = obj.get("created_at", "")
        content = obj.get("content") or ""
        trunc_fields = obj.get("truncated_fields") or []
        if etype in ("USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE") and (
            "content" in trunc_fields or "<truncated " in content
        ):
            if etype != "SYSTEM_MESSAGE" or "[手机远程" in content:
                content = _hydrate_full_content(line_idx, step_idx, etype, content)

        if etype == "USER_INPUT":
            _close_all_open_ask_questions()
            current_assistant = None
            media = obj.get("media") or []
            items.append(
                {
                    "kind": "user",
                    "step_index": step_idx,
                    "content": _clean_user_content(content),
                    "created_at": created_at,
                    "source": obj.get("source") or "",
                    "media_count": len(media) if isinstance(media, list) else 0,
                }
            )
        elif etype == "PLANNER_RESPONSE":
            _close_all_open_ask_questions()
            inp = int(obj.get("input_tokens") or 0)
            cr = int(obj.get("cache_read_tokens") or 0)
            out_tok = int(obj.get("output_tokens") or 0)
            model_name = obj.get("model") or ""
            if model_name:
                last_model = model_name
            if inp + cr > 0:
                last_in = inp
                last_cache = cr
                last_out = out_tok
                seg_in += inp
                seg_cache += cr
                tot_in += inp
                tot_cache += cr
                tot_out += out_tok
                tot_turns += 1
                just_compacted = False
            elif out_tok > 0:
                tot_out += out_tok

            tcalls_raw = obj.get("tool_calls") or []
            if any(
                isinstance(tc, dict) and tc.get("name") == "ask_question" for tc in tcalls_raw
            ):
                needs_full_tc = "tool_calls" in trunc_fields or any(
                    "<truncated " in str((tc.get("args") or {}).get("questions") or "")
                    for tc in tcalls_raw
                    if isinstance(tc, dict) and tc.get("name") == "ask_question"
                )
                if needs_full_tc:
                    full_obj = _hydrate_full_record(line_idx, step_idx, etype)
                    if full_obj and isinstance(full_obj.get("tool_calls"), list):
                        tcalls_raw = full_obj["tool_calls"]

            tcalls = []
            ask_q_blocks: list[dict[str, Any]] = []
            for tc in tcalls_raw:
                if isinstance(tc, dict):
                    tc_name = tc.get("name", "tool")
                    if tc_name == "ask_question":
                        parsed_qs = _parse_ask_questions_raw(
                            (tc.get("args") or {}).get("questions")
                        )
                        if parsed_qs:
                            ask_q_blocks.append(
                                {
                                    "step_index": step_idx,
                                    "questions": parsed_qs,
                                    "answered": False,
                                    "answer_text": "",
                                }
                            )
                        tcalls.append(
                            {
                                "name": tc_name,
                                "args": f"({len(parsed_qs)} 个提问，见下方卡片)" if parsed_qs else "",
                            }
                        )
                        continue
                    args_str = ""
                    if tc.get("args"):
                        try:
                            args_str = _truncate(
                                json.dumps(tc["args"], ensure_ascii=False), 500
                            )
                        except Exception:
                            args_str = _truncate(str(tc["args"]), 500)
                    tcalls.append({"name": tc_name, "args": args_str})

            thinking = _truncate(obj.get("thinking") or "", 4000)
            has_visible_text = bool(content.strip())

            # Merge consecutive silent tool-only assistant turns into one card
            if (
                not has_visible_text
                and not ask_q_blocks
                and current_assistant is not None
                and not current_assistant["content"].strip()
                and not current_assistant.get("ask_questions")
            ):
                if thinking:
                    current_assistant["thinking"] = _truncate(
                        (current_assistant["thinking"] + "\n\n---\n\n" + thinking).strip(),
                        6000,
                    )
                current_assistant["tool_calls"].extend(tcalls)
                current_assistant["step_index"] = step_idx
                current_assistant["created_at"] = created_at or current_assistant["created_at"]
                if model_name:
                    current_assistant["model"] = model_name
                if inp + cr > 0:
                    current_assistant["input_tokens"] = inp
                    current_assistant["cache_read_tokens"] = cr
                    current_assistant["context_tokens"] = inp + cr
                if out_tok > 0:
                    current_assistant["output_tokens"] = (
                        current_assistant.get("output_tokens") or 0
                    ) + out_tok
                continue

            node = {
                "kind": "assistant",
                "step_index": step_idx,
                "content": content,
                "thinking": thinking,
                "tool_calls": tcalls,
                "tool_results": [],
                "ask_questions": ask_q_blocks,
                "model": model_name,
                "input_tokens": inp,
                "cache_read_tokens": cr,
                "context_tokens": inp + cr,
                "output_tokens": out_tok,
                "created_at": created_at,
                "status": obj.get("status") or "",
            }
            items.append(node)
            current_assistant = node

        elif etype == "GENERIC":
            err = obj.get("error") or ""
            if current_assistant is not None and any(
                not aq.get("answered") for aq in (current_assistant.get("ask_questions") or [])
            ):
                ans_text = _extract_ask_answer(content)
                _close_open_ask_questions(ans_text or _truncate(content, 800))
            summary_text = _truncate(content, 1600)
            if current_assistant is not None:
                if summary_text or err:
                    current_assistant["tool_results"].append(
                        {
                            "step_index": step_idx,
                            "content": summary_text,
                            "error": _truncate(str(err), 800) if err else "",
                            "status": obj.get("status") or "",
                        }
                    )
            elif err:
                items.append(
                    {
                        "kind": "error",
                        "step_index": step_idx,
                        "content": _truncate(str(err), 1200),
                        "created_at": created_at,
                    }
                )

        elif etype == "ERROR_MESSAGE":
            _close_all_open_ask_questions()
            current_assistant = None
            err = obj.get("error") or content or "执行出错"
            items.append(
                {
                    "kind": "error",
                    "step_index": step_idx,
                    "content": _truncate(str(err), 2000),
                    "created_at": created_at,
                }
            )

        elif etype == "CHECKPOINT":
            _close_all_open_ask_questions()
            current_assistant = None
            checkpoint_count += 1
            just_compacted = True
            last_checkpoint_at = created_at
            cp_in = int(obj.get("input_tokens") or 0)
            cp_cr = int(obj.get("cache_read_tokens") or 0)
            if cp_in + cp_cr > 0:
                last_pre_compact_tokens = cp_in + cp_cr
            seg_in = 0
            seg_cache = 0
            items.append(
                {
                    "kind": "checkpoint",
                    "step_index": step_idx,
                    "content": _truncate(content, 2000),
                    "created_at": created_at,
                }
            )

        elif etype == "SYSTEM_MESSAGE":
            board_msg, is_handoff_trigger = _extract_board_sent_message(content)
            if is_handoff_trigger:
                _close_all_open_ask_questions()
                current_assistant = None
                items.append(
                    {
                        "kind": "checkpoint",
                        "subtype": "handoff",
                        "step_index": step_idx,
                        "content": "已发起一键接力（生成交接摘要）",
                        "created_at": created_at,
                    }
                )
                continue
            if board_msg is not None:
                _close_all_open_ask_questions()
                current_assistant = None
                items.append(
                    {
                        "kind": "user",
                        "step_index": step_idx,
                        "content": board_msg,
                        "created_at": created_at,
                        "source": "mobile_board",
                        "media_count": 0,
                    }
                )
                continue
            # Filter out repetitive internal hooks/reminders; keep real async messages
            low = content.lower()
            if (
                "reminder: work efficiently" in low
                or "[进度轻推]" in content
                or "[agy-fast startup snapshot]" in content
                or "[context-mode active]" in content
            ):
                continue
            if content.strip():
                items.append(
                    {
                        "kind": "system",
                        "step_index": step_idx,
                        "content": _truncate(content, 1600),
                        "created_at": created_at,
                    }
                )

    ctx_limit = _context_limit_for_model(last_model)
    last_total = last_in + last_cache
    ctx_tokens = None if just_compacted else last_total
    ctx_ratio = (
        round(ctx_tokens / ctx_limit, 4)
        if (ctx_tokens is not None and ctx_tokens > 0 and ctx_limit > 0)
        else None
    )
    seg_total = seg_in + seg_cache
    tot_prompt = tot_in + tot_cache

    context_stats: dict[str, Any] = {
        "model": last_model,
        "context_tokens": ctx_tokens,
        "context_limit": ctx_limit,
        "context_ratio": ctx_ratio,
        "last_input_tokens": last_in,
        "last_cache_read_tokens": last_cache,
        "last_output_tokens": last_out,
        "last_cache_hit_rate": (
            round(last_cache / last_total, 4) if last_total > 0 else None
        ),
        "segment_cache_hit_rate": (
            round(seg_cache / seg_total, 4) if seg_total > 0 else None
        ),
        "total_cache_hit_rate": (
            round(tot_cache / tot_prompt, 4) if tot_prompt > 0 else None
        ),
        "total_input_tokens": tot_in,
        "total_cache_read_tokens": tot_cache,
        "total_output_tokens": tot_out,
        "planner_turns": tot_turns,
        "checkpoint_count": checkpoint_count,
        "just_compacted": just_compacted,
        "last_checkpoint_at": last_checkpoint_at,
        "last_pre_compact_tokens": last_pre_compact_tokens,
    }

    return (
        items,
        {"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns},
        context_stats,
    )


def list_artifacts(cid: str) -> list[dict[str, Any]]:
    cdir = _brain_dir_for(cid)
    if not cdir.exists() or not cdir.is_dir():
        return []
    out = []
    for p in sorted(cdir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and p.suffix.lower() == ".md" and SAFE_FILENAME_RE.match(p.name):
            st = p.stat()
            out.append(
                {
                    "name": p.name,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                }
            )
    return out


def get_conversation_detail(
    cid: str,
    limit: int = 50,
    before_index: int | None = None,
    mark_read: bool = False,
) -> dict[str, Any] | None:
    projects_map = load_projects_map()
    row = _query_single_conversation_row(cid)
    subagents: list[dict[str, Any]] = []
    sub_rows = _query_subagent_rows(cid, limit=30)
    for idx_sr, sr in enumerate(sub_rows):
        sa_status, sa_detail = _normalize_status(
            sr[3] or "", not_fully_idle=sr[6] or 0, killed=sr[7] or 0
        )
        sa_act = (
            _get_transcript_activity(sr[0])
            if (sa_status == "running" or idx_sr < 8)
            else None
        )
        sa_step = max(int(sr[4] or 0), int((sa_act or {}).get("last_step") or 0))
        sa_last_reply = (
            (sa_act or {}).get("last_reply_at")
            or (sa_act or {}).get("last_event_at")
            or (sr[5] or "")
        )
        subagents.append(
            {
                "id": sr[0],
                "title": (sr[1] or sr[2] or f"子代理 {sr[0][:8]}").strip(),
                "status": sa_status,
                "status_detail": sa_detail,
                "step_count": sa_step,
                "last_modified_time": sr[5] or "",
                "last_reply_time": sa_last_reply,
                "last_tool": (sa_act or {}).get("last_tool") or "",
                "last_summary": (sa_act or {}).get("last_summary") or "",
                "has_error": bool((sa_act or {}).get("has_recent_error")),
                "last_error": (sa_act or {}).get("last_error") or "",
                "waiting_input": bool((sa_act or {}).get("waiting_input")),
            }
        )

    ls_data, _ = call_conversation_service(
        "GetConversation", {"conversationId": cid}, timeout=2.0
    )
    ls_conv = (
        (ls_data or {}).get("conversation")
        or (ls_data if isinstance(ls_data, dict) and ls_data.get("id") else {})
    )
    ann = ls_conv.get("annotations") or {}
    ls_state_obj = ls_conv.get("state") or {}
    ls_meta_obj = ls_conv.get("metadata") or {}
    cli_run = _CLI_BACKEND.get_run_state(cid)

    if not row and not ls_conv and not _brain_dir_for(cid).exists() and not cli_run:
        return None

    pid = (
        (row[8] if row else None)
        or ls_meta_obj.get("projectId")
        or (cli_run.get("project_id") if cli_run else None)
        or "outside-of-project"
    )
    pinfo = projects_map.get(pid) or {"id": pid, "name": pid[:12]}
    db_title = row[1] if row else ""
    db_preview = row[2] if row else ""
    display_title = (
        ann.get("title")
        or db_title
        or ls_state_obj.get("summary")
        or db_preview
        or (cli_run.get("title") if cli_run else "")
        or f"会话 {cid[:8]}"
    ).strip()

    has_running_sub = any(sa["status"] == "running" for sa in subagents)
    activity = _get_transcript_activity(cid)
    eff_status, status_detail = _normalize_status(
        (row[6] if row else "") or "",
        ls_state_obj.get("runState", ""),
        not_fully_idle=(row[11] if row else 0) or 0,
        killed=(row[12] if row else 0) or 0,
        has_running_subagents=has_running_sub,
    )
    eff_status, status_detail = _apply_recent_send_bridge(
        cid, eff_status, status_detail, activity
    )
    if _CLI_BACKEND.is_running(cid):
        eff_status, status_detail = "running", "cli_running"

    last_mod_eff = (
        ls_state_obj.get("updateTime")
        or (row[4] if row else "")
        or (cli_run.get("started_iso") if cli_run else "")
        or ""
    )
    last_reply_time = activity["last_reply_at"] or activity["last_event_at"] or last_mod_eff
    eff_step_count = max(
        (row[3] if row else 0) or 0,
        int(activity["last_step"] or 0),
        int((cli_run or {}).get("last_step") or 0),
    )
    if mark_read:
        _mark_conversation_read(cid, last_mod_eff, eff_step_count, activity=activity)
    rstate = _load_read_state()
    is_unread = _is_conv_unread(
        cid,
        eff_status,
        bool(ann.get("archived", False)),
        last_mod_eff,
        eff_step_count,
        rstate,
        activity=activity,
    )

    all_items, tmeta, context_stats = _parse_transcript_items(cid)
    # 若 CLI 子进程正在流式输出且尚未落盘到 transcript.jsonl，追加实时流式气泡供移动端围观
    if _CLI_BACKEND.is_running(cid) and cli_run:
        if not all_items and cli_run.get("preview"):
            all_items.append(
                {
                    "kind": "user",
                    "step_index": 0,
                    "content": str(cli_run.get("preview") or ""),
                    "created_at": str(cli_run.get("started_iso") or ""),
                    "source": "mobile_board",
                    "media_count": 0,
                }
            )
        stream_txt = str(cli_run.get("stream_text") or "").strip()
        if stream_txt:
            last_asst = all_items[-1] if (all_items and all_items[-1].get("kind") == "assistant") else None
            if not last_asst or stream_txt not in str(last_asst.get("content") or ""):
                all_items.append(
                    {
                        "kind": "assistant",
                        "step_index": max(eff_step_count, int(cli_run.get("last_step") or 0)),
                        "content": stream_txt,
                        "thinking": "",
                        "tool_calls": (
                            [{"name": str(cli_run["last_tool"]), "args": ""}]
                            if cli_run.get("last_tool")
                            else []
                        ),
                        "tool_results": [],
                        "ask_questions": [],
                        "model": context_stats.get("model") or "",
                        "input_tokens": 0,
                        "cache_read_tokens": 0,
                        "context_tokens": 0,
                        "output_tokens": 0,
                        "created_at": str(cli_run.get("started_iso") or ""),
                        "status": "ACTIVE",
                    }
                )
    elif cli_run and cli_run.get("status") == "error" and cli_run.get("last_error"):
        if not activity.get("has_recent_error"):
            all_items.append(
                {
                    "kind": "error",
                    "step_index": eff_step_count + 1,
                    "content": _truncate(str(cli_run.get("last_error") or ""), 2000),
                    "created_at": str(cli_run.get("started_iso") or ""),
                }
            )

    total = len(all_items)
    end_idx = total if before_index is None else max(0, min(before_index, total))
    start_idx = max(0, end_idx - max(1, min(limit, 120)))
    sliced = []
    for idx in range(start_idx, end_idx):
        item = dict(all_items[idx])
        item["idx"] = idx
        sliced.append(item)

    has_pending_ask = any(
        it.get("kind") == "assistant"
        and any(not aq.get("answered") for aq in (it.get("ask_questions") or []))
        for it in all_items[-4:]
    )
    eff_waiting = bool(has_pending_ask or activity.get("waiting_input"))
    if eff_status != "running":
        _clear_stop_flag(cid)
        stop_pending = False
    else:
        stop_pending = _is_stop_pending(cid)

    conv_source = "cli" if _CLI_BACKEND.is_cli_conversation(cid) else ((row[7] if row else "") or "app")
    return {
        "meta": {
            "id": cid,
            "title": display_title,
            "project_id": pid,
            "project_name": pinfo["name"],
            "source": conv_source,
            "send_backend": _effective_send_backend(),
            "status": eff_status,
            "status_detail": status_detail,
            "stop_pending": stop_pending,
            "waiting_input": eff_waiting,
            "pending_question_preview": str(activity.get("pending_question_preview") or ""),
            "has_recent_error": bool(
                activity.get("has_recent_error")
                or (cli_run and cli_run.get("status") == "error")
            ),
            "watched": _is_cid_watched(cid),
            "unread": is_unread,
            "step_count": eff_step_count,
            "last_modified_time": last_mod_eff,
            "last_reply_time": last_reply_time,
            "parent_conversation_id": (
                (row[9] if row else "") or ls_meta_obj.get("parentConversationId") or ""
            ),
            "pinned": bool(ann.get("pinned", False)),
            "starred": bool(ann.get("starred", False)),
            "archived": bool(ann.get("archived", False)),
            "subagents": subagents,
        },
        "artifacts": list_artifacts(cid),
        "items": sliced,
        "total_items": total,
        "start_index": start_idx,
        "has_more": start_idx > 0,
        "transcript": tmeta,
        "context_stats": context_stats,
        "active_handoff": get_active_handoff_for_source(cid),
    }


# ---------------------------------------------------------------------------
# One-Tap Handoff Orchestrator (Background Thread)
# ---------------------------------------------------------------------------

def _serialize_handoff_job(job: dict[str, Any]) -> dict[str, Any]:
    out = dict(job)
    end_ts = out.get("finished_at") or time.time()
    out["elapsed_sec"] = max(0, int(end_ts - float(out.get("started_at") or time.time())))
    return out


def get_handoff_job(job_id: str) -> dict[str, Any] | None:
    with _HANDOFF_LOCK:
        job = _HANDOFF_JOBS.get(job_id)
        return _serialize_handoff_job(job) if job else None


def get_active_handoff_for_source(source_cid: str) -> dict[str, Any] | None:
    now = time.time()
    with _HANDOFF_LOCK:
        jid = _HANDOFF_BY_SOURCE.get(source_cid)
        if not jid:
            return None
        job = _HANDOFF_JOBS.get(jid)
        if not job:
            return None
        if job["status"] == "running":
            return _serialize_handoff_job(job)
        finished_at = float(job.get("finished_at") or 0.0)
        if now - finished_at <= 600.0:
            return _serialize_handoff_job(job)
        return None


def _update_handoff_job(job_id: str, **updates: Any) -> None:
    with _HANDOFF_LOCK:
        job = _HANDOFF_JOBS.get(job_id)
        if job:
            job.update(updates)


def _suggest_handoff_title(old_title: str) -> str:
    t = (old_title or "会话").strip()
    m = re.match(r"^(.*?)\s*·\s*接力(?:\s*(\d+))?$", t)
    if m:
        base = m.group(1).strip() or "会话"
        num = int(m.group(2) or "1") + 1
        return f"{base} · 接力 {num}"
    return f"{t} · 接力"


def _read_transcript_baseline(cid: str) -> tuple[int, int]:
    tpath = _brain_dir_for(cid) / ".system_generated" / "logs" / "transcript.jsonl"
    if not tpath.exists():
        return 0, -1
    lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
    max_step = -1
    for ln in lines:
        if not ln.strip():
            continue
        try:
            st = int(json.loads(ln).get("step_index") or 0)
            if st > max_step:
                max_step = st
        except Exception:
            continue
    return len(lines), max_step


def _is_conversation_idle_now(cid: str) -> bool:
    if _CLI_BACKEND.is_running(cid):
        return False
    db_status = ""
    not_fully_idle = 0
    killed = 0
    has_running_sub = bool(_get_running_subagent_ids(cid))
    r = _query_single_conversation_row(cid)
    if r:
        db_status, not_fully_idle, killed = r[6] or "", r[11] or 0, r[12] or 0
    ls_data, _ = call_conversation_service("GetConversation", {"conversationId": cid}, timeout=2.0)
    ls_conv = (
        (ls_data or {}).get("conversation")
        or (ls_data if isinstance(ls_data, dict) and ls_data.get("id") else {})
    )
    ls_run = (ls_conv.get("state") or {}).get("runState", "")
    st, _ = _normalize_status(
        db_status, ls_run, not_fully_idle=not_fully_idle, killed=killed, has_running_subagents=has_running_sub
    )
    return st == "idle"


def _extract_handoff_summary(texts: list[str]) -> str:
    for txt in reversed(texts):
        m = re.search(
            re.escape(HANDOFF_BEGIN_MARK) + r"\s*([\s\S]*?)\s*" + re.escape(HANDOFF_END_MARK),
            txt,
        )
        if m and m.group(1).strip():
            return m.group(1).strip()[:24000]
    for txt in reversed(texts):
        if txt.strip():
            return txt.strip()[:24000]
    return ""


def _run_handoff_job(job_id: str) -> None:
    with _HANDOFF_LOCK:
        job = dict(_HANDOFF_JOBS.get(job_id) or {})
    if not job:
        return

    source_cid = job["source_conversation_id"]
    source_title = job["source_title"]
    project_id = job["project_id"]
    model = job["model"]
    new_title = job["title"]
    next_prompt = job["next_prompt"]
    archive_old = bool(job.get("archive_old"))

    try:
        base_lines, base_step = _read_transcript_baseline(source_cid)
        summary_req = (
            f"{HANDOFF_TRIGGER_PREFIX} 请停止其他操作、不要调用任何工具，仅基于当前会话已有记忆，"
            "用中文输出一份高密度交接摘要供新会话无缝接力。\n"
            f"请严格用 {HANDOFF_BEGIN_MARK} 与 {HANDOFF_END_MARK} 包裹正文，覆盖：\n"
            "1. 核心目标与约束（范围、红线、用户明确偏好）\n"
            "2. 已完成进度与关键改动（附精确文件路径、服务/配置状态）\n"
            "3. 已验证事实与关键踩坑（区分已证实与未验证边界）\n"
            "4. 当前状态与剩余未完成待办（按优先级列出下一步）"
        )
        ok, stdout, stderr = run_agentapi(
            ["send-message", "--title=OneTapHandoff", "--", source_cid, summary_req],
            timeout=20.0,
        )
        if not ok:
            _update_handoff_job(
                job_id,
                status="failed",
                stage="failed",
                error=f"向原会话发送交接指令失败: {stderr or stdout or 'agentapi 错误'}",
                finished_at=time.time(),
            )
            return

        # Phase 1: Wait for source conversation to emit summary and become idle
        tpath = _brain_dir_for(source_cid) / ".system_generated" / "logs" / "transcript.jsonl"
        deadline = time.time() + 120.0
        time.sleep(1.5)

        summary_text = ""
        last_error = ""
        saw_activity = False

        while time.time() < deadline:
            new_planners: list[str] = []
            has_done_marked = False
            if tpath.exists():
                lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
                for idx, ln in enumerate(lines):
                    if idx < base_lines:
                        continue
                    if not ln.strip():
                        continue
                    try:
                        obj = json.loads(ln)
                    except Exception:
                        continue
                    step_idx = int(obj.get("step_index") or 0)
                    if step_idx <= base_step and idx < base_lines:
                        continue
                    saw_activity = True
                    etype = obj.get("type")
                    if etype == "PLANNER_RESPONSE":
                        c = (obj.get("content") or "").strip()
                        if c:
                            new_planners.append(c)
                            if (
                                HANDOFF_BEGIN_MARK in c
                                and HANDOFF_END_MARK in c
                                and obj.get("status") == "DONE"
                            ):
                                has_done_marked = True
                    elif etype == "ERROR_MESSAGE":
                        last_error = str(obj.get("error") or obj.get("content") or "原会话推理报错")

            is_idle = _is_conversation_idle_now(source_cid)
            if has_done_marked and is_idle:
                summary_text = _extract_handoff_summary(new_planners)
                break
            if new_planners and is_idle:
                summary_text = _extract_handoff_summary(new_planners)
                break
            if last_error and is_idle and not new_planners:
                _update_handoff_job(
                    job_id,
                    status="failed",
                    stage="failed",
                    error=f"原会话生成摘要失败: {_truncate(last_error, 300)}",
                    finished_at=time.time(),
                )
                return
            if not saw_activity and is_idle and (time.time() - float(job["started_at"])) > 18.0:
                _update_handoff_job(
                    job_id,
                    status="failed",
                    stage="failed",
                    error="原会话未响应交接指令，请确认桌面端服务正常后重试",
                    finished_at=time.time(),
                )
                return
            time.sleep(1.2)

        if not summary_text:
            _update_handoff_job(
                job_id,
                status="failed",
                stage="failed",
                error="等待原会话生成交接摘要超时（120s），未创建新会话",
                finished_at=time.time(),
            )
            return

        # Phase 2: Mark source handoff summary turn as read so old session doesn't ping unread/notify
        try:
            src_act = _get_transcript_activity(source_cid)
            _mark_conversation_read(
                source_cid,
                src_act.get("last_reply_at") or "",
                int(src_act.get("last_step") or 0),
                activity=src_act,
            )
            with _HANDOFF_LOCK:
                sup = _HANDOFF_SUPPRESSED_SOURCES.get(source_cid)
                if sup is not None:
                    sup["summary_step"] = max(
                        int(sup.get("summary_step") or 0),
                        int(src_act.get("last_reply_step") or 0),
                        int(src_act.get("last_step") or 0),
                    )
        except Exception:
            pass

        # Assemble handoff prompt and create fresh conversation
        _update_handoff_job(
            job_id,
            stage="creating",
            message="正在创建同项目新会话…",
        )
        arts = list_artifacts(source_cid)[:12]
        src_bdir = _brain_dir_for(source_cid)
        ref_lines = [
            f"- 原会话 ID：`{source_cid}`（标题：{source_title}）",
            f"- 原会话日志：`{src_bdir / '.system_generated' / 'logs' / 'transcript.jsonl'}`",
        ]
        for a in arts:
            ref_lines.append(f"- 原会话产物：`{src_bdir / a['name']}`")

        next_instruction = next_prompt if next_prompt else HANDOFF_STANDBY_INSTRUCTION
        initial_prompt = (
            "以下是来自上一会话的上下文接力（如需核对完整细节可按需读取下方原会话路径）：\n"
            + "\n".join(ref_lines)
            + "\n\n---\n\n"
            + summary_text
            + "\n\n---\n\n[接力后的下一步指令]\n"
            + next_instruction
        )

        req_payload: dict[str, Any] = {
            "prompt": [{"text": initial_prompt}],
            "title": new_title,
        }
        if project_id and project_id not in ("outside-of-project", "default-cli-project"):
            req_payload["projectId"] = project_id
        if model:
            req_payload["model"] = model

        data, cs_err = call_conversation_service("CreateConversation", req_payload, timeout=15.0)
        new_cid = (data or {}).get("conversation", {}).get("id") or ""

        if not new_cid:
            args = ["new-conversation"]
            if model:
                args.append(f"--model={model}")
            if new_title:
                args.append(f"--title={new_title}")
            args.extend(["--", initial_prompt])
            ok2, out2, err2 = run_agentapi(args, timeout=20.0)
            if ok2:
                m_id = re.search(
                    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                    out2,
                )
                if m_id:
                    new_cid = m_id.group(0)
            if not new_cid:
                _update_handoff_job(
                    job_id,
                    status="failed",
                    stage="failed",
                    error=f"创建新会话失败: ConversationService({cs_err}); agentapi({err2 or out2})",
                    finished_at=time.time(),
                )
                return

        if not next_prompt:
            with _HANDOFF_LOCK:
                _HANDOFF_STANDBY_TARGETS[new_cid] = time.time()
        else:
            _mark_cid_auto_watched(new_cid)

        if archive_old:
            call_conversation_service(
                "UpdateConversation",
                {"conversationId": source_cid, "annotations": {"archived": True}},
                timeout=5.0,
            )
            _patch_ls_annotations_cache(source_cid, {"archived": True})

        log(
            f"Handoff {job_id} complete: {source_cid} -> {new_cid} "
            f"(project={project_id or 'default'}, model={model or 'default'}, archive_old={archive_old})"
        )
        _update_handoff_job(
            job_id,
            status="done",
            stage="done",
            message="接力完成，已创建新会话",
            new_conversation_id=new_cid,
            finished_at=time.time(),
        )
    except Exception as exc:
        log(f"Handoff {job_id} crashed: {exc}")
        _update_handoff_job(
            job_id,
            status="failed",
            stage="failed",
            error=f"接力执行异常: {exc}",
            finished_at=time.time(),
        )
    finally:
        try:
            src_act_end = _get_transcript_activity(source_cid)
            end_step = max(
                int(src_act_end.get("last_reply_step") or 0),
                int(src_act_end.get("last_step") or 0),
            )
        except Exception:
            end_step = 0
        with _HANDOFF_LOCK:
            sup = _HANDOFF_SUPPRESSED_SOURCES.get(source_cid)
            if sup is not None:
                sup["active"] = False
                sup["finished_at"] = time.time()
                sup["summary_step"] = max(int(sup.get("summary_step") or 0), end_step)


def start_handoff_job(
    source_cid: str,
    model: str = "",
    title: str = "",
    next_prompt: str = "",
    archive_old: bool = False,
) -> tuple[dict[str, Any] | None, int, str]:
    detail = get_conversation_detail(source_cid, limit=1)
    if detail is None:
        return None, 404, "原会话不存在"

    meta = detail["meta"]
    with _HANDOFF_LOCK:
        existing_id = _HANDOFF_BY_SOURCE.get(source_cid)
        if existing_id and existing_id in _HANDOFF_JOBS:
            existing = _HANDOFF_JOBS[existing_id]
            if existing["status"] == "running":
                return _serialize_handoff_job(existing), 200, ""

    if meta["status"] == "running":
        return None, 409, "当前会话仍在运行，请等本轮结束后再发起接力"

    eff_model = model.strip() or (detail.get("context_stats") or {}).get("model") or "gemini-4-neon-xhigh"
    eff_title = title.strip() or _suggest_handoff_title(meta["title"])
    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "source_conversation_id": source_cid,
        "source_title": meta["title"],
        "project_id": meta["project_id"],
        "project_name": meta["project_name"],
        "model": eff_model,
        "title": eff_title,
        "next_prompt": next_prompt.strip(),
        "archive_old": bool(archive_old),
        "status": "running",
        "stage": "summarizing",
        "message": "阶段 1/2：正在让原会话生成交接摘要…",
        "new_conversation_id": "",
        "error": "",
        "started_at": time.time(),
        "finished_at": 0.0,
    }
    with _HANDOFF_LOCK:
        _HANDOFF_JOBS[job_id] = job
        _HANDOFF_BY_SOURCE[source_cid] = job_id
        _HANDOFF_SUPPRESSED_SOURCES[source_cid] = {
            "active": True,
            "started_at": job["started_at"],
            "finished_at": 0.0,
            "summary_step": 0,
        }
        if len(_HANDOFF_JOBS) > 50:
            oldest = sorted(_HANDOFF_JOBS.items(), key=lambda kv: kv[1].get("started_at", 0.0))
            for k, _ in oldest[:-50]:
                _HANDOFF_JOBS.pop(k, None)
        if len(_HANDOFF_SUPPRESSED_SOURCES) > 100:
            oldest_s = sorted(
                _HANDOFF_SUPPRESSED_SOURCES.items(),
                key=lambda kv: float(kv[1].get("started_at") or 0.0),
            )
            for k, _ in oldest_s[:-60]:
                _HANDOFF_SUPPRESSED_SOURCES.pop(k, None)
        if len(_HANDOFF_STANDBY_TARGETS) > 100:
            oldest_t = sorted(_HANDOFF_STANDBY_TARGETS.items(), key=lambda kv: kv[1])
            for k, _ in oldest_t[:-60]:
                _HANDOFF_STANDBY_TARGETS.pop(k, None)

    th = threading.Thread(target=_run_handoff_job, args=(job_id,), daemon=True)
    th.start()
    return _serialize_handoff_job(job), 200, ""


def _should_suppress_turn_done_notification(
    cid: str,
    act: dict[str, Any],
    cur_step: int,
    now: float,
) -> bool:
    """Suppress internal handoff summary turns (old session) and standby-only init turns (new handoff session)."""
    if act.get("last_reply_is_handoff_summary"):
        return True
    prompt_kind = str(act.get("last_turn_prompt_kind") or "")
    if prompt_kind in ("handoff_summary_trigger", "handoff_standby_init"):
        return True
    with _HANDOFF_LOCK:
        sup = _HANDOFF_SUPPRESSED_SOURCES.get(cid)
        if sup:
            if sup.get("active"):
                return True
            summary_step = int(sup.get("summary_step") or 0)
            finished_at = float(sup.get("finished_at") or 0.0)
            if summary_step > 0 and cur_step > 0 and cur_step <= summary_step:
                return True
            if finished_at > 0 and (now - finished_at) < 90.0 and prompt_kind != "normal":
                return True
        standby_ts = _HANDOFF_STANDBY_TARGETS.get(cid)
        if standby_ts:
            if prompt_kind == "normal" or cur_step > 6 or (now - standby_ts) >= 600.0:
                _HANDOFF_STANDBY_TARGETS.pop(cid, None)
            else:
                _HANDOFF_STANDBY_TARGETS.pop(cid, None)
                return True
    return False


# ---------------------------------------------------------------------------
# Low-Overhead State Watcher & Notification Stream (Channel A Backend)
# ---------------------------------------------------------------------------

def _path_sig(p: Path) -> tuple[int, int]:
    try:
        st = p.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


def _transcript_path(cid: str) -> Path:
    return _brain_dir_for(cid) / ".system_generated" / "logs" / "transcript.jsonl"


def _normalize_hhmm(raw: Any, fallback: str) -> str:
    s = str(raw or "").strip()
    m = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", s)
    if not m:
        return fallback
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def _sanitize_notify_config(raw: Any) -> dict[str, Any]:
    cfg = dict(DEFAULT_NOTIFY_CONFIG)
    if isinstance(raw, dict):
        if "enabled" in raw:
            cfg["enabled"] = bool(raw["enabled"])
        scope = str(raw.get("scope") or cfg["scope"]).strip().lower()
        cfg["scope"] = scope if scope in ("all", "watched") else "all"
        for k in (
            "notify_turn_done",
            "notify_waiting_input",
            "notify_turn_error",
            "notify_context_high",
            "dnd_enabled",
        ):
            if k in raw:
                cfg[k] = bool(raw[k])
        if "context_threshold" in raw:
            try:
                th = float(raw["context_threshold"])
                cfg["context_threshold"] = round(min(0.95, max(0.50, th)), 2)
            except (TypeError, ValueError):
                pass
        cfg["dnd_start"] = _normalize_hhmm(raw.get("dnd_start"), cfg["dnd_start"])
        cfg["dnd_end"] = _normalize_hhmm(raw.get("dnd_end"), cfg["dnd_end"])
        wraw = raw.get("watched_cids")
        if isinstance(wraw, list):
            seen: set[str] = set()
            cleaned: list[str] = []
            for item in wraw:
                s = str(item or "").strip()
                if UUID_RE.match(s) and s not in seen:
                    seen.add(s)
                    cleaned.append(s)
                    if len(cleaned) >= 100:
                        break
            cfg["watched_cids"] = cleaned
    return cfg


def _save_notify_config_locked(cfg: dict[str, Any]) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = NOTIFY_CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, NOTIFY_CONFIG_PATH)
    except OSError as exc:
        log(f"save notify_config failed: {exc}")


def _load_notify_config() -> dict[str, Any]:
    global _NOTIFY_CONFIG_CACHE
    with _NOTIFY_LOCK:
        if _NOTIFY_CONFIG_CACHE is None:
            loaded: Any = None
            if NOTIFY_CONFIG_PATH.exists():
                try:
                    loaded = json.loads(NOTIFY_CONFIG_PATH.read_text(encoding="utf-8"))
                except Exception:
                    loaded = None
            _NOTIFY_CONFIG_CACHE = _sanitize_notify_config(loaded)
        return dict(_NOTIFY_CONFIG_CACHE)


def _update_notify_config(patch: dict[str, Any]) -> dict[str, Any]:
    global _NOTIFY_CONFIG_CACHE
    with _NOTIFY_LOCK:
        cur = _NOTIFY_CONFIG_CACHE or _sanitize_notify_config(None)
        merged = {**cur, **(patch or {})}
        updated = _sanitize_notify_config(merged)
        _NOTIFY_CONFIG_CACHE = updated
        _save_notify_config_locked(updated)
        _NOTIFY_COND.notify_all()
        return dict(updated)


def _mark_cid_auto_watched(cid: str) -> None:
    if not UUID_RE.match(cid):
        return
    now = time.time()
    with _NOTIFY_LOCK:
        _AUTO_WATCHED[cid] = now + AUTO_WATCH_TTL_SEC
        if len(_AUTO_WATCHED) > 200:
            expired = [k for k, exp in _AUTO_WATCHED.items() if exp <= now]
            for k in expired:
                _AUTO_WATCHED.pop(k, None)
    _WATCHER_WAKE.set()


def _set_cid_watched(cid: str, watched: bool) -> bool:
    global _NOTIFY_CONFIG_CACHE
    if not UUID_RE.match(cid):
        return False
    with _NOTIFY_LOCK:
        if _NOTIFY_CONFIG_CACHE is None:
            loaded = None
            if NOTIFY_CONFIG_PATH.exists():
                try:
                    loaded = json.loads(NOTIFY_CONFIG_PATH.read_text(encoding="utf-8"))
                except Exception:
                    loaded = None
            _NOTIFY_CONFIG_CACHE = _sanitize_notify_config(loaded)
        wlist = list(_NOTIFY_CONFIG_CACHE.get("watched_cids") or [])
        if watched:
            if cid not in wlist:
                wlist.insert(0, cid)
            _AUTO_WATCHED[cid] = time.time() + AUTO_WATCH_TTL_SEC
        else:
            wlist = [x for x in wlist if x != cid]
            _AUTO_WATCHED.pop(cid, None)
        _NOTIFY_CONFIG_CACHE["watched_cids"] = wlist[:100]
        _save_notify_config_locked(_NOTIFY_CONFIG_CACHE)
        _NOTIFY_COND.notify_all()
    _WATCHER_WAKE.set()
    return watched


def _is_cid_watched(cid: str, cfg: dict[str, Any] | None = None) -> bool:
    if not cid:
        return False
    now = time.time()
    with _NOTIFY_LOCK:
        c = cfg or _NOTIFY_CONFIG_CACHE
        if c is None:
            c = _sanitize_notify_config(None)
        if cid in (c.get("watched_cids") or []):
            return True
        return _AUTO_WATCHED.get(cid, 0.0) > now


def _is_in_dnd(cfg: dict[str, Any]) -> bool:
    if not cfg.get("dnd_enabled"):
        return False
    try:
        sh, sm = (int(x) for x in str(cfg.get("dnd_start", "23:00")).split(":"))
        eh, em = (int(x) for x in str(cfg.get("dnd_end", "08:00")).split(":"))
    except Exception:
        return False
    now_local = datetime.now()
    cur_m = now_local.hour * 60 + now_local.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def _emit_notification_event(
    event_type: str,
    cid: str,
    title: str,
    project_name: str,
    headline: str,
    body: str,
    *,
    watched: bool,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    global _NOTIFY_NEXT_ID
    cfg = _load_notify_config()
    if not cfg.get("enabled", True):
        return None
    type_toggle = {
        "turn_done": "notify_turn_done",
        "waiting_input": "notify_waiting_input",
        "turn_error": "notify_turn_error",
        "context_high": "notify_context_high",
    }.get(event_type)
    if type_toggle and not cfg.get(type_toggle, True):
        return None

    silent = _is_in_dnd(cfg)
    with _NOTIFY_LOCK:
        ev_id = _NOTIFY_NEXT_ID
        _NOTIFY_NEXT_ID += 1
        ev: dict[str, Any] = {
            "id": ev_id,
            "type": event_type,
            "conversation_id": cid,
            "title": title,
            "project_name": project_name,
            "headline": headline,
            "body": body,
            "watched": watched,
            "silent": silent,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ts": round(time.time(), 3),
        }
        if extra:
            ev.update(extra)
        _NOTIFY_EVENTS.append(ev)
        _NOTIFY_COND.notify_all()
    _bump_board_state_version()
    return ev


def _get_watch_summary_and_events(
    since_id: int = 0,
    scope: str = "",
    limit: int = 30,
) -> dict[str, Any]:
    cfg = _load_notify_config()
    eff_scope = scope if scope in ("all", "watched") else str(cfg.get("scope") or "all")
    with _NOTIFY_LOCK:
        latest_id = _NOTIFY_NEXT_ID - 1
        summary = dict(_WATCH_SUMMARY)
        stats = dict(_WATCHER_STATS)
        events = [
            ev
            for ev in _NOTIFY_EVENTS
            if ev["id"] > since_id and (eff_scope != "watched" or ev.get("watched"))
        ]
    if limit > 0 and len(events) > limit:
        events = events[-limit:]
    return {
        "latest_id": latest_id,
        "scope": eff_scope,
        "watch_state": summary,
        "events": events,
        "watcher_stats": stats,
    }


def _notification_watcher_loop() -> None:
    """Zero-idle-cost state observer for Channel A notifications (stat-gated, tail-only)."""
    wal_path = Path(str(DB_PATH) + "-wal")
    cli_wal_path = Path(str(CLI_DB_PATH) + "-wal")
    initialized = False
    last_db_sig: tuple[tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]] = (
        (0, 0),
        (0, 0),
        (0, 0),
        (0, 0),
    )
    last_tracked_sigs: dict[str, tuple[int, int]] = {}
    snapshots: dict[str, dict[str, Any]] = {}
    notified_ask: set[tuple[str, int]] = set()
    notified_err: set[tuple[str, int]] = set()
    notified_ctx: set[str] = set()
    tracked_cids: list[str] = []

    while True:
        _WATCHER_WAKE.wait(WATCHER_INTERVAL_SEC)
        woken = _WATCHER_WAKE.is_set()
        _WATCHER_WAKE.clear()

        now = time.time()
        _WATCHER_STATS["ticks"] += 1
        _WATCHER_STATS["last_tick_at"] = round(now, 3)

        if not DB_PATH.exists() and not CLI_DB_PATH.exists() and not _CLI_BACKEND.list_active_runs():
            continue

        cur_db_sig = (
            _path_sig(DB_PATH),
            _path_sig(wal_path),
            _path_sig(CLI_DB_PATH),
            _path_sig(cli_wal_path),
        )
        cur_tracked_sigs: dict[str, tuple[int, int]] = {}
        changed_cids: set[str] = set()
        for cid in tracked_cids:
            sig = _path_sig(_transcript_path(cid))
            cur_tracked_sigs[cid] = sig
            if last_tracked_sigs.get(cid) != sig:
                changed_cids.add(cid)

        if initialized and not woken and cur_db_sig == last_db_sig and not changed_cids:
            continue

        t0 = time.perf_counter()
        try:
            merged_rows = _query_merged_conversation_rows(limit=120)
            rows = [
                (r[0], r[1], r[2], r[3], r[4], r[6], r[8], r[9], r[10], r[11])
                for r in merged_rows
            ]
        except Exception as exc:
            log(f"notification watcher db read error: {exc}")
            continue

        sub_running: dict[str, int] = {}
        for r in rows:
            pid_parent = r[7] or ""
            if pid_parent:
                if r[5] == "CASCADE_RUN_STATUS_RUNNING" or (bool(r[8]) and not bool(r[9])):
                    sub_running[pid_parent] = sub_running.get(pid_parent, 0) + 1

        projects_map = load_projects_map()
        with _CONV_CACHE_LOCK:
            ls_by_id = dict(_CONV_LIST_CACHE["active"]["by_id"])
        cfg = _load_notify_config()
        ctx_threshold = float(cfg.get("context_threshold") or 0.80)

        running_ids: list[str] = []
        waiting_ids: list[str] = []
        next_tracked: list[str] = []
        main_seen = 0

        for r in rows:
            (
                cid,
                db_title,
                db_preview,
                db_step,
                last_mod,
                db_status,
                pid,
                parent_id,
                not_fully_idle,
                killed,
            ) = r
            if parent_id:
                continue
            main_seen += 1
            if main_seen > 60:
                break

            ls_item = ls_by_id.get(cid)
            ann = (ls_item or {}).get("annotations") or {}
            if ann.get("archived"):
                continue

            prev = snapshots.get(cid)
            has_run_sub = sub_running.get(cid, 0) > 0
            raw_status, raw_detail = _normalize_status(
                db_status or "",
                "",
                not_fully_idle=not_fully_idle or 0,
                killed=killed or 0,
                has_running_subagents=has_run_sub,
            )
            watched = _is_cid_watched(cid, cfg)

            need_activity = (
                raw_status == "running"
                or (prev is not None and (prev["status"] == "running" or prev["waiting_input"]))
                or cid in changed_cids
                or watched
                or (not initialized and main_seen <= 20)
                or main_seen <= 10
            )
            if not need_activity:
                continue

            act = _get_transcript_activity(cid)
            eff_status, status_detail = _apply_recent_send_bridge(
                cid, raw_status, raw_detail, act
            )
            if _CLI_BACKEND.is_running(cid):
                eff_status, status_detail = "running", "cli_running"
            waiting_input = bool(act.get("waiting_input"))
            pending_q_step = int(act.get("pending_question_step") or 0)
            pending_q_preview = str(act.get("pending_question_preview") or "")
            has_recent_err = bool(act.get("has_recent_error"))
            last_err_step = int(act.get("last_error_step") or 0)
            last_err_text = str(act.get("last_error") or "")
            ctx_ratio = act.get("context_ratio")
            reply_step = int(act.get("last_reply_step") or 0)
            reply_ts = float(act.get("last_reply_ts") or 0.0)
            last_step = max(int(db_step or 0), int(act.get("last_step") or 0))

            pinfo = projects_map.get(pid or "outside-of-project") or {
                "name": (pid or "未分类")[:12]
            }
            display_title = (
                ann.get("title") or db_title or db_preview or f"会话 {cid[:8]}"
            ).strip()

            if eff_status == "running":
                running_ids.append(cid)
            if waiting_input:
                waiting_ids.append(cid)
            if eff_status == "running" or waiting_input or watched or main_seen <= 10:
                if len(next_tracked) < 25:
                    next_tracked.append(cid)

            running_since = (
                prev["running_since"]
                if (prev and prev["status"] == "running" and eff_status == "running")
                else (now if eff_status == "running" else 0.0)
            )

            if not initialized:
                if waiting_input and pending_q_step > 0:
                    notified_ask.add((cid, pending_q_step))
                if has_recent_err and last_err_step > 0:
                    notified_err.add((cid, last_err_step))
                if ctx_ratio is not None and ctx_ratio >= ctx_threshold:
                    notified_ctx.add(cid)
            else:
                if waiting_input and pending_q_step > 0 and (cid, pending_q_step) not in notified_ask:
                    notified_ask.add((cid, pending_q_step))
                    _emit_notification_event(
                        "waiting_input",
                        cid,
                        display_title,
                        pinfo["name"],
                        f"等你拍板 · {display_title}",
                        pending_q_preview or "桌面端 ask_question 等待确认",
                        watched=watched,
                        extra={"step_index": pending_q_step},
                    )

                if (
                    has_recent_err
                    and last_err_step > 0
                    and (cid, last_err_step) not in notified_err
                    and (prev is None or last_err_step > prev["last_error_step"])
                ):
                    notified_err.add((cid, last_err_step))
                    _emit_notification_event(
                        "turn_error",
                        cid,
                        display_title,
                        pinfo["name"],
                        f"执行出错 · {display_title}",
                        last_err_text or "桌面端会话出现异常",
                        watched=watched,
                        extra={"step_index": last_err_step},
                    )

                if (
                    prev is not None
                    and prev["status"] == "running"
                    and eff_status == "idle"
                    and not waiting_input
                    and (
                        reply_step > prev["last_reply_step"]
                        or reply_ts > prev["last_reply_ts"] + 0.5
                        or last_step > prev["last_step"]
                    )
                ):
                    eff_step = reply_step or last_step
                    if not _should_suppress_turn_done_notification(cid, act, eff_step, now):
                        dur_sec = (
                            max(1, int(now - prev["running_since"]))
                            if prev["running_since"] > 0
                            else 0
                        )
                        dur_txt = f"（耗时 {dur_sec}s）" if dur_sec > 0 else ""
                        summary_txt = str(act.get("last_summary") or "已完成本轮回复")
                        _emit_notification_event(
                            "turn_done",
                            cid,
                            display_title,
                            pinfo["name"],
                            f"已完成 · {display_title}",
                            f"{summary_txt}{dur_txt}",
                            watched=watched,
                            extra={"duration_sec": dur_sec, "step_index": eff_step},
                        )

                if ctx_ratio is not None:
                    if (
                        ctx_ratio >= ctx_threshold
                        and cid not in notified_ctx
                        and not _should_suppress_turn_done_notification(cid, act, reply_step or last_step, now)
                    ):
                        notified_ctx.add(cid)
                        pct = int(round(ctx_ratio * 100))
                        _emit_notification_event(
                            "context_high",
                            cid,
                            display_title,
                            pinfo["name"],
                            f"上下文已达 {pct}% · {display_title}",
                            "建议在合适节点使用一键接力开启 0% 上下文新会话",
                            watched=watched,
                            extra={"context_ratio": ctx_ratio},
                        )
                    elif ctx_ratio < max(0.3, ctx_threshold - 0.15) and cid in notified_ctx:
                        notified_ctx.discard(cid)

            snapshots[cid] = {
                "status": eff_status,
                "status_detail": status_detail,
                "waiting_input": waiting_input,
                "pending_question_step": pending_q_step,
                "last_reply_step": reply_step,
                "last_reply_ts": reply_ts,
                "last_step": last_step,
                "last_error_step": last_err_step,
                "running_since": running_since,
            }

        if len(snapshots) > 150:
            keep = set(next_tracked) | set(running_ids) | set(waiting_ids)
            for old_cid in list(snapshots.keys()):
                if old_cid not in keep and len(snapshots) > 100:
                    snapshots.pop(old_cid, None)
        if len(notified_ask) > 400:
            notified_ask.clear()
        if len(notified_err) > 400:
            notified_err.clear()

        tracked_cids = next_tracked
        last_db_sig = cur_db_sig
        last_tracked_sigs = {c: _path_sig(_transcript_path(c)) for c in tracked_cids}
        initialized = True

        scan_ms = round((time.perf_counter() - t0) * 1000, 2)
        with _NOTIFY_LOCK:
            prev_summary_key = (
                _WATCH_SUMMARY["running_count"],
                _WATCH_SUMMARY["waiting_count"],
                tuple(_WATCH_SUMMARY["running_ids"]),
                tuple(_WATCH_SUMMARY["waiting_ids"]),
            )
            _WATCH_SUMMARY["running_count"] = len(running_ids)
            _WATCH_SUMMARY["waiting_count"] = len(waiting_ids)
            _WATCH_SUMMARY["running_ids"] = running_ids
            _WATCH_SUMMARY["waiting_ids"] = waiting_ids
            _WATCH_SUMMARY["updated_at"] = round(now, 3)
            _WATCHER_STATS["scans"] += 1
            _WATCHER_STATS["last_scan_ms"] = scan_ms
            new_summary_key = (
                len(running_ids),
                len(waiting_ids),
                tuple(running_ids),
                tuple(waiting_ids),
            )
            if new_summary_key != prev_summary_key:
                _NOTIFY_COND.notify_all()


def _start_notification_watcher() -> None:
    global _WATCHER_STARTED
    with _NOTIFY_LOCK:
        if _WATCHER_STARTED:
            return
        _WATCHER_STARTED = True
    t = threading.Thread(
        target=_notification_watcher_loop,
        name="notify-watcher",
        daemon=True,
    )
    t.start()


# ---------------------------------------------------------------------------
# HTTP Server & Request Handler
# ---------------------------------------------------------------------------

class BoardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class BoardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _drain_request_body(self, max_drain: int = 256 * 1024) -> None:
        if getattr(self, "_body_consumed", False):
            return
        self._body_consumed = True
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.close_connection = True
            return
        if length <= 0:
            return
        if length > max_drain:
            self.close_connection = True
            return
        try:
            self.rfile.read(length)
        except Exception:
            self.close_connection = True

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if self.command in ("POST", "PATCH", "PUT"):
            self._drain_request_body()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, max_bytes: int = 128 * 1024) -> tuple[dict[str, Any] | None, str | None]:
        self._body_consumed = True
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.close_connection = True
            return None, "Invalid Content-Length"
        if length <= 0 or length > max_bytes:
            if length > 0:
                self.close_connection = True
            return None, "请求体大小超出限制"
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, "无效的 JSON 请求体"
        if not isinstance(data, dict):
            return None, "JSON 必须为对象"
        return data, None

    def do_OPTIONS(self) -> None:
        self._body_consumed = False
        self._drain_request_body()
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _extract_request_token(self, qs: dict[str, list[str]] | None = None) -> str:
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            return auth_hdr[7:].strip()
        hdr_tok = (self.headers.get("X-Board-Token") or "").strip()
        if hdr_tok:
            return hdr_tok
        raw_cookie = self.headers.get("Cookie") or ""
        if raw_cookie:
            c = SimpleCookie()
            try:
                c.load(raw_cookie)
                m = c.get(AUTH_COOKIE_NAME)
                if m and m.value:
                    return m.value.strip()
            except Exception:
                pass
        if qs:
            qtok = (qs.get("token") or [""])[0].strip()
            if qtok:
                return qtok
        return ""

    def _is_authenticated(self, qs: dict[str, list[str]] | None = None) -> bool:
        if not _auth_enabled():
            return True
        return _is_token_valid(self._extract_request_token(qs))

    def _require_auth(self, qs: dict[str, list[str]] | None = None) -> bool:
        if self._is_authenticated(qs):
            return True
        self._send_json(
            401,
            {"error": "未授权，请先输入访问口令", "auth_required": True},
        )
        return False

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        root = WEB_DIR.resolve()
        target = (WEB_DIR / clean).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            self._send_json(404, {"error": "Not found"})
            return
        if not target.is_file():
            self._send_json(404, {"error": "Not found"})
            return
        mime, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".json":
            mime = "application/manifest+json; charset=utf-8"
        elif target.suffix == ".js":
            mime = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            mime = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            mime = "text/html; charset=utf-8"
        elif target.suffix == ".svg":
            mime = "image/svg+xml"
        elif target.suffix == ".png":
            mime = "image/png"
        else:
            mime = mime or "application/octet-stream"

        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache" if target.suffix in (".html", ".js", ".css") else "public, max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _handle_sse(self, query: dict[str, list[str]]) -> None:
        cid = (query.get("conversation_id") or [""])[0].strip()
        if cid and not UUID_RE.match(cid):
            self._send_json(400, {"error": "无效的 conversation_id"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def _sig(p: Path) -> tuple[int, int]:
            try:
                st = p.stat()
                return st.st_mtime_ns, st.st_size
            except OSError:
                return 0, 0

        def _conv_db_sig(target_cid: str) -> tuple[Any, ...]:
            if not target_cid:
                return ()
            try:
                row = _query_single_conversation_row(target_cid)
                r = (row[6], row[11], row[12], row[3]) if row else None
                sub_rows = _query_subagent_rows(target_cid, limit=8)
                sub_sig = tuple(
                    (
                        sr[0],
                        sr[3],
                        sr[4],
                        sr[6],
                        sr[7],
                        _sig(_transcript_path(sr[0]))
                        if (sr[3] == "CASCADE_RUN_STATUS_RUNNING" or (sr[6] and not sr[7]))
                        else (0, 0),
                    )
                    for sr in sub_rows
                )
                return (r, sub_sig, _CLI_BACKEND.get_run_version(target_cid))
            except Exception:
                return ()

        wal_path = Path(str(DB_PATH) + "-wal")
        cli_wal_path = Path(str(CLI_DB_PATH) + "-wal")

        def _current_conv_paths(target_cid: str) -> tuple[Path, Path]:
            bd = _brain_dir_for(target_cid)
            return bd / ".system_generated" / "logs" / "transcript.jsonl", bd

        last_db_sig = (
            _sig(DB_PATH),
            _sig(wal_path),
            _sig(CLI_DB_PATH),
            _sig(cli_wal_path),
        )
        last_state_ver = _BOARD_STATE_VERSION
        if cid:
            tpath0, cdir0 = _current_conv_paths(cid)
            last_conv_sig: tuple[Any, ...] | None = (_sig(tpath0), _sig(cdir0), _conv_db_sig(cid))
        else:
            last_conv_sig = None
        last_ping = time.time()

        try:
            self.wfile.write(b"event: connected\ndata: {}\n\n")
            self.wfile.flush()
            while True:
                time.sleep(1.2)
                cur_db_sig = (
                    _sig(DB_PATH),
                    _sig(wal_path),
                    _sig(CLI_DB_PATH),
                    _sig(cli_wal_path),
                )
                cur_state_ver = _BOARD_STATE_VERSION
                db_changed = cur_db_sig != last_db_sig
                state_changed = cur_state_ver != last_state_ver
                if db_changed or state_changed:
                    last_db_sig = cur_db_sig
                    last_state_ver = cur_state_ver
                    self.wfile.write(b"event: list_updated\ndata: {}\n\n")
                    self.wfile.flush()

                if cid:
                    tpath, cdir = _current_conv_paths(cid)
                    prev_sub_active = bool(
                        last_conv_sig
                        and len(last_conv_sig) >= 3
                        and last_conv_sig[2]
                        and len(last_conv_sig[2]) >= 2
                        and any(
                            x[1] == "CASCADE_RUN_STATUS_RUNNING" or (x[3] and not x[4])
                            for x in last_conv_sig[2][1]
                        )
                    )
                    cur_row_sig = (
                        _conv_db_sig(cid)
                        if (db_changed or state_changed or prev_sub_active or _CLI_BACKEND.is_running(cid))
                        else (last_conv_sig[2] if last_conv_sig else ())
                    )
                    cur_conv_sig = (_sig(tpath), _sig(cdir), cur_row_sig)
                    if cur_conv_sig != last_conv_sig:
                        last_conv_sig = cur_conv_sig
                        self.wfile.write(
                            f'event: conv_updated\ndata: {{"id":"{cid}"}}\n\n'.encode("utf-8")
                        )
                        self.wfile.flush()

                now = time.time()
                if now - last_ping >= 15.0:
                    last_ping = now
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _handle_notification_sse(self, query: dict[str, list[str]]) -> None:
        raw_since = (query.get("since") or ["0"])[0].strip()
        try:
            last_sent_id = max(0, int(raw_since))
        except ValueError:
            last_sent_id = 0
        scope_param = (query.get("scope") or [""])[0].strip().lower()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def _send_evt(name: str, payload: dict[str, Any], ev_id: int | None = None) -> None:
            chunks: list[str] = []
            if ev_id is not None:
                chunks.append(f"id: {ev_id}\n")
            chunks.append(f"event: {name}\n")
            chunks.append(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n")
            self.wfile.write("".join(chunks).encode("utf-8"))
            self.wfile.flush()

        try:
            init_pack = _get_watch_summary_and_events(
                since_id=last_sent_id, scope=scope_param, limit=50
            )
            if last_sent_id > init_pack["latest_id"]:
                # Sidecar restarted and reset in-memory event ID sequence
                last_sent_id = init_pack["latest_id"]
            _send_evt(
                "connected",
                {
                    "latest_id": init_pack["latest_id"],
                    "scope": init_pack["scope"],
                    "watch_state": init_pack["watch_state"],
                },
            )
            last_state_key = (
                init_pack["watch_state"]["running_count"],
                init_pack["watch_state"]["waiting_count"],
                tuple(init_pack["watch_state"]["running_ids"]),
                tuple(init_pack["watch_state"]["waiting_ids"]),
            )
            for ev in init_pack["events"]:
                _send_evt("notification", ev, ev_id=ev["id"])
                last_sent_id = max(last_sent_id, int(ev["id"]))
            if raw_since == "0" and not init_pack["events"]:
                last_sent_id = init_pack["latest_id"]

            while True:
                with _NOTIFY_COND:
                    _NOTIFY_COND.wait(timeout=15.0)
                    cfg = _NOTIFY_CONFIG_CACHE or _sanitize_notify_config(None)
                    eff_scope = (
                        scope_param
                        if scope_param in ("all", "watched")
                        else str(cfg.get("scope") or "all")
                    )
                    new_events = [
                        ev
                        for ev in _NOTIFY_EVENTS
                        if ev["id"] > last_sent_id
                        and (eff_scope != "watched" or ev.get("watched"))
                    ]
                    ws = dict(_WATCH_SUMMARY)
                for ev in new_events:
                    _send_evt("notification", ev, ev_id=ev["id"])
                    last_sent_id = max(last_sent_id, int(ev["id"]))
                cur_state_key = (
                    ws["running_count"],
                    ws["waiting_count"],
                    tuple(ws["running_ids"]),
                    tuple(ws["waiting_ids"]),
                )
                if cur_state_key != last_state_key:
                    last_state_key = cur_state_key
                    _send_evt("watch_state", ws)
                elif not new_events:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            eff_backend = _effective_send_backend()
            self._send_json(
                200,
                {
                    "ok": True,
                    "auth_required": _auth_enabled(),
                    "version": SERVER_VERSION,
                    "sidecar_id": SIDECAR_ID,
                    "platform": sys.platform,
                    "send_backend": eff_backend,
                    "send_backend_mode": SEND_BACKEND_MODE,
                    "ls_ready": bool(_ls_address() and _csrf_token()),
                    "agentapi_ready": bool(_agentapi_bin()),
                    "cli_ready": bool(_CLI_BACKEND.cli_bin),
                    "cli_active_runs": len(_CLI_BACKEND.list_active_runs()),
                    "stop_hook_ready": _is_stop_hook_configured(),
                },
            )
            return

        if path == "/api/auth/me":
            authed = self._is_authenticated(qs)
            if not authed:
                self._send_json(
                    200,
                    {
                        "authenticated": False,
                        "auth_required": True,
                        "version": SERVER_VERSION,
                    },
                )
                return
            eff_backend = _effective_send_backend()
            self._send_json(
                200,
                {
                    "authenticated": True,
                    "auth_required": _auth_enabled(),
                    "version": SERVER_VERSION,
                    "capabilities": {
                        "send_backend": eff_backend,
                        "can_send_message": eff_backend in ("sidecar", "cli"),
                        "can_create_conversation": eff_backend in ("sidecar", "cli"),
                        "can_update_annotations": bool(_ls_address() and _csrf_token()),
                        "can_upload": True,
                        "can_notifications": True,
                        "can_stop": _is_stop_hook_configured() or eff_backend == "cli",
                    },
                },
            )
            return

        # Static PWA assets & HTML shell (public, API data protected by token)
        if not path.startswith("/api/"):
            if path in ("/", "/index.html", "/manifest.json", "/icon.svg", "/icon-192.png", "/icon-512.png", "/styles.css", "/app.js"):
                self._serve_static(path)
                return
            self._serve_static("/index.html")
            return

        if not self._require_auth(qs):
            return

        # Serve uploaded attachments safely
        m_up = re.match(r"^/api/uploads/([^/]+)/([^/]+)$", path)
        if m_up:
            scope = m_up.group(1)
            stored_name = urllib.parse.unquote(m_up.group(2))
            fpath = _resolve_upload_file(scope, stored_name)
            if not fpath or not fpath.is_file():
                self._send_json(404, {"error": "附件不存在"})
                return
            ext = fpath.suffix.lower()
            if ext in INLINE_IMAGE_EXTS:
                mime, _ = mimetypes.guess_type(str(fpath))
                mime = mime or "application/octet-stream"
                disposition = "inline"
            else:
                mime = "application/octet-stream"
                safe_dl = urllib.parse.quote(stored_name)
                disposition = f"attachment; filename*=UTF-8''{safe_dl}"
            try:
                data = fpath.read_bytes()
            except OSError as exc:
                self._send_json(500, {"error": f"读取附件失败: {exc}"})
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", disposition)
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/events":
            self._handle_sse(qs)
            return

        if path == "/api/notifications/stream":
            self._handle_notification_sse(qs)
            return

        if path == "/api/notifications/recent":
            try:
                since_id = max(0, int((qs.get("since") or ["0"])[0]))
            except ValueError:
                since_id = 0
            try:
                limit = max(1, min(100, int((qs.get("limit") or ["30"])[0])))
            except ValueError:
                limit = 30
            scope = (qs.get("scope") or [""])[0].strip().lower()
            self._send_json(
                200,
                _get_watch_summary_and_events(since_id=since_id, scope=scope, limit=limit),
            )
            return

        if path == "/api/notifications/config":
            self._send_json(200, {"config": _load_notify_config()})
            return

        if path == "/api/conversations":
            project_id = (qs.get("project_id") or [""])[0].strip()
            status_filter = (qs.get("status") or [""])[0].strip()
            q = (qs.get("q") or [""])[0].strip()
            include_archived = (qs.get("include_archived") or ["0"])[0] == "1"
            include_subagents = (qs.get("include_subagents") or ["0"])[0] == "1"
            try:
                limit = int((qs.get("limit") or ["80"])[0])
            except ValueError:
                limit = 80
            try:
                data = list_projects_and_conversations(
                    project_id=project_id,
                    status_filter=status_filter,
                    query=q,
                    include_archived=include_archived,
                    include_subagents=include_subagents,
                    limit=limit,
                )
                self._send_json(200, data)
            except Exception as exc:
                self._send_json(500, {"error": f"读取会话列表失败: {exc}"})
            return

        m_hf = re.match(r"^/api/handoffs/([0-9a-fA-F]{8,32})$", path)
        if m_hf:
            job = get_handoff_job(m_hf.group(1))
            if not job:
                self._send_json(404, {"error": "接力任务不存在"})
                return
            self._send_json(200, {"job": job})
            return

        # /api/conversations/<cid> or /api/conversations/<cid>/artifacts/<name>
        m_art = re.match(r"^/api/conversations/([^/]+)/artifacts/([^/]+)$", path)
        if m_art:
            cid = m_art.group(1)
            fname = urllib.parse.unquote(m_art.group(2))
            if not UUID_RE.match(cid) or not SAFE_FILENAME_RE.match(fname):
                self._send_json(400, {"error": "非法参数"})
                return
            cdir = _brain_dir_for(cid).resolve()
            fpath = (cdir / fname).resolve()
            try:
                fpath.relative_to(cdir)
            except ValueError:
                self._send_json(404, {"error": "Artifact 不存在"})
                return
            if not fpath.is_file():
                self._send_json(404, {"error": "Artifact 不存在"})
                return
            if fpath.stat().st_size > 512 * 1024:
                text = fpath.read_text(encoding="utf-8", errors="replace")[: 512 * 1024] + "\n\n*(文档过大已截断)*"
            else:
                text = fpath.read_text(encoding="utf-8", errors="replace")
            self._send_json(200, {"name": fname, "content": text})
            return

        m_conv = re.match(r"^/api/conversations/([^/]+)$", path)
        if m_conv:
            cid = m_conv.group(1)
            if not UUID_RE.match(cid):
                self._send_json(400, {"error": "无效的会话 ID"})
                return
            try:
                limit = int((qs.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            before_raw = (qs.get("before_index") or [""])[0].strip()
            before_index = int(before_raw) if before_raw.isdigit() else None
            mark_read = (qs.get("mark_read") or ["0"])[0] == "1"
            detail = get_conversation_detail(
                cid, limit=limit, before_index=before_index, mark_read=mark_read
            )
            if detail is None:
                self._send_json(404, {"error": "会话不存在"})
                return
            self._send_json(200, detail)
            return

        self._send_json(404, {"error": "接口不存在"})

    def do_POST(self) -> None:
        self._body_consumed = False
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/auth/login":
            if not _auth_enabled():
                self._send_json(200, {"ok": True, "authenticated": True, "auth_required": False})
                return
            body, err = self._read_json_body(4096)
            if err or not body:
                self._send_json(400, {"error": err or "参数错误"})
                return
            candidate = str(body.get("token") or "").strip()
            if not _is_token_valid(candidate):
                self._send_json(401, {"error": "访问口令不正确", "auth_required": True})
                return
            cookie_val = (
                f"{AUTH_COOKIE_NAME}={ACCESS_TOKEN}; Path=/; HttpOnly; SameSite=Lax; "
                f"Max-Age={AUTH_COOKIE_MAX_AGE}"
            )
            self._send_json(
                200,
                {"ok": True, "authenticated": True, "auth_required": True},
                extra_headers={"Set-Cookie": cookie_val},
            )
            return

        if path == "/api/auth/logout":
            self._drain_request_body()
            cookie_val = f"{AUTH_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            self._send_json(
                200,
                {"ok": True, "authenticated": not _auth_enabled()},
                extra_headers={"Set-Cookie": cookie_val},
            )
            return

        if not self._require_auth(qs):
            return

        if path == "/api/uploads":
            qs = urllib.parse.parse_qs(parsed.query)
            req_scope = (qs.get("conversation_id") or ["drafts"])[0].strip() or "drafts"
            if not _is_valid_upload_scope(req_scope):
                self._send_json(400, {"error": "无效的会话标识"})
                return
            self._body_consumed = True
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.close_connection = True
                self._send_json(400, {"error": "缺少有效的 Content-Length"})
                return
            if length <= 0:
                self._send_json(400, {"error": "文件内容为空"})
                return
            if length > MAX_UPLOAD_BYTES:
                self.close_connection = True
                self._send_json(
                    413,
                    {"error": f"单个文件不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"},
                )
                return

            raw_filename = self.headers.get("X-Filename") or (qs.get("filename") or [""])[0]
            mime = (self.headers.get("Content-Type") or "application/octet-stream").split(";", 1)[0].strip().lower()
            display_name, stored_name = _sanitize_upload_filename(raw_filename, mime)
            target = _resolve_upload_file(req_scope, stored_name)
            if not target:
                self._send_json(400, {"error": "非法文件名"})
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.with_name(f".{stored_name}.{uuid.uuid4().hex[:6]}.tmp")
            written = 0
            try:
                with tmp_path.open("wb") as fp:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk:
                            break
                        fp.write(chunk)
                        written += len(chunk)
                        remaining -= len(chunk)
                if written != length:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    self.close_connection = True
                    self._send_json(400, {"error": "文件上传未完整送达，请重试"})
                    return
                os.replace(tmp_path, target)
            except Exception as exc:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self.close_connection = True
                self._send_json(500, {"error": f"保存文件失败: {exc}"})
                return

            ext = target.suffix.lower()
            guessed_mime, _ = mimetypes.guess_type(str(target))
            eff_mime = mime if mime and mime != "application/octet-stream" else (guessed_mime or "application/octet-stream")
            is_image = ext in IMAGE_EXTS or eff_mime.startswith("image/")
            att_id = f"{req_scope}/{stored_name}"
            log(f"Uploaded attachment {att_id} ({_format_file_size(written)}, {eff_mime})")
            self._send_json(
                200,
                {
                    "ok": True,
                    "attachment": {
                        "id": att_id,
                        "scope": req_scope,
                        "stored_name": stored_name,
                        "name": display_name,
                        "path": str(target),
                        "url": f"/api/uploads/{req_scope}/{urllib.parse.quote(stored_name)}",
                        "mime": eff_mime,
                        "size": written,
                        "is_image": is_image,
                    },
                },
            )
            return

        if path == "/api/conversations/mark-all-read":
            self._drain_request_body()
            _mark_all_read()
            self._send_json(200, {"ok": True})
            return

        m_read = re.match(r"^/api/conversations/([^/]+)/read$", path)
        if m_read:
            cid = m_read.group(1)
            if not UUID_RE.match(cid):
                self._send_json(400, {"error": "无效的会话 ID"})
                return
            body, err = self._read_json_body(4096)
            if err or not body:
                self._send_json(400, {"error": err or "参数错误"})
                return
            is_read = bool(body.get("read", True))
            if is_read:
                last_mod, step_cnt = "", 0
                r = _query_single_conversation_row(cid)
                if r:
                    last_mod, step_cnt = str(r[4] or ""), int(r[3] or 0)
                _mark_conversation_read(cid, last_mod, step_cnt)
            else:
                _set_conversation_unread(cid)
            self._send_json(200, {"ok": True, "read": is_read})
            return

        if path == "/api/notifications/config":
            body, err = self._read_json_body(16 * 1024)
            if err or body is None:
                self._send_json(400, {"error": err or "参数错误"})
                return
            updated = _update_notify_config(body)
            self._send_json(200, {"ok": True, "config": updated})
            return

        if path == "/api/notifications/watch":
            body, err = self._read_json_body(4096)
            if err or not body:
                self._send_json(400, {"error": err or "参数错误"})
                return
            cid = str(body.get("conversation_id") or "").strip()
            if not UUID_RE.match(cid):
                self._send_json(400, {"error": "无效的会话 ID"})
                return
            watched = bool(body.get("watched", True))
            _set_cid_watched(cid, watched)
            self._send_json(200, {"ok": True, "conversation_id": cid, "watched": watched})
            return

        m_handoff = re.match(r"^/api/conversations/([^/]+)/handoff$", path)
        if m_handoff:
            cid = m_handoff.group(1)
            if not UUID_RE.match(cid):
                self._send_json(400, {"error": "无效的会话 ID"})
                return
            body, err = self._read_json_body(16 * 1024)
            if err or body is None:
                self._send_json(400, {"error": err or "参数错误"})
                return
            job, code, err_msg = start_handoff_job(
                source_cid=cid,
                model=str(body.get("model") or ""),
                title=str(body.get("title") or ""),
                next_prompt=str(body.get("next_prompt") or ""),
                archive_old=bool(body.get("archive_old", False)),
            )
            if err_msg or not job:
                self._send_json(code, {"error": err_msg or "发起接力失败"})
                return
            _mark_cid_auto_watched(cid)
            self._send_json(200, {"ok": True, "job": job})
            return

        # Create a new conversation in a chosen project
        if path == "/api/conversations":
            body, err = self._read_json_body(128 * 1024)
            if err or not body:
                self._send_json(400, {"error": err or "参数错误"})
                return
            prompt = str(body.get("prompt") or "").strip()
            att_block, att_cnt, att_err = _build_attachments_block(body.get("attachments"))
            if att_err:
                self._send_json(400, {"error": att_err})
                return
            if not prompt and att_cnt == 0:
                self._send_json(400, {"error": "消息内容和附件不能同时为空"})
                return
            if att_block:
                prompt = f"{prompt}\n\n{att_block}" if prompt else f"请查看以下附件：\n\n{att_block}"
            project_id = str(body.get("project_id") or "").strip()
            model = str(body.get("model") or "").strip()
            title = str(body.get("title") or "").strip()

            t0 = time.time()
            eff_backend = _effective_send_backend()
            if eff_backend == "readonly":
                self._send_json(
                    503,
                    {
                        "error": "当前为只读模式：未检测到桌面端 Sidecar 注入环境，也未找到官方 Antigravity CLI (agy)。"
                    },
                )
                return

            if eff_backend == "cli":
                cwd = resolve_project_cwd(project_id, PROJECTS_DIR)
                ok, new_cid, cli_err = _CLI_BACKEND.start_new_conversation(
                    prompt=prompt,
                    project_id=project_id,
                    cwd=cwd,
                    model=model,
                    title=title,
                    uploads_dir=UPLOADS_DIR,
                )
                dur = int((time.time() - t0) * 1000)
                if not ok or not new_cid:
                    log(f"CLI new conversation failed ({dur}ms): {cli_err}")
                    self._send_json(502, {"error": f"新建 CLI 会话失败: {cli_err}"})
                    return
                _mark_cid_auto_watched(new_cid)
                log(
                    f"Created conversation {new_cid} via agy cli ({dur}ms, "
                    f"cwd={cwd}, project={project_id or 'default'}, model={model or 'default'}, attachments={att_cnt})"
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "method": "agy cli",
                        "conversation_id": new_cid,
                        "duration_ms": dur,
                    },
                )
                return

            # Preferred (sidecar mode): official ConversationService/CreateConversation (supports dynamic projectId)
            req_payload: dict[str, Any] = {"prompt": [{"text": prompt}]}
            if project_id and project_id not in ("outside-of-project", "default-cli-project"):
                req_payload["projectId"] = project_id
            if model:
                req_payload["model"] = model
            if title:
                req_payload["title"] = title

            data, cs_err = call_conversation_service(
                "CreateConversation", req_payload, timeout=15.0
            )
            if data and data.get("conversation", {}).get("id"):
                cid = data["conversation"]["id"]
                _mark_cid_auto_watched(cid)
                log(
                    f"Created conversation {cid} via ConversationService "
                    f"(project={project_id or 'default'}, model={model or 'default'}, attachments={att_cnt})"
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "method": "ConversationService/CreateConversation",
                        "conversation_id": cid,
                        "duration_ms": int((time.time() - t0) * 1000),
                    },
                )
                return

            # Fallback: official agentapi new-conversation
            args = ["new-conversation"]
            if model:
                args.append(f"--model={model}")
            if title:
                args.append(f"--title={title}")
            args.extend(["--", prompt])
            ok, stdout, stderr = run_agentapi(args, timeout=20.0)
            if ok:
                new_cid = ""
                m_id = re.search(
                    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                    stdout,
                )
                if m_id:
                    new_cid = m_id.group(0)
                    _mark_cid_auto_watched(new_cid)
                log(f"Created conversation {new_cid or '<unknown>'} via agentapi new-conversation")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "method": "agentapi new-conversation",
                        "conversation_id": new_cid,
                        "stdout": stdout[:400],
                        "duration_ms": int((time.time() - t0) * 1000),
                    },
                )
                return

            self._send_json(
                502,
                {
                    "error": f"新建会话失败: ConversationService({cs_err}); agentapi({stderr or stdout})"
                },
            )
            return

        # Send message to an existing conversation (sidecar or CLI backend)
        m_msg = re.match(r"^/api/conversations/([^/]+)/messages$", path)
        if m_msg:
            cid = m_msg.group(1)
            if not UUID_RE.match(cid):
                self._send_json(400, {"error": "无效的会话 ID"})
                return
            body, err = self._read_json_body(128 * 1024)
            if err or not body:
                self._send_json(400, {"error": err or "参数错误"})
                return
            content = str(body.get("content") or "").strip()
            att_block, att_cnt, att_err = _build_attachments_block(body.get("attachments"))
            if att_err:
                self._send_json(400, {"error": att_err})
                return
            if not content and att_cnt == 0:
                self._send_json(400, {"error": "消息内容和附件不能同时为空"})
                return
            if att_block:
                content = f"{content}\n\n{att_block}" if content else f"请查看以下附件：\n\n{att_block}"
            msg_title = str(body.get("title") or "MobileBoard").strip()
            tagged_content = content if content.startswith("[手机远程]") else f"[手机远程] {content}"

            t0 = time.time()
            _clear_stop_flag(cid)
            eff_backend = _effective_send_backend()
            if eff_backend == "readonly":
                self._send_json(
                    503,
                    {
                        "error": "当前为只读模式：未检测到桌面端 Sidecar 注入环境，也未找到官方 Antigravity CLI (agy)。"
                    },
                )
                return

            if eff_backend == "cli":
                if not _CLI_BACKEND.is_cli_conversation(cid):
                    self._send_json(
                        409,
                        {
                            "error": "当前为 Antigravity CLI 后端，桌面 App 原生会话仅支持只读浏览；请点击右上角「新建会话」在同一项目下开启 CLI 双向会话。"
                        },
                    )
                    return
                row = _query_single_conversation_row(cid)
                ws_raw = str(row[5] or "") if row else ""
                pid = str(row[8] or "") if row else ""
                cwd = resolve_project_cwd(pid, PROJECTS_DIR, workspace_uris_raw=ws_raw)
                ok, cli_err = _CLI_BACKEND.send_message(
                    cid=cid,
                    content=content,
                    cwd=cwd,
                    uploads_dir=UPLOADS_DIR,
                )
                dur = int((time.time() - t0) * 1000)
                if not ok:
                    log(f"agy cli send_message to {cid} failed ({dur}ms): {cli_err}")
                    status_code = 409 if "正在执行中" in cli_err else 502
                    self._send_json(status_code, {"error": f"发送失败: {cli_err}"})
                    return

                with _HANDOFF_LOCK:
                    _HANDOFF_SUPPRESSED_SOURCES.pop(cid, None)
                    _HANDOFF_STANDBY_TARGETS.pop(cid, None)
                act = _get_transcript_activity(cid)
                _mark_conversation_read(cid, act["last_reply_at"], act["last_step"], activity=act)
                _record_recent_send(cid, act)
                _mark_cid_auto_watched(cid)
                log(f"Sent message to {cid} via agy cli ({dur}ms, cwd={cwd}, attachments={att_cnt})")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "method": "agy cli",
                        "duration_ms": dur,
                    },
                )
                return

            args = ["send-message", f"--title={msg_title}", "--", cid, tagged_content]
            ok, stdout, stderr = run_agentapi(args, timeout=20.0)
            dur = int((time.time() - t0) * 1000)
            if not ok:
                log(f"agentapi send-message to {cid} failed ({dur}ms): {stderr or stdout}")
                self._send_json(
                    502, {"error": f"发送失败: {stderr or stdout or 'agentapi 返回错误'}"}
                )
                return

            with _HANDOFF_LOCK:
                _HANDOFF_SUPPRESSED_SOURCES.pop(cid, None)
                _HANDOFF_STANDBY_TARGETS.pop(cid, None)
            act = _get_transcript_activity(cid)
            _mark_conversation_read(cid, act["last_reply_at"], act["last_step"], activity=act)
            _record_recent_send(cid, act)
            _mark_cid_auto_watched(cid)
            log(f"Sent message to {cid} via agentapi ({dur}ms, attachments={att_cnt})")
            self._send_json(
                200,
                {
                    "ok": True,
                    "method": "agentapi send-message",
                    "duration_ms": dur,
                    "stdout": stdout[:300],
                },
            )
            return

        # Request emergency stop for a running conversation (direct process stop for CLI, hook flag for Sidecar)
        m_stop = re.match(r"^/api/conversations/([^/]+)/stop$", path)
        if m_stop:
            cid = m_stop.group(1)
            if not UUID_RE.match(cid):
                self._send_json(400, {"error": "无效的会话 ID"})
                return
            body, _ = self._read_json_body(16 * 1024)
            custom_msg = str((body or {}).get("message") or "").strip()

            if _CLI_BACKEND.is_running(cid):
                stopped, reason = _CLI_BACKEND.stop_conversation(cid)
                _clear_stop_flag(cid)
                log(f"Stopped active CLI process for {cid} (stopped={stopped}, reason={reason})")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "already_idle": not stopped,
                        "stop_pending": False,
                        "stopped_cli_process": stopped,
                        "stopped_subagents": 0,
                    },
                )
                return

            db_status = ""
            db_nfi = 0
            db_killed = 0
            for db_file in (CLI_DB_PATH, DB_PATH) if _CLI_BACKEND.is_cli_conversation(cid) else (DB_PATH, CLI_DB_PATH):
                if not db_file.exists():
                    continue
                try:
                    conn = open_ro_db_at(db_file)
                    try:
                        r = conn.execute(
                            "SELECT status, not_fully_idle, killed FROM conversation_summaries WHERE conversation_id = ?",
                            (cid,),
                        ).fetchone()
                        if r:
                            db_status, db_nfi, db_killed = r[0] or "", r[1] or 0, r[2] or 0
                            break
                    finally:
                        conn.close()
                except Exception:
                    continue
            ls_data, _ = call_conversation_service(
                "GetConversation", {"conversationId": cid}, timeout=2.0
            )
            ls_conv = (
                (ls_data or {}).get("conversation")
                or (ls_data if isinstance(ls_data, dict) and ls_data.get("id") else {})
            )
            ls_run_state = (ls_conv.get("state") or {}).get("runState", "")
            running_subs = _get_running_subagent_ids(cid)
            activity = _get_transcript_activity(cid)
            eff_status, _ = _normalize_status(
                db_status,
                ls_run_state,
                not_fully_idle=db_nfi,
                killed=db_killed,
                has_running_subagents=bool(running_subs),
            )
            eff_status, _ = _apply_recent_send_bridge(cid, eff_status, "", activity)

            if eff_status != "running":
                _clear_stop_flag(cid)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "already_idle": True,
                        "stop_pending": False,
                        "stopped_subagents": 0,
                    },
                )
                return

            _write_stop_flag(cid, custom_msg)
            for sa_id in running_subs:
                _write_stop_flag(sa_id, custom_msg)
            _bump_board_state_version()
            _WATCHER_WAKE.set()
            log(
                f"Requested emergency stop for {cid} "
                f"(subagents={len(running_subs)}, ttl={int(STOP_FLAG_TTL_SEC)}s)"
            )
            self._send_json(
                200,
                {
                    "ok": True,
                    "already_idle": False,
                    "stop_pending": True,
                    "stopped_subagents": len(running_subs),
                    "expires_in": int(STOP_FLAG_TTL_SEC),
                },
            )
            return

        self._send_json(404, {"error": "接口不存在"})

    def do_DELETE(self) -> None:
        self._body_consumed = False
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if not self._require_auth(qs):
            return
        m_up = re.match(r"^/api/uploads/([^/]+)/([^/]+)$", parsed.path)
        if not m_up:
            self._send_json(404, {"error": "接口不存在"})
            return
        scope = m_up.group(1)
        stored_name = urllib.parse.unquote(m_up.group(2))
        fpath = _resolve_upload_file(scope, stored_name)
        if not fpath:
            self._send_json(400, {"error": "非法附件路径"})
            return
        try:
            fpath.unlink(missing_ok=True)
        except OSError as exc:
            self._send_json(500, {"error": f"删除失败: {exc}"})
            return
        self._send_json(200, {"ok": True})

    def do_PATCH(self) -> None:
        self._body_consumed = False
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if not self._require_auth(qs):
            return

        m_conv = re.match(r"^/api/conversations/([^/]+)$", parsed.path)
        if not m_conv:
            self._send_json(404, {"error": "接口不存在"})
            return
        cid = m_conv.group(1)
        if not UUID_RE.match(cid):
            self._send_json(400, {"error": "无效的会话 ID"})
            return

        body, err = self._read_json_body(8192)
        if err or not body:
            self._send_json(400, {"error": err or "参数错误"})
            return

        annotations: dict[str, Any] = {}
        if "title" in body and isinstance(body["title"], str):
            annotations["title"] = body["title"].strip()
        for key in ("pinned", "starred", "archived"):
            if key in body and isinstance(body[key], bool):
                annotations[key] = body[key]
        if not annotations:
            self._send_json(400, {"error": "没有可更新的字段"})
            return

        data, cs_err = call_conversation_service(
            "UpdateConversation",
            {"conversationId": cid, "annotations": annotations},
            timeout=5.0,
        )
        if cs_err or not data:
            self._send_json(502, {"error": f"更新失败: {cs_err}"})
            return
        _patch_ls_annotations_cache(cid, annotations)
        self._send_json(200, {"ok": True, "conversation": data.get("conversation") or data})


def _validate_bind_config(host: str, allow_all: bool, token: str) -> tuple[bool, str]:
    h = (host or "").strip()
    if h in ("0.0.0.0", "::", ""):
        if not allow_all:
            return (
                False,
                "Refusing to bind 0.0.0.0 by default; set BOARD_BIND_HOST to your private overlay/LAN IP, "
                "or set BOARD_ALLOW_ALL_INTERFACES=1 together with a non-empty BOARD_ACCESS_TOKEN.",
            )
        if not (token or "").strip():
            return (
                False,
                "Refusing to bind 0.0.0.0 without BOARD_ACCESS_TOKEN; set a strong token first.",
            )
    return True, ""


def main() -> None:
    ok_cfg, err_cfg = _validate_bind_config(BIND_HOST, ALLOW_ALL_INTERFACES, ACCESS_TOKEN)
    if not ok_cfg:
        log(err_cfg)
        sys.exit(1)

    if not _auth_enabled():
        log("WARNING: BOARD_ACCESS_TOKEN is empty; authentication is disabled.")

    log(
        f"Starting AGY Remote v{SERVER_VERSION} on http://{BIND_HOST}:{BIND_PORT} "
        f"(auth={'on' if _auth_enabled() else 'off'}, send_backend={_effective_send_backend()}, "
        f"ls={'ok' if _ls_address() else 'missing'}, agentapi={'ok' if _agentapi_bin() else 'missing'}, "
        f"cli={'ok' if _CLI_BACKEND.cli_bin else 'missing'}, stop_hook={'ok' if _is_stop_hook_configured() else 'missing'})"
    )
    trigger_ls_annotations_refresh(False, force=True)

    server = None
    for attempt in range(1, 31):
        try:
            server = BoardHTTPServer((BIND_HOST, BIND_PORT), BoardHandler)
            break
        except OSError as exc:
            log(f"Bind {BIND_HOST}:{BIND_PORT} attempt {attempt}/30 failed: {exc}")
            time.sleep(2)

    if server is None:
        log(
            f"Fatal: could not bind {BIND_HOST}:{BIND_PORT} after retries. "
            "Check that your private network interface is up or update BOARD_BIND_HOST in sidecar.json."
        )
        sys.exit(1)

    log(f"Listening on http://{BIND_HOST}:{BIND_PORT}")
    _start_notification_watcher()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _CLI_BACKEND.shutdown_all()
        server.server_close()


if __name__ == "__main__":
    main()
