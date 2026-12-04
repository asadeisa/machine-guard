"""Sentinel: watch the whole machine and rein in heavy commands the agent ran WITHOUT guard.py.

    python guard.py sentinel [limits]      start it once per session, in the background
    python guard.py inbox                  read what it did (the agent runs this after heavy or failed commands)
    python guard.py sentinel --stop        stop it

Which processes it may touch (and nothing else):
  the "scope" is the agent's own process, found by walking up from the sentinel past shells and Python launchers
  (claude, codex, cursor, node...). Only processes the agent starts after the sentinel starts are candidates: the
  commands it runs (through its shell or directly) and everything they start. The agent itself, its MCP servers, your browser,
  IDE and every other program are never touched. Also left alone: anything the agent was already running when the
  sentinel started, any process whose command line names MCP, and jobs under `guard.py run` (that guard has them).

What it does when a limit is passed (the brake), then tells the agent (the decision):
  CPU over the limit for 5 s     -> the heaviest agent command gets low priority and is pinned to part of the cores;
                                    5 s later, if CPU is still over, it is throttled (paused/resumed within each
                                    second). It is released when the machine calms down. CPU alone never stops a job.
  RAM over the limit for 3 s     -> the agent command using the most memory is stopped, with everything it started.
    (or 3 points over at once)
  --job-ram GB passed for 3 s    -> that command is stopped.
  NVIDIA over --gpu-temp for 3 s -> the agent command using the GPU is stopped (if nvidia-smi names one), else an alert.
Every action is written to an inbox file; `guard.py inbox` prints the new ones with advice for the agent.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import psutil

SHELLS = {"bash", "sh", "zsh", "fish", "dash", "ksh", "tcsh", "csh", "cmd", "powershell", "pwsh", "nu", "elvish"}
LAUNCHERS = SHELLS | {"python", "python3", "pythonw", "py", "conhost", "uv", "uvx", "env", "nohup", "timeout",
                      "start", "winpty"}
NEVER = {"conhost", "openconsole", "windowsterminal"}  # console hosts are not jobs
MCP_MARKS = ("mcp", "modelcontextprotocol")  # MCP servers are part of the agent, not its jobs
STATE_DIR = Path.home() / ".machine-guard"
CPU_AFTER = 5  # seconds over the CPU limit before acting
CPU_ESCALATE = 5  # further seconds still over before throttling
CALM_SECS = 10  # seconds well under the limit before a throttled job is released
MIN_SHARE = 5.0  # an agent command must use at least this % of the machine's CPU to be blamed
ALERT_EVERY = 60  # seconds between repeated alerts about the same thing
CREATE_NO_WINDOW = 0x08000000

ADVICE = {
    "cpu": "Rerun it lighter: fewer workers or threads (guard.py check prints how many fit), and through guard.py run.",
    "ram": "Rerun it lighter: fewer workers, a smaller batch or a smaller input, and through guard.py run.",
    "job_ram": "It passed its memory cap. Rerun it with a smaller batch or input, through guard.py run.",
    "gpu_temp": "The NVIDIA card ran too hot. Rerun with lower GPU load (smaller batch, lower resolution), through "
                "guard.py run, after the card cools.",
}


def base(name):
    n = (name or "").lower()
    return n[:-4] if n.endswith(".exe") else n


def find_scope(pid=None):
    """The agent's process: first ancestor that is not a shell or a Python launcher."""
    p = psutil.Process(pid) if pid else psutil.Process()
    try:
        for a in p.parents():
            if base(a.name()) not in LAUNCHERS:
                return a
    except psutil.Error:
        pass
    return None


def paths(scope_pid):
    STATE_DIR.mkdir(exist_ok=True)
    stem = STATE_DIR / f"sentinel-{scope_pid}"
    return {k: stem.with_suffix(s) for k, s in
            (("events", ".jsonl"), ("pid", ".pid"), ("stop", ".stop"), ("read", ".read"))}


def short_cmd(p):
    try:
        cmd = " ".join(p.cmdline())
    except psutil.Error:
        cmd = ""
    cmd = cmd or p.name()
    return cmd if len(cmd) <= 200 else cmd[:80] + " ... " + cmd[-115:]  # keep the end: the script name is there


class Scan:
    """One pass over the process table: which agent commands exist, and which processes belong to each."""

    def __init__(self, scope, exclude, snapshot=True):
        self.scope, self.exclude = scope, exclude
        self.skip = {}  # pid -> True if this process and everything under it must be left alone (cached)
        self.ps_exe = None  # Git Bash's ps.exe, found next to the agent's bash.exe (Windows only)
        # Everything the agent already runs when the sentinel starts (MCP servers, its own helpers) is left alone.
        self.before = {}
        try:
            if not snapshot:
                raise psutil.Error
            for p in scope.children(recursive=True):
                try:
                    if base(p.name()) not in SHELLS:  # a shell may be the agent's next command starting up
                        self.before[p.pid] = p.create_time()
                except psutil.Error:
                    pass
        except psutil.Error:
            pass

    def _leave_alone(self, p):
        if p.pid not in self.skip:
            name = base(p.info["name"])
            try:
                argv = [a.lower() for a in p.cmdline()]
                old = p.pid in self.before and p.create_time() == self.before[p.pid]
            except psutil.Error:
                argv, old = [], False
            # A shell's command line is free text (it may merely mention guard.py or mcp), so these two marks
            # count only on real programs: a Python running guard.py, or a server whose arguments name MCP.
            guard = name not in SHELLS and any(a.replace("\\", "/").endswith("guard.py") for a in argv)
            mcp = name not in SHELLS and any(m in a for a in argv for m in MCP_MARKS)
            self.skip[p.pid] = old or guard or mcp or name in NEVER
        return self.skip[p.pid]

    def jobs(self):
        """{job root pid: [Process, ...]} for every command the agent started through a shell."""
        procs, kids = {}, {}
        for p in psutil.process_iter(["ppid", "name"]):
            procs[p.pid] = p
            kids.setdefault(p.info["ppid"], []).append(p.pid)
        if os.name == "nt":
            if self.ps_exe is None:
                for c in kids.get(self.scope.pid, []):
                    if c in procs and base(procs[c].info["name"]) == "bash":
                        try:
                            here = Path(procs[c].exe()).parent
                        except psutil.Error:
                            continue
                        # Git for Windows: binash.exe is a launcher; the MSYS tools live in usrin
                        for exe in (here / "ps.exe", here.parent / "usr" / "bin" / "ps.exe"):
                            if exe.is_file():
                                self.ps_exe = str(exe)
                                break
                        if self.ps_exe:
                            break
            if self.ps_exe:
                for parent, child in msys_links(self.ps_exe):
                    if child in procs and procs[child].info["ppid"] != parent:
                        kids.setdefault(parent, []).append(child)
        out, visited = {}, set()
        # (pid, inside a shell?, job root pid)
        # Every child the agent starts counts: a shell is followed down to its commands, and a program the agent
        # started directly is a command itself (a shell given one command may also turn into that command).
        stack = [(c, True, None) for c in kids.get(self.scope.pid, []) if c in procs]
        while stack:
            pid, in_shell, root = stack.pop()
            if pid in visited:
                continue
            visited.add(pid)
            p = procs.get(pid)
            if p is None or pid in self.exclude or self._leave_alone(p):
                continue  # left alone, with everything under it
            shell = base(p.info["name"]) in SHELLS
            if in_shell and root is None and not shell:
                root = pid
            if root is not None:
                out.setdefault(root, []).append(p)
            for c in kids.get(pid, []):
                stack.append((c, in_shell or (shell and pid != self.scope.pid), root))
        return out


def msys_links(ps_exe):
    """(parent windows pid, child windows pid) pairs from Git Bash's own process table.

    Git Bash (MSYS) emulates fork/exec on Windows: when a pipeline or a tool like `timeout` starts a program, the
    Windows process in between exits within milliseconds, so the Windows parent chain back to the agent is broken.
    MSYS keeps its own table where the chain is intact; `ps -l` prints it with each process's Windows pid.
    """
    try:
        r = subprocess.run([ps_exe, "-l"], capture_output=True, text=True, timeout=5,
                           creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = {}
    for line in r.stdout.splitlines()[1:]:
        parts = line.split()
        if parts and not parts[0].isdigit():
            parts = parts[1:]  # a status letter may come first
        if len(parts) < 4 or not all(x.isdigit() for x in parts[:4]):
            continue
        rows[int(parts[0])] = (int(parts[1]), int(parts[3]))
    return [(rows[pp][1], win) for pid, (pp, win) in rows.items() if pp in rows]


def group_cpu(procs, ncpu):
    total = 0.0
    for p in procs:
        try:
            total += p.cpu_percent(None)
        except psutil.Error:
            pass
    return total / ncpu


def group_rss(procs):
    total = 0
    for p in procs:
        try:
            total += p.memory_info().rss
        except psutil.Error:
            pass
    return total / 1024 ** 3


def each(procs, method, *args):
    for p in procs:
        try:
            getattr(p, method)(*args)
        except psutil.Error:
            pass


def stop_group(procs):
    each(procs, "resume")
    each(procs, "kill")
    psutil.wait_procs(procs, timeout=10)


def lower_group(procs, cores):
    low = psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10
    for p in procs:
        try:
            p.nice(low)
            if cores:
                p.cpu_affinity(cores)
        except (psutil.Error, AttributeError, ValueError):
            pass


def gpu_pids(smi):
    if not smi:
        return set()
    flags = CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        r = subprocess.run([smi, "--query-compute-apps=pid", "--format=csv,noheader,nounits"], capture_output=True,
                           text=True, timeout=5, creationflags=flags)
        return {int(x) for x in r.stdout.split() if x.strip().isdigit()}
    except (OSError, subprocess.SubprocessError, ValueError):
        return set()


class Sentinel:
    def __init__(self, lim, scope, files, say, job_cores, next_duty, sampler):
        self.lim, self.scope, self.files, self.say = lim, scope, files, say
        self.job_cores, self.next_duty, self.sm = job_cores, next_duty, sampler
        me = psutil.Process()
        self.exclude = {me.pid} | {a.pid for a in me.parents()}
        self.scan = Scan(scope, self.exclude)
        self.ncpu = psutil.cpu_count() or 1
        self.over = dict.fromkeys(("cpu", "ram", "job_ram", "gpu_temp"), 0)
        self.calm = 0
        self.slowed = {}  # job root pid -> {"level": 1|2, "name", "cmd"}
        self.duty = 1.0
        self.alerted = {}

    def log(self, action, reason, job=None, s=None, note=""):
        ev = {"t": datetime.now().isoformat(timespec="seconds"), "action": action, "reason": reason,
              "job": job, "machine": None if s is None else {
                  "cpu": round(s["cpu"]), "ram": round(s["ram"]),
                  "nv_temp": (s.get("nv") or {}).get("temp")}, "note": note,
              "advice": ADVICE.get(reason, "") if action in ("stopped", "throttled", "slowed") else ""}
        with open(self.files["events"], "a", encoding="utf-8") as f:
            f.write(json.dumps(ev) + "\n")
        self.say(f"sentinel: {action} {job['name'] if job else ''} ({reason}) {note}".rstrip())

    def describe(self, root, procs):
        p = next((q for q in procs if q.pid == root), procs[0])
        try:
            name = p.name()
        except psutil.Error:
            name = "?"
        return {"pid": root, "name": name, "cmd": short_cmd(p), "processes": len(procs)}

    def tick(self, s):
        lim = self.lim
        jobs = self.scan.jobs()
        cpu_of = {r: group_cpu(ps, self.ncpu) for r, ps in jobs.items()}
        nv = s.get("nv") or {}

        # memory and heat first: these are the ones that crash machines
        checks = {"ram": s["ram"] > lim["ram"],
                  "gpu_temp": bool(lim["gpu_temp"]) and (nv.get("temp") or 0) > lim["gpu_temp"]}
        for k, bad in checks.items():
            self.over[k] = self.over[k] + 1 if bad else 0
        rss_of = {r: group_rss(ps) for r, ps in jobs.items()} if jobs else {}
        if lim["job_ram"]:
            for r, gb in rss_of.items():
                if gb > lim["job_ram"]:
                    self._stop(r, jobs[r], "job_ram", s, f"{gb:.1f} GB > {lim['job_ram']} GB cap")
                    return
        if jobs and (self.over["ram"] >= 3 or s["ram"] > lim["ram"] + 3):
            r = max(rss_of, key=rss_of.get)
            self._stop(r, jobs[r], "ram", s, f"RAM {s['ram']:.0f}% > {lim['ram']:.0f}%; it held {rss_of[r]:.1f} GB")
            self.over["ram"] = 0
            return
        if self.over["ram"] >= 3 and not jobs:
            self._alert("ram", s, f"RAM {s['ram']:.0f}% > {lim['ram']:.0f}%, but no agent command is running")
        if self.over["gpu_temp"] >= 3:
            on_gpu = gpu_pids(self.sm.smi)
            hit = [r for r, ps in jobs.items() if any(p.pid in on_gpu for p in ps)]
            if hit:
                self._stop(hit[0], jobs[hit[0]], "gpu_temp", s, f"NVIDIA {nv.get('temp'):.0f} C")
                self.over["gpu_temp"] = 0
                return
            self._alert("gpu_temp", s, f"NVIDIA {nv.get('temp'):.0f} C, no agent command found on the GPU")

        # CPU: slow down, never stop
        if lim["cpu"] >= 100:
            return
        cpu_bad = s["cpu"] > lim["cpu"]
        self.over["cpu"] = self.over["cpu"] + 1 if cpu_bad else 0
        self.calm = self.calm + 1 if s["cpu"] < lim["cpu"] - 10 else 0
        busy = [r for r in jobs if cpu_of.get(r, 0) >= MIN_SHARE]
        if self.over["cpu"] >= CPU_AFTER and busy:
            top = max(busy, key=lambda r: cpu_of[r])
            state = self.slowed.get(top)
            if state is None:
                cores, _ = self.job_cores(self.lim)
                lower_group(jobs[top], cores)
                job = self.describe(top, jobs[top])
                self.slowed[top] = {"level": 1, "job": job, "since": self.over["cpu"]}
                where = f"pinned to {len(cores)} cores" if cores else "no core pinning on this OS"
                self.log("slowed", "cpu", job, s, f"CPU {s['cpu']:.0f}% > {lim['cpu']:.0f}%; it used "
                         f"{cpu_of[top]:.0f}%; low priority, {where}")
            elif state["level"] == 1 and self.over["cpu"] - state["since"] >= CPU_ESCALATE:
                state["level"] = 2
                self.log("throttled", "cpu", state["job"], s, f"CPU still {s['cpu']:.0f}%; pausing it part of "
                         "every second")
        if self.slowed:  # processes a slowed job started since then get the same treatment
            cores, _ = self.job_cores(self.lim)
            for r in self.slowed:
                if r in jobs:
                    lower_group(jobs[r], cores)
        throttled = [r for r, st in self.slowed.items() if st["level"] == 2 and r in jobs]
        if throttled:
            self.duty = self.next_duty(self.duty, s["cpu"], lim["cpu"], 99 if cpu_bad else 0)
            if self.duty >= 1.0 and self.calm >= CALM_SECS:
                for r in throttled:
                    self.slowed[r]["level"] = 1
                    self.log("released", "cpu", self.slowed[r]["job"], s, "load is back under the limit; it keeps "
                             "low priority")
        else:
            self.duty = 1.0
        for r in [r for r in self.slowed if r not in jobs]:
            del self.slowed[r]  # finished
        return [p for r in throttled for p in jobs[r]] if self.duty < 1.0 else []

    def _stop(self, root, procs, reason, s, note):
        job = self.describe(root, procs)
        stop_group(procs)
        self.slowed.pop(root, None)
        self.log("stopped", reason, job, s, note)

    def _alert(self, reason, s, note):
        now = time.monotonic()
        if now - self.alerted.get(reason, -ALERT_EVERY) >= ALERT_EVERY:
            self.alerted[reason] = now
            self.log("alert", reason, None, s, note)

    def run(self, duration=None):
        t0 = time.monotonic()
        paused = []
        try:
            while True:
                if self.files["stop"].exists() or not self.scope.is_running():
                    break
                if duration and time.monotonic() - t0 >= duration:
                    break
                if paused and self.duty < 1.0:
                    time.sleep(self.duty)
                    each(paused, "suspend")
                    time.sleep(1.0 - self.duty)
                    each(paused, "resume")
                else:
                    time.sleep(1.0)
                paused = self.tick(self.sm.sample()) or []
        except KeyboardInterrupt:
            pass
        finally:
            each(paused, "resume")  # never leave a job paused


def read_inbox(files, show_all=False, as_json=False):
    if not files["events"].exists():
        return []
    start = 0
    if not show_all and files["read"].exists():
        try:
            start = int(files["read"].read_text().strip() or 0)
        except ValueError:
            start = 0
    with open(files["events"], encoding="utf-8") as f:
        f.seek(start)
        data = f.read()
        end = f.tell()
    if not show_all:
        files["read"].write_text(str(end))
    return [json.loads(line) for line in data.splitlines() if line.strip()]
