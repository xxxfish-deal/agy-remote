<#
.SYNOPSIS
    Read-only diagnostics for AGY Remote on Windows (Python, agentapi, Sidecar/Plugin config, port, /api/health, Firewall, overlay NICs).
    Never prints raw Access Token.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\doctor.ps1
#>
[CmdletBinding()]
param(
    [string]$SidecarId = "agy-remote"
)

$ErrorActionPreference = "Continue"
$ConfigDir = Join-Path $env:USERPROFILE ".gemini\config"
$AppDataDir = if ($env:ANTIGRAVITY_APP_DATA_DIR) { $env:ANTIGRAVITY_APP_DATA_DIR } else { Join-Path $env:USERPROFILE ".gemini\antigravity" }

Write-Host "================ AGY Remote Windows Doctor ================"

# 1. Python & agentapi
$py = Get-Command python -ErrorAction SilentlyContinue
if ($py) {
    $pyVer = (& $py.Source -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>$null)
    Write-Host ("[OK]   Python    : {0} (v{1})" -f $py.Source, $pyVer)
} else {
    Write-Host "[FAIL] Python    : not found in PATH"
}

$agentapi = $null
foreach ($n in @("agentapi", "agentapi.exe", "agentapi.bat", "agentapi.cmd")) {
    $c = Get-Command $n -ErrorAction SilentlyContinue
    if ($c) { $agentapi = $c.Source; break }
}
if (-not $agentapi) {
    foreach ($n in @("agentapi.exe", "agentapi.bat", "agentapi.cmd", "agentapi")) {
        $cand = Join-Path (Join-Path $AppDataDir "bin") $n
        if (Test-Path $cand) { $agentapi = $cand; break }
    }
}
if ($agentapi) {
    Write-Host "[OK]   agentapi  : $agentapi"
} else {
    Write-Host "[WARN] agentapi  : not found in PATH or $AppDataDir\bin"
}

$agyCli = $null
foreach ($n in @("agy", "agy.exe", "agy.cmd")) {
    $c = Get-Command $n -ErrorAction SilentlyContinue
    if ($c) { $agyCli = $c.Source; break }
}
if (-not $agyCli) {
    $cand = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"
    if (Test-Path $cand) { $agyCli = $cand }
}
if ($agyCli) {
    $agyVer = (& $agyCli --version 2>$null | Select-Object -First 1)
    Write-Host ("[OK]   agy CLI   : {0} (v{1})" -f $agyCli, $agyVer)
} else {
    Write-Host "[WARN] agy CLI   : not found (install via: irm https://antigravity.google/cli/install.ps1 | iex)"
}

# 2. Discover active sidecar.json (plugin or standalone)
$candidates = @(
    (Join-Path $ConfigDir "plugins\$SidecarId\sidecars\$SidecarId\sidecar.json"),
    (Join-Path $ConfigDir "sidecars\$SidecarId\sidecar.json")
)
$sidecarJson = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
$bindHost = "127.0.0.1"
$port = 4090
$effectiveId = $SidecarId

if ($sidecarJson -and $py) {
    $ReadCfgScript = @'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
d = json.loads(p.read_text(encoding="utf-8"))
e = d.get("env") or {}
tok = str(e.get("BOARD_ACCESS_TOKEN") or "")
print(f"CMD={d.get('command','')}")
print(f"SID={e.get('BOARD_SIDECAR_ID','agy-remote')}")
print(f"HOST={e.get('BOARD_BIND_HOST','127.0.0.1')}")
print(f"PORT={e.get('BOARD_PORT','4090')}")
print(f"AUTH={'on(len=' + str(len(tok)) + ')' if tok else 'off'}")
print(f"WEBUI={bool(d.get('has_web_ui'))}")
'@
    $kv = @{}
    ($ReadCfgScript | & $py.Source - $sidecarJson) | ForEach-Object {
        $parts = $_ -split "=", 2
        if ($parts.Length -eq 2) { $kv[$parts[0]] = $parts[1] }
    }
    $bindHost = $kv["HOST"]
    $port = [int]$kv["PORT"]
    $effectiveId = $kv["SID"]
    Write-Host "[OK]   Config    : $sidecarJson"
    Write-Host ("       Details   : id={0}, cmd={1}, bind={2}:{3}, auth={4}, has_web_ui={5}" -f $effectiveId, $kv["CMD"], $bindHost, $port, $kv["AUTH"], $kv["WEBUI"])
} else {
    Write-Host "[FAIL] Config    : sidecar.json not found in standalone or plugin directory"
}

# 3. Port & /api/health
$conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if ($conn) {
    $pids = ($conn | Select-Object -ExpandProperty OwningProcess -Unique) -join ","
    Write-Host "[OK]   Listener  : TCP :$port LISTENING (PID=$pids)"
    $probeHost = if ($bindHost -eq "0.0.0.0" -or $bindHost -eq "::") { "127.0.0.1" } else { $bindHost }
    try {
        $resp = Invoke-WebRequest -Uri "http://${probeHost}:${port}/api/health" -TimeoutSec 3 -UseBasicParsing
        Write-Host ("[OK]   Health    : HTTP {0} {1}" -f $resp.StatusCode, $resp.Content)
    } catch {
        Write-Host ("[WARN] Health    : {0}" -f $_.Exception.Message)
    }
} else {
    Write-Host "[WARN] Listener  : TCP :$port is NOT listening"
    Write-Host "       Hint      : Restart Antigravity desktop, or run scripts\start-standalone.ps1 for read-only dashboard fallback."
}

# 4. Sidecar logs
$logDir = Join-Path $AppDataDir ("sidecar_data\" + ($effectiveId -replace '/', '\') + "\logs")
if (Test-Path $logDir) {
    $latest = Get-ChildItem -Path $logDir -Filter "*.log" -File | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($latest) {
        Write-Host "[OK]   Logs      : $($latest.FullName)"
        Get-Content $latest.FullName -Tail 10 | ForEach-Object {
            Write-Host ("       | " + ($_ -replace 'token=[^&\s]+', 'token=<REDACTED>'))
        }
    }
} else {
    Write-Host "[INFO] Logs      : $logDir not created yet"
}

# 5. Firewall & Overlay NICs
$fw = Get-NetFirewallRule -Direction Inbound -Enabled True -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -match "AGY Remote" -or $_.DisplayName -match "$port" }
if ($fw) {
    Write-Host ("[OK]   Firewall  : {0}" -f (($fw | Select-Object -ExpandProperty DisplayName) -join "; "))
} else {
    Write-Host "[WARN] Firewall  : No enabled inbound rule matching 'AGY Remote' / $port"
    if ($bindHost -and $bindHost -ne "0.0.0.0" -and $bindHost -ne "127.0.0.1") {
        Write-Host "       Admin Cmd : New-NetFirewallRule -DisplayName 'AGY Remote ($bindHost)' -Direction Inbound -Protocol TCP -LocalAddress $bindHost -LocalPort $port -Action Allow"
    }
}

$nics = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' }
Write-Host "[INFO] IPv4 NICs :"
foreach ($n in $nics) {
    $mark = if ($n.IPAddress -eq $bindHost) { " <-- bound" } else { "" }
    Write-Host ("       - {0,-16} ({1}){2}" -f $n.IPAddress, $n.InterfaceAlias, $mark)
}
Write-Host "==========================================================="
