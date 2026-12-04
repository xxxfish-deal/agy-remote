<#
.SYNOPSIS
    Uninstall AGY Remote Sidecar, local plugin, and emergency stop hook on Windows.
    Fully compatible with Windows PowerShell 5.1 and PowerShell 7+.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\uninstall.ps1
#>
[CmdletBinding()]
param(
    [string]$SidecarId = "agy-remote"
)

$ErrorActionPreference = "Stop"

function Find-Python {
    foreach ($cmdName in @("python", "python3", "py")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    return $null
}

$PythonBin = Find-Python
if (-not $PythonBin) {
    Write-Error "Python is required to cleanly update config.json / hooks.json."
    exit 1
}

$ConfigDir = Join-Path $env:USERPROFILE ".gemini\config"
$UninstallScript = @'
import json, shutil, sys, time
from pathlib import Path

cfg_dir, sid = Path(sys.argv[1]), sys.argv[2]
ts = time.strftime("%Y%m%d%H%M%S")

def backup_file(p: Path) -> None:
    if p.is_file():
        shutil.copy2(p, p.with_name(f"{p.name}.bak-{ts}"))

for target in [
    cfg_dir / "sidecars" / sid,
    cfg_dir / "plugins" / sid,
]:
    if target.exists():
        shutil.rmtree(target)
        print(f"Removed directory: {target}")

hook_file = cfg_dir / "hooks" / "agy_remote_stop_guard.py"
if hook_file.is_file():
    hook_file.unlink()
    print(f"Removed hook script: {hook_file}")

cfg_path = cfg_dir / "config.json"
if cfg_path.is_file():
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    changed = False
    sidecars = cfg.get("sidecars")
    if isinstance(sidecars, dict):
        for key in (sid, f"{sid}/{sid}"):
            if key in sidecars:
                del sidecars[key]
                changed = True
                print(f"Removed sidecar entry '{key}' from {cfg_path}")
    plugins = cfg.get("plugins")
    if isinstance(plugins, dict) and sid in plugins:
        del plugins[sid]
        changed = True
        print(f"Removed plugin entry '{sid}' from {cfg_path}")
    if changed:
        backup_file(cfg_path)
        cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

hooks_path = cfg_dir / "hooks.json"
if hooks_path.is_file():
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    if isinstance(hooks, dict) and "agy-remote-stop" in hooks:
        backup_file(hooks_path)
        del hooks["agy-remote-stop"]
        if hooks:
            hooks_path.write_text(json.dumps(hooks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Removed 'agy-remote-stop' from {hooks_path}")
        else:
            hooks_path.unlink()
            print(f"Removed empty {hooks_path}")

print("Uninstall complete. Restart Antigravity desktop to stop any running sidecar process.")
'@

if ($PythonBin -match "py\.exe$") {
    $UninstallScript | & $PythonBin -3 - $ConfigDir $SidecarId
} else {
    $UninstallScript | & $PythonBin - $ConfigDir $SidecarId
}
exit $LASTEXITCODE
