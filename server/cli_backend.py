#!/usr/bin/env python3
"""Antigravity CLI (`agy`) 无头后端调度器。

通过官方公开命令 `agy -p --output-format stream-json` 与 `--conversation <cid>`
实现完全合规、支持锁屏后台运行的手机端新建会话、多轮续聊、图片附件读取（`--add-dir`）
与进程级一键急停。不触碰 OAuth 文件、不抓取内部未公开服务。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_agy_bin(custom_bin: str = "") -> str | None:
    """按优先级查找官方 Antigravity CLI (`agy`) 可执行文件路径。"""
    explicit = (custom_bin or os.environ.get("BOARD_CLI_BIN") or "").strip()
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p)
        found_explicit = shutil.which(explicit)
        if found_explicit:
            return found_explicit
        return None

    search_names = ("agy", "agy.exe", "agy.cmd", "agy.bat") if os.name == "nt" else ("agy",)
    for name in search_names:
        found = shutil.which(name)
        if found:
            return found

    candidates: list[Path] = []
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        candidates.append(Path(local_app_data) / "agy" / "bin" / "agy.exe")
        candidates.append(Path(local_app_data) / "agy" / "bin" / "agy.cmd")
    else:
        candidates.append(Path.home() / ".local" / "bin" / "agy")
        candidates.append(Path("/usr/local/bin/agy"))

    for cand in candidates:
        if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
            return str(cand)
    return None


def resolve_send_backend(
    mode: str,
    ls_ready: bool,
    agentapi_ready: bool,
    cli_ready: bool,
) -> str:
    """根据配置模式与本机环境能力决定实际生效的发送后端。

    返回值为 `"sidecar"`、`"cli"` 或 `"readonly"`。
    """
    m = (mode or "auto").strip().lower()
    sidecar_ok = bool(ls_ready and agentapi_ready)
    if m == "readonly":
        return "readonly"
    if m == "sidecar":
        return "sidecar" if sidecar_ok else "readonly"
    if m == "cli":
        return "cli" if cli_ready else "readonly"
    # 默认 auto：优先官方 Sidecar（当桌面端已注入 LS 环境变量），否则平滑回落官方 agy CLI
    if sidecar_ok:
        return "sidecar"
    if cli_ready:
        return "cli"
    return "readonly"


def file_uri_to_local_path(uri: str) -> Path | None:
    """将 `file:///d%3A/APP` 或普通本地路径安全转换为本机 Path。"""
    raw = (uri or "").strip()
    if not raw:
        return None
    if not raw.lower().startswith("file://"):
        return Path(raw)
    parsed = urllib.parse.urlparse(raw)
    path_str = urllib.parse.unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        path_str = f"//{parsed.netloc}{path_str}"
    elif os.name == "nt" and re.match(r"^/[A-Za-z]:", path_str):
        path_str = path_str[1:]
    if not path_str:
        return None
    return Path(path_str)


def extract_workspace_path_from_project_json(data: dict[str, Any]) -> str:
    """从 `~/.gemini/config/projects/<pid>.json` 解析首个本地工作区目录。"""
    resources = ((data.get("projectResources") or {}).get("resources")) or []
    if isinstance(resources, list):
        for res in resources:
            if not isinstance(res, dict):
                continue
            for key in ("gitFolder", "folder", "localFolder", "workspace"):
                sub = res.get(key)
                if isinstance(sub, dict):
                    uri = str(sub.get("folderUri") or sub.get("uri") or sub.get("path") or "").strip()
                    p = file_uri_to_local_path(uri)
                    if p:
                        return str(p)
            uri = str(res.get("folderUri") or res.get("uri") or "").strip()
            p = file_uri_to_local_path(uri)
            if p:
                return str(p)
    return ""


def resolve_project_cwd(
    project_id: str,
    projects_dir: Path,
    workspace_uris_raw: str = "",
) -> Path:
    """按 workspace_uris -> project JSON -> 用户主目录 的顺序解析 CLI 运行工作目录。"""
    if workspace_uris_raw:
        uris: list[str] = []
        try:
            parsed = json.loads(workspace_uris_raw)
            if isinstance(parsed, list):
                uris = [str(x) for x in parsed if x]
        except Exception:
            if isinstance(workspace_uris_raw, str):
                uris = [workspace_uris_raw]
        for u in uris:
            p = file_uri_to_local_path(u)
            if p and p.is_dir():
                return p

    pid = (project_id or "").strip()
    if pid and pid not in ("outside-of-project", "default-cli-project"):
        pjson = projects_dir / f"{pid}.json"
        if pjson.is_file():
            try:
                data = json.loads(pjson.read_text(encoding="utf-8"))
                ws = extract_workspace_path_from_project_json(data)
                if ws and Path(ws).is_dir():
                    return Path(ws)
            except Exception:
                pass

    return Path.home()


def _sanitize_for_win_batch(exe: str, args: list[str]) -> list[str]:
    """仅当测试或环境使用 .bat/.cmd 包装脚本时处理换行和百分号；原生 .exe 保持原文不变。"""
    if os.name != "nt" or Path(exe).suffix.lower() not in (".bat", ".cmd"):
        return list(args)
    out: list[str] = []
    for raw in args:
        s = str(raw).replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
        s = s.replace("%", "%%")
        out.append(s)
    return out


class CliBackend:
    """管理 `agy -p --output-format stream-json` 子进程生命周期与流式状态。"""

    def __init__(
        self,
        cli_data_dir: Path,
        custom_bin: str = "",
        cli_mode: str = "",
        on_state_change: Callable[[], None] | None = None,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.cli_data_dir = Path(cli_data_dir)
        self.custom_bin = (custom_bin or "").strip()
        self.cli_mode = (cli_mode or "").strip()
        self._on_state_change = on_state_change or (lambda: None)
        self._log = log_fn or (lambda _msg: None)
        self._lock = threading.Lock()
        self._active_procs: dict[str, subprocess.Popen[str]] = {}
        self._run_states: dict[str, dict[str, Any]] = {}
        self._run_versions: dict[str, int] = {}
        self._known_cli_cids: set[str] = set()

    @property
    def cli_bin(self) -> str | None:
        return find_agy_bin(self.custom_bin)

    def _notify_change(self, cid: str = "") -> None:
        if cid:
            with self._lock:
                self._run_versions[cid] = self._run_versions.get(cid, 0) + 1
        try:
            self._on_state_change()
        except Exception:
            pass

    def is_cli_conversation(self, cid: str) -> bool:
        """判断指定会话是否属于本地 Antigravity CLI 管理的会话。"""
        if not UUID_RE.match(cid or ""):
            return False
        with self._lock:
            if cid in self._active_procs or cid in self._known_cli_cids:
                return True
        if (self.cli_data_dir / "conversations" / f"{cid}.db").is_file():
            return True
        if (self.cli_data_dir / "brain" / cid).is_dir():
            return True
        return False

    def is_running(self, cid: str) -> bool:
        with self._lock:
            proc = self._active_procs.get(cid)
            return proc is not None and proc.poll() is None

    def get_run_state(self, cid: str) -> dict[str, Any] | None:
        with self._lock:
            st = self._run_states.get(cid)
            return dict(st) if st else None

    def get_run_version(self, cid: str) -> int:
        with self._lock:
            return self._run_versions.get(cid, 0)

    def list_active_runs(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for cid, proc in list(self._active_procs.items()):
                if proc.poll() is None:
                    st = self._run_states.get(cid) or {}
                    out[cid] = dict(st)
            return out

    def _build_child_env(self) -> dict[str, str]:
        # 剥离桌面端临时 Sidecar 环境变量，避免子进程误连桌面端或互相干扰
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            not in (
                "ANTIGRAVITY_LS_ADDRESS",
                "ANTIGRAVITY_CSRF_TOKEN",
                "ANTIGRAVITY_CONVERSATION_ID",
            )
        }
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def _build_cmd(
        self,
        exe: str,
        prompt: str,
        *,
        cid: str = "",
        project_id: str = "",
        model: str = "",
        uploads_dir: Path | None = None,
    ) -> list[str]:
        args: list[str] = []
        if cid:
            args.extend(["--conversation", cid])
        if project_id and project_id not in ("outside-of-project", "default-cli-project") and not cid:
            args.extend(["--project", project_id])
        if model and not cid:
            args.extend(["--model", model])
        if self.cli_mode:
            args.extend(["--mode", self.cli_mode])
        if uploads_dir:
            try:
                uploads_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            # 使用官方 --add-dir 将附件上传目录纳入本次工作区只读范围，保障无头模式正常多模态看图
            args.extend(["--add-dir", str(uploads_dir)])
        args.extend(["-p", prompt, "--output-format", "stream-json"])
        return [exe] + _sanitize_for_win_batch(exe, args)

    def _spawn_and_track(
        self,
        cmd: list[str],
        cwd: Path,
        *,
        expected_cid: str = "",
        project_id: str = "",
        title: str = "",
        prompt: str = "",
        wait_init_sec: float = 20.0,
    ) -> tuple[bool, str, str]:
        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd if cwd.is_dir() else Path.home()),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "shell": False,
            "env": self._build_child_env(),
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception as exc:
            return False, "", f"启动 agy CLI 失败: {exc}"

        init_evt = threading.Event()
        init_box: dict[str, Any] = {"cid": expected_cid, "error": ""}
        stderr_lines: list[str] = []

        def _drain_stderr() -> None:
            if not proc.stderr:
                return
            try:
                for line in proc.stderr:
                    s = line.strip()
                    if s and len(stderr_lines) < 40:
                        stderr_lines.append(s)
            except Exception:
                pass

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()

        def _register_run(active_cid: str) -> None:
            now_ts = time.time()
            with self._lock:
                self._active_procs[active_cid] = proc
                self._known_cli_cids.add(active_cid)
                self._run_states[active_cid] = {
                    "id": active_cid,
                    "status": "running",
                    "project_id": project_id or "default-cli-project",
                    "title": (title or prompt[:60]).strip(),
                    "preview": prompt[:160].strip(),
                    "cwd": str(cwd),
                    "started_at": now_ts,
                    "started_iso": _utc_iso_now(),
                    "finished_at": 0.0,
                    "last_tool": "",
                    "last_step": 0,
                    "stream_text": "",
                    "last_error": "",
                    "pid": proc.pid,
                }
            self._notify_change(active_cid)

        if expected_cid:
            _register_run(expected_cid)

        def _consume_stdout() -> None:
            active_cid = expected_cid
            last_push = 0.0
            result_error = ""
            result_status = ""
            try:
                if proc.stdout:
                    for raw_line in proc.stdout:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        ev_type = str(obj.get("event") or "")
                        if ev_type == "init":
                            cand_cid = str(obj.get("conversation_id") or "").strip()
                            if cand_cid and UUID_RE.match(cand_cid):
                                active_cid = cand_cid
                                init_box["cid"] = cand_cid
                                _register_run(cand_cid)
                                init_evt.set()
                        elif ev_type == "step_update":
                            su = obj.get("step_update") or {}
                            su_cid = str(su.get("conversation_id") or active_cid).strip()
                            if su_cid and not active_cid and UUID_RE.match(su_cid):
                                active_cid = su_cid
                                init_box["cid"] = su_cid
                                _register_run(su_cid)
                                init_evt.set()
                            if active_cid:
                                delta = str(su.get("text_delta") or "")
                                step_idx = int(su.get("step_index") or 0)
                                tool_name = str(su.get("tool_name") or "")
                                with self._lock:
                                    st = self._run_states.get(active_cid)
                                    if st is not None:
                                        if step_idx > int(st.get("last_step") or 0):
                                            st["last_step"] = step_idx
                                        if tool_name:
                                            st["last_tool"] = tool_name
                                        if delta:
                                            st["stream_text"] = (st.get("stream_text") or "") + delta
                                now_m = time.monotonic()
                                if now_m - last_push >= 0.35:
                                    last_push = now_m
                                    self._notify_change(active_cid)
                        elif ev_type == "result":
                            res = obj.get("result") or {}
                            res_cid = str(res.get("conversation_id") or active_cid).strip()
                            if res_cid and not active_cid and UUID_RE.match(res_cid):
                                active_cid = res_cid
                                init_box["cid"] = res_cid
                                _register_run(res_cid)
                            result_status = str(res.get("status") or "").upper()
                            result_error = str(res.get("error") or "").strip()
                            if result_error and not init_evt.is_set():
                                init_box["error"] = result_error
                            init_evt.set()
            finally:
                rc = proc.wait()
                err_thread.join(timeout=1.0)
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
                if not init_evt.is_set():
                    if not init_box["error"]:
                        err_joined = " | ".join(stderr_lines[-3:])
                        init_box["error"] = err_joined or f"agy CLI 提前退出 (exit={rc})"
                    init_evt.set()
                if active_cid:
                    with self._lock:
                        if self._active_procs.get(active_cid) is proc:
                            self._active_procs.pop(active_cid, None)
                        st = self._run_states.get(active_cid)
                        if st is not None:
                            was_cancelling = st.get("status") == "cancelling"
                            st["finished_at"] = time.time()
                            if was_cancelling:
                                st["status"] = "idle"
                            elif result_status == "ERROR" or (rc != 0 and result_status != "CANCELED"):
                                st["status"] = "error"
                                st["last_error"] = (
                                    result_error
                                    or " | ".join(stderr_lines[-2:])
                                    or f"agy CLI 退出码 {rc}"
                                )
                            else:
                                st["status"] = "idle"
                    self._notify_change(active_cid)
                    self._log(
                        f"CLI run finished for {active_cid} "
                        f"(rc={rc}, status={result_status or 'DONE'})"
                    )

        reader = threading.Thread(target=_consume_stdout, daemon=True)
        reader.start()

        if expected_cid:
            # 续聊已有会话：等待一小段时间确认进程未秒退，或直接捕获 init
            init_evt.wait(timeout=min(wait_init_sec, 4.0))
            if proc.poll() is not None and proc.returncode != 0:
                err_msg = init_box["error"] or " | ".join(stderr_lines[-2:]) or f"agy CLI 退出码 {proc.returncode}"
                return False, expected_cid, err_msg
            return True, expected_cid, ""

        # 新建会话：必须等待 init 事件拿到真实 conversation_id，便于前端直接跳转围观
        if not init_evt.wait(timeout=wait_init_sec):
            if proc.poll() is None:
                self._terminate_proc(proc)
            return False, "", f"等待 agy CLI 返回会话 ID 超时（>{int(wait_init_sec)}s）"

        got_cid = str(init_box.get("cid") or "").strip()
        if not got_cid or not UUID_RE.match(got_cid):
            err_msg = init_box["error"] or " | ".join(stderr_lines[-2:]) or "agy CLI 未返回有效会话 ID"
            return False, "", err_msg
        return True, got_cid, ""

    def start_new_conversation(
        self,
        prompt: str,
        project_id: str,
        cwd: Path,
        *,
        model: str = "",
        title: str = "",
        uploads_dir: Path | None = None,
        wait_init_sec: float = 20.0,
    ) -> tuple[bool, str, str]:
        exe = self.cli_bin
        if not exe:
            return False, "", "未找到官方 Antigravity CLI (agy)，请先安装 agy CLI"
        cmd = self._build_cmd(
            exe,
            prompt,
            project_id=project_id,
            model=model,
            uploads_dir=uploads_dir,
        )
        return self._spawn_and_track(
            cmd,
            cwd,
            project_id=project_id,
            title=title,
            prompt=prompt,
            wait_init_sec=wait_init_sec,
        )

    def send_message(
        self,
        cid: str,
        content: str,
        cwd: Path,
        *,
        uploads_dir: Path | None = None,
        wait_init_sec: float = 12.0,
    ) -> tuple[bool, str]:
        exe = self.cli_bin
        if not exe:
            return False, "未找到官方 Antigravity CLI (agy)，请先安装 agy CLI"
        if self.is_running(cid):
            return False, "该 CLI 会话正在执行中，请等待本轮完成或先点击急停"
        cmd = self._build_cmd(
            exe,
            content,
            cid=cid,
            uploads_dir=uploads_dir,
        )
        ok, _, err = self._spawn_and_track(
            cmd,
            cwd,
            expected_cid=cid,
            prompt=content,
            wait_init_sec=wait_init_sec,
        )
        return ok, err

    def _terminate_proc(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=5.0,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def stop_conversation(self, cid: str) -> tuple[bool, str]:
        with self._lock:
            proc = self._active_procs.get(cid)
            if proc is None or proc.poll() is not None:
                return False, "not_running"
            st = self._run_states.get(cid)
            if st is not None:
                st["status"] = "cancelling"
        self._terminate_proc(proc)
        with self._lock:
            if self._active_procs.get(cid) is proc:
                self._active_procs.pop(cid, None)
            st = self._run_states.get(cid)
            if st is not None:
                st["status"] = "idle"
                st["finished_at"] = time.time()
        self._notify_change(cid)
        return True, "terminated"

    def shutdown_all(self) -> None:
        with self._lock:
            procs = list(self._active_procs.values())
            self._active_procs.clear()
        for proc in procs:
            self._terminate_proc(proc)
