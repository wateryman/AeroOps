#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Flight Orchestrator & ROS 1 Visualization Bridge Manager for AeroOps (OpenXTerm).

Provides:
- Persistent multi-terminal tmux flight mission profiles (~/.openxterm/missions.json)
- Remote tmux session launch, graceful stop (SIGINT -> kill-session), and pane log capture
- Remote ROS 1 environment probe (roscore, rostopic list, image topics, foxglove_bridge, web_video_server)
- One-click start/stop for foxglove_bridge (port 8765) and web_video_server (port 8080)
"""
import json
import pathlib
import re
import shlex
import subprocess
import time

from ssh_manager import HAS_PARAMIKO, open_paramiko_client, resolve_ssh_params

SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
SAFE_WIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")

DEFAULT_MISSIONS = [
    {
        "id": "nx-e2e-real",
        "name": "无人机端到端避障 · 真机飞行 (Jetson NX)",
        "session": "aero_flight",
        "desc": "防 Wi-Fi 断线多终端编排：飞控 MAVROS + 深度相机 + 定位 + 机载规划/控制节点 + Foxglove 桥接",
        "windows": [
            {"name": "mavros", "cmd": "roslaunch mavros px4.launch", "delay": 0, "enabled": True},
            {"name": "d455", "cmd": "roslaunch realsense2_camera rs_camera.launch align_depth:=true", "delay": 2, "enabled": True},
            {"name": "odom", "cmd": "echo '请替换为你的定位启动命令 (VINS / 动捕 / LIO)'", "delay": 3, "enabled": False},
            {"name": "policy", "cmd": "echo '请替换为你的机载规划/避障节点启动命令'", "delay": 4, "enabled": True},
            {"name": "foxglove", "cmd": "roslaunch foxglove_bridge foxglove_bridge.launch port:=8765", "delay": 2, "enabled": True},
        ],
    },
    {
        "id": "gpu-e2e-sitl",
        "name": "PX4 SITL + ROS 1 仿真编排 (Ubuntu)",
        "session": "aero_sitl",
        "desc": "在仿真机上并行启动 PX4 SITL 仿真、算法节点与 Web 可视化桥接",
        "windows": [
            {"name": "sitl", "cmd": "echo '请替换为你的 SITL launch 命令，如 roslaunch px4 mavros_posix_sitl.launch'", "delay": 0, "enabled": True},
            {"name": "policy", "cmd": "echo '请替换为你的规划/避障算法节点启动命令'", "delay": 5, "enabled": True},
            {"name": "foxglove", "cmd": "roslaunch foxglove_bridge foxglove_bridge.launch port:=8765", "delay": 2, "enabled": True},
            {"name": "video", "cmd": "rosrun web_video_server web_video_server _port:=8080", "delay": 2, "enabled": True},
        ],
    },
]


def load_missions(data_dir: pathlib.Path) -> list:
    f = data_dir / "missions.json"
    if f.is_file():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_MISSIONS))


def save_missions(data_dir: pathlib.Path, missions: list) -> list:
    cleaned = []
    for i, raw in enumerate(missions or []):
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or f"飞行任务 {i+1}").strip()[:64]
        session = str(raw.get("session") or "aero_flight").strip()
        if not SAFE_SESSION_RE.match(session):
            session = "aero_flight"
        wins = []
        seen_w = set()
        for j, w in enumerate(raw.get("windows") or []):
            if not isinstance(w, dict):
                continue
            wname = re.sub(r"[^A-Za-z0-9_.-]", "_", str(w.get("name") or f"win{j+1}").strip())[:32] or f"win{j+1}"
            if not SAFE_WIN_RE.match(wname):
                wname = f"win{j+1}"
            base_w = wname
            k = 2
            while wname in seen_w:
                wname = f"{base_w}_{k}"
                k += 1
            seen_w.add(wname)
            cmd = str(w.get("cmd") or "").strip()[:1000]
            if not cmd:
                continue
            try:
                delay = max(0, min(60, int(w.get("delay", 0))))
            except (ValueError, TypeError):
                delay = 0
            wins.append({
                "name": wname,
                "cmd": cmd,
                "delay": delay,
                "enabled": bool(w.get("enabled", True)),
            })
        cleaned.append({
            "id": str(raw.get("id") or f"m-{int(time.time()*1000)}-{i}")[:48],
            "name": name,
            "session": session,
            "desc": str(raw.get("desc") or "").strip()[:200],
            "windows": wins,
        })
    data_dir.mkdir(parents=True, exist_ok=True)
    f = data_dir / "missions.json"
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(f)
    return cleaned


def run_remote_script(server_cfg: dict, script_text: str, ssh_base: list, subproc_kwargs: dict, needs_paramiko: bool, timeout: int = 12):
    """Run a small bash script on remote Linux host via OpenSSH or Paramiko (stdin-fed, quote-safe)."""
    if server_cfg.get("os") == "windows":
        return False, "Windows 主机不支持 Linux tmux / ROS 1 飞行编排"

    try:
        if needs_paramiko and HAS_PARAMIKO:
            client = open_paramiko_client(server_cfg, timeout=10.0)
            try:
                stdin, stdout, stderr = client.exec_command("bash -s", timeout=timeout)
                stdin.write(script_text.encode("utf-8"))
                stdin.flush()
                stdin.channel.shutdown_write()
                out = stdout.read().decode("utf-8", "replace")
                err = stderr.read().decode("utf-8", "replace")
                code = stdout.channel.recv_exit_status()
            finally:
                client.close()
            return code == 0, (out if out.strip() else err).strip()

        r = subprocess.run(
            ssh_base + [server_cfg["ssh"], "bash -s"],
            input=script_text.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            **subproc_kwargs,
        )
        out = r.stdout.decode("utf-8", "replace").strip()
        err = r.stderr.decode("utf-8", "replace").strip()
        return r.returncode == 0, (out if out else err)
    except subprocess.TimeoutExpired:
        return False, "远程命令执行超时"
    except Exception as e:
        return False, str(e)


def probe_flight_status(server_cfg: dict, session_name: str, ssh_base: list, subproc_kwargs: dict, needs_paramiko: bool) -> dict:
    """Single-SSH-call status probe: tmux windows, ROS 1 master/topics, foxglove_bridge & web_video_server."""
    if not SAFE_SESSION_RE.match(session_name or ""):
        session_name = "aero_flight"

    resolved = resolve_ssh_params(server_cfg)
    host_ip = server_cfg.get("ip") or resolved.get("hostname") or ""

    probe_py = f"""
import json, os, shutil, socket, subprocess

def has_port(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.35):
            return True
    except OSError:
        return False

def run_cmd(cmd, timeout=2.5):
    try:
        r = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return r.returncode, r.stdout.decode("utf-8", "replace").strip()
    except Exception:
        return -1, ""

ros_setup = ""
for d in ("noetic", "melodic", "kinetic"):
    p = f"/opt/ros/{{d}}/setup.bash"
    if os.path.isfile(p):
        ros_setup = f"source {{p}} && "
        ros_distro = d
        break
else:
    ros_distro = ""

has_tmux = bool(shutil.which("tmux"))
sessions = []
windows = []
if has_tmux:
    rc, out = run_cmd("tmux list-sessions -F '#{{session_name}}\\t#{{session_windows}}\\t#{{session_attached}}'")
    if rc == 0 and out:
        for line in out.splitlines():
            parts = line.split("\\t")
            if len(parts) >= 2:
                sessions.append({{"name": parts[0], "windows": int(parts[1] or 0), "attached": parts[2] == "1" if len(parts) > 2 else False}})
    rc, out = run_cmd("tmux list-windows -t {shlex.quote(session_name)} -F '#{{window_index}}\\t#{{window_name}}\\t#{{pane_current_command}}\\t#{{pane_dead}}'")
    if rc == 0 and out:
        for line in out.splitlines():
            parts = line.split("\\t")
            if len(parts) >= 3:
                windows.append({{
                    "index": parts[0],
                    "name": parts[1],
                    "cmd": parts[2],
                    "dead": (parts[3] == "1") if len(parts) > 3 else False,
                }})

ros_master = has_port(11311)
topics = []
image_topics = []
if ros_master and ros_setup:
    rc, out = run_cmd(f"bash -c '{{ros_setup}}rostopic list 2>/dev/null'", timeout=2.5)
    if rc == 0 and out:
        topics = [t.strip() for t in out.splitlines() if t.strip()][:120]
    rc2, out2 = run_cmd(f"bash -c '{{ros_setup}}rostopic find sensor_msgs/Image 2>/dev/null'", timeout=2.5)
    if rc2 == 0 and out2:
        image_topics = [t.strip() for t in out2.splitlines() if t.strip()][:30]

def has_ros_pkg(pkg):
    if not ros_distro:
        return False
    return os.path.isdir(f"/opt/ros/{{ros_distro}}/share/{{pkg}}")

print(json.dumps({{
    "hasTmux": has_tmux,
    "rosDistro": ros_distro,
    "rosMaster": ros_master,
    "foxgloveInstalled": has_ros_pkg("foxglove_bridge"),
    "foxgloveRunning": has_port(8765),
    "videoInstalled": has_ros_pkg("web_video_server"),
    "videoRunning": has_port(8080),
    "sessions": sessions,
    "windows": windows,
    "topics": topics,
    "imageTopics": image_topics,
}}))
"""
    script = f"python3 - <<'PYEOF'\n{probe_py}\nPYEOF\n"
    ok, out = run_remote_script(server_cfg, script, ssh_base, subproc_kwargs, needs_paramiko, timeout=12)
    if not ok:
        return {"ok": False, "msg": out or "无法探测远程状态", "hostIp": host_ip}
    try:
        # Grab last JSON line in case bashrc printed anything
        last_line = [ln for ln in out.splitlines() if ln.strip().startswith("{")][-1]
        data = json.loads(last_line)
        data["ok"] = True
        data["hostIp"] = host_ip
        return data
    except Exception as e:
        return {"ok": False, "msg": f"解析远程探测结果失败：{e}", "raw": out[-300:], "hostIp": host_ip}


def launch_mission(server_cfg: dict, session_name: str, windows: list, ssh_base: list, subproc_kwargs: dict, needs_paramiko: bool) -> dict:
    if not SAFE_SESSION_RE.match(session_name or ""):
        return {"ok": False, "msg": "tmux 会话名不合法（仅支持字母、数字、下划线、短横线）"}

    active_wins = [w for w in (windows or []) if w.get("enabled") and str(w.get("cmd") or "").strip()]
    if not active_wins:
        return {"ok": False, "msg": "请至少启用一个窗口命令"}

    lines = [
        "set -e",
        "if ! command -v tmux >/dev/null 2>&1; then echo 'ERROR: 远程主机未安装 tmux，请先执行 sudo apt install -y tmux'; exit 1; fi",
        f"SESSION={shlex.quote(session_name)}",
        'if tmux has-session -t "$SESSION" 2>/dev/null; then',
        '  for w in $(tmux list-windows -t "$SESSION" -F "#{window_index}"); do tmux send-keys -t "$SESSION:$w" C-c 2>/dev/null || true; done',
        '  sleep 0.8',
        '  tmux kill-session -t "$SESSION" 2>/dev/null || true',
        'fi',
    ]

    for idx, w in enumerate(active_wins):
        wname = re.sub(r"[^A-Za-z0-9_.-]", "_", str(w.get("name") or f"win{idx+1}").strip())[:32] or f"win{idx+1}"
        cmd = str(w.get("cmd") or "").strip()
        delay = max(0, min(60, int(w.get("delay") or 0)))
        ros_env = 'for d in noetic melodic; do [ -f "/opt/ros/$d/setup.bash" ] && source "/opt/ros/$d/setup.bash" && break; done; '
        sleep_part = f"echo '[AeroOps] 等待 {delay}s 后启动...'; sleep {delay}; " if delay > 0 else ""
        inner = f"{ros_env}{sleep_part}echo '[AeroOps] 启动: {wname}'; {cmd}; echo ''; echo '[AeroOps] 进程已退出，保留终端以便查看日志'; exec bash"
        shell_cmd = f"bash -ic {shlex.quote(inner)}"
        if idx == 0:
            lines.append(f'tmux new-session -d -s "$SESSION" -n {shlex.quote(wname)} {shlex.quote(shell_cmd)}')
        else:
            lines.append(f'tmux new-window -t "$SESSION" -n {shlex.quote(wname)} {shlex.quote(shell_cmd)}')

    lines.append('echo "LAUNCHED_OK"')
    ok, out = run_remote_script(server_cfg, "\n".join(lines) + "\n", ssh_base, subproc_kwargs, needs_paramiko, timeout=20)
    if ok and "LAUNCHED_OK" in out:
        return {"ok": True, "msg": f"已在 tmux 会话 {session_name} 中并行拉起 {len(active_wins)} 个终端窗口（断网不掉进程）"}
    return {"ok": False, "msg": out or "启动失败"}


def stop_mission(server_cfg: dict, session_name: str, ssh_base: list, subproc_kwargs: dict, needs_paramiko: bool) -> dict:
    if not SAFE_SESSION_RE.match(session_name or ""):
        return {"ok": False, "msg": "会话名无效"}
    script = f"""
SESSION={shlex.quote(session_name)}
if ! tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "NOT_RUNNING"
  exit 0
fi
for w in $(tmux list-windows -t "$SESSION" -F "#{{window_index}}"); do
  tmux send-keys -t "$SESSION:$w" C-c 2>/dev/null || true
done
sleep 1.2
tmux kill-session -t "$SESSION" 2>/dev/null || true
echo "STOPPED_OK"
"""
    ok, out = run_remote_script(server_cfg, script, ssh_base, subproc_kwargs, needs_paramiko, timeout=15)
    if "NOT_RUNNING" in out:
        return {"ok": True, "msg": f"会话 {session_name} 当前未运行"}
    if ok and "STOPPED_OK" in out:
        return {"ok": True, "msg": f"已向 {session_name} 所有节点发送 SIGINT 并安全关闭会话"}
    return {"ok": False, "msg": out or "停止失败"}


def capture_pane_log(server_cfg: dict, session_name: str, window_name: str, ssh_base: list, subproc_kwargs: dict, needs_paramiko: bool) -> dict:
    if not SAFE_SESSION_RE.match(session_name or "") or not SAFE_WIN_RE.match(window_name or ""):
        return {"ok": False, "msg": "会话名或窗口名无效"}
    script = f'tmux capture-pane -p -S -100 -t {shlex.quote(session_name + ":" + window_name)} 2>&1\n'
    ok, out = run_remote_script(server_cfg, script, ssh_base, subproc_kwargs, needs_paramiko, timeout=8)
    return {"ok": ok, "log": out}


def control_bridge(server_cfg: dict, action: str, port: int, ssh_base: list, subproc_kwargs: dict, needs_paramiko: bool) -> dict:
    port = max(1024, min(65535, int(port or 8765)))
    if action == "start_foxglove":
        cmd = f"roslaunch foxglove_bridge foxglove_bridge.launch port:={port}"
        return launch_mission(server_cfg, "aero_foxglove", [{"name": "foxglove", "cmd": cmd, "delay": 0, "enabled": True}], ssh_base, subproc_kwargs, needs_paramiko)
    if action == "stop_foxglove":
        return stop_mission(server_cfg, "aero_foxglove", ssh_base, subproc_kwargs, needs_paramiko)
    if action == "start_video":
        cmd = f"rosrun web_video_server web_video_server _port:={port}"
        return launch_mission(server_cfg, "aero_video", [{"name": "video", "cmd": cmd, "delay": 0, "enabled": True}], ssh_base, subproc_kwargs, needs_paramiko)
    if action == "stop_video":
        return stop_mission(server_cfg, "aero_video", ssh_base, subproc_kwargs, needs_paramiko)
    return {"ok": False, "msg": "不支持的桥接操作"}
