"""Sentinel tests: a fake agent starts one command through a shell and one MCP-like helper directly.

The sentinel must act on the shell command only, and report what it did in the inbox.
Jobs are small: one busy core, a few hundred MB.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
GUARD = str(ROOT / "scripts" / "guard.py")
sys.path.insert(0, str(ROOT / "scripts"))
import sentinel as sn  # noqa: E402

PY = sys.executable

AGENT = r'''
import os, subprocess, sys, time
job, helper_secs = sys.argv[1], float(sys.argv[2])
time.sleep(4)  # let the sentinel start first, as in a real session
helper = subprocess.Popen([sys.executable, "-c", "import time\nend=time.time()+%s\nwhile time.time()<end: pass" % helper_secs,
                           "fake-mcp-server"])
shell = ["cmd", "/c"] if os.name == "nt" else ["sh", "-c"]
cmd = subprocess.list2cmdline([sys.executable, job]) if os.name == "nt" else "'%s' '%s'" % (sys.executable, job)
r = subprocess.run(shell + [cmd])
helper.wait()
print("JOB_EXIT", r.returncode, flush=True)
'''


def run_case(tmp_path, job_code, sentinel_args, helper_secs=12, duration=20):
    job = tmp_path / "job.py"
    job.write_text(job_code)
    agent_py = tmp_path / "agent.py"
    agent_py.write_text(AGENT)
    agent = subprocess.Popen([PY, str(agent_py), str(job), str(helper_secs)], stdout=subprocess.PIPE, text=True)
    files = sn.paths(agent.pid)
    for f in files.values():
        f.unlink(missing_ok=True)
    sent = subprocess.Popen([PY, GUARD, "sentinel", "--scope", str(agent.pid), "--duration", str(duration),
                             *sentinel_args], stdout=subprocess.PIPE, text=True)
    helper_nice = None
    agent_nice = psutil.Process(agent.pid).nice()  # CI runners do not start processes at normal priority
    deadline = time.time() + 60
    while agent.poll() is None and time.time() < deadline:
        for c in psutil.Process(agent.pid).children():
            try:
                if "fake-mcp-server" in " ".join(c.cmdline()):
                    helper_nice = c.nice()
            except psutil.Error:
                pass
        time.sleep(0.5)
    out = agent.communicate(timeout=30)[0]
    sent.wait(timeout=60)
    r = subprocess.run([PY, GUARD, "inbox", "--scope", str(agent.pid), "--json", "--all"], capture_output=True,
                       text=True)
    events = json.loads(r.stdout)["events"] if r.returncode == 0 and r.stdout.strip() else []
    if not events and files["events"].exists():
        events = [json.loads(x) for x in files["events"].read_text().splitlines() if x.strip()]
    for f in files.values():
        f.unlink(missing_ok=True)
    return out, events, (helper_nice, agent_nice)


def test_slows_a_busy_agent_command_but_not_the_agents_helper(tmp_path):
    busy = "import time\nend = time.time() + 14\nwhile time.time() < end: pass\n"
    out, events, helper_nice = run_case(tmp_path, busy, ["--cpu", "1"])
    slowed = [e for e in events if e["action"] == "slowed"]
    assert slowed, events
    assert "job" in slowed[0]["job"]["cmd"]
    assert all("fake-mcp-server" not in ((e.get("job") or {}).get("cmd") or "") for e in events)
    assert helper_nice[0] == helper_nice[1]  # the MCP-like helper keeps the agent's priority
    assert "JOB_EXIT 0" in out  # CPU alone never stops a job


def test_stops_an_agent_command_over_its_memory_cap(tmp_path):
    leak = "import time\nx = []\nfor _ in range(30):\n    x.append(bytearray(20 * 1024 * 1024))\n    time.sleep(0.2)\ntime.sleep(30)\n"
    out, events, _ = run_case(tmp_path, leak, ["--job-ram", "0.2", "--cpu", "100"], helper_secs=1)
    stopped = [e for e in events if e["action"] == "stopped"]
    assert stopped and stopped[0]["reason"] == "job_ram", events
    assert "job" in stopped[0]["job"]["cmd"]
    assert "JOB_EXIT 0" not in out


def test_inbox_returns_only_new_events(tmp_path, monkeypatch):
    monkeypatch.setattr(sn, "STATE_DIR", tmp_path)
    files = sn.paths(424242)
    files["events"].write_text(json.dumps({"t": "x", "action": "slowed", "reason": "cpu"}) + "\n")
    assert len(sn.read_inbox(files)) == 1
    assert sn.read_inbox(files) == []
    with open(files["events"], "a") as f:
        f.write(json.dumps({"t": "y", "action": "stopped", "reason": "ram"}) + "\n")
    assert [e["action"] for e in sn.read_inbox(files)] == ["stopped"]
    assert len(sn.read_inbox(files, show_all=True)) == 2
