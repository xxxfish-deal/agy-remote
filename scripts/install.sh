#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SIDECAR_ID="agy-remote"
BIND_HOST=""
BIND_PORT="4090"
ACCESS_TOKEN=""
NO_AUTH="0"
ALLOW_ALL="0"
INSTALL_HOOK="1"
DEV_SYMLINK="0"
NON_INTERACTIVE="0"

usage() {
  cat <<'EOF'
Usage: bash scripts/install.sh [options]

Options:
  --bind-host <ip>      Bind IP address (default: interactive detection, or 0.0.0.0 with --allow-all)
  --port <port>         Listen port (default: 4090)
  --token <token>       Custom access token (default: auto-generated random token)
  --no-auth             Disable token authentication (cannot be combined with 0.0.0.0)
  --allow-all           Allow binding 0.0.0.0 (requires non-empty token)
  --no-hook             Skip installing the emergency stop lifecycle hook
  --sidecar-id <id>     Sidecar ID (default: agy-remote)
  --dev                 Symlink server.py & web/ instead of copying (for development)
  -y, --yes             Non-interactive mode (use detected/provided defaults)
  -h, --help            Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bind-host) BIND_HOST="$2"; shift 2 ;;
    --port) BIND_PORT="$2"; shift 2 ;;
    --token) ACCESS_TOKEN="$2"; shift 2 ;;
    --no-auth) NO_AUTH="1"; shift ;;
    --allow-all) ALLOW_ALL="1"; shift ;;
    --no-hook) INSTALL_HOOK="0"; shift ;;
    --sidecar-id) SIDECAR_ID="$2"; shift 2 ;;
    --dev) DEV_SYMLINK="1"; shift ;;
    -y|--yes) NON_INTERACTIVE="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

# 1. Detect Python >= 3.9
detect_python() {
  local cand
  for cand in "$(command -v python3 2>/dev/null || true)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    [ -n "$cand" ] && [ -x "$cand" ] || continue
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

PYTHON_BIN="$(detect_python || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "ERROR: Python 3.9+ is required but was not found." >&2
  exit 1
fi
PY_VER="$("$PYTHON_BIN" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
echo "[1/5] Python detected: $PYTHON_BIN (v$PY_VER)"

# 2. Detect private / overlay IPv4 addresses
mapfile_ips=()
while IFS= read -r line; do
  [ -n "$line" ] && mapfile_ips+=("$line")
done < <("$PYTHON_BIN" - <<'PY'
import re, subprocess, sys

ips = []
def add(iface, ip):
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        return
    if any(x[1] == ip for x in ips):
        return
    ips.append((iface, ip))

try:
    if sys.platform == "darwin":
        out = subprocess.check_output(["ifconfig"], text=True, errors="ignore")
        cur = ""
        for ln in out.splitlines():
            m_if = re.match(r"^([a-zA-Z0-9._-]+):", ln)
            if m_if:
                cur = m_if.group(1)
            m_ip = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", ln)
            if m_ip:
                add(cur, m_ip.group(1))
    else:
        out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True, errors="ignore")
        for ln in out.splitlines():
            parts = ln.split()
            if len(parts) >= 4:
                add(parts[1], parts[3].split("/")[0])
except Exception:
    pass

# Prioritize common private overlay / VPN ranges (10.x, 100.64-127.x, utun/tun/tailscale/easytier)
def rank(item):
    iface, ip = item
    low = iface.lower()
    if any(k in low for k in ("easytier", "tailscale", "zt", "wg", "utun", "tun")):
        return (0, ip)
    if ip.startswith("10.") or ip.startswith("100."):
        return (1, ip)
    if ip.startswith("172.") or ip.startswith("192.168."):
        return (2, ip)
    return (3, ip)

ips.sort(key=rank)
for iface, ip in ips:
    print(f"{iface}|{ip}")
PY
)

if [ -z "$BIND_HOST" ]; then
  if [ "$NON_INTERACTIVE" = "1" ]; then
    if [ "$ALLOW_ALL" = "1" ]; then
      BIND_HOST="0.0.0.0"
    elif [ "${#mapfile_ips[@]}" -gt 0 ]; then
      BIND_HOST="${mapfile_ips[0]#*|}"
    else
      BIND_HOST="127.0.0.1"
    fi
  else
    echo ""
    echo "[2/5] 选择服务端监听地址（建议选择你的个人内网组网 IP，如 EasyTier / Tailscale / WireGuard）："
    idx=1
    for entry in "${mapfile_ips[@]}"; do
      iface="${entry%%|*}"
      ip="${entry#*|}"
      echo "  [$idx] $ip  ($iface)"
      idx=$((idx + 1))
    done
    echo "  [0] 0.0.0.0 (监听全部网卡，需开启随机口令保护，适合组网 IP 会变动的情况)"
    echo "  [m] 手动输入 IP 地址"
    default_choice="1"
    if [ "${#mapfile_ips[@]}" -eq 0 ]; then
      default_choice="0"
    fi
    read -r -p "请输入编号 [默认 $default_choice]: " choice
    choice="${choice:-$default_choice}"
    if [ "$choice" = "0" ]; then
      BIND_HOST="0.0.0.0"
      ALLOW_ALL="1"
    elif [ "$choice" = "m" ] || [ "$choice" = "M" ]; then
      read -r -p "请输入监听 IP 地址: " BIND_HOST
    elif [[ "$choice" =~ ^[0-9]+$ ]] && [ "$choice" -ge 1 ] && [ "$choice" -le "${#mapfile_ips[@]}" ]; then
      sel="${mapfile_ips[$((choice - 1))]}"
      BIND_HOST="${sel#*|}"
    else
      echo "无效选择: $choice" >&2
      exit 1
    fi

    read -r -p "监听端口 [默认 $BIND_PORT]: " port_in
    if [ -n "${port_in:-}" ]; then
      BIND_PORT="$port_in"
    fi
  fi
fi

if [ "$BIND_HOST" = "0.0.0.0" ] || [ "$BIND_HOST" = "::" ]; then
  ALLOW_ALL="1"
  if [ "$NO_AUTH" = "1" ]; then
    echo "ERROR: Cannot disable authentication (--no-auth) when binding 0.0.0.0." >&2
    exit 1
  fi
fi

# 3. Access Token
if [ "$NO_AUTH" = "1" ]; then
  ACCESS_TOKEN=""
elif [ -z "$ACCESS_TOKEN" ]; then
  if [ "$NON_INTERACTIVE" = "0" ] && [ "$ALLOW_ALL" = "0" ]; then
    read -r -p "是否开启访问口令保护（推荐，自动生成随机口令）? [Y/n]: " auth_ans
    if [[ "${auth_ans:-Y}" =~ ^[Nn]$ ]]; then
      NO_AUTH="1"
      ACCESS_TOKEN=""
    fi
  fi
  if [ "$NO_AUTH" = "0" ]; then
    ACCESS_TOKEN="$("$PYTHON_BIN" -c 'import secrets; print(secrets.token_urlsafe(24))')"
  fi
fi

# 4. Install sidecar files
CONFIG_DIR="$HOME/.gemini/config"
SIDECAR_DIR="$CONFIG_DIR/sidecars/$SIDECAR_ID"
HOOKS_DIR="$CONFIG_DIR/hooks"
mkdir -p "$SIDECAR_DIR" "$HOOKS_DIR"

echo "[3/5] Installing sidecar to $SIDECAR_DIR ..."
if [ "$DEV_SYMLINK" = "1" ]; then
  ln -sfn "$REPO_DIR/server/server.py" "$SIDECAR_DIR/server.py"
  if [ -f "$REPO_DIR/server/cli_backend.py" ]; then
    ln -sfn "$REPO_DIR/server/cli_backend.py" "$SIDECAR_DIR/cli_backend.py"
  fi
  rm -rf "$SIDECAR_DIR/web"
  ln -sfn "$REPO_DIR/server/web" "$SIDECAR_DIR/web"
else
  cp "$REPO_DIR/server/server.py" "$SIDECAR_DIR/server.py"
  chmod +x "$SIDECAR_DIR/server.py"
  if [ -f "$REPO_DIR/server/cli_backend.py" ]; then
    cp "$REPO_DIR/server/cli_backend.py" "$SIDECAR_DIR/cli_backend.py"
  fi
  rm -rf "$SIDECAR_DIR/web"
  cp -R "$REPO_DIR/server/web" "$SIDECAR_DIR/web"
fi

"$PYTHON_BIN" - "$REPO_DIR/server/sidecar.json.template" "$SIDECAR_DIR/sidecar.json" \
  "$PYTHON_BIN" "$BIND_HOST" "$BIND_PORT" "$ALLOW_ALL" "$ACCESS_TOKEN" "$SIDECAR_ID" <<'PY'
import json, os, sys
from pathlib import Path

tpl_path, out_path, py_bin, host, port, allow_all, token, sidecar_id = sys.argv[1:9]
data = json.loads(Path(tpl_path).read_text(encoding="utf-8"))
data["command"] = py_bin
data["env"]["BOARD_SIDECAR_ID"] = sidecar_id
data["env"]["BOARD_BIND_HOST"] = host
data["env"]["BOARD_PORT"] = str(port)
data["env"]["BOARD_ALLOW_ALL_INTERFACES"] = "1" if allow_all == "1" else "0"
data["env"]["BOARD_ACCESS_TOKEN"] = token
Path(out_path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
os.chmod(out_path, 0o600)
PY

# 5. Merge ~/.gemini/config/config.json and optional hooks.json
echo "[4/5] Registering sidecar in $CONFIG_DIR/config.json ..."
"$PYTHON_BIN" - "$CONFIG_DIR/config.json" "$SIDECAR_ID" <<'PY'
import json, shutil, sys, time
from pathlib import Path

cfg_path = Path(sys.argv[1])
sidecar_id = sys.argv[2]

if cfg_path.is_file():
    bak = cfg_path.with_name(f"{cfg_path.name}.bak-{time.strftime('%Y%m%d%H%M%S')}")
    shutil.copy2(cfg_path, bak)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
else:
    cfg = {}

sidecars = cfg.setdefault("sidecars", {})
entry = sidecars.get(sidecar_id) if isinstance(sidecars.get(sidecar_id), dict) else {}
entry["enabled"] = True
entry.setdefault("schemaVersion", 1)
sidecars[sidecar_id] = entry

cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY

if [ "$INSTALL_HOOK" = "1" ]; then
  if [ "$NON_INTERACTIVE" = "0" ]; then
    read -r -p "是否同时安装「手机远程急停」Hook（推荐）? [Y/n]: " hook_ans
    if [[ "${hook_ans:-Y}" =~ ^[Nn]$ ]]; then
      INSTALL_HOOK="0"
    fi
  fi
fi

if [ "$INSTALL_HOOK" = "1" ]; then
  HOOK_DEST="$HOOKS_DIR/agy_remote_stop_guard.py"
  cp "$REPO_DIR/hooks/stop_guard.py" "$HOOK_DEST"
  chmod +x "$HOOK_DEST"
  echo "[5/5] Registering emergency stop hook in $CONFIG_DIR/hooks.json ..."
  "$PYTHON_BIN" - "$CONFIG_DIR/hooks.json" "$PYTHON_BIN" "$HOOK_DEST" "$SIDECAR_ID" <<'PY'
import json, shlex, shutil, sys, time
from pathlib import Path

hooks_path = Path(sys.argv[1])
py_bin = sys.argv[2]
hook_dest = sys.argv[3]
sidecar_id = sys.argv[4]

if hooks_path.is_file():
    bak = hooks_path.with_name(f"{hooks_path.name}.bak-{time.strftime('%Y%m%d%H%M%S')}")
    shutil.copy2(hooks_path, bak)
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
else:
    hooks = {}

cmd = f"{shlex.quote(py_bin)} {shlex.quote(hook_dest)} --sidecar-id {shlex.quote(sidecar_id)}"
hooks["agy-remote-stop"] = {
    "enabled": True,
    "PreInvocation": [{"type": "command", "command": cmd, "timeout": 5}],
    "PostInvocation": [{"type": "command", "command": cmd, "timeout": 5}],
    "Stop": [{"type": "command", "command": cmd, "timeout": 5}],
}
hooks_path.write_text(json.dumps(hooks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
else
  echo "[5/5] Skipped emergency stop hook installation."
fi

# Print connection info & pairing string
CONNECT_HOST="$BIND_HOST"
if [ "$BIND_HOST" = "0.0.0.0" ] && [ "${#mapfile_ips[@]}" -gt 0 ]; then
  CONNECT_HOST="${mapfile_ips[0]#*|}"
fi
HOST_LABEL="$(hostname -s 2>/dev/null || hostname || echo Desktop)"

"$PYTHON_BIN" - "$CONNECT_HOST" "$BIND_PORT" "$ACCESS_TOKEN" "$HOST_LABEL" "$BIND_HOST" "$SIDECAR_DIR/sidecar.json" <<'PY'
import sys, urllib.parse

connect_host, port, token, host_label, bind_host, sidecar_json = sys.argv[1:7]
base_url = f"http://{connect_host}:{port}"
q = {"url": base_url, "name": host_label}
if token:
    q["token"] = token
pair_uri = "agyremote://connect?" + urllib.parse.urlencode(q)

print("")
print("============================================================")
print("  AGY Remote 安装完成！请重启 Antigravity 桌面端使其生效。")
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
print("  提示：若需关闭口令保护，将 sidecar.json 中 BOARD_ACCESS_TOKEN 清空并重启 Antigravity。")
print("============================================================")
PY
