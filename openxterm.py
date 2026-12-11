#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenXTerm — Open-source, Zero-Login Server Monitor + SSH Terminal + SFTP Workspace.

Combines server-monitor-main's agentless GPU/NPU/cluster monitoring dashboard with an
Xterminal-style multi-tab interactive SSH/Local terminal, visual SFTP file manager with
inline code editor, and reusable quick command snippets — 100% local, no login required.
"""
import argparse
import base64
import collections
import getpass
import json
import mimetypes
import os
import pathlib
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from flight_manager import (
    capture_pane_log,
    control_bridge,
    launch_mission,
    load_missions,
    probe_flight_status,
    save_missions,
    stop_mission,
)
from ssh_manager import (
    HAS_LOCAL_PTY,
    HAS_PARAMIKO,
    LocalTerminalSession,
    SFTPManager,
    SSHTerminalSession,
    open_paramiko_client,
    test_ssh_paramiko,
)
from ws_server import WebSocketClosed, WebSocketConnection

VERSION = "1.0.0"
APP_NAME = "OpenXTerm"
BASE = pathlib.Path(__file__).resolve().parent


def _resolve_data_dir() -> pathlib.Path:
    env_dir = os.environ.get("OPENXTERM_DATA_DIR") or os.environ.get("SM_DATA_DIR")
    candidates = [
        pathlib.Path(env_dir).expanduser() if env_dir else None,
        pathlib.Path.home() / ".openxterm",
        BASE / ".data",
    ]
    for c in candidates:
        if c is None:
            continue
        try:
            c.mkdir(parents=True, exist_ok=True)
            return c
        except OSError:
            continue
    fallback = pathlib.Path("/tmp/openxterm")
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


DATA_DIR = _resolve_data_dir()
CONFIG_FILE = DATA_DIR / "config.json"
SNIPPETS_FILE = DATA_DIR / "snippets.json"
LEGACY_CONFIG = pathlib.Path.home() / ".server-monitor" / "config.json"

DEFAULT_CFG = {
    "servers": [],
    "interval": 3,
    "port": 18765,
}

DEFAULT_SNIPPETS = [
    {"id": "uav-jtop", "group": "无人机 / Jetson NX", "name": "查看 Jetson 实时功耗与频率", "cmd": "tegrastats --interval 1000", "autoEnter": True},
    {"id": "uav-ros1-topics", "group": "无人机 / Jetson NX", "name": "ROS1 查看活跃话题", "cmd": "rostopic list", "autoEnter": True},
    {"id": "uav-ros2-topics", "group": "无人机 / Jetson NX", "name": "ROS2 查看活跃话题", "cmd": "ros2 topic list", "autoEnter": True},
    {"id": "uav-mavros", "group": "无人机 / Jetson NX", "name": "检查飞控串口设备", "cmd": "ls -l /dev/ttyACM* /dev/ttyUSB* /dev/ttyTHS* 2>/dev/null", "autoEnter": True},
    {"id": "uav-tmux-new", "group": "无人机 / Jetson NX", "name": "创建防断线飞行 tmux 会话", "cmd": "tmux new -s flight", "autoEnter": True},
    {"id": "gpu-smi", "group": "GPU / 算力", "name": "查看 NVIDIA 显卡状态", "cmd": "nvidia-smi", "autoEnter": True},
    {"id": "gpu-watch", "group": "GPU / 算力", "name": "实时刷新显卡 (1s)", "cmd": "watch -n 1 nvidia-smi", "autoEnter": True},
    {"id": "npu-smi", "group": "GPU / 算力", "name": "查看昇腾 NPU 状态", "cmd": "npu-smi info", "autoEnter": True},
    {"id": "sys-top", "group": "系统运维", "name": "查看磁盘空间 (防 rosbag 爆盘)", "cmd": "df -h", "autoEnter": True},
    {"id": "sys-mem", "group": "系统运维", "name": "查看内存占用", "cmd": "free -h", "autoEnter": True},
    {"id": "docker-ps", "group": "Docker", "name": "查看运行中容器", "cmd": "docker ps --format 'table {{.Names}}\\t{{.Status}}\\t{{.Ports}}'", "autoEnter": True},
    {"id": "tmux-ls", "group": "会话管理", "name": "列出 tmux 会话", "cmd": "tmux ls", "autoEnter": True},
]

IS_WIN_HOST = sys.platform == "win32"
SUBPROC_KWARGS = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if IS_WIN_HOST else {}


def find_ssh_bin() -> str:
    found = shutil.which("ssh")
    if found:
        return found
    if IS_WIN_HOST:
        win_ssh = pathlib.Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
        if win_ssh.is_file():
            return str(win_ssh)
    return "ssh"


SSH_BIN = find_ssh_bin()
HAS_SSH = bool(shutil.which("ssh") or (IS_WIN_HOST and pathlib.Path(SSH_BIN).is_file()))

SSH_BASE = [
    SSH_BIN,
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=8",
    "-o", "ServerAliveInterval=10",
    "-o", "ServerAliveCountMax=3",
]


def _default_my_users():
    try:
        u = getpass.getuser()
        return [u] if u else []
    except Exception:
        return []


def _needs_paramiko(server: dict) -> bool:
    return bool(server.get("password") or server.get("port") or server.get("keyPath") or not HAS_SSH)


def load_cfg():
    # Migrate from legacy ~/.server-monitor/config.json if ~/.openxterm/config.json does not exist
    if not CONFIG_FILE.is_file() and LEGACY_CONFIG.is_file():
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(LEGACY_CONFIG, CONFIG_FILE)
        except OSError:
            pass

    for candidate in (CONFIG_FILE, LEGACY_CONFIG, BASE / "config.json"):
        if candidate.is_file():
            try:
                cfg = json.loads(candidate.read_text(encoding="utf-8"))
                if not isinstance(cfg, dict):
                    continue
                for k, v in DEFAULT_CFG.items():
                    cfg.setdefault(k, v if not isinstance(v, list) else list(v))
                if not isinstance(cfg.get("servers"), list):
                    cfg["servers"] = []
                cfg["interval"] = max(1, min(30, int(cfg.get("interval", 3))))
                cfg["port"] = max(1024, min(65535, int(cfg.get("port", 18765))))
                return cfg
            except Exception:
                pass
    return {"servers": [], "interval": 3, "port": 18765}


def save_cfg(new_cfg: dict):
    servers = []
    seen_names = set()
    for raw in new_cfg.get("servers") or []:
        if not isinstance(raw, dict):
            continue
        ssh_target = str(raw.get("ssh") or "").strip()
        if not ssh_target:
            continue
        name = str(raw.get("name") or ssh_target).strip()[:64]
        base_name = name
        idx = 2
        while name in seen_names:
            name = f"{base_name} ({idx})"
            idx += 1
        seen_names.add(name)

        entry = {
            "name": name,
            "ssh": ssh_target,
            "ip": str(raw.get("ip") or "").strip()[:64],
            "gpuHint": str(raw.get("gpuHint") or "").strip()[:64],
            "kind": "npu" if raw.get("kind") == "npu" else ("cpu" if raw.get("kind") == "cpu" else "gpu"),
        }
        if raw.get("os") == "windows":
            entry["os"] = "windows"
        if raw.get("port"):
            try:
                p = int(raw["port"])
                if 1 <= p <= 65535 and p != 22:
                    entry["port"] = p
            except (ValueError, TypeError):
                pass
        if raw.get("password"):
            entry["password"] = str(raw["password"])
        if raw.get("keyPath"):
            kp = str(raw["keyPath"]).strip()
            if kp:
                entry["keyPath"] = kp
        if raw.get("group"):
            grp = str(raw["group"]).strip()[:32]
            if grp:
                entry["group"] = grp
        if isinstance(raw.get("myUsers"), list):
            cleaned_users = [str(u).strip() for u in raw["myUsers"] if str(u).strip()]
            if cleaned_users:
                entry["myUsers"] = cleaned_users
        servers.append(entry)

    interval = max(1, min(30, int(new_cfg.get("interval", CFG.get("interval", 3)))))
    port = max(1024, min(65535, int(new_cfg.get("port", CFG.get("port", 18765)))))

    merged = {
        "servers": servers,
        "interval": interval,
        "port": port,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONFIG_FILE)
    return merged


def load_snippets():
    if SNIPPETS_FILE.is_file():
        try:
            data = json.loads(SNIPPETS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return list(DEFAULT_SNIPPETS)


def save_snippets(items):
    cleaned = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        cmd = str(raw.get("cmd") or "").strip()
        if not cmd:
            continue
        cleaned.append({
            "id": str(raw.get("id") or f"s-{int(time.time()*1000)}-{len(cleaned)}")[:48],
            "group": str(raw.get("group") or "常用命令").strip()[:32],
            "name": str(raw.get("name") or cmd[:24]).strip()[:64],
            "cmd": cmd[:2000],
            "autoEnter": bool(raw.get("autoEnter", True)),
        })
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SNIPPETS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(SNIPPETS_FILE)
    return cleaned


def parse_ssh_config():
    """Read local ~/.ssh/config and return importable Host aliases."""
    ssh_cfg = pathlib.Path.home() / ".ssh" / "config"
    if not ssh_cfg.is_file():
        return []
    hosts = []
    cur = None
    try:
        for raw_line in ssh_cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^([A-Za-z]+)\s*=?\s*(.+)$", line)
            if not m:
                continue
            key, val = m.group(1).lower(), m.group(2).strip()
            if key == "host":
                aliases = [a for a in val.split() if "*" not in a and "?" not in a and not a.startswith("!")]
                if aliases:
                    cur = {"alias": aliases[0], "hostname": "", "user": "", "port": ""}
                    hosts.append(cur)
                else:
                    cur = None
            elif cur is not None:
                if key == "hostname" and not cur["hostname"]:
                    cur["hostname"] = val
                elif key == "user" and not cur["user"]:
                    cur["user"] = val
                elif key == "port" and not cur["port"]:
                    cur["port"] = val
    except OSError:
        return []
    seen = set()
    out = []
    for h in hosts:
        if h["alias"] not in seen:
            seen.add(h["alias"])
            out.append(h)
    return out


def test_ssh_connection(req: dict):
    """Quick SSH probe with friendly diagnostics (supports key & password auth)."""
    ssh_target = str(req.get("ssh") or "").strip()
    target_os = req.get("os", "linux")
    if not ssh_target:
        return {"ok": False, "msg": "请填写 SSH 连接地址（如 user@192.168.1.100 或 ~/.ssh/config 中的别名）"}
    if any(c in ssh_target for c in ("\n", "\r", ";", "|", "&", "`", "$")):
        return {"ok": False, "msg": "SSH 地址包含非法字符"}

    if _needs_paramiko(req) and HAS_PARAMIKO:
        return test_ssh_paramiko(req)

    if not HAS_SSH:
        if HAS_PARAMIKO:
            return test_ssh_paramiko(req)
        return {"ok": False, "msg": "本机未检测到 ssh 命令且未安装 paramiko，请安装 OpenSSH 或运行 pip install paramiko。"}

    probe_base = [
        SSH_BIN,
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=6",
        "-o", "StrictHostKeyChecking=accept-new",
    ]
    is_win = target_os == "windows"
    if is_win:
        ps_cmd = (
            "$h=$env:COMPUTERNAME; "
            "$g=''; if(Get-Command nvidia-smi -EA SilentlyContinue){"
            "$g=(nvidia-smi --query-gpu=name --format=csv,noheader 2>$null | Select-Object -First 4) -join '; '}; "
            "Write-Output \"HOST=$h\"; Write-Output \"GPU=$g\""
        )
        cmd = probe_base + [ssh_target, f"powershell -NoProfile -NonInteractive -Command {json.dumps(ps_cmd)}"]
    else:
        sh_cmd = (
            'echo "HOST=$(hostname 2>/dev/null)"; '
            'echo "PY3=$(command -v python3 2>/dev/null || echo MISSING)"; '
            'if command -v nvidia-smi >/dev/null 2>&1; then '
            '  echo "GPU=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 4 | tr "\\n" ";")"; '
            'elif command -v npu-smi >/dev/null 2>&1; then '
            '  echo "NPU=Ascend NPU"; '
            'fi'
        )
        cmd = probe_base + [ssh_target, sh_cmd]

    try:
        r = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            **SUBPROC_KWARGS,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "msg": "连接超时（10秒）：请检查 IP/端口是否正确、网络是否互通，或目标服务器是否开启了 SSH 服务。"}
    except Exception as e:
        return {"ok": False, "msg": f"调用 ssh 失败：{e}"}

    out = r.stdout.decode("utf-8", "replace").strip()
    err = r.stderr.decode("utf-8", "replace").strip()

    if r.returncode != 0:
        low = err.lower()
        if "permission denied" in low or "publickey" in low:
            hint = "SSH 免密登录未配置（Permission denied）。你可以配置公钥免密，或在下方填写密码直接连接。"
        elif "host key verification failed" in low:
            hint = "主机指纹尚未信任。请先在终端手动执行一次 `ssh " + ssh_target + "` 并输入 yes 确认。"
        elif "could not resolve hostname" in low:
            hint = "无法解析主机名：请检查 IP 地址、域名或 ~/.ssh/config 中的别名拼写。"
        elif "connection refused" in low:
            hint = "连接被拒绝（Connection refused）：请确认目标服务器已开启 SSH 服务且端口号正确。"
        elif "timed out" in low or "no route to host" in low or "network is unreachable" in low:
            hint = "网络不可达或超时：请确认本机与服务器在同一网络 / VPN 已连接，防火墙已放行 SSH 端口。"
        else:
            hint = err[-260:] or f"SSH 返回错误码 {r.returncode}"
        return {"ok": False, "msg": hint, "raw": err[-300:]}

    info = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()

    if not is_win and info.get("PY3") == "MISSING":
        return {
            "ok": False,
            "msg": f"SSH 已连通主机 {info.get('HOST', ssh_target)}，但远程缺少 python3，请先在服务器安装 Python 3。",
        }

    gpu_raw = info.get("GPU", "").strip("; ")
    npu_raw = info.get("NPU", "").strip()
    gpu_hint = ""
    kind = "gpu"
    if gpu_raw:
        parts = [p.strip().replace("NVIDIA GeForce ", "").replace("NVIDIA ", "") for p in gpu_raw.split(";") if p.strip()]
        if parts:
            gpu_hint = f"{len(parts)}×{parts[0]}" if len(set(parts)) == 1 else parts[0]
    elif npu_raw:
        gpu_hint = npu_raw
        kind = "npu"
    else:
        kind = "cpu"

    summary = f"连接成功！主机：{info.get('HOST') or ssh_target}"
    if gpu_hint:
        summary += f" · 检测到硬件：{gpu_hint}"
    else:
        summary += " · 通用服务器（未检测到 NVIDIA GPU / 昇腾 NPU）"

    return {
        "ok": True,
        "msg": summary,
        "hostname": info.get("HOST") or "",
        "gpuHint": gpu_hint,
        "kind": kind,
    }


CFG = load_cfg()
CFG_LOCK = threading.Lock()
COLLECTORS = {}
SFTP = SFTPManager()
PORT = CFG["port"]


def summarize(d):
    gs = d.get("gpus") or []
    pct = lambda a, b: 100.0 * a / b if b else 0.0
    return {
        "ts": d["ts"],
        "cpu": d["cpu"]["total"],
        "mem": pct(d["mem"]["used"], d["mem"]["total"]),
        "rx": sum(n["rx"] for n in d["net"]),
        "tx": sum(n["tx"] for n in d["net"]),
        "load": d["load"][0],
        "gpuU": {g["index"]: g["util"] or 0 for g in gs},
        "gpuM": {g["index"]: pct(g["memUsed"] or 0, g["memTotal"] or 0) for g in gs},
    }


class Collector:
    """One persistent SSH collector per server running remote_agent; supports OpenSSH and Paramiko."""

    def __init__(self, server, interval=3):
        self.server = server
        self.interval = interval
        self.latest = None
        self.status = "connecting"
        self.error = ""
        self.last_ok = 0.0
        self.proc = None
        self.pclient = None
        self.history = collections.deque(maxlen=150)
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        threading.Thread(target=self.loop, daemon=True).start()

    def _consume_line(self, raw_line: bytes):
        try:
            snap = json.loads(raw_line.decode("utf-8", "replace"))
        except Exception:
            return False
        with self.lock:
            self.latest = snap
            self.history.append(summarize(snap))
            self.status = "online"
            self.error = ""
            self.last_ok = time.time()
        return True

    def _run_paramiko(self, is_win, script_body, win_b64, my_users):
        client = open_paramiko_client(self.server, timeout=10.0)
        self.pclient = client
        try:
            if is_win:
                remote_cmd = f"powershell -NoProfile -NonInteractive -EncodedCommand {win_b64}"
                payload = f"$env:SM_INTERVAL='{self.interval}'\n$env:SM_MY_USERS='{my_users}'\n{script_body}"
            else:
                remote_cmd = f"SM_INTERVAL={self.interval} SM_MY_USERS={my_users} python3 -u -"
                payload = script_body

            stdin, stdout, stderr = client.exec_command(remote_cmd)
            stdin.write(payload.encode("utf-8"))
            stdin.flush()
            stdin.channel.shutdown_write()

            for line in stdout:
                if self.stop_ev.is_set():
                    break
                self._consume_line(line.encode("utf-8") if isinstance(line, str) else line)

            err = stderr.read().decode("utf-8", "replace").strip()
            self.error = err[-400:] or "连接已断开"
        finally:
            try:
                client.close()
            except Exception:
                pass
            self.pclient = None

    def loop(self):
        use_paramiko = _needs_paramiko(self.server)
        if use_paramiko and not HAS_PARAMIKO:
            self.status = "offline"
            self.error = "该服务器使用密码/自定义端口，请先安装 paramiko（pip install paramiko）"
            return
        if not use_paramiko and not HAS_SSH:
            if HAS_PARAMIKO:
                use_paramiko = True
            else:
                self.status = "offline"
                self.error = "本机未找到 ssh 命令且未安装 paramiko"
                return

        is_win = self.server.get("os") == "windows"
        win_b64 = ""
        if is_win:
            script_body = (BASE / "remote_agent_win.ps1").read_text(encoding="utf-8")
            win_boot = (
                "[Console]::InputEncoding=[Text.Encoding]::UTF8; "
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                "$s=[Console]::In.ReadToEnd(); Invoke-Expression $s"
            )
            win_b64 = base64.b64encode(win_boot.encode("utf-16le")).decode("ascii")
        else:
            script_body = (BASE / "remote_agent.py").read_text(encoding="utf-8")

        backoff = 2
        while not self.stop_ev.is_set():
            self.status = "connecting"
            try:
                my_users = ",".join(self.server.get("myUsers") or _default_my_users())
                if use_paramiko:
                    self._run_paramiko(is_win, script_body, win_b64, my_users)
                else:
                    if is_win:
                        cmd = SSH_BASE + [
                            self.server["ssh"],
                            "powershell -NoProfile -NonInteractive -EncodedCommand %s" % win_b64,
                        ]
                        payload = "$env:SM_INTERVAL='%s'\n$env:SM_MY_USERS='%s'\n%s" % (
                            self.interval, my_users, script_body
                        )
                    else:
                        cmd = SSH_BASE + [
                            self.server["ssh"],
                            "SM_INTERVAL=%s SM_MY_USERS=%s python3 -u -" % (self.interval, my_users),
                        ]
                        payload = script_body

                    self.proc = subprocess.Popen(
                        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **SUBPROC_KWARGS
                    )
                    self.proc.stdin.write(payload.encode("utf-8"))
                    self.proc.stdin.close()

                    for line in self.proc.stdout:
                        if self.stop_ev.is_set():
                            break
                        if self._consume_line(line):
                            backoff = 2
                    err = (self.proc.stderr.read() if self.proc and self.proc.stderr else b"").decode("utf-8", "replace").strip()
                    self.error = err[-400:] or "连接已断开"
            except Exception as e:
                self.error = str(e)
            if self.stop_ev.is_set():
                break
            self.status = "offline"
            self.stop_ev.wait(backoff)
            backoff = min(backoff * 2, 30)

    def stop(self):
        self.stop_ev.set()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        if self.pclient:
            try:
                self.pclient.close()
            except Exception:
                pass

    def state(self, with_history=False):
        with self.lock:
            stale = self.status == "online" and time.time() - self.last_ok > max(12, self.interval * 5)
            r = {
                "server": self.server["name"],
                "ssh": self.server.get("ssh", ""),
                "ip": self.server.get("ip", ""),
                "gpuHint": self.server.get("gpuHint", ""),
                "kind": self.server.get("kind", "gpu"),
                "os": self.server.get("os", "linux"),
                "group": self.server.get("group", ""),
                "hasPassword": bool(self.server.get("password")),
                "port": self.server.get("port", 22),
                "status": "stale" if stale else self.status,
                "error": self.error,
                "lastOk": self.last_ok,
                "data": self.latest,
            }
            if with_history:
                r["history"] = list(self.history)
            return r


def reload_collectors(new_cfg: dict):
    global CFG
    with CFG_LOCK:
        old = dict(COLLECTORS)
        COLLECTORS.clear()
        for c in old.values():
            c.stop()
        CFG = new_cfg
        interval = CFG.get("interval", 3)
        for s in CFG.get("servers", []):
            COLLECTORS[s["name"]] = Collector(s, interval=interval)


def get_server_cfg(server_name: str):
    with CFG_LOCK:
        return next((dict(s) for s in CFG.get("servers", []) if s["name"] == server_name), None)


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def log_action(server, cmd, code, out):
    try:
        with (DATA_DIR / "actions.log").open("a", encoding="utf-8") as f:
            f.write("%s\t%s\t%s\texit=%s\t%s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), server, cmd, code, out.replace("\n", " ")[:300]
            ))
    except OSError:
        pass


def run_action(server_name, action, target, signal_name=None, scope=None):
    srv = get_server_cfg(server_name)
    if not srv:
        return False, "未知服务器"
    is_win = srv.get("os") == "windows"
    if action == "kill":
        try:
            pid = int(target)
        except Exception:
            return False, "PID 无效"
        if pid <= (4 if is_win else 1):
            return False, "拒绝操作该进程"
        if is_win:
            remote = "taskkill %s /PID %d" % ("/F" if signal_name == "KILL" else "", pid)
        else:
            sig = "KILL" if signal_name == "KILL" else "TERM"
            remote = "kill -%s %d" % (sig, pid)
    elif action == "kill_group":
        raw_pids = target if isinstance(target, list) else str(target).split(",")
        pids = []
        min_pid = 4 if is_win else 1
        for x in raw_pids:
            try:
                v = int(x)
            except Exception:
                continue
            if v > min_pid:
                pids.append(v)
        pids = sorted(set(pids))[:64]
        if not pids:
            return False, "没有可结束的有效 PID"
        if is_win:
            remote = "taskkill %s %s" % ("/F" if signal_name == "KILL" else "", " ".join("/PID %d" % v for v in pids))
        else:
            sig = "KILL" if signal_name == "KILL" else "TERM"
            remote = "kill -%s %s" % (sig, " ".join(str(v) for v in pids))
    elif action in ("docker_stop", "docker_start", "docker_restart"):
        if not NAME_RE.match(str(target)):
            return False, "容器名无效"
        verb = action.split("_")[1]
        if scope == "system" and not is_win:
            remote = "sg docker -c %s" % json.dumps("docker --context default %s %s" % (verb, target))
        else:
            remote = "docker %s %s" % (verb, target)
    elif action == "tmux_kill":
        if not NAME_RE.match(str(target)):
            return False, "会话名无效"
        remote = "tmux kill-session -t %s" % target
    else:
        return False, "不支持的操作"

    try:
        if _needs_paramiko(srv) and HAS_PARAMIKO:
            client = open_paramiko_client(srv, timeout=10.0)
            try:
                _, stdout, stderr = client.exec_command(remote, timeout=30)
                code = stdout.channel.recv_exit_status()
                out = (stdout.read() + stderr.read()).decode("utf-8", "replace").strip()
            finally:
                client.close()
            log_action(server_name, remote, code, out)
            return code == 0, out or ("完成" if code == 0 else "失败 (exit %d)" % code)

        r = subprocess.run(
            SSH_BASE + [srv["ssh"], remote],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, **SUBPROC_KWARGS
        )
        out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
        log_action(server_name, remote, r.returncode, out)
        return r.returncode == 0, out or ("完成" if r.returncode == 0 else "失败 (exit %d)" % r.returncode)
    except Exception as e:
        return False, str(e)


def handle_terminal_ws(ws: WebSocketConnection, query: dict):
    """Bridge one WebSocket connection to either a Local PTY or an SSH PTY session."""
    server_name = (query.get("server") or [""])[0]
    cols = int((query.get("cols") or ["120"])[0] or 120)
    rows = int((query.get("rows") or ["32"])[0] or 32)
    session = None

    def send_json(obj: dict):
        try:
            ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception:
            pass

    def start_session(override_password: str = ""):
        nonlocal session
        if server_name == "__local__":
            sess = LocalTerminalSession(
                on_output=lambda data: send_json({"type": "output", "data": data}),
                on_close=lambda msg: send_json({"type": "exit", "msg": msg}),
                cols=cols,
                rows=rows,
            )
            sess.start()
            session = sess
            send_json({"type": "ready", "title": "本机终端 (Local)"})
            return

        srv = get_server_cfg(server_name)
        if not srv:
            send_json({"type": "error", "msg": f"找不到服务器配置：{server_name}"})
            return

        sess = SSHTerminalSession(
            server_cfg=srv,
            on_output=lambda data: send_json({"type": "output", "data": data}),
            on_close=lambda msg: send_json({"type": "exit", "msg": msg}),
            cols=cols,
            rows=rows,
            password=override_password,
        )
        sess.start()
        session = sess
        send_json({"type": "ready", "title": srv["name"]})

    try:
        try:
            start_session()
        except Exception as e:
            err_name = type(e).__name__
            err_msg = str(e)
            if (
                "authentication" in err_name.lower()
                or "password" in err_name.lower()
                or "authentication" in err_msg.lower()
                or "password" in err_msg.lower()
                or "encrypted" in err_msg.lower()
            ):
                send_json({
                    "type": "need_password",
                    "msg": f"连接 {server_name} 需要密码或密钥口令，请输入：",
                })
            else:
                send_json({"type": "error", "msg": f"连接失败：{err_msg}"})
                ws.close()
                return

        while True:
            raw = ws.recv()
            if raw is None:
                break
            if isinstance(raw, bytes):
                if session:
                    session.write(raw.decode("utf-8", "replace"))
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            mtype = msg.get("type")
            if mtype == "input" and session:
                session.write(str(msg.get("data") or ""))
            elif mtype == "resize":
                cols = int(msg.get("cols") or cols)
                rows = int(msg.get("rows") or rows)
                if session:
                    session.resize(cols, rows)
            elif mtype == "auth" and session is None:
                pw = str(msg.get("password") or "")
                try:
                    start_session(override_password=pw)
                except Exception as e:
                    send_json({"type": "need_password", "msg": f"密码验证失败：{e}，请重新输入："})
    except (WebSocketClosed, OSError):
        pass
    finally:
        if session:
            session.close()
        ws.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin", "")
        if not origin:
            return True
        return bool(re.match(r"^http://(127\.0\.0\.1|localhost):%d$" % PORT, origin))

    def send(self, code, body, ctype="application/json; charset=utf-8", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, rel_path: str):
        ui_root = (BASE / "ui").resolve()
        target = (ui_root / rel_path.lstrip("/")).resolve()
        try:
            target.relative_to(ui_root)
        except ValueError:
            return self.send(403, '{"error":"forbidden"}')
        if not target.is_file():
            return self.send(404, '{"error":"not found"}')
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif not ctype:
            ctype = "application/octet-stream"
        return self.send(200, target.read_bytes(), ctype)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        # WebSocket Terminal Upgrade
        if path == "/ws/terminal":
            if not self._origin_ok():
                return self.send(403, '{"error":"forbidden"}')
            try:
                self.connection.settimeout(None)
                ws = WebSocketConnection.upgrade(self)
            except Exception as e:
                return self.send(400, json.dumps({"error": str(e)}))
            handle_terminal_ws(ws, query)
            return

        if path in ("/", "/index.html"):
            return self.send(200, (BASE / "ui" / "index.html").read_bytes(), "text/html; charset=utf-8")

        if path.startswith("/ui/"):
            return self._serve_static(path[4:])

        if path == "/api/state":
            hist = "history=1" in parsed.query
            with CFG_LOCK:
                cols = list(COLLECTORS.values())
                interval = CFG["interval"]
            payload = {
                "servers": [c.state(hist) for c in cols],
                "interval": interval,
            }
            return self.send(200, json.dumps(payload, ensure_ascii=False))

        if path == "/api/config":
            with CFG_LOCK:
                cfg_copy = {
                    "servers": list(CFG.get("servers", [])),
                    "interval": CFG.get("interval", 3),
                    "port": PORT,
                }
            cfg_copy.update({
                "configPath": str(CONFIG_FILE),
                "hasSsh": HAS_SSH,
                "hasParamiko": HAS_PARAMIKO,
                "hasLocalPty": HAS_LOCAL_PTY,
                "platform": sys.platform,
                "version": VERSION,
                "appName": APP_NAME,
                "isFirstRun": len(cfg_copy["servers"]) == 0,
            })
            return self.send(200, json.dumps(cfg_copy, ensure_ascii=False))

        if path == "/api/ssh-hosts":
            return self.send(200, json.dumps({"hosts": parse_ssh_config()}, ensure_ascii=False))

        if path == "/api/snippets":
            return self.send(200, json.dumps({"snippets": load_snippets()}, ensure_ascii=False))

        # Flight Orchestrator & ROS 1 Visualization GET APIs
        if path == "/api/flight/missions":
            return self.send(200, json.dumps({"missions": load_missions(DATA_DIR)}, ensure_ascii=False))

        if path == "/api/flight/status":
            srv = get_server_cfg((query.get("server") or [""])[0])
            if not srv:
                return self.send(404, json.dumps({"ok": False, "msg": "未知服务器"}, ensure_ascii=False))
            sess = (query.get("session") or ["aero_flight"])[0]
            res = probe_flight_status(srv, sess, SSH_BASE, SUBPROC_KWARGS, _needs_paramiko(srv))
            return self.send(200, json.dumps(res, ensure_ascii=False))

        if path == "/api/flight/pane-log":
            srv = get_server_cfg((query.get("server") or [""])[0])
            if not srv:
                return self.send(404, json.dumps({"ok": False, "msg": "未知服务器"}, ensure_ascii=False))
            sess = (query.get("session") or ["aero_flight"])[0]
            win = (query.get("window") or [""])[0]
            res = capture_pane_log(srv, sess, win, SSH_BASE, SUBPROC_KWARGS, _needs_paramiko(srv))
            return self.send(200, json.dumps(res, ensure_ascii=False))

        if path == "/api/ping":
            return self.send(200, json.dumps({
                "app": "openxterm",
                "version": VERSION,
                "hasParamiko": HAS_PARAMIKO,
                "hasLocalPty": HAS_LOCAL_PTY,
            }))

        # SFTP GET APIs
        if path == "/api/sftp/list":
            srv = get_server_cfg((query.get("server") or [""])[0])
            if not srv:
                return self.send(404, json.dumps({"ok": False, "msg": "未知服务器"}, ensure_ascii=False))
            rpath = (query.get("path") or ["."])[0]
            try:
                res = SFTP.list_dir(srv, rpath)
                return self.send(200, json.dumps({"ok": True, **res}, ensure_ascii=False))
            except Exception as e:
                return self.send(200, json.dumps({"ok": False, "msg": str(e)}, ensure_ascii=False))

        if path == "/api/sftp/read":
            srv = get_server_cfg((query.get("server") or [""])[0])
            if not srv:
                return self.send(404, json.dumps({"ok": False, "msg": "未知服务器"}, ensure_ascii=False))
            rpath = (query.get("path") or [""])[0]
            try:
                res = SFTP.read_file(srv, rpath)
                return self.send(200, json.dumps({"ok": True, **res}, ensure_ascii=False))
            except Exception as e:
                return self.send(200, json.dumps({"ok": False, "msg": str(e)}, ensure_ascii=False))

        if path == "/api/sftp/download":
            srv = get_server_cfg((query.get("server") or [""])[0])
            if not srv:
                return self.send(404, json.dumps({"ok": False, "msg": "未知服务器"}, ensure_ascii=False))
            rpath = (query.get("path") or [""])[0]
            try:
                fname, raw = SFTP.download_file(srv, rpath)
                quoted = urllib.parse.quote(fname)
                return self.send(
                    200,
                    raw,
                    "application/octet-stream",
                    {"Content-Disposition": f"attachment; filename*=UTF-8''{quoted}"},
                )
            except Exception as e:
                return self.send(400, json.dumps({"ok": False, "msg": str(e)}, ensure_ascii=False))

        self.send(404, '{"error":"not found"}')

    def do_POST(self):
        if not self._origin_ok():
            return self.send(403, '{"error":"forbidden"}')

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        max_body = 64 * 1024 * 1024 if path == "/api/sftp/upload" else 4 * 1024 * 1024
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > max_body:
            return self.send(413, json.dumps({"ok": False, "msg": "请求体超过限制"}, ensure_ascii=False))
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.send(400, '{"error":"bad json"}')

        if path == "/api/test-ssh":
            res = test_ssh_connection(req)
            return self.send(200, json.dumps(res, ensure_ascii=False))

        if path == "/api/config":
            try:
                saved = save_cfg(req)
                reload_collectors(saved)
                return self.send(200, json.dumps({"ok": True, "config": saved}, ensure_ascii=False))
            except Exception as e:
                return self.send(400, json.dumps({"ok": False, "msg": str(e)}, ensure_ascii=False))

        if path == "/api/snippets":
            try:
                saved = save_snippets(req.get("snippets"))
                return self.send(200, json.dumps({"ok": True, "snippets": saved}, ensure_ascii=False))
            except Exception as e:
                return self.send(400, json.dumps({"ok": False, "msg": str(e)}, ensure_ascii=False))

        # Flight Orchestrator & ROS 1 Visualization POST APIs
        if path == "/api/flight/missions":
            try:
                saved = save_missions(DATA_DIR, req.get("missions"))
                return self.send(200, json.dumps({"ok": True, "missions": saved}, ensure_ascii=False))
            except Exception as e:
                return self.send(400, json.dumps({"ok": False, "msg": str(e)}, ensure_ascii=False))

        if path in ("/api/flight/launch", "/api/flight/stop", "/api/flight/bridge"):
            srv = get_server_cfg(str(req.get("server") or ""))
            if not srv:
                return self.send(404, json.dumps({"ok": False, "msg": "未知服务器"}, ensure_ascii=False))
            if path == "/api/flight/launch":
                res = launch_mission(
                    srv,
                    str(req.get("session") or "aero_flight"),
                    req.get("windows") or [],
                    SSH_BASE,
                    SUBPROC_KWARGS,
                    _needs_paramiko(srv),
                )
                log_action(srv["name"], f"flight_launch:{req.get('session')}", 0 if res.get("ok") else 1, res.get("msg", ""))
                return self.send(200, json.dumps(res, ensure_ascii=False))
            if path == "/api/flight/stop":
                res = stop_mission(
                    srv,
                    str(req.get("session") or "aero_flight"),
                    SSH_BASE,
                    SUBPROC_KWARGS,
                    _needs_paramiko(srv),
                )
                log_action(srv["name"], f"flight_stop:{req.get('session')}", 0 if res.get("ok") else 1, res.get("msg", ""))
                return self.send(200, json.dumps(res, ensure_ascii=False))
            if path == "/api/flight/bridge":
                res = control_bridge(
                    srv,
                    str(req.get("action") or ""),
                    int(req.get("port") or 8765),
                    SSH_BASE,
                    SUBPROC_KWARGS,
                    _needs_paramiko(srv),
                )
                log_action(srv["name"], f"flight_bridge:{req.get('action')}", 0 if res.get("ok") else 1, res.get("msg", ""))
                return self.send(200, json.dumps(res, ensure_ascii=False))

        if path == "/api/action":
            if req.get("confirm") is not True:
                return self.send(400, json.dumps({"ok": False, "msg": "需要确认"}, ensure_ascii=False))
            ok, msg = run_action(
                req.get("server"), req.get("action"), req.get("target"), req.get("signal"), req.get("scope")
            )
            return self.send(200, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))

        # SFTP POST APIs
        if path.startswith("/api/sftp/"):
            srv = get_server_cfg(str(req.get("server") or ""))
            if not srv:
                return self.send(404, json.dumps({"ok": False, "msg": "未知服务器"}, ensure_ascii=False))
            try:
                if path == "/api/sftp/write":
                    res = SFTP.write_file(srv, str(req.get("path") or ""), str(req.get("content") or ""))
                elif path == "/api/sftp/upload":
                    raw = base64.b64decode(str(req.get("dataBase64") or ""))
                    res = SFTP.upload_file(srv, str(req.get("dir") or "."), str(req.get("filename") or ""), raw)
                elif path == "/api/sftp/mkdir":
                    res = SFTP.mkdir(srv, str(req.get("path") or ""))
                elif path == "/api/sftp/rename":
                    res = SFTP.rename(srv, str(req.get("oldPath") or ""), str(req.get("newPath") or ""))
                elif path == "/api/sftp/delete":
                    res = SFTP.delete(srv, str(req.get("path") or ""))
                else:
                    return self.send(404, '{"error":"not found"}')
                return self.send(200, json.dumps({"ok": True, **res}, ensure_ascii=False))
            except Exception as e:
                return self.send(200, json.dumps({"ok": False, "msg": str(e)}, ensure_ascii=False))

        self.send(404, '{"error":"not found"}')


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _pick_port(host: str, preferred: int) -> int:
    for p in (preferred, preferred + 1, preferred + 2, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, p))
                return s.getsockname()[1]
            except OSError:
                continue
    return preferred


def main():
    global PORT
    parser = argparse.ArgumentParser(description="OpenXTerm — Open-source Server Monitor + SSH Terminal + SFTP")
    parser.add_argument("--host", default=os.environ.get("OPENXTERM_HOST", "127.0.0.1"), help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("OPENXTERM_PORT", CFG["port"])), help="Port (default: 18765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open the browser")
    args = parser.parse_args()

    PORT = _pick_port(args.host, args.port)
    reload_collectors(CFG)

    httpd = Server((args.host, PORT), Handler)
    url = f"http://{args.host}:{PORT}"

    print("=" * 64)
    print(f"  {APP_NAME} v{VERSION} ({platform.system()}) — Zero-Login Open Source")
    print(f"  Web UI    : {url}")
    print(f"  Config    : {CONFIG_FILE}")
    print(f"  SSH / PTY : OpenSSH={'OK' if HAS_SSH else 'NO'} | Paramiko={'OK' if HAS_PARAMIKO else 'NO'} | LocalPTY={'OK' if HAS_LOCAL_PTY else 'NO'}")
    print("  Press Ctrl+C to stop.")
    print("=" * 64)
    sys.stdout.flush()

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    def _shutdown(*_):
        with CFG_LOCK:
            for c in COLLECTORS.values():
                c.stop()
        SFTP.close_all()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        httpd.serve_forever()
    finally:
        with CFG_LOCK:
            for c in COLLECTORS.values():
                c.stop()
        SFTP.close_all()
        httpd.server_close()


if __name__ == "__main__":
    main()
