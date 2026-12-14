"""Machine facts, quiet-machine checks and daemon control."""
from __future__ import annotations

import os
import platform
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .util import log, run, warn

_DAEMON_PATTERNS = (
    ("gradle", re.compile(r"org\.gradle\.launcher\.daemon\.bootstrap\.GradleDaemon")),
    ("kotlin", re.compile(r"org\.jetbrains\.kotlin\.daemon\.KotlinCompileDaemon")),
    ("worker", re.compile(r"worker\.org\.gradle\.process\.internal\.worker\.GradleWorkerMain")),
)
_NOISY = re.compile(r"Android Studio|studio\.sh|idea\.sh|IntelliJ IDEA|qemu-system|emulator64|/emulator/", re.I)


def _read(path: str) -> Optional[str]:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _sh(cmd: List[str]) -> str:
    try:
        return subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def machine_info(java_home: Optional[str] = None) -> Dict[str, Any]:
    """Static description of the machine, stored with every session."""
    info: Dict[str, Any] = {
        "hostname": platform.node(),
        "os": platform.platform(),
        "system": platform.system(),
        "arch": platform.machine(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
    }
    if platform.system() == "Linux":
        cpuinfo = _read("/proc/cpuinfo") or ""
        m = re.search(r"model name\s*:\s*(.+)", cpuinfo)
        info["cpu_model"] = m.group(1).strip() if m else None
        info["physical_cores"] = len(set(re.findall(r"core id\s*:\s*(\d+)", cpuinfo))) or None
        mem = _read("/proc/meminfo") or ""
        m = re.search(r"MemTotal:\s*(\d+) kB", mem)
        info["ram_gb"] = round(int(m.group(1)) / 1e6, 1) if m else None
        info["governor"] = _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
        info["turbo_disabled"] = _read("/sys/devices/system/cpu/intel_pstate/no_turbo")
        info["virtualization"] = _sh(["systemd-detect-virt"]) or None
        info["kernel"] = platform.release()
    elif platform.system() == "Darwin":
        info["cpu_model"] = _sh(["sysctl", "-n", "machdep.cpu.brand_string"]) or None
        info["physical_cores"] = int(_sh(["sysctl", "-n", "hw.physicalcpu"]) or 0) or None
        mem = _sh(["sysctl", "-n", "hw.memsize"])
        info["ram_gb"] = round(int(mem) / 1e9, 1) if mem.isdigit() else None
        info["model"] = _sh(["sysctl", "-n", "hw.model"]) or None
    if java_home:
        try:
            out = subprocess.run([str(Path(java_home) / "bin" / "java"), "-version"], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        info["java_version"] = "; ".join(l.strip() for l in out.splitlines() if l.strip() and not l.startswith("Picked up")) or None
        m = re.search(r'version "(\d+)', out)
        info["java_major"] = int(m.group(1)) if m else None
    for var in ("GITHUB_ACTIONS", "RUNNER_NAME", "RUNNER_OS", "ImageOS", "ImageVersion"):
        if os.environ.get(var):
            info.setdefault("ci", {})[var] = os.environ[var]
    return info


def machine_state() -> Dict[str, Any]:
    """Cheap snapshot taken before and after every block."""
    state: Dict[str, Any] = {"time": time.time()}
    try:
        state["loadavg"] = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        state["loadavg"] = None
    if platform.system() == "Linux":
        temps = []
        for z in sorted(Path("/sys/class/thermal").glob("thermal_zone*/temp")):
            v = _read(str(z))
            if v and v.lstrip("-").isdigit():
                temps.append(round(int(v) / 1000.0, 1))
        state["temps_c"] = temps[:8] or None
        freqs = []
        for f in sorted(Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq"))[:64]:
            v = _read(str(f))
            if v and v.isdigit():
                freqs.append(int(v) / 1000.0)
        state["cpu_mhz_mean"] = round(sum(freqs) / len(freqs)) if freqs else None
        mem = _read("/proc/meminfo") or ""
        m = re.search(r"MemAvailable:\s*(\d+) kB", mem)
        state["mem_available_gb"] = round(int(m.group(1)) / 1e6, 1) if m else None
    elif platform.system() == "Darwin":
        batt = _sh(["pmset", "-g", "batt"])
        state["on_ac_power"] = "AC Power" in batt
        therm = _sh(["pmset", "-g", "therm"])
        m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", therm)
        state["cpu_speed_limit"] = int(m.group(1)) if m else None
    return state


def list_processes() -> List[Tuple[int, int, str]]:
    out = _sh(["ps", "-axo", "pid=,uid=,command="])
    procs = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            procs.append((int(parts[0]), int(parts[1]), parts[2]))
    return procs


def find_daemons() -> List[Tuple[int, str]]:
    """Gradle daemons, Kotlin daemons and Gradle workers of the current user."""
    uid = os.getuid()
    found = []
    for pid, puid, cmd in list_processes():
        if puid != uid or pid == os.getpid():
            continue
        for kind, rx in _DAEMON_PATTERNS:
            if rx.search(cmd):
                found.append((pid, kind))
                break
    return found


def find_noisy() -> List[str]:
    """Programs that should be closed during measurements (IDE, emulator)."""
    names = set()
    for _pid, _uid, cmd in list_processes():
        m = _NOISY.search(cmd)
        if m and "ps -axo" not in cmd:
            names.add(m.group(0))
    return sorted(names)


def stop_daemons(kill: bool, wait_s: float = 30.0) -> Dict[str, Any]:
    """Make sure no Gradle or Kotlin daemon is left from an earlier block.

    Gradle Profiler stops the daemons it started. A Kotlin daemon shuts down a little after
    its Gradle daemon, so this waits for it. On a dedicated machine (kill=True) anything
    still alive is terminated; on a shared machine it is only reported.
    """
    if os.environ.get("LAB_SKIP_DAEMON_CONTROL"):  # self-test only: never touch real daemons
        return {"killed": 0, "left": []}
    deadline = time.time() + wait_s
    left = find_daemons()
    while left and time.time() < deadline and not kill:
        time.sleep(1.0)
        left = find_daemons()
    killed = []
    if left and kill:
        for pid, kind in left:
            try:
                os.kill(pid, signal.SIGTERM)
                killed.append((pid, kind))
            except ProcessLookupError:
                pass
        t0 = time.time()
        while find_daemons() and time.time() - t0 < 15:
            time.sleep(0.5)
        for pid, _kind in find_daemons():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.5)
        left = find_daemons()
    return {"killed": len(killed), "left": [{"pid": p, "kind": k} for p, k in left]}


def wait_for_quiet(max_load: float, max_wait_s: float) -> Dict[str, Any]:
    """Wait until the 1-minute load average is below max_load (a cool-down between blocks)."""
    t0 = time.time()
    load = None
    while True:
        try:
            load = os.getloadavg()[0]
        except OSError:
            break
        if load <= max_load or time.time() - t0 >= max_wait_s:
            break
        time.sleep(5)
    return {"waited_s": round(time.time() - t0, 1), "load": None if load is None else round(load, 2)}


def tune_report() -> List[str]:
    """Human-readable notes about settings that add noise. Nothing is changed here."""
    notes = []
    if platform.system() == "Linux":
        gov = _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
        if gov and gov != "performance":
            notes.append(f"CPU governor is '{gov}', not 'performance' (setup/setup_ubuntu.sh sets it)")
        virt = _sh(["systemd-detect-virt"])
        if virt and virt != "none":
            notes.append(f"This machine is virtualised ({virt}); the proposal asks for a bare-metal server")
        swap = _read("/proc/swaps") or ""
        if len(swap.splitlines()) > 1:
            notes.append("Swap is enabled; with enough RAM this is harmless")
    elif platform.system() == "Darwin":
        batt = _sh(["pmset", "-g", "batt"])
        if "AC Power" not in batt:
            notes.append("The laptop runs on battery; plug it in")
    noisy = find_noisy()
    if noisy:
        notes.append("Close before measuring: " + ", ".join(noisy))
    return notes
