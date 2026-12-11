# -*- coding: utf-8 -*-
# Runs ON THE SERVER (python3 >= 3.6). Streamed over one persistent ssh stdin; prints one JSON line per tick.
# Read-only: reads /proc, nvidia-smi, docker (rootless + system), tmux ls, and ComfyUI /queue.
import calendar
import json
import os
import pathlib
import platform
import pwd
import re
import socket
import statistics
import subprocess
import sys
import time

try:
    from urllib.request import urlopen
except Exception:
    urlopen = None

INTERVAL = float(os.environ.get("SM_INTERVAL", "2"))
SLOW_EVERY = 8.0  # seconds between docker / tmux / comfy task refresh


def sh(cmd, timeout=8):
    try:
        out = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=timeout, universal_newlines=True)
        return out.stdout
    except Exception:
        return ""


def sh_raw(cmd, timeout=15):
    """Like sh() but keeps '\\r' so tqdm lines stay attached to their docker timestamp."""
    try:
        out = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        return out.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


_users = {}
_subuids = None


def _load_subuids():
    global _subuids
    if _subuids is not None:
        return _subuids
    _subuids = []
    try:
        with open("/etc/subuid") as f:
            for ln in f:
                parts = ln.strip().split(":")
                if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
                    _subuids.append((int(parts[1]), int(parts[1]) + int(parts[2]), parts[0]))
    except Exception:
        pass
    return _subuids


def uname(uid):
    if uid not in _users:
        try:
            _users[uid] = pwd.getpwuid(uid).pw_name
        except Exception:
            mapped = None
            for lo, hi, owner in _load_subuids():
                if lo <= uid < hi:
                    mapped = owner
                    break
            _users[uid] = mapped or str(uid)
    return _users[uid]


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except Exception:
        return ""


def cpu_times():
    res = []
    for line in read("/proc/stat").splitlines():
        if line.startswith("cpu"):
            p = line.split()
            v = [int(x) for x in p[1:9]]
            idle = v[3] + v[4]
            res.append((sum(v), idle))
    return res


def meminfo():
    m = {}
    for line in read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        try:
            m[k] = int(v.split()[0]) * 1024
        except Exception:
            pass
    return m


SKIP_IF = ("lo", "veth", "br-", "docker", "virbr")


def netdev():
    r = {}
    for line in read("/proc/net/dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        name = name.strip()
        if name.startswith(SKIP_IF):
            continue
        p = rest.split()
        if len(p) >= 9:
            r[name] = (int(p[0]), int(p[8]))
    return r


def diskstats():
    r = {}
    for line in read("/proc/diskstats").splitlines():
        p = line.split()
        if len(p) < 10:
            continue
        name = p[2]
        if (name.startswith("sd") and not name[-1].isdigit()) or (name.startswith("nvme") and "p" not in name[4:]):
            r[name] = (int(p[5]) * 512, int(p[9]) * 512)
    return r


def mounts():
    res, seen = [], set()
    for line in read("/proc/mounts").splitlines():
        p = line.split()
        if len(p) < 3:
            continue
        dev, mnt, fs = p[0], p[1], p[2]
        if not dev.startswith("/dev/") or dev in seen or mnt.startswith(("/snap", "/var/lib/docker")):
            continue
        seen.add(dev)
        try:
            st = os.statvfs(mnt)
        except Exception:
            continue
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        if total <= 0:
            continue
        res.append({"dev": dev, "mount": mnt, "fs": fs, "total": total, "used": used, "free": free})
    return res


CLK = os.sysconf("SC_CLK_TCK")
BTIME = 0
for _l in read("/proc/stat").splitlines():
    if _l.startswith("btime"):
        BTIME = int(_l.split()[1])
PAGE = os.sysconf("SC_PAGE_SIZE")


def proc_snapshot():
    r = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % pid) as f:
                s = f.read()
            l, rr = s.find("("), s.rfind(")")
            comm = s[l + 1:rr]
            f2 = s[rr + 2:].split()
            ppid = int(f2[1])
            ticks = int(f2[11]) + int(f2[12])
            rss = int(f2[21]) * PAGE
            r[int(pid)] = (ticks, rss, comm, f2[0], int(f2[19]), ppid)
        except Exception:
            pass
    return r


def resolve_tgid(pid):
    if os.path.exists("/proc/%d" % pid):
        for ln in read("/proc/%d/status" % pid).splitlines():
            if ln.startswith("Tgid:"):
                try:
                    return int(ln.split()[1])
                except Exception:
                    return pid
    return pid


def proc_detail(pid):
    try:
        uid = os.stat("/proc/%d" % pid).st_uid
    except Exception:
        uid = -1
    cmd = read("/proc/%d/cmdline" % pid).replace("\0", " ").strip()
    try:
        cwd = os.readlink("/proc/%d/cwd" % pid)
    except Exception:
        cwd = ""
    return uname(uid) if uid >= 0 else "?", cmd, cwd


def _jetson_gpus():
    """Read NVIDIA Jetson Orin/Xavier GPU telemetry via tegrastats (works without sudo)."""
    out = sh("timeout 1.8 tegrastats --interval 500 2>/dev/null | head -n 1", timeout=3)
    if not out or not out.strip():
        return []
    ln = out.strip()
    model = read("/proc/device-tree/model").replace("\x00", "").strip()
    ml = model.lower()
    if "orin nano" in ml:
        name, board = "Jetson Orin Nano", "NVIDIA Jetson Orin Nano DK"
    elif "jetson-agx" in ml or "agx xavier" in ml:
        name, board = "Jetson AGX Xavier", "NVIDIA Jetson AGX Xavier 32G"
    elif "orin" in ml:
        name, board = model[:28], model
    else:
        name, board = (model[:28] if model else "Jetson GPU"), (model or "NVIDIA Jetson")
    util = 0.0
    mu = re.search(r"GR3D_FREQ\s+(\d+)%", ln)
    if mu:
        util = float(mu.group(1))
    mem_u, mem_t = None, None
    mm = re.search(r"RAM\s+(\d+)/(\d+)MB", ln)
    if mm:
        mem_u, mem_t = float(mm.group(1)), float(mm.group(2))
    temp = None
    mt = re.search(r"gpu@([0-9.]+)C", ln, re.I) or re.search(r"tj@([0-9.]+)C", ln, re.I)
    if mt:
        temp = round(float(mt.group(1)), 1)
    cpu_temp = None
    mct = re.search(r"cpu@([0-9.]+)C", ln, re.I)
    if mct:
        cpu_temp = round(float(mct.group(1)), 1)
    power = None
    mp = re.search(r"VDD_IN\s+(\d+)mW", ln, re.I) or re.search(r"POM_5V_IN\s+(\d+)/", ln, re.I)
    if mp:
        power = round(float(mp.group(1)) / 1000.0, 1)
    l4t = ""
    rel = read("/etc/nv_tegra_release")
    mr = re.search(r"R(\d+)\s*\(release\),\s*REVISION:\s*([0-9.]+)", rel)
    if mr:
        l4t = "L4T R%s.%s" % (mr.group(1), mr.group(2))
    return [{
        "index": 0, "uuid": "jetson-0", "name": name, "kind": "jetson",
        "boardModel": board, "sdk": l4t or "JetPack", "cpuTemp": cpu_temp,
        "util": util, "memUtil": (100.0 * mem_u / mem_t) if (mem_u is not None and mem_t) else None,
        "memUsed": mem_u, "memTotal": mem_t, "temp": temp, "power": power, "powerLimit": 30.0 if "agx" in ml else 15.0,
        "fan": None, "clock": None, "clockMax": None, "offline": False, "error": None, "procs": [],
    }]


_cann_ver_cache = None


def _cann_version():
    global _cann_ver_cache
    if _cann_ver_cache is not None:
        return _cann_ver_cache
    _cann_ver_cache = ""
    for cand in (
        "/usr/local/Ascend/ascend-toolkit/latest/aarch64-linux/ascend_toolkit_install.info",
        "/usr/local/Ascend/ascend-toolkit/latest/version.cfg",
    ):
        txt = read(cand)
        if txt:
            m = re.search(r"^version\s*=\s*(.+)$", txt, re.M)
            if m:
                _cann_ver_cache = "CANN " + m.group(1).strip()
                break
    return _cann_ver_cache


def _ti_edgeai_gpus():
    """Read Texas Instruments TDA4VM / J721E C7x/MMA + DSP/R5F + thermal telemetry."""
    model = read("/proc/device-tree/model").replace("\x00", "").strip()
    if not any(k in model.lower() for k in ("texas instruments", "j721e", "tda4", "am62", "am68", "am69")):
        return []
    temps = {}
    for z in sorted(pathlib.Path("/sys/class/thermal").glob("thermal_zone*")):
        tname = read(str(z / "type")).strip().lower()
        tval = read(str(z / "temp")).strip()
        if tname and tval.lstrip("-").isdigit():
            temps[tname] = round(int(tval) / 1000.0, 1)
    c7x_temp = temps.get("c7x-thermal") or temps.get("gpu-thermal") or temps.get("mpu-thermal")
    cpu_temp = temps.get("mpu-thermal")

    dsp_on, r5f_on = 0, 0
    rp_dir = pathlib.Path("/sys/class/remoteproc")
    if rp_dir.is_dir():
        for rp in rp_dir.glob("remoteproc*"):
            st = read(str(rp / "state")).strip().lower()
            nm = read(str(rp / "name")).strip().lower()
            if st in ("attached", "running"):
                if "dsp" in nm:
                    dsp_on += 1
                elif "r5f" in nm:
                    r5f_on += 1

    m = meminfo()
    mt = (m.get("MemTotal", 0) / 1048576.0) if m.get("MemTotal") else None
    mu = ((m.get("MemTotal", 0) - m.get("MemAvailable", 0)) / 1048576.0) if (m.get("MemTotal") and m.get("MemAvailable") is not None) else None

    os_ver = ""
    for ln in read("/etc/os-release").splitlines():
        if ln.startswith("PRETTY_NAME="):
            os_ver = ln.split("=", 1)[1].strip('"')
            break
    sdk = ("TI Edge AI · " + os_ver) if os.path.isdir("/opt/edgeai-gst-apps") else (os_ver or "TI Linux SDK")

    return [{
        "index": 0, "uuid": "ti-c7x-0", "name": "C7x / MMA (8 TOPS)", "kind": "ti_npu",
        "health": "OK" if dsp_on > 0 else "IDLE",
        "boardModel": "TI SK-TDA4VM (J721E)" if "j721e" in model.lower() else model[:28],
        "sdk": sdk[:34], "cpuTemp": cpu_temp, "dspInfo": "%d DSP · %d R5F" % (dsp_on, r5f_on),
        "util": 0.0, "memUtil": (100.0 * mu / mt) if (mu is not None and mt) else None,
        "memUsed": round(mu, 1) if mu is not None else None,
        "memTotal": round(mt, 1) if mt is not None else None,
        "temp": c7x_temp, "power": None, "powerLimit": None,
        "fan": None, "clock": None, "clockMax": None, "offline": False, "error": None, "procs": [],
    }]


def _npu_gpus():
    out = sh("npu-smi info", timeout=4)
    if not out or not out.strip():
        return []
    chip, health, power, temp, aicore, mem_u, mem_t, driver, hp = "Ascend NPU", "OK", None, None, 0.0, None, None, "", ""
    procs = []
    for ln in out.splitlines():
        mv = re.search(r"Version:\s*([^\s|]+)", ln)
        if mv:
            driver = mv.group(1).strip()
        m1 = re.match(r"^\|\s*\d+\s+([A-Za-z0-9_\-]+)\s*\|\s*([A-Za-z]+)\s*\|\s*([0-9.]+|NA)\s+([0-9.]+|NA)\s+(\d+)\s*/\s*(\d+)", ln)
        if m1:
            c = m1.group(1).strip()
            chip = c if c.lower().startswith("ascend") else ("Ascend " + c)
            health = m1.group(2).strip()
            power = float(m1.group(3)) if m1.group(3) != "NA" else None
            temp = float(m1.group(4)) if m1.group(4) != "NA" else None
            hp = "%s/%s" % (m1.group(5), m1.group(6))
            continue
        m2 = re.match(r"^\|\s*\d+\s+\d+\s*\|\s*\S+\s*\|\s*([0-9.]+|NA)\s+(\d+)\s*/\s*(\d+)", ln)
        if m2:
            aicore = float(m2.group(1)) if m2.group(1) != "NA" else 0.0
            mem_u = float(m2.group(2))
            mem_t = float(m2.group(3))
            continue
        mp = re.match(r"^\|\s*\d+\s+\d+\s*\|\s*(\d+)\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|", ln)
        if mp:
            pid = resolve_tgid(int(mp.group(1)))
            user, cmd, cwd = proc_detail(pid)
            procs.append({"pid": pid, "mem": float(mp.group(3)), "user": user, "cmd": (cmd or mp.group(2).strip())[:300], "cwd": cwd[:200]})
    if mem_t is None and power is None and temp is None:
        return []
    return [{
        "index": 0, "uuid": "npu-0", "name": chip + " NPU", "kind": "npu", "health": health, "driver": driver,
        "boardModel": "HUAWEI Atlas 200I DK A2", "sdk": _cann_version(), "hugepages": hp,
        "util": aicore, "memUtil": (100.0 * mem_u / mem_t) if (mem_u is not None and mem_t) else None,
        "memUsed": mem_u, "memTotal": mem_t, "temp": temp, "power": power, "powerLimit": 24.0,
        "fan": None, "clock": None, "clockMax": None, "offline": False, "error": None, "procs": procs,
    }]


def gpus():
    q = "index,uuid,name,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,power.draw,power.limit,fan.speed,clocks.sm,clocks.max.sm"

    def num(x):
        try:
            return float(x)
        except Exception:
            return None

    def parse_row(p):
        return {
            "index": int(p[0]), "uuid": p[1], "name": p[2], "util": num(p[3]), "memUtil": num(p[4]),
            "memUsed": num(p[5]), "memTotal": num(p[6]), "temp": num(p[7]), "power": num(p[8]),
            "powerLimit": num(p[9]), "fan": num(p[10]), "clock": num(p[11]), "clockMax": num(p[12]),
            "offline": False, "error": None, "procs": [],
        }

    out = sh("nvidia-smi --query-gpu=%s --format=csv,noheader,nounits" % q, timeout=5)
    res = []
    for line in out.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) >= 13 and p[0].isdigit():
            res.append(parse_row(p))

    # Jetson Orin/Xavier nvgpu reports [N/A] in nvidia-smi; use tegrastats instead
    if res and all(("nvgpu" in (g.get("name") or "").lower() or (g.get("memTotal") is None and g.get("util") is None)) for g in res):
        jg = _jetson_gpus()
        if jg:
            return jg

    if not res:
        # Check if nvidia-smi failed due to a single dropped GPU (e.g. Xid 79); probe per-index
        probe_any = sh("nvidia-smi -i 0 --query-gpu=index --format=csv,noheader 2>&1", timeout=3)
        if probe_any and ("0" in probe_any or "Unknown Error" in probe_any or "handle" in probe_any):
            pci_cnt = sum(1 for ln in sh("lspci -n 2>/dev/null", timeout=2).splitlines()
                          if "10de:" in ln.lower() and (" 0300:" in ln or " 0302:" in ln))
            max_gpus = pci_cnt if 1 <= pci_cnt <= 8 else 4
            for idx in range(max_gpus):
                oi = sh("nvidia-smi -i %d --query-gpu=%s --format=csv,noheader,nounits 2>&1" % (idx, q), timeout=3)
                first = (oi.strip().splitlines() or [""])[0]
                p = [x.strip() for x in first.split(",")]
                if len(p) >= 13 and p[0].isdigit():
                    res.append(parse_row(p))
                elif "Unknown Error" in oi or "fallen off" in oi or "handle" in oi:
                    res.append({
                        "index": idx, "uuid": "", "name": "GPU 异常", "util": None, "memUtil": None,
                        "memUsed": None, "memTotal": None, "temp": None, "power": None, "powerLimit": None,
                        "fan": None, "clock": None, "clockMax": None, "offline": True,
                        "error": "掉卡 / 总线异常", "procs": [],
                    })
                else:
                    break

    if not res:
        jg = _jetson_gpus()
        if jg:
            return jg
        npu_res = _npu_gpus()
        if npu_res:
            return npu_res
        return _ti_edgeai_gpus()

    by_uuid = {g["uuid"]: g for g in res if g.get("uuid")}

    def parse_apps(apps_out):
        added = 0
        for line in apps_out.strip().splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) < 3 or p[1] not in by_uuid:
                continue
            try:
                pid = resolve_tgid(int(p[0]))
            except Exception:
                continue
            user, cmd, cwd = proc_detail(pid)
            try:
                mem = float(p[2])
            except Exception:
                mem = None
            by_uuid[p[1]]["procs"].append({"pid": pid, "mem": mem, "user": user, "cmd": cmd[:300], "cwd": cwd[:200]})
            added += 1
        return added

    apps = sh("nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory --format=csv,noheader,nounits", timeout=4)
    if apps.strip() and "Unknown Error" not in apps:
        parse_apps(apps)
    elif any(g.get("offline") for g in res):
        for g in res:
            if not g.get("offline"):
                ai = sh("nvidia-smi -i %d --query-compute-apps=pid,gpu_uuid,used_memory --format=csv,noheader,nounits" % g["index"], timeout=3)
                parse_apps(ai)
    return res


def docker_contexts():
    """Return available docker command prefixes: rootless + system (via socket or sg docker)."""
    ctxs = []
    rootless_sock = "/run/user/%d/docker.sock" % os.getuid()
    if os.path.exists(rootless_sock) and os.access(rootless_sock, os.R_OK | os.W_OK):
        ctxs.append(("rootless", "DOCKER_HOST=unix://%s docker" % rootless_sock))
    if os.path.exists("/var/run/docker.sock"):
        if os.access("/var/run/docker.sock", os.R_OK | os.W_OK):
            ctxs.append(("system", "DOCKER_HOST=unix:///var/run/docker.sock docker"))
        else:
            # Fallback for users with docker group access via `sg docker`
            ctxs.append(("system", "sg docker -c"))
    if not ctxs:
        ctxs.append(("default", "docker"))
    return ctxs


def run_docker(scope, prefix, args_str, timeout=10, raw=False):
    if prefix == "sg docker -c":
        full_cmd = "sg docker -c %s" % json.dumps("docker --context default " + args_str)
    else:
        full_cmd = prefix + " " + args_str
    return sh_raw(full_cmd + " 2>&1", timeout=timeout) if raw else sh(full_cmd, timeout=timeout)


def docker_list():
    res = []
    seen = set()
    stopped_count = 0
    for scope, prefix in docker_contexts():
        out = run_docker(scope, prefix, "ps -a --format '{{json .}}'", timeout=8)
        for line in out.strip().splitlines():
            try:
                d = json.loads(line)
            except Exception:
                continue
            name = d.get("Names") or ""
            if not name or name in seen:
                continue
            state = d.get("State", "")
            # Include all running containers and up to 20 stopped containers to avoid clutter
            if state != "running":
                if stopped_count >= 20:
                    continue
                stopped_count += 1
            seen.add(name)
            res.append({"id": d.get("ID"), "name": name, "image": d.get("Image"), "status": d.get("Status"),
                        "state": state, "ports": d.get("Ports"), "created": d.get("RunningFor"), "scope": scope})
    res.sort(key=lambda x: (0 if x["state"] == "running" else 1, x["name"]))
    return res


def tmux():
    out = sh("tmux ls -F '#{session_name}|#{session_windows}|#{session_created}|#{session_attached}' 2>/dev/null")
    res = []
    for line in out.strip().splitlines():
        p = line.split("|")
        if len(p) >= 4:
            res.append({"name": p[0], "windows": int(p[1] or 0), "created": int(p[2] or 0), "attached": p[3] != "0"})
    return res


# ---- ComfyUI generation tasks: rich workflow metadata + anchored ETA + progress ----
TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z\s?(.*)$")
EXEC_RE = re.compile(r"Prompt executed in (?:(\d+):(\d+):(\d+)|([\d.]+) seconds)")
TQDM_RE = re.compile(r"(\d+)/(\d+) \[[\d:?]+<[\d:?]+,\s*([\d.?]+)(s/it|it/s)")
FAIL_RE = re.compile(r"!!! Exception during processing|Failed to validate prompt|Prompt failed|interrupted", re.I)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
GPU_RE = re.compile(r"gpu(\d)", re.I)
PORT_TO_GPU = {}  # Optional custom port -> GPU index mapping
_comfy = {}  # key -> parser state


def _parse_ts(a, frac):
    return calendar.timegm(time.strptime(a, "%Y-%m-%dT%H:%M:%S")) + (float("0" + frac[:7]) if frac else 0.0)


def _clean_model(models, loras):
    m = (models[0] if models else "").strip()
    low = m.lower()
    if "minimax_h3" in low or "minimax-h3" in low:
        lbl = "MiniMax-H3" + (" INT8" if "int8" in low else " FP8" if "fp8" in low else "")
    elif "wan" in low:
        lbl = "Wan 2.2" + (" 14B" if "14b" in low else " 5B" if "5b" in low else "")
    elif "qwen" in low:
        lbl = "Qwen-Image"
    elif "flux" in low:
        lbl = "FLUX.1"
    elif m:
        lbl = pathlib.PurePosixPath(m).stem[:24]
    else:
        lbl = ""
    if any(k in " ".join(loras).lower() for k in ("turbo", "8step", "lightx2v")):
        lbl = (lbl + " · Turbo").strip(" ·")
    return lbl


def _parse_workflow(graph):
    if not isinstance(graph, dict):
        return {}
    nodes = [n for n in graph.values() if isinstance(n, dict)]
    prefix = ""
    for cls_pref in ("SaveVideo", "VHS_VideoCombine", "SaveAnimatedWEBP", "SaveImage"):
        for n in nodes:
            if n.get("class_type") == cls_pref:
                val = (n.get("inputs") or {}).get("filename_prefix")
                if isinstance(val, str) and val.strip():
                    prefix = val.strip()
                    break
        if prefix:
            break
    models, loras = [], []
    steps, w, h = None, None, None
    for n in nodes:
        cls = str(n.get("class_type") or "")
        inp = n.get("inputs") or {}
        if not isinstance(inp, dict):
            continue
        if cls in ("UNETLoader", "CheckpointLoaderSimple", "DiffusionModelLoader"):
            for k in ("unet_name", "ckpt_name", "model_name"):
                if isinstance(inp.get(k), str):
                    models.append(inp[k])
        elif "LoraLoader" in cls and isinstance(inp.get("lora_name"), str):
            loras.append(inp["lora_name"])
        elif cls in ("BasicScheduler", "KSampler", "KSamplerAdvanced"):
            if isinstance(inp.get("steps"), (int, float)) and not isinstance(inp.get("steps"), bool):
                steps = max(steps or 0, int(inp["steps"]))
        for wk, hk in (("width", "height"), ("empty_latent_width", "empty_latent_height")):
            wv, hv = inp.get(wk), inp.get(hk)
            if isinstance(wv, int) and isinstance(hv, int) and wv > 64 and hv > 64:
                w, h = wv, hv
    proj, clip = "", ""
    if prefix:
        parts = [x for x in prefix.strip("/").split("/") if x]
        if len(parts) >= 2:
            proj, clip = parts[0], parts[-1]
        elif parts:
            clip = parts[0]
    return {
        "project": proj,
        "clip": clip,
        "model": _clean_model(models, loras),
        "steps": steps,
        "res": ("%dx%d" % (w, h)) if (w and h) else "",
    }


def _feed(st, line):
    m = TS_RE.match(line)
    if not m:
        cur = st["cur"]
        if cur and cur["stages"] and "%|" in line:
            segs = TQDM_RE.findall(line)
            if segs:
                n, total, rate, unit = segs[-1]
                cur["stages"][-1]["steps"] = int(total)
                cur["stages"][-1]["done"] = int(n)
                try:
                    rv = float(rate)
                    cur["stages"][-1]["spi"] = rv if unit == "s/it" else (1.0 / rv if rv else 0)
                except ValueError:
                    pass
        return
    ts = _parse_ts(m.group(1), m.group(2) or "")
    if ts <= st.get("last_ts", 0):
        return
    st["last_ts"] = ts
    text = ANSI_RE.sub("", m.group(3))
    st["last_ts_raw"] = m.group(1) + (m.group(2) or "") + "Z"
    cur = st["cur"]
    if "got prompt" in text:
        st["cur"] = {"start": ts, "stages": [], "hint": "准备中"}
        return
    if cur is None:
        return
    low = text.lower()
    if "videovae" in low or ("vae" in low and "video" in low):
        cur["hint"] = "视频 VAE 解码中"
    elif "audiovae" in low or ("vae" in low and "audio" in low):
        cur["hint"] = "音频 VAE 解码中"
    elif "diffusion_models" in low or "model_type" in low:
        cur["hint"] = "加载扩散模型权重"
    elif "text_encoders" in low or "qwen" in low or "clip" in low:
        cur["hint"] = "提示词与视觉编码"

    if "%|" in text:
        segs = TQDM_RE.findall(text)
        done, steps, spi = None, None, None
        if segs:
            n, total, rate, unit = segs[-1]
            done, steps = int(n), int(total)
            try:
                rv = float(rate)
                spi = rv if unit == "s/it" else (1.0 / rv if rv else 0)
            except ValueError:
                pass
        cur["stages"].append({"end": ts - cur["start"], "done": done, "steps": steps, "spi": spi})
        return
    m2 = EXEC_RE.search(text)
    if m2:
        if m2.group(4):
            d = float(m2.group(4))
        else:
            d = int(m2.group(1)) * 3600 + int(m2.group(2)) * 60 + int(m2.group(3))
        st["hist"].append({"dur": d, "stages": [s["end"] for s in cur["stages"]], "end": ts,
                           "steps": cur["stages"][0]["steps"] if cur["stages"] else None})
        st["hist"] = st["hist"][-30:]
        st["cur"] = None
        return
    if FAIL_RE.search(text):
        st["cur"] = None


def _queue_info(port):
    if not port or urlopen is None:
        return None
    try:
        with urlopen("http://127.0.0.1:%d/queue" % port, timeout=2) as r:
            q = json.loads(r.read().decode("utf-8", "replace"))
        running = q.get("queue_running") or []
        pending = q.get("queue_pending") or []
        wf = {}
        if running and len(running[0]) > 2 and isinstance(running[0][2], dict):
            wf = _parse_workflow(running[0][2])
        return len(running), len(pending), wf
    except Exception:
        return None


def _estimate(st, now):
    hist = st["hist"][-5:]
    cur = st["cur"]
    durs = [h["dur"] for h in hist]
    med = statistics.median(durs) if durs else None
    res = {"avg": med, "samples": len(durs), "recent": [round(d) for d in durs[-5:]]}
    if cur is None:
        return res
    elapsed = max(0.0, now - cur["start"])
    res.update({"start": cur["start"], "elapsed": elapsed, "stagesDone": len(cur["stages"])})
    k = len(cur["stages"])
    expected_end, phase = None, cur.get("hint") or "准备/采样中"
    if med is not None:
        expected_end = cur["start"] + med
        if k:
            similar = [h for h in hist if len(h["stages"]) >= k]
            if similar:
                rest = statistics.median([h["dur"] - h["stages"][k - 1] for h in similar])
                expected_end = cur["start"] + cur["stages"][-1]["end"] + rest
            total_stages = statistics.median([len(h["stages"]) for h in hist]) if hist else k
            phase = "解码/保存中" if k >= total_stages else "采样阶段 %d 完成" % k
    elif k:
        phase = "采样阶段 %d 完成" % k
    if expected_end is not None and expected_end < now:
        expected_end = now + max(15.0, 0.05 * elapsed)
        res["overdue"] = True
    res["expectedEnd"] = expected_end
    res["phase"] = phase
    if cur["stages"]:
        res["spi"] = cur["stages"][-1].get("spi")
        res["stepDone"] = cur["stages"][-1].get("done")
        res["stepTotal"] = cur["stages"][-1].get("steps")
    return res


def comfy_tasks():
    out_list = []
    seen = set()
    now = time.time()
    for scope, prefix in docker_contexts():
        ps = run_docker(scope, prefix, "ps --no-trunc --format '{{.ID}}|{{.Names}}|{{.Ports}}|{{.Command}}'", timeout=8)
        for line in ps.strip().splitlines():
            p = line.split("|", 3)
            if len(p) < 4 or "main.py" not in p[3] or "comfy" not in (p[3] + p[1]).lower():
                continue
            cid, name, ports, cmd = p
            key = scope + ":" + cid
            seen.add(key)
            st = _comfy.get(key)
            if st is None:
                st = _comfy[key] = {"hist": [], "cur": None, "last_ts_raw": None}
                logs = run_docker(scope, prefix, "logs --timestamps --tail 3000 %s" % cid, timeout=16, raw=True)
            else:
                args = ("logs --timestamps --since %s %s" % (st["last_ts_raw"], cid)) if st["last_ts_raw"] \
                    else ("logs --timestamps --tail 200 %s" % cid)
                logs = run_docker(scope, prefix, args, timeout=12, raw=True)
            for l in logs.replace("\r", " ").splitlines():
                _feed(st, l)
            mp = re.search(r"127\.0\.0\.1:(\d+)->|0\.0\.0\.0:(\d+)->", ports)
            port = int(mp.group(1) or mp.group(2)) if mp else None
            q = _queue_info(port)
            wf = {}
            if q is not None:
                q_run, q_pend, wf = q
                if q_run == 0 and st["cur"] is not None and now - st["cur"]["start"] > 20:
                    st["cur"] = None
                elif q_run > 0 and st["cur"] is None:
                    st["cur"] = {"start": now, "stages": [], "hint": "执行中"}
            else:
                q_pend = None
            g = GPU_RE.search(name) or GPU_RE.search(cmd)
            gpu_idx = int(g.group(1)) if g else PORT_TO_GPU.get(port)
            item = {
                "name": name, "port": port, "gpu": gpu_idx,
                "scope": scope, "pending": q_pend, "api": q is not None,
                "project": wf.get("project") or "",
                "clip": wf.get("clip") or "",
                "model": wf.get("model") or "",
                "res": wf.get("res") or "",
                "steps": wf.get("steps"),
            }
            item.update(_estimate(st, now))
            out_list.append(item)
    for k in list(_comfy):
        if k not in seen:
            del _comfy[k]
    out_list.sort(key=lambda x: (x["gpu"] is None, x["gpu"], x["name"]))
    return out_list


def logged_in():
    out = sh("who")
    return [l.split()[0] for l in out.strip().splitlines() if l.strip()]


def my_sessions(cur_tmux, plist):
    """Detect interactive SSH terminals, tmux, screen, and remote IDE sessions belonging to the user."""
    raw_u = os.environ.get("SM_MY_USERS", "")
    my_set = {x.strip() for x in raw_u.split(",") if x.strip()}
    try:
        my_set.add(uname(os.getuid()))
    except Exception:
        pass

    ssh_list = []
    for ln in sh("who 2>/dev/null", timeout=3).splitlines():
        parts = ln.split()
        if len(parts) < 2:
            continue
        u, tty = parts[0], parts[1]
        if u not in my_set:
            continue
        # Skip local desktop display (:0 / :1) unless it's a pts terminal
        if tty.startswith(":") and len(parts) < 5:
            continue
        since = " ".join(parts[2:4]) if len(parts) >= 4 else ""
        frm = ""
        m = re.search(r"\(([^)]+)\)", ln)
        if m:
            frm = m.group(1)
        ssh_list.append({"user": u, "tty": tty, "since": since, "from": frm})

    screen_list = []
    for ln in sh("screen -ls 2>/dev/null", timeout=3).splitlines():
        m = re.match(r"^\s*(\d+\.\S+)\s+\([^)]+\)\s+\((Attached|Detached)\)", ln)
        if not m:
            m = re.match(r"^\s*(\d+\.\S+)\s+\((Attached|Detached)\)", ln)
        if m:
            screen_list.append({"name": m.group(1), "attached": m.group(2) == "Attached"})

    ide_seen = set()
    ide_list = []
    for p in plist:
        u = p.get("user")
        if u not in my_set:
            continue
        cmd = (p.get("cmd") or "").lower()
        kind = None
        if "cursor-server" in cmd or ".cursor-server" in cmd:
            kind = "Cursor"
        elif "vscode-server" in cmd or ".vscode-server" in cmd:
            kind = "VS Code"
        elif "jupyter-lab" in cmd or "jupyter-notebook" in cmd:
            kind = "Jupyter"
        if kind and (u, kind) not in ide_seen:
            ide_seen.add((u, kind))
            ide_list.append({"user": u, "kind": kind})

    tmux_list = [{"name": t["name"], "windows": t["windows"], "attached": t["attached"]} for t in (cur_tmux or [])]
    return {
        "ssh": ssh_list,
        "tmux": tmux_list,
        "screen": screen_list,
        "ide": ide_list,
        "total": len(ssh_list) + len(tmux_list) + len(screen_list) + len(ide_list),
    }


def main():
    host = {"hostname": socket.gethostname(), "kernel": platform.release(),
            "os": "", "cpuModel": "", "cores": os.cpu_count()}
    for line in read("/etc/os-release").splitlines():
        if line.startswith("PRETTY_NAME="):
            host["os"] = line.split("=", 1)[1].strip('"')
    for line in read("/proc/cpuinfo").splitlines():
        if line.startswith("model name"):
            host["cpuModel"] = line.split(":", 1)[1].strip()
            break

    prev_cpu = cpu_times(); prev_net = netdev(); prev_disk = diskstats(); prev_proc = proc_snapshot()
    prev_t = time.time()
    cpu_ema = {}
    SHELL_COMMS = {"bash", "sh", "zsh", "fish", "dash", "tmux: server", "tmux", "screen", "sshd", "systemd", "init", "sudo", "su", "nohup", "conda"}
    slow = {"docker": docker_list(), "tmux": tmux(), "users": logged_in(), "tasks": comfy_tasks()}
    last_slow = time.time()
    time.sleep(min(INTERVAL, 1.0))
    while True:
        t0 = time.time()
        cur_cpu = cpu_times(); cur_net = netdev(); cur_disk = diskstats(); cur_proc = proc_snapshot()
        now = time.time(); dt = max(now - prev_t, 1e-3)

        cores = []
        for (a, ai), (b, bi) in zip(prev_cpu, cur_cpu):
            tot = b - a; idl = bi - ai
            cores.append(round(100.0 * (tot - idl) / tot, 1) if tot > 0 else 0.0)
        cpu_total = cores[0] if cores else 0
        cores = cores[1:]

        m = meminfo()
        mem = {"total": m.get("MemTotal", 0), "available": m.get("MemAvailable", 0),
               "cached": m.get("Cached", 0) + m.get("Buffers", 0) + m.get("SReclaimable", 0),
               "swapTotal": m.get("SwapTotal", 0), "swapFree": m.get("SwapFree", 0)}
        mem["used"] = mem["total"] - mem["available"]

        net = []
        for k, (rx, tx) in cur_net.items():
            if k in prev_net:
                prx, ptx = prev_net[k]
                net.append({"iface": k, "rx": max(rx - prx, 0) / dt, "tx": max(tx - ptx, 0) / dt, "rxTotal": rx, "txTotal": tx})
        dio = []
        for k, (rd, wr) in cur_disk.items():
            if k in prev_disk:
                prd, pwr = prev_disk[k]
                dio.append({"dev": k, "read": max(rd - prd, 0) / dt, "write": max(wr - pwr, 0) / dt})

        procs = []
        new_ema = {}
        for pid, (ticks, rss, comm, state, st_ticks, ppid) in cur_proc.items():
            pt = prev_proc.get(pid)
            cpu = 100.0 * (ticks - pt[0]) / CLK / dt if pt else 0.0
            prev_e = cpu_ema.get(pid)
            ema = (0.35 * cpu + 0.65 * prev_e) if prev_e is not None else cpu
            new_ema[pid] = ema
            procs.append((cpu, ema, rss, pid, comm, state, BTIME + st_ticks / float(CLK), ppid))
        cpu_ema = new_ema
        nproc = len(procs)
        proc_by_pid = {p[3]: p for p in procs}

        top_cpu = [p for p in sorted(procs, key=lambda x: -max(x[0], x[1]))[:50] if max(p[0], p[1]) > 0.2]
        top_mem = sorted(procs, key=lambda x: -x[2])[:45]
        chosen = {}
        for p in top_cpu + top_mem:
            chosen[p[3]] = p

        gpu_pids = set()
        gpu_list = gpus()
        for g in gpu_list:
            for gp in g["procs"]:
                gpu_pids.add(gp["pid"])
        for pid in gpu_pids:
            if pid in proc_by_pid:
                chosen[pid] = proc_by_pid[pid]

        # Also include non-shell ancestor processes of chosen processes so child workers (DataLoader / multiprocessing.spawn / torchrun) roll up cleanly
        extra_ancestors = {}
        for p in list(chosen.values()):
            cur_ppid = p[7]
            hops = 0
            while cur_ppid > 2 and cur_ppid in proc_by_pid and hops < 5:
                anc = proc_by_pid[cur_ppid]
                if anc[4] in SHELL_COMMS:
                    break
                extra_ancestors[cur_ppid] = anc
                cur_ppid = anc[7]
                hops += 1
        chosen.update(extra_ancestors)

        detail_cache = {}
        def get_det(pid):
            if pid not in detail_cache:
                detail_cache[pid] = proc_detail(pid)
            return detail_cache[pid]

        plist = []
        for cpu, ema, rss, pid, comm, state, started, ppid in chosen.values():
            if rss <= 0 and pid not in gpu_pids:
                # Skip kernel threads (kworker, migration, ksoftirqd, etc. have rss == 0)
                continue
            user, cmd, cwd = get_det(pid)
            # Walk up to highest meaningful user job ancestor (same user, not shell/daemon)
            root_pid = pid
            cur_ppid = ppid
            hops = 0
            while cur_ppid > 2 and cur_ppid in proc_by_pid and hops < 5:
                anc = proc_by_pid[cur_ppid]
                if anc[4] in SHELL_COMMS or anc[2] <= 0:
                    break
                a_user, a_cmd, _ = get_det(cur_ppid)
                if a_user != user:
                    break
                a_low = (a_cmd or anc[4]).lower()
                if any(s in a_low for s in ("sshd", "systemd", "dockerd", "containerd", "rootlesskit", "tmux", "screen", "vscode-server", "cursor-server", "jupyter-lab", "jupyter-notebook")):
                    break
                root_pid = cur_ppid
                cur_ppid = anc[7]
                hops += 1

            plist.append({
                "pid": pid, "ppid": ppid, "rootPid": root_pid,
                "cpu": round(cpu, 1), "cpuAvg": round(ema, 1), "rss": rss,
                "name": comm, "state": state, "user": user,
                "cmd": (cmd or comm)[:400], "cwd": cwd[:200], "start": round(started),
            })

        if now - last_slow >= SLOW_EVERY:
            cur_tmux = tmux()
            slow = {"docker": docker_list(), "tmux": cur_tmux, "users": logged_in(),
                    "tasks": comfy_tasks(), "mySessions": my_sessions(cur_tmux, plist)}
            last_slow = now
        elif "mySessions" not in slow:
            slow["mySessions"] = my_sessions(slow.get("tmux") or [], plist)

        la = read("/proc/loadavg").split()
        up = float(read("/proc/uptime").split()[0] or 0)
        snap = {"ts": now, "host": host, "uptime": up, "load": [float(x) for x in la[:3]],
                "cpu": {"total": cpu_total, "cores": cores}, "mem": mem, "net": net, "diskio": dio,
                "disks": mounts(), "gpus": gpu_list, "procs": plist, "selfPid": os.getpid(), "procCount": nproc,
                "docker": slow["docker"], "tmux": slow["tmux"], "users": slow["users"], "tasks": slow["tasks"],
                "mySessions": slow["mySessions"]}
        sys.stdout.write(json.dumps(snap, separators=(",", ":")) + "\n")
        sys.stdout.flush()

        prev_cpu, prev_net, prev_disk, prev_proc, prev_t = cur_cpu, cur_net, cur_disk, cur_proc, now
        time.sleep(max(0.2, INTERVAL - (time.time() - t0)))


if __name__ == "__main__":
    try:
        main()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
