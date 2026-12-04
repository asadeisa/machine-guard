#!/usr/bin/env python3
"""machine-guard: run heavy jobs inside CPU, RAM and GPU limits, so they cannot freeze or crash the computer.

    python guard.py check [--json]                      can a heavy job start now, and how many workers fit?
    python guard.py run [limits] -- <command> [args]    run a command inside the limits, report the peaks
    python guard.py watch [--interval 2] [--count N]    print the load of every part until Ctrl+C
    python guard.py config [--cpu 65 --ram 80 ...]      save limits for this folder (or --global for this user)
    python guard.py sentinel                            watch the machine; rein in agent commands run without `run`
    python guard.py inbox                               what the sentinel did since the last read

How `run` keeps the machine usable:
  - The job starts at low priority, pinned to part of the CPU cores (Windows, Linux). Every process it starts later
    (compilers, browsers, ffmpeg, workers) inherits both.
  - If machine CPU stays over the limit anyway (or on macOS, which cannot pin cores), the guard throttles the job by
    pausing and resuming its processes within each second.
  - If RAM, the NVIDIA card's temperature, the CPU temperature or the job's own memory stays over its limit for 3
    seconds (RAM: or passes it by 3 points at once), the guard stops the job and every process it started, and exits
    with code 75: retry lighter.
  - At the end it prints the peak of every part and one GUARD_RESULT line of JSON for agents to read.
Otherwise the exit code is the command's own.
"""
import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import psutil

from sensors import GB, Sampler, fmt_sample

DEFAULTS = {"cpu": 65.0, "ram": 80.0, "gpu_temp": 85.0, "cpu_temp": None, "job_ram": None, "cores": None,
            "throttle": True, "wait": 60}
CONFIG_NAME = ".machine-guard.json"
EXIT_STOPPED = 75  # EX_TEMPFAIL: the guard stopped or refused the job; retry it lighter
SUSTAIN = 3  # seconds a limit may be passed before the job is stopped
HARD_RAM = 3  # ...but RAM this many points over its limit stops the job at once (a fast leak)
START_MARGIN = 5  # RAM must be this many points under its limit before a job starts
BUSY_PCT, BUSY_SECS = 95, 10  # a part held this high this long gets one warning
THROTTLE_AFTER = 5  # seconds over the CPU limit before throttling starts
MIN_DUTY = 0.25  # a throttled job still runs at least a quarter of each second
IS_WIN = os.name == "nt"
CAN_PIN = IS_WIN or hasattr(os, "sched_setaffinity")
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CREATE_SUSPENDED = 0x00000004
NICE = 10

ADVICE = {
    "ram": "RAM ran out of headroom. Retry with fewer workers or threads, a smaller batch, or close other programs.",
    "ram_before_start": "RAM was already near the limit before the job started. Close programs or wait, then retry.",
    "job_ram": "The job passed its own memory cap. Retry with fewer workers or a smaller batch.",
    "gpu_temp": "The NVIDIA card ran too hot. Lower the GPU load (smaller batch, lower resolution, fewer parallel "
                "renders) and let it cool before retrying.",
    "cpu_temp": "The CPU ran too hot. Retry with fewer cores (--cores) or a lower --cpu limit.",
}


def say(msg):
    print(f"[guard] {msg}", flush=True)


# ---------- limits ----------

def config_paths():
    return [Path.home() / CONFIG_NAME, Path.cwd() / CONFIG_NAME]  # later files win


def load_limits(args):
    lim, sources = dict(DEFAULTS), []
    for p in config_paths():
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                say(f"ignoring {p}: {e}")
                continue
            lim.update({k: v for k, v in data.items() if k in DEFAULTS})
            sources.append(str(p))
    for k in DEFAULTS:
        v = getattr(args, k, None)
        if v is not None:
            lim[k] = v
    return lim, sources


def allowed_cores():
    try:
        return sorted(psutil.Process().cpu_affinity())
    except (AttributeError, psutil.Error):
        return list(range(psutil.cpu_count() or 1))


def job_cores(lim):
    """Cores the job may use: --cores, else enough to stay under the CPU limit with room for the desktop."""
    cores = allowed_cores()
    if not CAN_PIN or lim["cores"] == 0 or (lim["cpu"] >= 100 and not lim["cores"]):
        return None, len(cores)  # --cpu 100: no CPU limit, every core
    keep = int(lim["cores"]) if lim["cores"] else int(len(cores) * lim["cpu"] / 100 * 0.8)
    keep = max(1, min(keep, len(cores)))
    return cores[:keep], len(cores)


def worker_hint(lim):
    pinned, n = job_cores(lim)
    return len(pinned) if pinned else max(1, int(n * lim["cpu"] / 100 * 0.8))


def headroom_gb(s, lim):
    used = s["ram_total_gb"] - s["ram_free_gb"]
    return max(0.0, s["ram_total_gb"] * lim["ram"] / 100 - used)


# ---------- the job's process tree ----------

class Tree:
    """The job and every process it starts, including ones left behind when their parent exits."""

    def __init__(self, root):
        self.root = root
        self.known = {root.pid: root}

    def refresh(self):
        alive = {pid for pid, p in self.known.items() if p.is_running()}
        try:
            procs = list(psutil.process_iter(["ppid"]))
        except psutil.Error:
            return
        grew = True
        while grew:
            grew = False
            for p in procs:
                ppid = p.info.get("ppid")
                if p.pid in self.known or ppid not in alive:
                    continue
                try:
                    if p.create_time() + 1 < self.known[ppid].create_time():
                        continue  # the parent's pid was reused; not ours
                except psutil.Error:
                    continue
                self.known[p.pid] = p
                alive.add(p.pid)
                grew = True

    def alive(self):
        out = []
        for p in self.known.values():
            try:
                if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                    out.append(p)
            except psutil.Error:
                pass
        return out

    def rss_gb(self):
        total = 0
        for p in self.alive():
            try:
                total += p.memory_info().rss
            except psutil.Error:
                pass
        return total / GB

    def _each(self, method):
        for p in self.alive():
            try:
                getattr(p, method)()
            except psutil.Error:
                pass

    def suspend(self):
        self._each("suspend")

    def resume(self):
        self._each("resume")

    def kill(self):
        procs = self.alive()
        for p in sorted(procs, key=lambda q: q.pid == self.root.pid):  # children first
            try:
                p.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(procs, timeout=10)
        return len(procs)


def start_job(cmd, cores):
    exe = shutil.which(cmd[0]) or cmd[0]
    argv = [exe] + cmd[1:]
    if IS_WIN:
        # Start suspended, so the core limit is in place before the job can start any process of its own.
        p = subprocess.Popen(argv, creationflags=BELOW_NORMAL_PRIORITY_CLASS | CREATE_SUSPENDED)
        proc = psutil.Process(p.pid)
        if cores:
            proc.cpu_affinity(cores)
        proc.resume()
        return p, proc

    def lower():
        os.nice(NICE)
        if cores:
            os.sched_setaffinity(0, cores)

    p = subprocess.Popen(argv, preexec_fn=lower)
    return p, psutil.Process(p.pid)


# ---------- peaks ----------

class Peaks:
    KEYS = ("cpu", "ram", "job_ram_gb", "cpu_temp", "nv_util", "nv_enc", "nv_temp", "nv_mem")

    def __init__(self):
        self.max = dict.fromkeys(self.KEYS)
        self.gpu = {}
        self.busy, self.warned = {}, set()

    def add(self, s):
        nv = s.get("nv") or {}
        flat = {"cpu": s["cpu"], "ram": s["ram"], "job_ram_gb": s.get("job_ram_gb"), "cpu_temp": s.get("cpu_temp"),
                "nv_util": nv.get("util"), "nv_enc": nv.get("enc"), "nv_temp": nv.get("temp"), "nv_mem": nv.get("mem")}
        for k, v in flat.items():
            if v is not None:
                self.max[k] = v if self.max[k] is None else max(self.max[k], v)
        for name, v in s.get("gpu", {}).items():
            self.gpu[name] = max(self.gpu.get(name, 0.0), v)
        parts = {"CPU": s["cpu"], **{f"{n} GPU": v for n, v in s.get("gpu", {}).items()}}
        if nv.get("util") is not None:
            parts["NVIDIA GPU"] = nv["util"]
        for name, v in parts.items():
            self.busy[name] = self.busy.get(name, 0) + 1 if (v or 0) >= BUSY_PCT else 0
            if self.busy[name] >= BUSY_SECS and name not in self.warned:
                self.warned.add(name)
                say(f"warning: {name} at {v:.0f}% for {BUSY_SECS} s. If other parts sit idle, move work to them.")

    def line(self):
        g = lambda k, unit="%", d=0: "-" if self.max[k] is None else f"{self.max[k]:.{d}f}{unit}"
        out = [f"CPU {g('cpu')}", f"RAM {g('ram')}", f"job memory {g('job_ram_gb', ' GB', 1)}"]
        if self.max["cpu_temp"] is not None:
            out.append(f"CPU temp {g('cpu_temp', ' C')}")
        if self.max["nv_temp"] is not None:
            out.append(f"NVIDIA {g('nv_util')} (encoder {g('nv_enc')}, {g('nv_temp', ' C')}, {g('nv_mem', ' MB')})")
        for name, v in sorted(self.gpu.items()):
            if not (name == "NVIDIA" and self.max["nv_temp"] is not None):
                out.append(f"{name} GPU {v:.0f}%")
        return " | ".join(out)

    def as_dict(self):
        d = {k: (None if v is None else round(v, 2)) for k, v in self.max.items()}
        d["gpu"] = {k: round(v, 1) for k, v in self.gpu.items()}
        return d


def next_duty(duty, cpu, limit, over_secs):
    """Share of each second the job may run, nudged toward keeping machine CPU under the limit."""
    if duty >= 1.0 and over_secs < THROTTLE_AFTER:
        return 1.0
    if cpu > limit:
        return max(MIN_DUTY, round(duty - 0.15, 2))
    if cpu < limit - 10:
        return min(1.0, round(duty + 0.1, 2))
    return duty


def result_line(**kw):
    print("GUARD_RESULT " + json.dumps(kw), flush=True)


# ---------- commands ----------

def cmd_check(args):
    lim, sources = load_limits(args)
    sm = Sampler()
    time.sleep(1)
    s = sm.sample()
    pinned, n = job_cores(lim)
    workers = worker_hint(lim)
    room = headroom_gb(s, lim)
    problems = []
    if s["ram"] >= lim["ram"] - START_MARGIN:
        problems.append(f"RAM at {s['ram']:.0f}%, too close to the {lim['ram']:.0f}% limit")
    nv = s["nv"]
    if nv and nv["temp"] is not None and lim["gpu_temp"] and nv["temp"] >= lim["gpu_temp"] - 5:
        problems.append(f"NVIDIA card at {nv['temp']:.0f} C, close to the {lim['gpu_temp']:.0f} C limit")
    if s["cpu_temp"] is not None and lim["cpu_temp"] and s["cpu_temp"] >= lim["cpu_temp"] - 5:
        problems.append(f"CPU at {s['cpu_temp']:.0f} C, close to the {lim['cpu_temp']:.0f} C limit")
    if args.json:
        print(json.dumps({"ok": not problems, "problems": problems, "limits": lim, "config_files": sources,
                          "cores": n, "job_cores": len(pinned) if pinned else None, "workers": workers,
                          "ram_headroom_gb": round(room, 2), "sample": s}, indent=2))
        return 0
    print(f"Now:      {fmt_sample(s)}")
    core_txt = f"on {len(pinned)} of {n} cores" if pinned else f"throttled to the CPU limit ({n} cores; cannot pin here)"
    gpu_lim = f"{lim['gpu_temp']:.0f} C" if lim["gpu_temp"] else "off"
    print(f"Limits:   CPU {lim['cpu']:.0f}% | RAM {lim['ram']:.0f}% | NVIDIA {gpu_lim}"
          + (f" | CPU {lim['cpu_temp']:.0f} C" if lim["cpu_temp"] else "")
          + (f"   (from {', '.join(sources)})" if sources else "   (defaults)"))
    print(f"Job size: heavy jobs run {core_txt}; use at most {workers} workers or threads "
          f"(make -j{workers}, --workers {workers}); about {room:.1f} GB of RAM is left for the job.")
    print("Verdict:  " + ("OK to start a heavy job." if not problems else "WAIT: " + "; ".join(problems) + "."))
    return 0


def cmd_watch(args):
    sm = Sampler()
    i = 0
    try:
        while args.count is None or i < args.count:
            time.sleep(args.interval)
            print(fmt_sample(sm.sample()), flush=True)
            i += 1
    except KeyboardInterrupt:
        pass
    return 0


def cmd_config(args):
    path = (Path.home() if args.global_ else Path.cwd()) / CONFIG_NAME
    data = {}
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
    changed = {k: getattr(args, k) for k in DEFAULTS if getattr(args, k, None) is not None}
    if changed:
        data.update(changed)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"saved {path}: {json.dumps(data)}")
    lim, sources = load_limits(argparse.Namespace())
    print(f"effective limits: {json.dumps(lim)}  (files: {', '.join(sources) or 'none, defaults'})")
    return 0


def cmd_run(args):
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        print("guard run: give the command after --, e.g. guard.py run -- npm run build", file=sys.stderr)
        return 2
    lim, sources = load_limits(args)
    label = args.label or Path(cmd[0]).name
    sm = Sampler()
    list(psutil.process_iter(["ppid"]))  # the first scan of all processes is slow on Windows; do it before the job
    time.sleep(0.5)
    s = sm.sample()
    waited = 0
    while s["ram"] >= lim["ram"] - START_MARGIN and waited < lim["wait"]:
        if waited == 0:
            say(f"RAM at {s['ram']:.0f}%; waiting up to {lim['wait']} s for it to drop under "
                f"{lim['ram'] - START_MARGIN:.0f}% before starting")
        time.sleep(1)
        waited += 1
        s = sm.sample()
    if s["ram"] >= lim["ram"] - START_MARGIN:
        say(f"not started: RAM at {s['ram']:.0f}% (limit {lim['ram']:.0f}%). {ADVICE['ram_before_start']}")
        result_line(status="refused", reason="ram_before_start", label=label, ram=s["ram"], limits=lim)
        return EXIT_STOPPED

    cores, n = job_cores(lim)
    p, proc = start_job(cmd, cores)
    tree = Tree(proc)
    where = f"on {len(cores)} of {n} cores" if cores else "throttled to the CPU limit"
    say(f"{label}: started (pid {p.pid}) at low priority, {where} | limits CPU {lim['cpu']:.0f}%, "
        f"RAM {lim['ram']:.0f}% (now {s['ram']:.0f}%)"
        + (f", NVIDIA {lim['gpu_temp']:.0f} C" if sm.smi and lim["gpu_temp"] else "")
        + (f", CPU {lim['cpu_temp']:.0f} C" if lim["cpu_temp"] else "")
        + (f", job memory {lim['job_ram']} GB" if lim["job_ram"] else ""))

    log = None
    if args.log:
        log_file = open(args.log, "w", newline="", encoding="utf-8")
        log = csv.writer(log_file)
        log.writerow(["t", "cpu", "ram", "job_ram_gb", "cpu_temp", "nv_util", "nv_temp", "nv_mem", "duty", "gpus"])
    peaks, over = Peaks(), dict.fromkeys(("ram", "job_ram", "gpu_temp", "cpu_temp"), 0)
    duty, cpu_over, throttled, tick, reason = 1.0, 0, 0.0, 0, None
    t0 = next_tick = time.monotonic()
    try:
        while p.poll() is None:
            next_tick += 1.0
            if duty < 1.0:
                time.sleep(duty)
                tree.suspend()
                time.sleep(1.0 - duty)
                tree.resume()
                throttled += 1.0 - duty
            else:
                time.sleep(max(0.0, next_tick - time.monotonic()))
            next_tick = max(next_tick, time.monotonic())
            tick += 1
            tree.refresh()
            s = sm.sample()
            s["job_ram_gb"] = tree.rss_gb()
            peaks.add(s)
            nv = s["nv"] or {}
            checks = {"ram": s["ram"] > lim["ram"],
                      "job_ram": bool(lim["job_ram"]) and s["job_ram_gb"] > lim["job_ram"],
                      "gpu_temp": bool(lim["gpu_temp"]) and (nv.get("temp") or 0) > lim["gpu_temp"],
                      "cpu_temp": bool(lim["cpu_temp"]) and (s["cpu_temp"] or 0) > lim["cpu_temp"]}
            for k, bad in checks.items():
                over[k] = over[k] + 1 if bad else 0
                if over[k] >= SUSTAIN and reason is None:
                    reason = k
            if reason is None and s["ram"] > lim["ram"] + HARD_RAM:
                reason, over["ram"] = "ram", -1  # -1: stopped at once, not after SUSTAIN seconds
            if log:
                log.writerow([round(time.monotonic() - t0, 1), s["cpu"], s["ram"], round(s["job_ram_gb"], 2),
                              s["cpu_temp"], nv.get("util"), nv.get("temp"), nv.get("mem"), duty,
                              json.dumps({k: round(v, 1) for k, v in s["gpu"].items()})])
            if reason:
                break
            if lim["throttle"] and lim["cpu"] < 100:
                cpu_over = cpu_over + 1 if s["cpu"] > lim["cpu"] else 0
                new = next_duty(duty, s["cpu"], lim["cpu"], cpu_over)
                if new < 1.0 <= duty:
                    say(f"CPU at {s['cpu']:.0f}% for {THROTTLE_AFTER} s (limit {lim['cpu']:.0f}%): throttling the job")
                duty = new
            if args.every and tick % args.every == 0:
                say(f"{time.monotonic() - t0:.0f} s | {fmt_sample(s)} | job memory {s['job_ram_gb']:.1f} GB"
                    + (f" | running {duty:.0%} of the time" if duty < 1 else ""))
    except KeyboardInterrupt:
        reason = "interrupted"
    finally:
        if log:
            log_file.close()

    secs = time.monotonic() - t0
    stats = {"label": label, "seconds": round(secs, 1), "throttled_pct": round(100 * throttled / secs, 1) if secs else 0,
             "peaks": peaks.as_dict(), "limits": lim, "job_cores": len(cores) if cores else None, "cores": n}
    if reason:
        tree.resume()
        killed = tree.kill()
        if reason == "interrupted":
            say(f"{label}: interrupted; stopped {killed} process(es)")
            say(f"peaks: {peaks.line()}")
            result_line(status="interrupted", **stats)
            return 130
        what = {"ram": lambda: f"RAM over {lim['ram']:.0f}%",
                "job_ram": lambda: f"job memory over {lim['job_ram']} GB",
                "gpu_temp": lambda: f"NVIDIA card over {lim['gpu_temp']:.0f} C",
                "cpu_temp": lambda: f"CPU over {lim['cpu_temp']:.0f} C"}[reason]()
        when = f"by more than {HARD_RAM} points" if over.get("ram") == -1 and reason == "ram" else f"for {SUSTAIN} s"
        say(f"{label}: STOPPED after {secs:.0f} s: {what} {when}. Stopped {killed} process(es).")
        say(f"peaks: {peaks.line()}")
        say(f"next: {ADVICE[reason]}")
        result_line(status="stopped", reason=reason, advice=ADVICE[reason], **stats)
        return EXIT_STOPPED
    code = p.returncode if p.returncode >= 0 else 128 - p.returncode
    say(f"{label}: finished in {secs:.0f} s with exit code {code}"
        + (f"; throttled {stats['throttled_pct']:.0f}% of the time" if throttled else ""))
    say(f"peaks: {peaks.line()}")
    result_line(status="completed", exit_code=code, **stats)
    return code


def cmd_sentinel(args):
    import sentinel as sn
    scope = psutil.Process(args.scope) if args.scope else sn.find_scope()
    if scope is None:
        print("sentinel: cannot tell which process is the agent; pass --scope PID", file=sys.stderr)
        return 2
    files = sn.paths(scope.pid)
    if args.list:
        me = psutil.Process()
        jobs = sn.Scan(scope, {me.pid} | {a.pid for a in me.parents()}, snapshot=False).jobs()
        print(f"agent: {scope.name()} (pid {scope.pid}); commands it started through a shell: {len(jobs)}")
        for root, procs in jobs.items():
            print(f"  pid {root}: {len(procs)} process(es): {sn.short_cmd(next(p for p in procs if p.pid == root))}")
        return 0
    if args.stop:
        files["stop"].write_text("stop", encoding="utf-8")
        print(f"sentinel for {scope.name()} (pid {scope.pid}): asked to stop")
        return 0
    if files["pid"].exists():
        try:
            other = int(files["pid"].read_text())
            if other != os.getpid() and psutil.pid_exists(other) and "python" in psutil.Process(other).name().lower():
                print(f"sentinel already watching {scope.name()} (pid {scope.pid}) as pid {other}")
                return 0
        except (ValueError, psutil.Error):
            pass
    files["stop"].unlink(missing_ok=True)
    files["pid"].write_text(str(os.getpid()), encoding="utf-8")
    lim, _ = load_limits(args)
    sm = Sampler()
    list(psutil.process_iter(["ppid", "name"]))  # warm the process table (slow the first time on Windows)
    say(f"sentinel: watching commands started by {scope.name()} (pid {scope.pid}) | limits CPU {lim['cpu']:.0f}%, "
        f"RAM {lim['ram']:.0f}%" + (f", NVIDIA {lim['gpu_temp']:.0f} C" if sm.smi and lim["gpu_temp"] else "")
        + (f", job memory {lim['job_ram']} GB" if lim["job_ram"] else "") + f" | inbox: {files['events']}")
    try:
        sn.Sentinel(lim, scope, files, say, job_cores, next_duty, sm).run(args.duration)
    finally:
        files["pid"].unlink(missing_ok=True)
        files["stop"].unlink(missing_ok=True)
    say("sentinel: stopped")
    return 0


def cmd_inbox(args):
    import sentinel as sn
    scope = psutil.Process(args.scope) if args.scope else sn.find_scope()
    if scope is None:
        print("inbox: cannot tell which process is the agent; pass --scope PID", file=sys.stderr)
        return 2
    files = sn.paths(scope.pid)
    events = sn.read_inbox(files, show_all=args.all)
    running = files["pid"].exists()
    if args.json:
        print(json.dumps({"sentinel_running": running, "events": events}, indent=2))
        return 0
    if not running:
        print("sentinel: not running for this agent (start it: guard.py sentinel, in the background)")
    if not events:
        print("inbox: nothing new")
    for e in events:
        job = e.get("job") or {}
        what = f"{job.get('cmd') or job.get('name', '')}" if job else ""
        print(f"[{e['t']}] {e['action'].upper()} ({e['reason']}) {what}")
        if e.get("note"):
            print(f"    {e['note']}")
        if e.get("advice"):
            print(f"    next: {e['advice']}")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(prog="guard.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def limits(p):
        p.add_argument("--cpu", type=float, help="machine CPU limit in %% (default 65; 100 = no CPU limit)")
        p.add_argument("--ram", type=float, help="machine RAM limit in %% (default 80; 100 = off)")
        p.add_argument("--gpu-temp", dest="gpu_temp", type=float, help="NVIDIA temperature limit in C (default 85; 0 = off)")
        p.add_argument("--cpu-temp", dest="cpu_temp", type=float, help="CPU temperature limit in C (Linux; off by default)")
        p.add_argument("--job-ram", dest="job_ram", type=float, help="memory cap in GB for the job and all its processes")
        p.add_argument("--cores", type=int, help="pin the job to this many cores (0 = do not pin)")

    p = sub.add_parser("check", help="can a heavy job start now, and how big may it be?")
    limits(p)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("run", help="run a command inside the limits")
    limits(p)
    p.add_argument("--no-throttle", dest="throttle", action="store_const", const=False, default=None,
                   help="never pause the job to hold the CPU limit")
    p.add_argument("--wait", type=int, help="seconds to wait for RAM to drop before refusing to start (default 60)")
    p.add_argument("--label", help="name for the job in the guard's lines")
    p.add_argument("--every", type=int, default=0, help="print a status line every N seconds")
    p.add_argument("--log", help="write one CSV row per second to this file")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command and its arguments")
    p = sub.add_parser("watch", help="print the load of every part")
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--count", type=int)
    p = sub.add_parser("sentinel", help="watch the machine and rein in heavy agent commands run without guard.py")
    limits(p)
    p.add_argument("--scope", type=int, help="pid of the agent process (default: found automatically)")
    p.add_argument("--duration", type=float, help="stop after this many seconds (default: when the agent exits)")
    p.add_argument("--stop", action="store_true", help="stop the sentinel watching this agent")
    p.add_argument("--list", action="store_true", help="show which processes count as the agent's commands, and exit")
    p = sub.add_parser("inbox", help="what the sentinel did since the last read")
    p.add_argument("--scope", type=int)
    p.add_argument("--all", action="store_true", help="every event, not only the new ones")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("config", help="save limits in .machine-guard.json")
    limits(p)
    p.add_argument("--no-throttle", dest="throttle", action="store_const", const=False, default=None)
    p.add_argument("--throttle", dest="throttle", action="store_const", const=True)
    p.add_argument("--wait", type=int)
    p.add_argument("--global", dest="global_", action="store_true", help="save for this user, not this folder")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    return {"check": cmd_check, "run": cmd_run, "watch": cmd_watch, "config": cmd_config,
            "sentinel": cmd_sentinel, "inbox": cmd_inbox}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
