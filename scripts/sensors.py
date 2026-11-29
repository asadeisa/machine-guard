"""Read the load of every part of the machine, once per call.

- CPU use and RAM use: psutil, on Windows, Linux and macOS.
- NVIDIA cards (any OS): nvidia-smi, which ships with the NVIDIA driver: use, video encoder, temperature, memory.
- Windows: every card's use (Intel, AMD, NVIDIA) from the same counters Task Manager reads (gpu_windows.py).
- Linux: CPU temperature, when the kernel exposes it.

A part this machine does not have, or cannot report, is None and is shown as "-".
"""
import os
import shutil
import subprocess
import threading
import time

import psutil

GB = 1024 ** 3
CREATE_NO_WINDOW = 0x08000000
SMI_FIELDS = "name,utilization.gpu,utilization.encoder,temperature.gpu,memory.used,memory.total"
CPU_SENSORS = ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal", "acpitz")


def nvidia(smi):
    """Busiest NVIDIA card: {'name', 'util', 'enc', 'temp', 'mem', 'mem_total', 'count'} or None."""
    flags = CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        r = subprocess.run([smi, "--query-gpu=" + SMI_FIELDS, "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=5, creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        return None
    cards = []
    for line in r.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        num = []
        for p in parts[1:6]:
            try:
                num.append(float(p))
            except ValueError:
                num.append(None)
        cards.append({"name": parts[0], "util": num[0], "enc": num[1], "temp": num[2], "mem": num[3],
                      "mem_total": num[4]})
    if not cards:
        return None
    top = max(cards, key=lambda c: c["temp"] or 0)
    for k in ("util", "enc", "mem"):
        top[k] = max((c[k] for c in cards if c[k] is not None), default=None)
    top["count"] = len(cards)
    return top


def cpu_temp():
    """Hottest CPU sensor in C (Linux), else None."""
    read = getattr(psutil, "sensors_temperatures", None)
    if read is None:
        return None
    try:
        temps = read()
    except Exception:
        return None
    vals = [t.current for name in CPU_SENSORS for t in temps.get(name, []) if t.current]
    return max(vals) if vals else None


class Sampler:
    """sample() -> {'cpu', 'ram', 'ram_free_gb', 'ram_total_gb', 'cpu_temp', 'nv', 'gpu'}.

    nvidia-smi takes up to half a second, so a background thread reads it every 2 s and sample() never waits for it.
    """

    NVIDIA_EVERY = 2.0

    def __init__(self):
        psutil.cpu_percent(None)  # the first call only starts the measurement
        self.smi = shutil.which("nvidia-smi")
        self.nv = nvidia(self.smi) if self.smi else None
        if self.smi:
            threading.Thread(target=self._poll_nvidia, daemon=True).start()
        self.engines = None
        if os.name == "nt":
            try:
                from gpu_windows import GpuEngines
                self.engines = GpuEngines()
            except Exception:
                self.engines = None

    def _poll_nvidia(self):
        while True:
            time.sleep(self.NVIDIA_EVERY)
            self.nv = nvidia(self.smi)

    def sample(self):
        vm = psutil.virtual_memory()
        return {"cpu": psutil.cpu_percent(None), "ram": vm.percent, "ram_free_gb": vm.available / GB,
                "ram_total_gb": vm.total / GB, "cpu_temp": cpu_temp(), "nv": self.nv,
                "gpu": self.engines.read() if self.engines else {}}


def _n(v, unit="", digits=0):
    return "-" if v is None else f"{v:.{digits}f}{unit}"


def fmt_sample(s):
    out = [f"CPU {_n(s['cpu'], '%')}", f"RAM {_n(s['ram'], '%')} ({_n(s['ram_free_gb'], ' GB', 1)} free)"]
    if s.get("cpu_temp") is not None:
        out.append(f"CPU temp {_n(s['cpu_temp'], ' C')}")
    nv = s.get("nv")
    if nv:
        out.append(f"NVIDIA {_n(nv['util'], '%')} (encoder {_n(nv['enc'], '%')}, {_n(nv['temp'], ' C')}, "
                   f"{_n(nv['mem'])}/{_n(nv['mem_total'])} MB)")
    for name, v in sorted(s.get("gpu", {}).items()):
        if not (nv and name == "NVIDIA"):
            out.append(f"{name} GPU {_n(v, '%')}")
    return " | ".join(out)
