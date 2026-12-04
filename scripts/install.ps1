<#
.SYNOPSIS
    Install and register AGY Remote Sidecar (or Antigravity 2.0 local plugin) and optional emergency stop hook on Windows.
    Fully compatible with Windows PowerShell 5.1 and PowerShell 7+.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install.ps1
    powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -BindHost 10.0.0.2 -Port 4090 -Yes
    powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -Mode plugin -BindHost 10.0.0.2 -Port 4090 -KeepToken -Yes
#>
[CmdletBinding()]
param(
    [ValidateSet("sidecar", "plugin")]
    [string]$Mode = "sidecar",
    [string]$BindHost = "",
    [int]$Port = 4090,
    [string]$Token = "",
    [switch]$KeepToken,
    [switch]$NoAuth,
    [switch]$AllowAll,
    [switch]$NoHook,
    [string]$SidecarId = "agy-remote",
    [string]$ProjectId = "",
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$RepoDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

function Invoke-PythonStdin {
    param(
        [Parameter(Mandatory = $true)][string]$PythonBin,
        [Parameter(Mandatory = $true)][string]$Script,
        [string[]]$ScriptArgs = @()
    )
    # 通过 stdin 传入 Python 代码，避免 Windows PowerShell 5.1 在 -c 参数中剥离双引号导致语法错误。
    $output = $Script | & $PythonBin - @ScriptArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Python helper exited with code $LASTEXITCODE"
    }
    return $output
}

function Find-Python39 {
    $probe = 'import sys; print(sys.executable if sys.version_info >= (3, 9) else "")'
    foreach ($cmdName in @("python", "python3", "py")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            if ($cmd.Source -match "py\.exe$") {
                $exe = ($probe | & $cmd.Source -3 - 2>$null | Select-Object -First 1)
            } else {
                $exe = ($probe | & $cmd.Source - 2>$null | Select-Object -First 1)
            }
            if ($exe) {
                $exe = $exe.Trim()
                if (Test-Path $exe) {
                    return [PSCustomObject]@{
                        Executable = $exe
                        PreferredCommand = if ($cmdName -eq "python") { "python" } else { $exe }
                    }
                }
            }
        } catch {}
    }
    return $null
}

$PyInfo = Find-Python39
if (-not $PyInfo) {
    Write-Error "Python 3.9+ is required but was not found in PATH. Please install Python 3.9+ first."
    exit 1
}
$PythonBin = $PyInfo.Executable
$SidecarPythonCmd = $PyInfo.PreferredCommand
$PyVer = (Invoke-PythonStdin -PythonBin $PythonBin -Script 'import sys; print(".".join(map(str, sys.version_info[:3])))' | Select-Object -First 1).Trim()
Write-Host "[1/5] Python detected: $PythonBin (v$PyVer)"

# Detect non-loopback IPv4 addresses
$IpEntries = @()
try {
    $addrs = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop |
        Where-Object {
            $_.IPAddress -notmatch "^127\." -and
            $_.IPAddress -notmatch "^169\.254\." -and
            $_.PrefixOrigin -ne "WellKnown"
        } |
        Sort-Object -Property @{
            Expression = {
                $alias = ($_.InterfaceAlias + "").ToLower()
                if ($alias -match "easytier|et_|tailscale|zerotier|wireguard|tun|wg") { 0 }
                elseif ($_.IPAddress -match "^(10\.|100\.)") { 1 }
                elseif ($_.IPAddress -match "^(172\.|192\.168\.)") { 2 }
                else { 3 }
            }
        }, IPAddress
    foreach ($a in $addrs) {
        $IpEntries += [PSCustomObject]@{ Alias = $a.InterfaceAlias; IP = $a.IPAddress }
    }
} catch {}

if (-not $BindHost) {
    if ($Yes) {
        if ($AllowAll) {
            $BindHost = "0.0.0.0"
        } elseif ($IpEntries.Count -gt 0) {
            $BindHost = $IpEntries[0].IP
        } else {
            $BindHost = "127.0.0.1"
        }
    } else {
        Write-Host ""
        Write-Host "[2/5] 选择服务端监听地址（建议选择个人内网组网 IP，如 EasyTier / Tailscale / WireGuard）："
        for ($i = 0; $i -lt $IpEntries.Count; $i++) {
            Write-Host ("  [{0}] {1}  ({2})" -f ($i + 1), $IpEntries[$i].IP, $IpEntries[$i].Alias)
        }
        Write-Host "  [0] 0.0.0.0 (监听全部网卡，需开启随机口令保护，适合组网 IP 会变动的情况)"
        Write-Host "  [m] 手动输入 IP 地址"
        $defaultChoice = if ($IpEntries.Count -gt 0) { "1" } else { "0" }
        $choice = Read-Host "请输入编号 [默认 $defaultChoice]"
        if ([string]::IsNullOrWhiteSpace($choice)) { $choice = $defaultChoice }

        if ($choice -eq "0") {
            $BindHost = "0.0.0.0"
            $AllowAll = $true
        } elseif ($choice -match "^[mM]$") {
            $BindHost = (Read-Host "请输入监听 IP 地址").Trim()
        } elseif ($choice -match "^\d+$" -and [int]$choice -ge 1 -and [int]$choice -le $IpEntries.Count) {
            $BindHost = $IpEntries[[int]$choice - 1].IP
        } else {
            Write-Error "无效选择: $choice"
            exit 1
        }

        $portIn = Read-Host "监听端口 [默认 $Port]"
        if (-not [string]::IsNullOrWhiteSpace($portIn)) {
            $Port = [int]$portIn
        }
    }
}

if ($BindHost -eq "0.0.0.0" -or $BindHost -eq "::") {
    $AllowAll = $true
    if ($NoAuth) {
        Write-Error "Cannot disable authentication (-NoAuth) when binding 0.0.0.0."
        exit 1
    }
}

$ConfigDir = Join-Path $env:USERPROFILE ".gemini\config"
$ExistingToken = ""
if ($KeepToken -and (-not $NoAuth) -and (-not $Token)) {
    $ReadTokenScript = @'
import json, sys
from pathlib import Path
cfg_dir, sid = Path(sys.argv[1]), sys.argv[2]
candidates = [
    cfg_dir / "plugins" / sid / "sidecars" / sid / "sidecar.json",
    cfg_dir / "sidecars" / sid / "sidecar.json",
]
for p in candidates:
    if p.is_file():
        try:
            tok = str((json.loads(p.read_text(encoding="utf-8")).get("env") or {}).get("BOARD_ACCESS_TOKEN") or "").strip()
            if tok:
                print(tok)
                break
        except Exception:
            pass
'@
    $foundTok = Invoke-PythonStdin -PythonBin $PythonBin -Script $ReadTokenScript -ScriptArgs @($ConfigDir, $SidecarId) | Select-Object -First 1
    if ($foundTok) { $ExistingToken = $foundTok.Trim() }
}

if ($NoAuth) {
    $Token = ""
} elseif (-not $Token) {
    if ($ExistingToken) {
        $Token = $ExistingToken
    } else {
        if ((-not $Yes) -and (-not $AllowAll)) {
            $authAns = Read-Host "是否开启访问口令保护（推荐，自动生成随机口令）? [Y/n]"
            if ($authAns -match "^[nN]$") {
                $NoAuth = $true
                $Token = ""
            }
        }
        if (-not $NoAuth) {
            $Token = (Invoke-PythonStdin -PythonBin $PythonBin -Script 'import secrets; print(secrets.token_urlsafe(24))' | Select-Object -First 1).Trim()
        }
    }
}

$InstallHook = -not $NoHook
if ($InstallHook -and (-not $Yes)) {
    $hookAns = Read-Host "是否同时安装「手机远程急停」Hook（推荐）? [Y/n]"
    if ($hookAns -match "^[nN]$") { $InstallHook = $false }
}

$AllowAllFlag = if ($AllowAll) { "1" } else { "0" }
$InstallHookFlag = if ($InstallHook) { "1" } else { "0" }

$DeployScript = @'
import json, os, shutil, sys, time
from pathlib import Path

(
    repo_dir_s,
    cfg_dir_s,
    mode,
    sidecar_id,
    py_cmd,
    bind_host,
    port_s,
    allow_all,
    install_hook,
) = sys.argv[1:10]
token = os.environ.get("_AGY_INSTALL_TOKEN", "")
project_id = os.environ.get("_AGY_INSTALL_PROJECT_ID", "").strip()

repo_dir = Path(repo_dir_s)
cfg_dir = Path(cfg_dir_s)
cfg_dir.mkdir(parents=True, exist_ok=True)
ts = time.strftime("%Y%m%d%H%M%S")

def backup_file(p: Path) -> None:
    if p.is_file():
        bak = p.with_name(f"{p.name}.bak-{ts}")
        shutil.copy2(p, bak)

tpl_data = json.loads((repo_dir / "server" / "sidecar.json.template").read_text(encoding="utf-8"))

if mode == "plugin":
    plugin_dir = cfg_dir / "plugins" / sidecar_id
    sidecar_dir = plugin_dir / "sidecars" / sidecar_id
    hooks_dir = plugin_dir / "hooks"
    assets_dir = plugin_dir / "assets"
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    icon_src = repo_dir / "server" / "web" / "icon-192.png"
    if icon_src.is_file():
        shutil.copy2(icon_src, assets_dir / "logo.png")

    plugin_manifest = {
        "name": sidecar_id,
        "displayName": "AGY Remote",
        "version": "1.0.0",
        "description": "Mobile & Web remote dashboard for monitoring and controlling Antigravity desktop sessions over your private network.",
        "logo": "assets/logo.png",
        "repository": "https://github.com/kunkunandtutu/agy-remote",
    }
    (plugin_dir / "plugin.json").write_text(
        json.dumps(plugin_manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    effective_sidecar_id = f"{sidecar_id}/{sidecar_id}"
    sidecar_data = dict(tpl_data)
    sidecar_data["command"] = py_cmd
    sidecar_data["has_web_ui"] = True
    sidecar_data["ui_config"] = {
        "views": [
            {
                "title": "AGY Remote",
                "path": "/",
                "entrypoint": "SIDECAR_UI_ENTRYPOINT_AUX_PANE",
            }
        ]
    }
else:
    sidecar_dir = cfg_dir / "sidecars" / sidecar_id
    hooks_dir = cfg_dir / "hooks"
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    effective_sidecar_id = sidecar_id
    sidecar_data = dict(tpl_data)
    sidecar_data["command"] = py_cmd

print(f"[3/5] Installing {mode} files to {sidecar_dir} ...")
shutil.copy2(repo_dir / "server" / "server.py", sidecar_dir / "server.py")
cli_backend_src = repo_dir / "server" / "cli_backend.py"
if cli_backend_src.is_file():
    shutil.copy2(cli_backend_src, sidecar_dir / "cli_backend.py")
web_dest = sidecar_dir / "web"
if web_dest.exists():
    shutil.rmtree(web_dest)
shutil.copytree(repo_dir / "server" / "web", web_dest)

env = dict(sidecar_data.get("env") or {})
env["BOARD_SIDECAR_ID"] = effective_sidecar_id
env["BOARD_BIND_HOST"] = bind_host
env["BOARD_PORT"] = str(port_s)
env["BOARD_ALLOW_ALL_INTERFACES"] = allow_all
env["BOARD_ACCESS_TOKEN"] = token
env.setdefault("BOARD_SEND_BACKEND", "auto")
env["PYTHONUNBUFFERED"] = "1"
sidecar_data["env"] = env

sidecar_json_path = sidecar_dir / "sidecar.json"
sidecar_json_path.write_text(
    json.dumps(sidecar_data, indent=2, ensure_ascii=False) + "\n",
    encoding="utf-8",
)

cfg_path = cfg_dir / "config.json"
print(f"[4/5] Registering sidecar ({effective_sidecar_id}) in {cfg_path} ...")
if cfg_path.is_file():
    backup_file(cfg_path)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
else:
    cfg = {}

if mode == "plugin":
    plugins = cfg.setdefault("plugins", {})
    p_entry = plugins.get(sidecar_id) if isinstance(plugins.get(sidecar_id), dict) else {}
    p_entry["enabled"] = True
    plugins[sidecar_id] = p_entry

sidecars = cfg.setdefault("sidecars", {})
entry = sidecars.get(effective_sidecar_id) if isinstance(sidecars.get(effective_sidecar_id), dict) else {}
entry["enabled"] = True
entry.setdefault("schemaVersion", 1)
entry.setdefault("resolvedPermissions", {})
if project_id:
    entry["projectId"] = project_id
sidecars[effective_sidecar_id] = entry
cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

if install_hook == "1":
    hook_dest = hooks_dir / "agy_remote_stop_guard.py"
    shutil.copy2(repo_dir / "hooks" / "stop_guard.py", hook_dest)
    if mode == "plugin":
        hooks_path = cfg_dir / "plugins" / sidecar_id / "hooks.json"
        cmd = f'{py_cmd} ./hooks/agy_remote_stop_guard.py --sidecar-id "{effective_sidecar_id}"'
    else:
        hooks_path = cfg_dir / "hooks.json"
        cmd = f'"{py_cmd}" "{hook_dest}" --sidecar-id "{effective_sidecar_id}"'
    print(f"[5/5] Registering emergency stop hook in {hooks_path} ...")
    if hooks_path.is_file():
        backup_file(hooks_path)
        hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    else:
        hooks = {}
    hooks["agy-remote-stop"] = {
        "enabled": True,
        "PreInvocation": [{"type": "command", "command": cmd, "timeout": 5}],
        "PostInvocation": [{"type": "command", "command": cmd, "timeout": 5}],
        "Stop": [{"type": "command", "command": cmd, "timeout": 5}],
    }
    hooks_path.write_text(json.dumps(hooks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
else:
    print("[5/5] Skipped emergency stop hook installation.")

print(f"SIDECAR_JSON={sidecar_json_path}")
'@

$env:_AGY_INSTALL_TOKEN = $Token
$env:_AGY_INSTALL_PROJECT_ID = $ProjectId
try {
    $deployOut = Invoke-PythonStdin -PythonBin $PythonBin -Script $DeployScript -ScriptArgs @(
        $RepoDir,
        $ConfigDir,
        $Mode,
        $SidecarId,
        $SidecarPythonCmd,
        $BindHost,
        "$Port",
        $AllowAllFlag,
        $InstallHookFlag
    )
} finally {
    Remove-Item Env:_AGY_INSTALL_TOKEN -ErrorAction SilentlyContinue
    Remove-Item Env:_AGY_INSTALL_PROJECT_ID -ErrorAction SilentlyContinue
}
$SidecarJsonPath = ""
foreach ($line in $deployOut) {
    if ($line -like "SIDECAR_JSON=*") {
        $SidecarJsonPath = $line.Substring("SIDECAR_JSON=".Length)
    } else {
        Write-Host $line
    }
}

$ConnectHost = if ($BindHost -eq "0.0.0.0" -and $IpEntries.Count -gt 0) { $IpEntries[0].IP } else { $BindHost }
$HostLabel = $env:COMPUTERNAME

# Check whether an inbound firewall rule already exists for this port
$HasFwRule = $false
try {
    $fwMatch = Get-NetFirewallRule -Direction Inbound -Enabled True -ErrorAction SilentlyContinue |
        Where-Object { $_.DisplayName -match "AGY Remote" -or $_.DisplayName -match "$Port" }
    if ($fwMatch) { $HasFwRule = $true }
} catch {}

$FwCmd = if ($BindHost -eq "0.0.0.0" -or $BindHost -eq "::") {
    "New-NetFirewallRule -DisplayName 'AGY Remote' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow"
} else {
    "New-NetFirewallRule -DisplayName 'AGY Remote ($BindHost)' -Direction Inbound -Protocol TCP -LocalAddress $BindHost -LocalPort $Port -Action Allow"
}

$PrintInfoScript = @'
import os, sys, urllib.parse
connect_host, port, host_label, bind_host, sidecar_json, mode, fw_ok, fw_cmd = sys.argv[1:9]
token = os.environ.get("_AGY_INSTALL_TOKEN", "")
base_url = f"http://{connect_host}:{port}"
q = {"url": base_url, "name": host_label}
if token:
    q["token"] = token
pair_uri = "agyremote://connect?" + urllib.parse.urlencode(q)
print("")
print("============================================================")
print(f"  AGY Remote ({mode}) 安装完成！请重启 Antigravity 桌面端使其生效。")
print("============================================================")
print(f"  监听地址  : http://{bind_host}:{port}")
print(f"  访问地址  : {base_url}")
if token:
    print(f"  访问口令  : {token}")
    print(f"  浏览器直达: {base_url}/#token={urllib.parse.quote(token, safe='')}")
else:
    print("  访问口令  : 已关闭（免密访问）")
print("")
print("  Android App 一键配对串（复制到手机，打开 App 点「粘贴配对串」）：")
print(f"  {pair_uri}")
print("")
print(f"  配置文件  : {sidecar_json}")
if fw_ok != "1":
    print(f"  Windows 防火墙尚未放行端口 {port}，请在管理员 PowerShell 运行：")
    print(f"  {fw_cmd}")
print("  排障体检  : powershell -ExecutionPolicy Bypass -File scripts\\doctor.ps1")
print("============================================================")
'@
$fwFlag = if ($HasFwRule) { "1" } else { "0" }
$env:_AGY_INSTALL_TOKEN = $Token
try {
    Invoke-PythonStdin -PythonBin $PythonBin -Script $PrintInfoScript -ScriptArgs @(
        $ConnectHost, "$Port", $HostLabel, $BindHost, $SidecarJsonPath, $Mode, $fwFlag, $FwCmd
    ) | ForEach-Object { Write-Host $_ }
} finally {
    Remove-Item Env:_AGY_INSTALL_TOKEN -ErrorAction SilentlyContinue
}
