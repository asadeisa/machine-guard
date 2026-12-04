# machine-guard

[![tests](https://github.com/asadeisa/machine-guard/actions/workflows/tests.yml/badge.svg)](https://github.com/asadeisa/machine-guard/actions/workflows/tests.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

An agent skill that runs heavy jobs inside CPU, RAM and GPU limits, so an AI coding agent cannot freeze, overheat
or crash the computer it works on.

Agents size jobs for a server: `make -j$(nproc)`, one test worker per core, a render that fills the GPU, a script
that leaks memory. On a laptop that ends in a frozen desktop or a blue screen. This skill was written after exactly
that: a render started by an agent blue-screened a 12-core laptop.

Example from a 12-core laptop:

```text
$ python scripts/guard.py run -- python burn_all_cores.py
[guard] python: started (pid 14032) at low priority, on 6 of 12 cores | limits CPU 65%, RAM 80% (now 47%), NVIDIA 85 C
starting 12 workers, one per core
[guard] python: finished in 22 s with exit code 0
[guard] peaks: CPU 62% | RAM 48% | job memory 0.2 GB | NVIDIA 1% (encoder 0%, 54 C, 0 MB) | Intel GPU 2%

$ python scripts/guard.py run --ram 60 -- python eat_memory.py
[guard] python: STOPPED after 7 s: RAM over 60% by more than 3 points. Stopped 4 process(es).
[guard] next: RAM ran out of headroom. Retry with fewer workers or threads, a smaller batch, or close other programs.
```

## What it does

- **check**: the load of every part now, the limits, how many workers fit, and OK or WAIT.
- **run**: starts the command at low priority, pinned to part of the cores (Windows, Linux); throttles it when CPU
  stays over the limit (and on macOS); stops it and every process it started when RAM, the NVIDIA card's
  temperature, the CPU temperature or the job's own memory passes a limit; prints the peak of every part and a
  `GUARD_RESULT` JSON line. Exit code 75 means "stopped: retry lighter".
- **watch**: one line of load every 2 s.
- **config**: limits saved per folder or per user.
- **sentinel**: runs in the background and catches heavy commands the agent ran *without* the guard: slows them
  when CPU stays over the limit, stops them before RAM runs out, and leaves the agent, its MCP servers and your
  other programs alone. **inbox** tells the agent what happened, so it can rerun the job lighter.

Nothing is tuned to one machine: core counts, worker counts and free RAM are read from the computer it runs on.
The defaults (CPU 65 %, RAM 80 %, NVIDIA 85 C) are a cautious starting point for a laptop, and every limit can be
raised or lowered, per run (`--cpu 90`) or saved once (`guard.py config --cpu 90 --ram 90 --global`); `--cpu 100`
lifts the CPU limit. Works on Windows, Linux and macOS. Reads NVIDIA cards through
`nvidia-smi`, and on Windows also Intel and AMD GPU use from the counters Task Manager shows.

## Install

```bash
pip install psutil
git clone https://github.com/asadeisa/machine-guard ~/.claude/skills/machine-guard
```

Then tell your agent: *"Build the project, but don't let it freeze my laptop."* The agent reads `SKILL.md`, checks
the machine, sizes the build and runs it through the guard.

## Tests

```bash
pip install pytest psutil
pytest -q tests
```

The tests run real guarded jobs (one busy core and a few hundred MB at most), so they are safe on a laptop.

## License

MIT
