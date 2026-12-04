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


if __name__ == "__main__":
    unittest.main()
