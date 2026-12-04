# Changelog

## 1.1.0 - 2026-12-04

- `sentinel`: watches the machine in the background and reins in heavy commands the agent ran without
  `guard.py run` (slows them on CPU, stops them on RAM, memory cap or GPU heat). Only commands the agent started
  through a shell are touched; the agent, its MCP servers and other programs never are.
- `inbox`: tells the agent what the sentinel did, with what to do next.
- Windows: commands behind Git Bash pipes and `timeout` stay attributed (reads Git Bash's own process table).

## 1.0.1 - 2026-11-29

- `--cpu 100` lifts the CPU limit: every core, no throttling.
- SKILL.md and README: limits can be raised as well as lowered; core counts come from each machine.

## 1.0.0 - 2026-11-29

First release.

- `check`: load of every part now, the limits, how many workers fit, OK or WAIT.
- `run`: runs a command at low priority and pinned to part of the cores; throttles it if CPU stays over the
  limit; stops it and every process it started when RAM, NVIDIA temperature, CPU temperature or its own memory
  passes a limit; prints the peaks and a `GUARD_RESULT` JSON line; exit code 75 when stopped.
- `watch`: one line of load every 2 s.
- `config`: limits saved per folder or per user in `.machine-guard.json`.
