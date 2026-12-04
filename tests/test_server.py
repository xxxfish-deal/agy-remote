from __future__ import annotations

import http.client
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = REPO_ROOT / "server" / "server.py"
HOOK_PATH = REPO_ROOT / "hooks" / "stop_guard.py"


def _load_server_module(env_overrides: dict[str, str]):
    old_env = {}
    for k, v in env_overrides.items():
        old_env[k] = os.environ.get(k)
        os.environ[k] = v
    try:
        mod_name = f"agy_remote_server_{time.time_ns()}"
        spec = importlib.util.spec_from_file_location(mod_name, str(SERVER_PATH))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, prev in old_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


class TestBindSafety(unittest.TestCase):
    def test_bind_config_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = _load_server_module(
                {
                    "ANTIGRAVITY_APP_DATA_DIR": tmp,
                    "BOARD_BIND_HOST": "127.0.0.1",
                    "BOARD_ACCESS_TOKEN": "",
                }
            )
            ok, _ = mod._validate_bind_config("0.0.0.0", False, "secret")
            self.assertFalse(ok)

            ok, _ = mod._validate_bind_config("0.0.0.0", True, "")
            self.assertFalse(ok)

            ok, _ = mod._validate_bind_config("0.0.0.0", True, "strong-token")
            self.assertTrue(ok)

            ok, _ = mod._validate_bind_config("10.0.0.2", False, "")
            self.assertTrue(ok)


class TestServerAuthAndUploads(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.token = "test-secret-token-123456"
        self.mod = _load_server_module(
            {
                "ANTIGRAVITY_APP_DATA_DIR": self.tmpdir.name,
                "BOARD_SIDECAR_ID": "agy-remote-test",
                "BOARD_BIND_HOST": "127.0.0.1",
                "BOARD_PORT": "0",
                "BOARD_ACCESS_TOKEN": self.token,
            }
        )
        self.httpd = self.mod.BoardHTTPServer(("127.0.0.1", 0), self.mod.BoardHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def test_health_and_auth_lifecycle(self):
        # 1. Health is public and reports auth_required=True
        st, _, raw = self._req("GET", "/api/health")
        self.assertEqual(st, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertTrue(data["auth_required"])

        # 2. /api/auth/me without credentials -> authenticated=False
        st, _, raw = self._req("GET", "/api/auth/me")
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(raw)["authenticated"])

        # 3. Protected endpoint without token -> 401
        st, _, _ = self._req("GET", "/api/conversations")
        self.assertEqual(st, 401)

        # 4. Login with wrong token -> 401
        st, _, _ = self._req(
            "POST",
            "/api/auth/login",
            body=json.dumps({"token": "wrong"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 401)

        # 5. Login with correct token -> 200 + Set-Cookie
        st, hdrs, raw = self._req(
            "POST",
            "/api/auth/login",
            body=json.dumps({"token": self.token}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["authenticated"])
        set_cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("agy_remote_token=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)

        cookie_pair = set_cookie.split(";", 1)[0]

        # 6. Access with Cookie -> 200
        st, _, raw = self._req("GET", "/api/auth/me", headers={"Cookie": cookie_pair})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["authenticated"])

        # 7. Access with Bearer header -> 200
        st, _, _ = self._req(
            "GET",
            "/api/notifications/config",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st, 200)

        # 8. Unknown API route -> 404 even when authenticated
        st, _, _ = self._req(
            "GET",
            "/api/unknown-endpoint",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st, 404)

    def test_upload_and_path_traversal_protection(self):
        auth_hdr = {"Authorization": f"Bearer {self.token}", "Content-Type": "text/plain"}

        # Upload succeeds with auth
        st, _, raw = self._req(
            "POST",
            "/api/uploads?conversation_id=drafts&filename=hello.txt",
            body=b"hello world",
            headers=auth_hdr,
        )
        self.assertEqual(st, 200)
        att = json.loads(raw)["attachment"]
        self.assertEqual(att["size"], 11)

        # Download succeeds with auth
        st, _, data = self._req("GET", att["url"], headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(st, 200)
        self.assertEqual(data, b"hello world")

        # Download blocked without auth
        st, _, _ = self._req("GET", att["url"])
        self.assertEqual(st, 401)

        # Path traversal blocked
        st, _, _ = self._req(
            "GET",
            "/api/uploads/drafts/..%2F..%2Fetc%2Fpasswd",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(st, 404)

        # Delete works
        st, _, _ = self._req("DELETE", att["url"], headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(st, 200)


class TestServerNoAuthMode(unittest.TestCase):
    def test_no_auth_allows_direct_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = _load_server_module(
                {
                    "ANTIGRAVITY_APP_DATA_DIR": tmp,
                    "BOARD_BIND_HOST": "127.0.0.1",
                    "BOARD_ACCESS_TOKEN": "",
                }
            )
            httpd = mod.BoardHTTPServer(("127.0.0.1", 0), mod.BoardHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/auth/me")
                resp = conn.getresponse()
                data = json.loads(resp.read())
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertTrue(data["authenticated"])
                self.assertFalse(data["auth_required"])
            finally:
                httpd.shutdown()
                httpd.server_close()


class TestStopGuardHook(unittest.TestCase):
    def test_hook_passthrough_and_terminate(self):
        cid = "12345678-1234-1234-1234-1234567890ab"
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["ANTIGRAVITY_APP_DATA_DIR"] = tmp
            cmd = [sys.executable, str(HOOK_PATH), "--sidecar-id", "agy-remote-test"]

            # No flag -> empty JSON
            payload = json.dumps({"conversationId": cid, "hookEventName": "PreInvocation"})
            proc = subprocess.run(cmd, input=payload, text=True, capture_output=True, env=env, check=True)
            self.assertEqual(json.loads(proc.stdout), {})

            # Write flag -> terminates and consumes flag
            flag_dir = Path(tmp) / "sidecar_data" / "agy-remote-test" / "data" / "stop_flags"
            flag_dir.mkdir(parents=True, exist_ok=True)
            flag_file = flag_dir / f"{cid}.json"
            flag_file.write_text(
                json.dumps({"message": "手动急停测试", "expires_at": time.time() + 60}),
                encoding="utf-8",
            )
            proc = subprocess.run(
                cmd,
                input=payload,
                text=True,
                encoding="utf-8",
                capture_output=True,
                env=env,
                check=True,
            )
            out = json.loads(proc.stdout)
            self.assertEqual(out.get("terminationBehavior"), "terminate")
            self.assertEqual(
                out["injectSteps"][0]["errorMessage"]["userMessage"],
                "手动急停测试",
            )
            self.assertFalse(flag_file.exists())


class TestWindowsCompatibility(unittest.TestCase):
    def test_agentapi_bin_discovers_windows_bat(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            bat_path = bin_dir / "agentapi.bat"
            bat_path.write_text("@echo off\r\necho ok\r\n", encoding="utf-8")

            mod = _load_server_module(
                {
                    "ANTIGRAVITY_APP_DATA_DIR": tmp,
                    "BOARD_BIND_HOST": "127.0.0.1",
                    "BOARD_ACCESS_TOKEN": "",
                }
            )
            orig_which = mod.shutil.which
            orig_name = mod.os.name
            try:
                mod.shutil.which = lambda _name: None
                mod.os.name = "nt"
                found = mod._agentapi_bin()
                self.assertEqual(Path(found).resolve(), bat_path.resolve())
            finally:
                mod.shutil.which = orig_which
                mod.os.name = orig_name

    def test_prepare_agentapi_args_handles_windows_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = _load_server_module({"ANTIGRAVITY_APP_DATA_DIR": tmp})
            bat_args = mod._prepare_agentapi_args(
                r"C:\Users\demo\.gemini\antigravity\bin\agentapi.bat",
                ["send-message", "cid-1", "第一行\r\n第二行 100% 完成\n第三行"],
                is_windows=True,
            )
            self.assertEqual(bat_args[2], "第一行 第二行 100%% 完成 第三行")

            # 非批处理可执行文件保持原样不改写多行内容
            exe_args = mod._prepare_agentapi_args(
                r"C:\Users\demo\.gemini\antigravity\bin\agentapi.exe",
                ["send-message", "cid-1", "line1\nline2 50%"],
                is_windows=True,
            )
            self.assertEqual(exe_args[2], "line1\nline2 50%")

    def test_stop_hook_detection_supports_plugin_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            plugin_dir = cfg_dir / "plugins" / "agy-remote"
            plugin_dir.mkdir(parents=True, exist_ok=True)
            (plugin_dir / "plugin.json").write_text(
                json.dumps({"name": "agy-remote"}),
                encoding="utf-8",
            )
            (plugin_dir / "hooks.json").write_text(
                json.dumps(
                    {
                        "agy-remote-stop": {
                            "enabled": True,
                            "PreInvocation": [
                                {"type": "command", "command": "python ./hooks/agy_remote_stop_guard.py"}
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )

            mod = _load_server_module({"ANTIGRAVITY_APP_DATA_DIR": tmp})
            mod.CONFIG_DIR = cfg_dir
            mod.HOOKS_CONFIG_PATH = cfg_dir / "hooks.json"

            # 插件默认启用 -> 检测到急停 Hook
            self.assertTrue(mod._is_stop_hook_configured())

            # config.json 显式禁用插件 -> 不应再识别为已启用
            (cfg_dir / "config.json").write_text(
                json.dumps({"plugins": {"agy-remote": {"enabled": False}}}),
                encoding="utf-8",
            )
            self.assertFalse(mod._is_stop_hook_configured())

    @unittest.skipUnless(os.name == "nt", "Windows-only batch execution & PowerShell 5.1 sandbox test")
    def test_run_agentapi_utf8_and_multiline_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            bat_path = bin_dir / "agentapi.bat"
            bat_path.write_text(
                f'@echo off\r\n"{sys.executable}" -c "import sys; print(\'OK:\' + \'|\'.join(sys.argv[1:]))" %*\r\n',
                encoding="utf-8",
            )

            mod = _load_server_module({"ANTIGRAVITY_APP_DATA_DIR": tmp})
            orig_which = mod.shutil.which
            try:
                mod.shutil.which = lambda _name: str(bat_path)
                ok, out, err = mod.run_agentapi(["send-message", "cid-1", "你好\n世界 100%"])
                self.assertTrue(ok, f"run_agentapi failed: {err}")
                self.assertIn("你好 世界 100%", out)
            finally:
                mod.shutil.which = orig_which

    @unittest.skipUnless(os.name == "nt", "Windows-only PowerShell install/uninstall sandbox test")
    def test_install_and_uninstall_ps1_sandbox(self):
        install_ps1 = REPO_ROOT / "scripts" / "install.ps1"
        uninstall_ps1 = REPO_ROOT / "scripts" / "uninstall.ps1"
        with tempfile.TemporaryDirectory() as tmp_home:
            env = os.environ.copy()
            env["USERPROFILE"] = tmp_home

            # 1. 插件模式安装（兼容 Windows PowerShell 5.1）
            proc1 = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(install_ps1),
                    "-Mode",
                    "plugin",
                    "-BindHost",
                    "10.0.0.2",
                    "-Port",
                    "4090",
                    "-ProjectId",
                    "11111111-2222-3333-4444-555555555555",
                    "-Yes",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=30,
            )
            self.assertEqual(proc1.returncode, 0, proc1.stdout + "\n" + proc1.stderr)

            cfg_dir = Path(tmp_home) / ".gemini" / "config"
            sc_path = cfg_dir / "plugins" / "agy-remote" / "sidecars" / "agy-remote" / "sidecar.json"
            self.assertTrue(sc_path.is_file())
            self.assertTrue((sc_path.parent / "cli_backend.py").is_file())
            sc_data = json.loads(sc_path.read_text(encoding="utf-8"))
            self.assertTrue(sc_data.get("has_web_ui"))
            cfg_mid = json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                cfg_mid["sidecars"]["agy-remote/agy-remote"].get("projectId"),
                "11111111-2222-3333-4444-555555555555",
            )
            tok1 = sc_data["env"]["BOARD_ACCESS_TOKEN"]
            self.assertTrue(len(tok1) >= 24)

            # 2. 再次安装并带 -KeepToken 应保留原口令
            proc2 = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(install_ps1),
                    "-Mode",
                    "plugin",
                    "-BindHost",
                    "10.0.0.2",
                    "-Port",
                    "4090",
                    "-KeepToken",
                    "-Yes",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=30,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stdout + "\n" + proc2.stderr)
            tok2 = json.loads(sc_path.read_text(encoding="utf-8"))["env"]["BOARD_ACCESS_TOKEN"]
            self.assertEqual(tok1, tok2)

            # 3. 卸载脚本应完整清理插件目录与 config.json 条目
            proc3 = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(uninstall_ps1),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=30,
            )
            self.assertEqual(proc3.returncode, 0, proc3.stdout + "\n" + proc3.stderr)
            self.assertFalse((cfg_dir / "plugins" / "agy-remote").exists())
            cfg_after = json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))
            self.assertNotIn("agy-remote", cfg_after.get("plugins", {}))
            self.assertNotIn("agy-remote/agy-remote", cfg_after.get("sidecars", {}))

    def test_stop_endpoint_reads_running_status_from_db(self):
        import sqlite3

        cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "conversation_summaries.db"
            con = sqlite3.connect(str(db_path))
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    status TEXT,
                    not_fully_idle INTEGER,
                    killed INTEGER
                )
                """
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                (cid, "CASCADE_RUN_STATUS_RUNNING", 1, 0),
            )
            con.commit()
            con.close()

            mod = _load_server_module(
                {
                    "ANTIGRAVITY_APP_DATA_DIR": tmp,
                    "BOARD_SIDECAR_ID": "agy-remote-test",
                    "BOARD_BIND_HOST": "127.0.0.1",
                    "BOARD_ACCESS_TOKEN": "",
                }
            )
            httpd = mod.BoardHTTPServer(("127.0.0.1", 0), mod.BoardHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request(
                    "POST",
                    f"/api/conversations/{cid}/stop",
                    body=json.dumps({"message": "测试急停"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(resp.status, 200, data)
                self.assertTrue(data.get("ok"))
                flag_file = Path(tmp) / "sidecar_data" / "agy-remote-test" / "data" / "stop_flags" / f"{cid}.json"
                self.assertTrue(flag_file.is_file())
            finally:
                httpd.shutdown()
                httpd.server_close()


def _create_full_summaries_db(db_path: Path, rows: list[tuple]) -> None:
    import sqlite3

    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT "",
            preview TEXT NOT NULL DEFAULT "",
            step_count INTEGER NOT NULL DEFAULT 0,
            last_modified_time TEXT NOT NULL DEFAULT "",
            workspace_uris TEXT NOT NULL DEFAULT "[]",
            status TEXT NOT NULL DEFAULT "",
            source TEXT NOT NULL DEFAULT "",
            project_id TEXT NOT NULL DEFAULT "",
            parent_conversation_id TEXT NOT NULL DEFAULT "",
            not_fully_idle INTEGER NOT NULL DEFAULT 0,
            killed INTEGER NOT NULL DEFAULT 0,
            last_user_input_time TEXT NOT NULL DEFAULT ""
        )
        """
    )
    con.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()


def _make_mock_agy_script(tmp_dir: Path, cli_data_dir: Path, log_file: Path, *, sleep_sec: float = 0.0) -> Path:
    """生成跨平台 mock `agy` 脚本，输出官方 stream-json NDJSON 并写入真实 CLI transcript/db。"""
    py_script = tmp_dir / "mock_agy.py"
    py_script.write_text(
        f"""
import json, pathlib, sqlite3, sys, time

argv = sys.argv[1:]
cli_dir = pathlib.Path({str(cli_data_dir)!r})
log_path = pathlib.Path({str(log_file)!r})

cid = ""
prompt = ""
project_id = "default-cli-project"
model = ""
add_dirs = []
i = 0
while i < len(argv):
    a = argv[i]
    if a == "--conversation" and i + 1 < len(argv):
        cid = argv[i + 1]; i += 2
    elif a == "-p" and i + 1 < len(argv):
        prompt = argv[i + 1]; i += 2
    elif a == "--project" and i + 1 < len(argv):
        project_id = argv[i + 1]; i += 2
    elif a == "--model" and i + 1 < len(argv):
        model = argv[i + 1]; i += 2
    elif a == "--add-dir" and i + 1 < len(argv):
        add_dirs.append(argv[i + 1]); i += 2
    else:
        i += 1

if not cid:
    cid = "11111111-2222-3333-4444-555555555555"

rec = {{"cid": cid, "prompt": prompt, "project_id": project_id, "model": model, "add_dirs": add_dirs, "cwd": str(pathlib.Path.cwd())}}
with log_path.open("a", encoding="utf-8") as fp:
    fp.write(json.dumps(rec, ensure_ascii=False) + "\\n")

print(json.dumps({{"event": "init", "conversation_id": cid, "init": {{"cwd": str(pathlib.Path.cwd()), "tools": ["view_file"], "permission_mode": "request-review"}}}}, ensure_ascii=False), flush=True)

sleep_s = {sleep_sec!r}
if sleep_s > 0:
    print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "正在处理中..."}}}}, ensure_ascii=False), flush=True)
    time.sleep(sleep_s)

# 写入真实 CLI 目录结构（conversations/<cid>.db + brain/<cid>/transcript.jsonl）
(cli_dir / "conversations").mkdir(parents=True, exist_ok=True)
(cli_dir / "conversations" / f"{{cid}}.db").write_bytes(b"mock-db")
tdir = cli_dir / "brain" / cid / ".system_generated" / "logs"
tdir.mkdir(parents=True, exist_ok=True)
tpath = tdir / "transcript.jsonl"
existing_lines = tpath.read_text(encoding="utf-8").splitlines() if tpath.is_file() else []
base_step = len(existing_lines)
with tpath.open("a", encoding="utf-8") as tfp:
    tfp.write(json.dumps({{"step_index": base_step, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T10:00:00Z", "content": prompt}}, ensure_ascii=False) + "\\n")
    tfp.write(json.dumps({{"step_index": base_step + 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T10:00:02Z", "model": model or "gemini-4-neon-high", "content": f"收到：{{prompt}}"}}, ensure_ascii=False) + "\\n")

db_path = cli_dir / "conversation_summaries.db"
con = sqlite3.connect(str(db_path))
con.execute(\"\"\"
    CREATE TABLE IF NOT EXISTS conversation_summaries (
        conversation_id TEXT PRIMARY KEY,
        title TEXT NOT NULL DEFAULT "",
        preview TEXT NOT NULL DEFAULT "",
        step_count INTEGER NOT NULL DEFAULT 0,
        last_modified_time TEXT NOT NULL DEFAULT "",
        workspace_uris TEXT NOT NULL DEFAULT "[]",
        status TEXT NOT NULL DEFAULT "",
        source TEXT NOT NULL DEFAULT "",
        project_id TEXT NOT NULL DEFAULT "",
        parent_conversation_id TEXT NOT NULL DEFAULT "",
        not_fully_idle INTEGER NOT NULL DEFAULT 0,
        killed INTEGER NOT NULL DEFAULT 0,
        last_user_input_time TEXT NOT NULL DEFAULT ""
    )
\"\"\")
con.execute(
    "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    (cid, "", prompt[:120], base_step + 2, "2026-12-04 10:00:02+00:00", json.dumps([pathlib.Path.cwd().as_uri()]), "CASCADE_RUN_STATUS_IDLE", "cli", project_id, "", 0, 0, "2026-12-04 10:00:00+00:00"),
)
con.commit()
con.close()

print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": base_step + 1, "state": "DONE", "step_type": "agent_response", "text_delta": f"收到：{{prompt}}"}}}}, ensure_ascii=False), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS", "response": f"收到：{{prompt}}", "num_turns": 1}}}}, ensure_ascii=False), flush=True)
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = tmp_dir / "agy_mock.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = tmp_dir / "agy_mock.sh"
    wrapper.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


class TestCliBackendAndDualStore(unittest.TestCase):
    def test_send_backend_auto_routing_and_uri_resolution(self):
        sys.path.insert(0, str(REPO_ROOT / "server"))
        import cli_backend

        self.assertEqual(cli_backend.resolve_send_backend("auto", True, True, True), "sidecar")
        self.assertEqual(cli_backend.resolve_send_backend("auto", False, True, True), "cli")
        self.assertEqual(cli_backend.resolve_send_backend("auto", False, False, False), "readonly")
        self.assertEqual(cli_backend.resolve_send_backend("cli", True, True, True), "cli")
        self.assertEqual(cli_backend.resolve_send_backend("readonly", True, True, True), "readonly")

        p = cli_backend.file_uri_to_local_path("file:///d%3A/APP")
        self.assertIsNotNone(p)
        if os.name == "nt":
            self.assertEqual(str(p).lower(), "d:\\app")

    def test_cli_backend_new_conversation_resume_and_attachments(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ,
            {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""},
        ):
            tmp_path = Path(tmp)
            app_dir = tmp_path / "antigravity"
            cli_dir = tmp_path / "antigravity-cli"
            app_dir.mkdir(parents=True, exist_ok=True)
            cli_dir.mkdir(parents=True, exist_ok=True)
            log_file = tmp_path / "invocations.jsonl"
            mock_bin = _make_mock_agy_script(tmp_path, cli_dir, log_file, sleep_sec=0.0)

            desktop_cid = "99999999-8888-7777-6666-555555555555"
            _create_full_summaries_db(
                app_dir / "conversation_summaries.db",
                [
                    (
                        desktop_cid,
                        "桌面原生会话",
                        "桌面问题",
                        4,
                        "2026-12-04 09:00:00+00:00",
                        "[]",
                        "CASCADE_RUN_STATUS_IDLE",
                        "app",
                        "outside-of-project",
                        "",
                        0,
                        0,
                        "2026-12-04 08:59:00+00:00",
                    )
                ],
            )

            mod = _load_server_module(
                {
                    "ANTIGRAVITY_APP_DATA_DIR": str(app_dir),
                    "ANTIGRAVITY_CLI_DATA_DIR": str(cli_dir),
                    "BOARD_SIDECAR_ID": "agy-remote-test",
                    "BOARD_BIND_HOST": "127.0.0.1",
                    "BOARD_ACCESS_TOKEN": "",
                    "BOARD_SEND_BACKEND": "auto",
                    "BOARD_CLI_BIN": str(mock_bin),
                    "ANTIGRAVITY_LS_ADDRESS": "",
                    "ANTIGRAVITY_CSRF_TOKEN": "",
                }
            )
            httpd = mod.BoardHTTPServer(("127.0.0.1", 0), mod.BoardHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                def req(method: str, path: str, body=None, headers=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    try:
                        conn.request(method, path, body=body, headers=headers or {})
                        r = conn.getresponse()
                        return r.status, json.loads(r.read().decode("utf-8"))
                    finally:
                        conn.close()

                # 1. /api/health 与 /api/auth/me 应识别为 cli 后端且开放发送/急停能力
                st, health = req("GET", "/api/health")
                self.assertEqual(st, 200)
                self.assertEqual(health["send_backend"], "cli")
                self.assertTrue(health["cli_ready"])

                st, me = req("GET", "/api/auth/me")
                self.assertEqual(st, 200)
                self.assertTrue(me["capabilities"]["can_send_message"])
                self.assertTrue(me["capabilities"]["can_create_conversation"])
                self.assertTrue(me["capabilities"]["can_stop"])

                # 2. 上传图片并通过 CLI 新建会话（验证 --add-dir 传入上传目录）
                st, up = req(
                    "POST",
                    "/api/uploads?conversation_id=drafts",
                    body=b"\x89PNG\r\n\x1a\nfake-png",
                    headers={"Content-Type": "image/png", "X-Filename": "phone_photo.png"},
                )
                self.assertEqual(st, 200, up)
                att_id = up["attachment"]["id"]

                st, created = req(
                    "POST",
                    "/api/conversations",
                    body=json.dumps(
                        {
                            "prompt": "帮我看看这张手机截图",
                            "model": "gemini-4-neon-high",
                            "attachments": [{"id": att_id, "name": "phone_photo.png"}],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 200, created)
                self.assertEqual(created["method"], "agy cli")
                new_cid = created["conversation_id"]
                self.assertEqual(new_cid, "11111111-2222-3333-4444-555555555555")

                # 等待 mock 子进程落盘完成
                deadline = time.time() + 5.0
                while mod._CLI_BACKEND.is_running(new_cid) and time.time() < deadline:
                    time.sleep(0.05)

                st, detail = req("GET", f"/api/conversations/{new_cid}")
                self.assertEqual(st, 200, detail)
                self.assertEqual(detail["meta"]["source"], "cli")
                self.assertGreaterEqual(len(detail["items"]), 2)

                # 3. 同一 CLI 会话连续追问
                st, sent = req(
                    "POST",
                    f"/api/conversations/{new_cid}/messages",
                    body=json.dumps({"content": "继续追问第二句"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 200, sent)
                self.assertEqual(sent["method"], "agy cli")

                deadline = time.time() + 5.0
                while mod._CLI_BACKEND.is_running(new_cid) and time.time() < deadline:
                    time.sleep(0.05)

                invocations = [
                    json.loads(line)
                    for line in log_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(invocations), 2)
                self.assertIn(str(mod.UPLOADS_DIR), invocations[0]["add_dirs"])
                self.assertEqual(invocations[0]["model"], "gemini-4-neon-high")
                self.assertEqual(invocations[1]["cid"], new_cid)
                self.assertIn("继续追问第二句", invocations[1]["prompt"])

                # 4. 在 CLI 后端下向桌面原生会话发送消息应返回清晰 409 引导
                st, err_resp = req(
                    "POST",
                    f"/api/conversations/{desktop_cid}/messages",
                    body=json.dumps({"content": "尝试发往桌面会话"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 409, err_resp)
                self.assertIn("新建会话", err_resp["error"])
            finally:
                mod._CLI_BACKEND.shutdown_all()
                httpd.shutdown()
                httpd.server_close()

    def test_cli_backend_emergency_stop_terminates_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_dir = tmp_path / "antigravity"
            cli_dir = tmp_path / "antigravity-cli"
            app_dir.mkdir(parents=True, exist_ok=True)
            cli_dir.mkdir(parents=True, exist_ok=True)
            log_file = tmp_path / "invocations.jsonl"
            mock_bin = _make_mock_agy_script(tmp_path, cli_dir, log_file, sleep_sec=15.0)

            mod = _load_server_module(
                {
                    "ANTIGRAVITY_APP_DATA_DIR": str(app_dir),
                    "ANTIGRAVITY_CLI_DATA_DIR": str(cli_dir),
                    "BOARD_SIDECAR_ID": "agy-remote-test",
                    "BOARD_BIND_HOST": "127.0.0.1",
                    "BOARD_ACCESS_TOKEN": "",
                    "BOARD_SEND_BACKEND": "cli",
                    "BOARD_CLI_BIN": str(mock_bin),
                }
            )
            httpd = mod.BoardHTTPServer(("127.0.0.1", 0), mod.BoardHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request(
                    "POST",
                    "/api/conversations",
                    body=json.dumps({"prompt": "执行长耗时任务"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                r = conn.getresponse()
                created = json.loads(r.read().decode("utf-8"))
                conn.close()
                self.assertEqual(r.status, 200, created)
                cid = created["conversation_id"]
                self.assertTrue(mod._CLI_BACKEND.is_running(cid))

                # 发起远程急停应立即终止 CLI 子进程
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request(
                    "POST",
                    f"/api/conversations/{cid}/stop",
                    body=json.dumps({"message": "立即停止"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                r = conn.getresponse()
                stopped = json.loads(r.read().decode("utf-8"))
                conn.close()
                self.assertEqual(r.status, 200, stopped)
                self.assertTrue(stopped.get("stopped_cli_process"))
                self.assertFalse(mod._CLI_BACKEND.is_running(cid))
            finally:
                mod._CLI_BACKEND.shutdown_all()
                httpd.shutdown()
                httpd.server_close()

    def test_dual_store_merges_desktop_and_cli_conversations(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_dir = tmp_path / "antigravity"
            cli_dir = tmp_path / "antigravity-cli"
            desktop_cid = "aaaaaaaa-1111-2222-3333-444444444444"
            cli_cid = "bbbbbbbb-1111-2222-3333-444444444444"

            # 桌面 DB 只有 desktop_cid；CLI DB 同时缓存了镜像 desktop_cid 与原生 cli_cid
            _create_full_summaries_db(
                app_dir / "conversation_summaries.db",
                [
                    (
                        desktop_cid,
                        "桌面会话标题",
                        "桌面预览",
                        10,
                        "2026-12-04 08:00:00+00:00",
                        "[]",
                        "CASCADE_RUN_STATUS_IDLE",
                        "app",
                        "outside-of-project",
                        "",
                        0,
                        0,
                        "2026-12-04 07:59:00+00:00",
                    )
                ],
            )
            _create_full_summaries_db(
                cli_dir / "conversation_summaries.db",
                [
                    (
                        desktop_cid,
                        "旧镜像标题",
                        "旧预览",
                        2,
                        "2026-12-04 07:00:00+00:00",
                        "[]",
                        "",
                        "",
                        "outside-of-project",
                        "",
                        0,
                        0,
                        "",
                    ),
                    (
                        cli_cid,
                        "CLI 手机会话",
                        "CLI 预览",
                        4,
                        "2026-12-04 10:30:00+00:00",
                        "[]",
                        "CASCADE_RUN_STATUS_IDLE",
                        "",
                        "default-cli-project",
                        "",
                        0,
                        0,
                        "2026-12-04 10:29:00+00:00",
                    ),
                ],
            )
            (cli_dir / "conversations").mkdir(parents=True, exist_ok=True)
            (cli_dir / "conversations" / f"{cli_cid}.db").write_bytes(b"cli")
            cli_brain = cli_dir / "brain" / cli_cid
            cli_brain.mkdir(parents=True, exist_ok=True)
            (cli_brain / "plan.md").write_text("# CLI Artifact", encoding="utf-8")

            desk_brain = app_dir / "brain" / desktop_cid
            desk_brain.mkdir(parents=True, exist_ok=True)
            (desk_brain / "notes.md").write_text("# Desktop Artifact", encoding="utf-8")

            mod = _load_server_module(
                {
                    "ANTIGRAVITY_APP_DATA_DIR": str(app_dir),
                    "ANTIGRAVITY_CLI_DATA_DIR": str(cli_dir),
                    "BOARD_SIDECAR_ID": "agy-remote-test",
                    "BOARD_BIND_HOST": "127.0.0.1",
                    "BOARD_ACCESS_TOKEN": "",
                }
            )
            data = mod.list_projects_and_conversations()
            ids = [c["id"] for c in data["conversations"]]
            # 去重后两条都在，且桌面原生会话保留桌面标题，CLI 会话标记为 cli
            self.assertEqual(len(ids), 2)
            by_id = {c["id"]: c for c in data["conversations"]}
            self.assertEqual(by_id[desktop_cid]["title"], "桌面会话标题")
            self.assertEqual(by_id[cli_cid]["title"], "CLI 手机会话")
            self.assertEqual(by_id[cli_cid]["source"], "cli")

            # Artifact 定位同时兼容桌面与 CLI brain 目录
            self.assertEqual([a["name"] for a in mod.list_artifacts(cli_cid)], ["plan.md"])
            self.assertEqual([a["name"] for a in mod.list_artifacts(desktop_cid)], ["notes.md"])


if __name__ == "__main__":
    unittest.main()
