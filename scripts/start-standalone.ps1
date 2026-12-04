<#
.SYNOPSIS
    Start or stop AGY Remote server.py as a standalone Windows background process (fallback read-only dashboard mode).
    Reads configuration from installed sidecar.json without passing Access Token on the command line.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\start-standalone.ps1
    powershell -ExecutionPolicy Bypass -File scripts\start-standalone.ps1 -Stop
#>
[CmdletBinding()]
param(
    [string]$SidecarId = "agy-remote",
    [ValidateSet("auto", "sidecar", "cli", "readonly")]
    [string]$Backend = "auto",
    [switch]$Stop
)

$ErrorActionPreference = "Stop"
$ConfigDir = Join-Path $env:USERPROFILE ".gemini\config"
$AppDataDir = if ($env:ANTIGRAVITY_APP_DATA_DIR) { $env:ANTIGRAVITY_APP_DATA_DIR } else { Join-Path $env:USERPROFILE ".gemini\antigravity" }

$candidates = @(
    (Join-Path $ConfigDir "plugins\$SidecarId\sidecars\$SidecarId\sidecar.json"),
    (Join-Path $ConfigDir "sidecars\$SidecarId\sidecar.json")
)
$sidecarJson = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $sidecarJson) {
    Write-Error "sidecar.json not found. Run scripts\install.ps1 first."
    exit 1
}

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Error "Python 3.9+ not found in PATH."
    exit 1
}

$HelperScript = @'
import json, os, subprocess, sys
from pathlib import Path

sidecar_json = Path(sys.argv[1])
app_data_dir = Path(sys.argv[2])
action = sys.argv[3]
backend_mode = sys.argv[4] if len(sys.argv) > 4 else "auto"

data = json.loads(sidecar_json.read_text(encoding="utf-8"))
env_map = dict(data.get("env") or {})
sid = str(env_map.get("BOARD_SIDECAR_ID") or "agy-remote")
bind_host = str(env_map.get("BOARD_BIND_HOST") or "127.0.0.1")
bind_port = str(env_map.get("BOARD_PORT") or "4090")

log_dir = app_data_dir / "sidecar_data" / sid / "logs"
log_dir.mkdir(parents=True, exist_ok=True)
pid_file = log_dir / "standalone.pid"
log_file = log_dir / "standalone.log"

if action == "stop":
    if not pid_file.is_file():
        print("No standalone PID file found.")
        sys.exit(0)
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
    pid_file.unlink(missing_ok=True)
    print(f"Stopped standalone AGY Remote (PID={pid}).")
    sys.exit(0)

# Prevent duplicate listener on Windows (where SO_REUSEADDR can allow dual bind)
import socket
try:
    probe = socket.create_connection(
        ("127.0.0.1" if bind_host in ("0.0.0.0", "::", "") else bind_host, int(bind_port)),
        timeout=0.5,
    )
    probe.close()
    print(f"AGY Remote is already listening on {bind_host}:{bind_port}; skipping duplicate start.")
    sys.exit(0)
except OSError:
    pass

# Start hidden background process inheriting sidecar.json env (token stays in env, never in CLI args).
# Explicitly strip any ephemeral agent-shell LS/CSRF variables so standalone mode stays strictly clean read-only.
child_env = {
    k: v for k, v in os.environ.items()
    if k.upper() not in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_CONVERSATION_ID")
}
for k, v in env_map.items():
    child_env[str(k)] = str(v)
if backend_mode:
    child_env["BOARD_SEND_BACKEND"] = backend_mode
child_env["PYTHONUTF8"] = "1"
child_env["PYTHONIOENCODING"] = "utf-8"

server_dir = sidecar_json.parent
log_fp = open(log_file, "ab")
flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
proc = subprocess.Popen(
    [sys.executable, "-u", "server.py"],
    cwd=str(server_dir),
    env=child_env,
    stdout=log_fp,
    stderr=subprocess.STDOUT,
    stdin=subprocess.DEVNULL,
    creationflags=flags,
)
pid_file.write_text(str(proc.pid), encoding="utf-8")
print(f"Started standalone AGY Remote (PID={proc.pid}, backend={backend_mode}) on http://{bind_host}:{bind_port}")
print(f"Log file: {log_file}")
print("Note: When official Antigravity CLI (agy) is installed, backend=auto/cli enables full two-way messaging, image reading, and emergency stop even while screen is locked.")
'@

$act = if ($Stop) { "stop" } else { "start" }
$HelperScript | & $py.Source - $sidecarJson $AppDataDir $act $Backend
exit $LASTEXITCODE
