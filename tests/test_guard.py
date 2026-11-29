"""End-to-end tests: each one runs scripts/guard.py as a real process, the way an agent does.

Every job here is small (one busy core, a few hundred MB at most), so the suite is safe on a laptop.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
GUARD = str(ROOT / "scripts" / "guard.py")
sys.path.insert(0, str(ROOT / "scripts"))
import guard  # noqa: E402

PY = sys.executable


def run_guard(*args, cwd=None, timeout=90):
    r = subprocess.run([PY, GUARD, *args], capture_output=True, text=True, timeout=timeout, cwd=cwd)
    result = None
    for line in r.stdout.splitlines():
        if line.startswith("GUARD_RESULT "):
            result = json.loads(line[len("GUARD_RESULT "):])
    return r, result


def test_check_json_reports_every_part():
    r, _ = run_guard("check", "--json")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert isinstance(data["ok"], bool)
    assert data["workers"] >= 1
    assert data["ram_headroom_gb"] >= 0
    for key in ("cpu", "ram", "ram_free_gb", "nv", "gpu"):
        assert key in data["sample"]


def test_exit_code_passes_through():
    r, res = run_guard("run", "--", PY, "-c", "import sys; sys.exit(3)")
    assert r.returncode == 3, r.stdout + r.stderr
    assert res["status"] == "completed" and res["exit_code"] == 3


def test_refuses_to_start_when_ram_is_already_over_the_limit():
    r, res = run_guard("run", "--ram", "1", "--wait", "0", "--", PY, "-c", "print('should not run')")
    assert r.returncode == guard.EXIT_STOPPED
    assert "should not run" not in r.stdout
    assert res["status"] == "refused" and res["reason"] == "ram_before_start"


def test_memory_cap_stops_the_whole_tree(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    job = (
        "import subprocess, sys, time\n"
        f"g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open(r'{pid_file}', 'w').write(str(g.pid))\n"
        "chunks = []\n"
        "for _ in range(40):\n"
        "    chunks.append(bytearray(10 * 1024 * 1024))\n"
        "    time.sleep(0.1)\n"
        "time.sleep(120)\n"
    )
    t0 = time.monotonic()
    r, res = run_guard("run", "--job-ram", "0.15", "--", PY, "-c", job)
    assert r.returncode == guard.EXIT_STOPPED, r.stdout + r.stderr
    assert res["status"] == "stopped" and res["reason"] == "job_ram"
    assert time.monotonic() - t0 < 60
    gpid = int(pid_file.read_text())
    assert not psutil.pid_exists(gpid) or psutil.Process(gpid).status() == psutil.STATUS_ZOMBIE


@pytest.mark.skipif(not guard.CAN_PIN, reason="this OS cannot pin processes to cores")
def test_job_and_its_children_are_pinned_and_low_priority():
    probe = (
        "import os, subprocess, sys, psutil\n"
        "def me():\n"
        "    p = psutil.Process()\n"
        "    low = p.nice() == psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == 'nt' else p.nice() >= 10\n"
        "    return f'{len(p.cpu_affinity())} {low}'\n"
        "print('JOB', me())\n"
        "child = 'import os, psutil; p = psutil.Process(); '"
        " \"low = p.nice() == psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == 'nt' else p.nice() >= 10; \""
        " \"print('CHILD', len(p.cpu_affinity()), low)\"\n"
        "subprocess.run([sys.executable, '-c', child])\n"
    )
    r, res = run_guard("run", "--cores", "1", "--", PY, "-c", probe)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "JOB 1 True" in r.stdout
    assert "CHILD 1 True" in r.stdout
    assert res["job_cores"] == 1


def test_throttles_a_job_that_holds_cpu_over_the_limit():
    busy = "import time\nend = time.time() + 12\nwhile time.time() < end: pass\n"
    r, res = run_guard("run", "--cpu", "1", "--cores", "0", "--", PY, "-c", busy)
    assert r.returncode == 0, r.stdout + r.stderr
    assert res["throttled_pct"] > 0
    assert "throttling the job" in r.stdout


def test_duty_controller():
    assert guard.next_duty(1.0, 90, 65, over_secs=2) == 1.0  # a short spike is ignored
    assert guard.next_duty(1.0, 90, 65, over_secs=guard.THROTTLE_AFTER) == 0.85
    assert guard.next_duty(0.3, 90, 65, over_secs=9) == guard.MIN_DUTY
    assert guard.next_duty(0.5, 40, 65, over_secs=0) == 0.6
    assert guard.next_duty(0.5, 60, 65, over_secs=0) == 0.5  # inside the band: hold


def test_config_file_sets_the_limits(tmp_path):
    r, _ = run_guard("config", "--cpu", "50", "--ram", "75", cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    saved = json.loads((tmp_path / ".machine-guard.json").read_text())
    assert saved == {"cpu": 50.0, "ram": 75.0}
    r, _ = run_guard("check", "--json", cwd=tmp_path)
    data = json.loads(r.stdout)
    assert data["limits"]["cpu"] == 50.0 and data["limits"]["ram"] == 75.0
    r, _ = run_guard("check", "--json", "--cpu", "40", cwd=tmp_path)
    assert json.loads(r.stdout)["limits"]["cpu"] == 40.0  # the command line wins over the file


def test_log_writes_one_row_per_second(tmp_path):
    log = tmp_path / "load.csv"
    r, _ = run_guard("run", "--log", str(log), "--", PY, "-c", "import time; time.sleep(3)")
    assert r.returncode == 0, r.stderr
    rows = log.read_text().strip().splitlines()
    assert rows[0].startswith("t,cpu,ram")
    assert len(rows) >= 3


def test_core_share_follows_the_machine_and_the_limit(monkeypatch):
    for n, want in ((2, 1), (4, 2), (8, 4), (12, 6), (16, 8), (64, 33)):
        monkeypatch.setattr(guard, "allowed_cores", lambda n=n: list(range(n)))
        lim = dict(guard.DEFAULTS)
        cores, total = guard.job_cores(lim)
        if guard.CAN_PIN:
            assert (len(cores), total) == (want, n)
        lim["cpu"] = 100  # no CPU limit: every core, nothing pinned
        assert guard.job_cores(lim) == (None, n)
        lim["cpu"], lim["cores"] = 100, 3  # --cores still wins
        if guard.CAN_PIN:
            assert len(guard.job_cores(lim)[0]) == min(3, n)
