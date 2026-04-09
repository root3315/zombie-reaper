#!/usr/bin/env python3
"""
zombie-reaper: Automatically clean up zombie processes before they pile up.

Monitors the system for zombie (defunct) processes and reaps them by
waiting on their parent processes. Can run as a one-shot cleanup or
as a persistent daemon.
"""

import os
import sys
import signal
import time
import argparse
import logging
import psutil
from pathlib import Path
from datetime import datetime

PID_FILE = Path("/tmp/zombie-reaper.pid")
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"

logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
logger = logging.getLogger("zombie-reaper")


def find_zombies():
    """Scan the process table and return a list of zombie processes."""
    zombies = []
    for proc in psutil.process_iter(["pid", "ppid", "status", "name"]):
        try:
            info = proc.info
            if info["status"] == psutil.STATUS_ZOMBIE:
                zombies.append({
                    "pid": info["pid"],
                    "ppid": info["ppid"],
                    "name": info["name"] or "<unknown>",
                })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return zombies


def is_orphaned_zombie(zombie):
    """
    Determine if a zombie is orphaned.

    A zombie is considered orphaned if its parent is dead or if the parent
    is init/systemd (PID 1), meaning the original parent abandoned it.
    """
    ppid = zombie["ppid"]
    pid = zombie["pid"]

    if not psutil.pid_exists(ppid):
        return True

    try:
        parent = psutil.Process(ppid)
        parent_status = parent.status()
        if parent_status == psutil.STATUS_ZOMBIE:
            return True
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return True

    return False


def try_reap_orphaned_zombie(zombie):
    """
    Attempt to clean up an orphaned zombie.

    Strategies (in order):
    1. If parent is dead, the zombie should be reparented to init (PID 1).
       Send SIGCHLD to PID 1 to prompt it to reap.
    2. If the parent is itself a zombie, signal the grandparent.
    3. As a last resort, try to kill the parent if it's still alive but
       unresponsive, forcing reparenting to init.
    """
    pid = zombie["pid"]
    ppid = zombie["ppid"]
    name = zombie["name"]

    if not psutil.pid_exists(ppid):
        logger.info(
            "Parent %d of zombie %d (%s) is dead, reparenting to init expected",
            ppid, pid, name,
        )
        try:
            os.kill(1, signal.SIGCHLD)
            time.sleep(0.2)
            if not psutil.pid_exists(pid):
                logger.info("Orphaned zombie %d (%s) cleaned up via init", pid, name)
                return True
        except (ProcessLookupError, PermissionError, OSError) as exc:
            logger.warning("Could not signal init: %s", exc)

        if not psutil.pid_exists(pid):
            return True

        logger.warning(
            "Orphaned zombie %d (%s) persists after init signal", pid, name,
        )
        return False

    try:
        parent = psutil.Process(ppid)
        if parent.status() == psutil.STATUS_ZOMBIE:
            logger.info(
                "Parent %d of zombie %d (%s) is itself a zombie, "
                "signaling grandparent",
                ppid, pid, name,
            )
            try:
                grandparent = psutil.Process(parent.ppid())
                os.kill(grandparent.pid, signal.SIGCHLD)
                time.sleep(0.2)
                if not psutil.pid_exists(pid):
                    logger.info(
                        "Zombie %d (%s) cleaned up via grandparent %d",
                        pid, name, grandparent.pid,
                    )
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as exc:
                logger.warning("Could not signal grandparent: %s", exc)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass

    logger.warning(
        "Orphaned zombie %d (%s) could not be reaped automatically",
        pid, name,
    )
    return False


def reap_zombies(zombies):
    """
    Attempt to reap zombie processes.

    Zombies can only be cleaned up by signaling their parent to call waitpid(),
    or if the parent is dead, by reparenting to init (PID 1) which reaps them.
    """
    reaped = 0
    failed = 0

    for zombie in zombies:
        pid = zombie["pid"]
        ppid = zombie["ppid"]
        name = zombie["name"]

        logger.info("Found zombie: PID=%d PPID=%d NAME=%s", pid, ppid, name)

        if is_orphaned_zombie(zombie):
            logger.info("Zombie %d (%s) is orphaned, using orphaned cleanup path",
                        pid, name)
            if try_reap_orphaned_zombie(zombie):
                reaped += 1
            else:
                failed += 1
            continue

        parent_alive = psutil.pid_exists(ppid)

        if not parent_alive:
            logger.info(
                "Parent %d of zombie %d (%s) is dead, should be reparented to init",
                ppid, pid, name,
            )
            if try_reap_orphaned_zombie(zombie):
                reaped += 1
            else:
                failed += 1
            continue

        try:
            parent = psutil.Process(ppid)
            parent_name = parent.name()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            parent_name = "<unknown>"

        logger.info(
            "Sending SIGCHLD to parent PID=%d (%s) to reap zombie %d (%s)",
            ppid, parent_name, pid, name,
        )

        try:
            os.kill(ppid, signal.SIGCHLD)
            time.sleep(0.1)

            if not psutil.pid_exists(pid):
                logger.info("Successfully reaped zombie %d (%s)", pid, name)
                reaped += 1
            else:
                try:
                    proc = psutil.Process(pid)
                    if proc.status() != psutil.STATUS_ZOMBIE:
                        logger.info("Zombie %d (%s) is no longer a zombie", pid, name)
                        reaped += 1
                    else:
                        logger.warning(
                            "Zombie %d (%s) still defunct after SIGCHLD to parent, "
                            "trying orphaned path",
                            pid, name,
                        )
                        if try_reap_orphaned_zombie(zombie):
                            reaped += 1
                        else:
                            failed += 1
                except psutil.NoSuchProcess:
                    logger.info("Zombie %d (%s) disappeared after signal", pid, name)
                    reaped += 1
        except ProcessLookupError:
            logger.info("Zombie %d (%s) already gone", pid, name)
            reaped += 1
        except PermissionError:
            logger.error("Permission denied sending signal to parent %d", ppid)
            failed += 1
        except OSError as exc:
            logger.error("Failed to signal parent %d: %s", ppid, exc)
            failed += 1

    return reaped, failed


def run_once(verbose=False):
    """Perform a single scan and cleanup pass."""
    if verbose:
        logger.setLevel(logging.DEBUG)

    logger.info("Starting zombie reaper scan")
    zombies = find_zombies()

    if not zombies:
        logger.info("No zombie processes found")
        return 0, 0

    logger.info("Found %d zombie process(es)", len(zombies))
    reaped, failed = reap_zombies(zombies)

    logger.info("Done: %d reaped, %d failed", reaped, failed)
    return reaped, failed


def run_daemon(interval=5, verbose=False, log_file=None):
    """Run as a persistent daemon, checking periodically."""
    if verbose:
        logger.setLevel(logging.DEBUG)

    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setFormatter(logging.Formatter(LOG_FORMAT))
        logger.addHandler(file_handler)

    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text().strip())
            if psutil.pid_exists(old_pid):
                logger.error(
                    "Daemon already running with PID %d (pid file: %s)",
                    old_pid, PID_FILE,
                )
                sys.exit(1)
            else:
                logger.warning("Stale PID file found, removing")
                PID_FILE.unlink()
        except ValueError:
            PID_FILE.unlink()

    PID_FILE.write_text(str(os.getpid()))
    logger.info("Daemon started with PID %d, checking every %ds", os.getpid(), interval)

    def cleanup(signum=None, frame=None):
        logger.info("Received signal, shutting down")
        if PID_FILE.exists():
            PID_FILE.unlink()
        sys.exit(0)

    signal.signal(signal.SIGTERM, cleanup)
    signal.signal(signal.SIGINT, cleanup)

    try:
        while True:
            reaped, failed = run_once(verbose=False)
            if reaped > 0:
                logger.info("Pass complete: %d reaped, %d failed", reaped, failed)
            time.sleep(interval)
    except KeyboardInterrupt:
        cleanup()
    finally:
        if PID_FILE.exists():
            PID_FILE.unlink()


def stop_daemon():
    """Stop a running daemon instance."""
    if not PID_FILE.exists():
        logger.info("No PID file found, daemon does not appear to be running")
        return

    try:
        pid = int(PID_FILE.read_text().strip())
    except ValueError:
        logger.error("PID file is corrupted")
        PID_FILE.unlink(missing_ok=True)
        return

    if not psutil.pid_exists(pid):
        logger.warning("Daemon PID %d not running, cleaning up stale PID file", pid)
        PID_FILE.unlink(missing_ok=True)
        return

    logger.info("Sending SIGTERM to daemon PID %d", pid)
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not psutil.pid_exists(pid):
                logger.info("Daemon stopped")
                PID_FILE.unlink(missing_ok=True)
                return
            time.sleep(0.25)
        logger.warning("Daemon did not stop gracefully, sending SIGKILL")
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
        PID_FILE.unlink(missing_ok=True)
    except PermissionError:
        logger.error("Permission denied, cannot stop daemon")
        sys.exit(1)
    except ProcessLookupError:
        logger.warning("Process already gone")
        PID_FILE.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(
        description="Automatically clean up zombie processes",
    )
    parser.add_argument(
        "--once", "-o",
        action="store_true",
        help="Run once and exit (default: run as daemon)",
    )
    parser.add_argument(
        "--daemon", "-d",
        action="store_true",
        help="Run as a persistent daemon",
    )
    parser.add_argument(
        "--stop", "-s",
        action="store_true",
        help="Stop a running daemon instance",
    )
    parser.add_argument(
        "--interval", "-i",
        type=int,
        default=10,
        help="Seconds between checks when running as daemon (default: 10)",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose/debug logging",
    )
    parser.add_argument(
        "--log-file", "-l",
        type=str,
        default=None,
        help="Path to log file (daemon mode only)",
    )

    args = parser.parse_args()

    if args.stop:
        stop_daemon()
        return

    if args.once:
        reaped, failed = run_once(verbose=args.verbose)
        if failed > 0:
            sys.exit(1)
        return

    if args.daemon:
        run_daemon(interval=args.interval, verbose=args.verbose, log_file=args.log_file)
        return

    parser.print_help()
    sys.exit(1)


if __name__ == "__main__":
    main()
