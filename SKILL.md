---
name: machine-guard
description: Run heavy jobs inside CPU, RAM and GPU limits so they cannot freeze, overheat or crash the user's computer. Use before starting anything that can load the whole machine - builds (gradle, cargo, webpack, flutter, docker build), full test suites, ML training or inference, video renders and ffmpeg encodes, many headless browsers, data processing, large installs. Also start its sentinel at the beginning of any session that will build, test or render, and use it whenever the user says their laptop froze, crashed, blue-screened, overheated or got slow during agent work, or asks to keep CPU, RAM or GPU under a limit.
---

# Machine Guard

Agents start jobs sized for a server: `make -j$(nproc)`, a test runner with one worker per core, a render that
fills the GPU, a script that leaks memory. On a laptop that means a frozen desktop, a fan at full speed, an
out-of-memory crash or a blue screen, and the agent never notices, because from inside the job everything looked fine.

This skill gives the agent one command that runs any job inside limits, stops it before the machine falls over,
and reports the peak of every part afterwards.

Nothing is fixed to one machine. Core counts, worker counts and free RAM are read from the computer it runs on,
and every limit can be raised or lowered. The defaults, **CPU 65 %, RAM 80 %, NVIDIA GPU 85 C**, are a cautious
starting point for a laptop; a desktop or workstation owner may well want them higher (see "Limits").

## Rules

0. **Start the sentinel once per session**, in the background, before any heavy work:
   `python <skill>/scripts/guard.py sentinel`. It catches heavy commands that were run without `guard.py run`.
   After a heavy, slow or failed command, run `python <skill>/scripts/guard.py inbox` and act on it (see "Sentinel").
1. **Check before a heavy job.** Run `check`. If it says WAIT, tell the user why and do not start.
2. **Size the job to the machine.** Use the worker count `check` prints for `-j`, `--workers`, `--jobs`,
   `--max-workers`, `-n` (pytest-xdist), `--parallel`, thread pools and batch sizes. Never "one per core".
3. **Run every heavy command through `run`.** Wrap the real command, nothing else changes:
   `python <skill>/scripts/guard.py run -- npm run build`
4. **Exit code 75 means the guard stopped the job.** Read the `[guard] next:` line, make the job lighter (half the
   workers, a smaller batch, lower resolution, close what is not needed), then run it again through the guard.
   Never rerun the same command unchanged, and never raise a limit by yourself to get past it.
5. **Report the peaks.** After a heavy job, tell the user the `[guard] peaks:` line in one sentence.
6. **Spread the load.** If the guard warns that one part sits at 95 % while others are idle, move work to the idle
   part when the tool allows it (for example `h264_nvenc` instead of `libx264` in ffmpeg when the NVIDIA card is idle).

`<skill>` is this skill's folder, for example `~/.claude/skills/machine-guard`.

## Commands

```bash
python <skill>/scripts/guard.py check            # load now, limits, how many workers fit, OK or WAIT
python <skill>/scripts/guard.py check --json     # the same for scripts
python <skill>/scripts/guard.py run -- <command> [args...]
python <skill>/scripts/guard.py watch            # one line every 2 s until Ctrl+C (--count N to stop)
python <skill>/scripts/guard.py config --cpu 60 --ram 75            # save limits for this folder
python <skill>/scripts/guard.py config --ram 70 --global            # save limits for this user
python <skill>/scripts/guard.py sentinel        # in the background: watch for heavy commands run without `run`
python <skill>/scripts/guard.py inbox           # what the sentinel did since the last read
python <skill>/scripts/guard.py sentinel --list # which processes count as this agent's commands
python <skill>/scripts/guard.py sentinel --stop
```

`run` options: `--cpu`, `--ram` (percent of the machine), `--gpu-temp` (C, 0 = off), `--cpu-temp` (C, Linux),
`--job-ram` (GB cap for the job and every process it starts), `--cores N` (pin to N cores, 0 = do not pin),
`--no-throttle`, `--wait S` (seconds to wait for RAM before refusing, default 60), `--label`, `--every N` (status
line every N seconds), `--log file.csv` (one row per second).

Shell syntax is not interpreted. For pipes or `&&`, wrap a shell yourself:
`guard.py run -- bash -c "npm ci && npm run build"` or `guard.py run -- cmd /c "npm ci && npm run build"`.

## What `run` does

- **Before starting:** if RAM is within 5 points of its limit, waits up to `--wait` seconds for it to drop, then
  refuses (exit 75) instead of starting into a full machine.
- **At start:** runs the command at low priority (Windows below-normal, `nice 10` elsewhere) and pinned to part of
  the cores (Windows, Linux), so it cannot take every core. On Windows the process is created suspended and pinned
  before its first instruction. Every process it starts later (compilers, browsers, ffmpeg, workers) inherits both.
- **While it runs**, once a second:
  - CPU still over the limit for 5 s (other load, or macOS, which cannot pin cores): the job is throttled, paused
    and resumed within each second, never below a quarter of the time.
  - RAM over its limit for 3 s, or more than 3 points over it at once: the job and every process it started are
    stopped.
  - NVIDIA card over its temperature limit for 3 s, CPU over `--cpu-temp`, or the job over `--job-ram`: stopped.
  - One part at 95 % for 10 s: one warning to spread the load.
- **At the end:** the peak of every part, then one line `GUARD_RESULT {json}` with `status` (completed, stopped,
  refused, interrupted), `reason`, `advice`, `exit_code`, `seconds`, `throttled_pct` and all peaks.
  The exit code is the command's own, or 75 when the guard stopped or refused it, or 130 after Ctrl+C.

Example from a 12-core laptop (your numbers come from your machine):

```text
[guard] python: started (pid 14032) at low priority, on 6 of 12 cores | limits CPU 65%, RAM 80% (now 47%), NVIDIA 85 C
starting 12 workers, one per core
[guard] python: finished in 22 s with exit code 0
[guard] peaks: CPU 62% | RAM 48% | job memory 0.2 GB | NVIDIA 1% (encoder 0%, 54 C, 0 MB) | Intel GPU 2%
```

## Sentinel

`run` only protects commands that go through it. The sentinel covers the ones that did not: a test command run
directly, a build in a pipeline, a script started by another script.

- **Whose processes:** the agent's own process is found automatically (the first ancestor that is not a shell or a
  Python launcher; `--scope PID` overrides). Only processes the agent starts after the sentinel starts are candidates:
  the commands it runs (through its shell or directly) and everything they start. Never touched: the agent itself, its MCP servers (anything whose
  arguments name MCP), anything already running when the sentinel started, jobs under `guard.py run`, and every
  other program on the machine. `sentinel --list` shows the current candidates.
- **The brake (it acts first, because the agent cannot read anything while a command runs):**
  - CPU over the limit for 5 s: the heaviest agent command gets low priority and is pinned to part of the cores;
    if CPU is still over 5 s later, it is paused and resumed within each second until the machine calms down.
    CPU alone never stops a command.
  - RAM over the limit for 3 s (or 3 points over at once): the agent command holding the most memory is stopped,
    with everything it started. `--job-ram GB`: any agent command over that size is stopped.
  - NVIDIA over `--gpu-temp` for 3 s: the agent command using the GPU (as `nvidia-smi` reports it) is stopped.
- **The decision is yours:** every action goes to an inbox file. Run `guard.py inbox` after a heavy, slow or
  failed command. For each event it prints what was done and a `next:` line. Follow it: rerun the command lighter
  and through `guard.py run`, and tell the user in one sentence what happened.
- It stops by itself when the agent process exits (or after `--duration S`, or on `sentinel --stop`). One sentinel
  per agent; starting a second one just reports the first.
- Windows with Git Bash: pipelines and tools like `timeout` break the Windows parent chain, so the sentinel also
  reads Git Bash's own process table (`ps -l` from Git's `usr/bin`) to keep those commands attributed.

## Limits

Every limit goes both ways: lower it on a small or hot laptop, raise it on a desktop or a build server.

| Limit | Default | Lower it (careful) | Raise it (more speed) | Off |
|---|---|---|---|---|
| `cpu` | 65 % | `--cpu 50` | `--cpu 90` | `--cpu 100` (every core, no throttling) |
| `ram` | 80 % | `--ram 70` | `--ram 90` | `--ram 100` |
| `gpu_temp` | 85 C | `--gpu-temp 78` | `--gpu-temp 88` | `--gpu-temp 0` |
| `cpu_temp` | off | `--cpu-temp 85` | | default |
| `job_ram` | off | `--job-ram 4` (GB) | | default |
| `cores` | from `cpu` | `--cores 2` | `--cores 16` | `--cores 0` (do not pin) |

Order, later wins: built-in defaults, `~/.machine-guard.json`, `./.machine-guard.json`, command-line flags.
When the user states a limit ("keep RAM under 70 %"), save it with `config` (`--global` if they mean every
project) so every later run uses it. Keys: `cpu`, `ram`, `gpu_temp`, `cpu_temp`, `job_ram`, `cores`, `throttle`,
`wait`.

Cores: unless `--cores` is given, the job gets `cores x cpu limit x 0.8` of this machine's cores, which leaves room
for the desktop and the agent itself. At the default 65 % that is about half: 1 of 2, 2 of 4, 4 of 8, 8 of 16,
33 of 64. At `--cpu 100` the job gets every core. Never assume a core count; `check` prints this machine's.

Raise a limit only when the user asks. If a job is stopped, make it lighter first (rule 4), and if the limit
itself seems too strict for this machine, say so and let the user decide.

## What it can read

| Part | Windows | Linux | macOS |
|---|---|---|---|
| CPU use, RAM use, job memory | yes | yes | yes |
| Pin to cores | yes | yes | no (throttling instead) |
| NVIDIA use, encoder, temperature, memory (`nvidia-smi`) | yes | yes | no NVIDIA cards |
| Intel / AMD GPU use (Task Manager counters) | yes | no | no |
| CPU temperature | no | when the kernel exposes it | no |

A part the machine cannot report shows as `-` and has no limit.

## Requirements

Python 3.10+ and `pip install psutil`. NVIDIA readings need the NVIDIA driver (it includes `nvidia-smi`).

## Security and permissions

- **Runs only the command you give it**, with `subprocess.Popen` and an argument list (no shell).
- **Starts other programs only to read:** `nvidia-smi` (every 2 s, if installed) for the NVIDIA card; on Windows
  the sentinel also runs Git Bash's `ps -l` (if Git Bash is the agent's shell) to read its process table.
- **Changes other processes only within its scope:** `run` pauses, resumes and stops only the job it started and
  that job's processes. The sentinel lowers priority, pins, pauses or stops only commands the agent started (see "Sentinel"), never the agent, its MCP servers or other programs.
- **Windows only:** reads GPU use through Windows system DLLs (`pdh.dll`, `dxgi.dll`) with ctypes
  (`scripts/gpu_windows.py`).
- **Files:** reads `.machine-guard.json` in the current folder and the home folder; writes it only on `config`;
  writes a CSV only when given `--log`; the sentinel keeps its inbox, pid and stop files in `~/.machine-guard/`.
- **No network access, no API keys, no environment variables.**
