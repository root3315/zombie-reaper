# zombie-reaper

Automatically clean up zombie processes before they pile up.

## What is this

A small utility that scans for zombie (defunct) processes and reaps them by
sending `SIGCHLD` to their parent processes. Can run as a one-shot cleanup
or stick around as a daemon that checks periodically.

## Why

Zombie processes don't consume resources, but they do hold entries in the
process table. If a buggy parent process keeps forking children without
calling `wait()`, you end up with a growing pile of zombies. This script
handles that so you don't have to.

## Quick start

```bash
# Install deps
pip install -r requirements.txt

# One-shot cleanup
python zombie_reaper.py --once

# Run as a daemon, checking every 10 seconds
python zombie_reaper.py --daemon

# Stop the daemon
python zombie_reaper.py --stop

# Verbose mode
python zombie_reaper.py --once --verbose
```

## How it works

1. Iterates over the process table using `psutil`
2. Identifies processes with `STATUS_ZOMBIE`
3. For each zombie, sends `SIGCHLD` to its parent process
4. Checks if the zombie was successfully reaped
5. If the parent is already dead, the zombie should get reparented to init (PID 1) which handles cleanup automatically

The daemon mode writes a PID file to `/tmp/zombie-reaper.pid` so you can
stop it cleanly later. It handles stale PID files gracefully.

## CLI options

| Flag | Description |
|------|-------------|
| `--once`, `-o` | Run once and exit |
| `--daemon`, `-d` | Run as a persistent daemon |
| `--stop`, `-s` | Stop a running daemon |
| `--interval`, `-i` | Seconds between daemon checks (default: 10) |
| `--verbose`, `-v` | Enable debug-level logging |

## Notes

- You might need root/sudo to reap zombies owned by other users
- If a parent process is fundamentally buggy (never calls `wait()`), this
  is a band-aid, not a cure. Fix the parent process.
- The daemon logs to stdout. Pipe it wherever you want.
