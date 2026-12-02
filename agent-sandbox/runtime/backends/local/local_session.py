#!/usr/bin/env python3
"""Run agentrun sessions on this machine, without Slurm (the local backend).

  local_session.py run RUN -- CMD...      interactive: CMD on its own terminal, relayed to ours
  local_session.py detach RUN -- CMD...   batch: CMD in the background, logs in RUN/live/slurm.{out,err};
                                          the conversation is archived when it ends
  local_session.py stop RUN [--wait S]    stop a running session (TERM to its processes, KILL after 30 s)
  local_session.py state RUN              print running / ended / unknown (another machine) / none

`run` stands in for `srun --pty`: the container gets a terminal of its own in a new session, our
terminal is put in raw mode and every byte is passed through (window size changes too), so
Ctrl+C and Ctrl+Z reach the CLI as before. Either way the session is recorded in
RUN/live/local_job.json (host, boot ID, pid and the process start time), which tells a running
session from a finished one even after a crash, and which `stop` uses.

Stopping sends SIGTERM to every process of the session, including those that started sessions of
their own, waits like Slurm's KillWait, then sends SIGKILL to what is left. Standard library only,
Python 3.9+.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import pty
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path

JOB = "live/local_job.json"
KILL_WAIT = 30.0  # seconds between SIGTERM and SIGKILL, as Slurm's KillWait on the test cluster
HERE = Path(__file__).resolve().parent
CORE = HERE.parents[1] / "agentrun"


# ---------------------------------------------------------------------------
# Who is running: the job record and the processes behind it
# ---------------------------------------------------------------------------

def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def start_ticks(pid: int) -> str:
    """The process start time in clock ticks since boot (stat field 22); "" when it is gone."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return ""
    return text.rsplit(")", 1)[1].split()[19]


def write_job(run: Path, pid: int, kind: str) -> dict:
    record = {"version": 1, "backend": "local", "kind": kind, "host": socket.gethostname(), "boot_id": boot_id(),
              "pid": pid, "start": start_ticks(pid), "started_at": time.time()}
    safe_files().write(run / JOB, json.dumps(record) + "\n", run)
    return record


def read_job(run: Path) -> dict | None:
    # live/ is writable from the container: never through a link, a fifo or a file without end.
    try:
        value = json.loads(safe_files().read_text(Path(run) / JOB, Path(run), limit=65536))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and isinstance(value.get("pid"), int) else None


def state(run: Path) -> str:
    """running, ended, unknown (recorded on another machine or before a reboot it cannot check) or none."""
    record = read_job(run)
    if record is None:
        return "none"
    if record.get("ended_at"):
        return "ended"
    if record.get("host") != socket.gethostname():
        return "unknown"
    if record.get("boot_id") and record["boot_id"] != boot_id():
        return "ended"  # the machine restarted since
    pid = record["pid"]
    return "running" if start_ticks(pid) and start_ticks(pid) == record.get("start") else "ended"


def mark_ended(run: Path, code: int) -> None:
    record = read_job(run) or {}
    record.update(ended_at=time.time(), exit_code=code)
    try:
        safe_files().write(run / JOB, json.dumps(record) + "\n", run)
    except (OSError, ValueError):
        pass


def safe_files():
    """runtime/agentrun/safe_files.py: writes in the run folder that never follow the agent's links."""
    if str(CORE) not in sys.path:
        sys.path.insert(0, str(CORE))
    import safe_files as module
    return module


def run_log(run: Path, name: str):
    """A file object appending to live/NAME, or DEVNULL when the agent left a link, a folder or
    a fifo there (opening a fifo for writing would wait for a reader that never comes)."""
    try:
        descriptor = os.open(run / "live" / name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
                             | os.O_NONBLOCK, 0o644)
    except OSError:
        return subprocess.DEVNULL
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        return subprocess.DEVNULL
    return os.fdopen(descriptor, "a")


def children() -> dict:
    found = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            text = Path(f"/proc/{entry}/stat").read_text()
        except OSError:
            continue
        found.setdefault(int(text.rsplit(")", 1)[1].split()[1]), []).append(int(entry))
    return found


def tree(pid: int) -> list:
    """pid and all its descendants, whatever session or group they moved to."""
    table = children()
    result, stack = [], [pid]
    while stack:
        current = stack.pop()
        result.append(current)
        stack.extend(table.get(current, []))
    return result


def signal_tree(pid: int, signum: int) -> int:
    sent = 0
    for member in tree(pid):
        try:
            os.kill(member, signum)
            sent += 1
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
    return sent


def end_tree(pid: int, done, wait: float = KILL_WAIT) -> None:
    """SIGTERM the tree, then SIGKILL whatever is left after `wait` seconds (done() says it ended)."""
    signal_tree(pid, signal.SIGTERM)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if done():
            return
        time.sleep(0.2)
    signal_tree(pid, signal.SIGKILL)


def exit_status(status: int) -> int:
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return 1


def clean_environment() -> dict:
    """The host's Slurm variables would make the session look like a Slurm job (and let a stop cancel it)."""
    return {key: value for key, value in os.environ.items()
            if not key.startswith(("SLURM_", "SRUN_", "SBATCH_", "SALLOC_"))}


# ---------------------------------------------------------------------------
# Interactive: a terminal of its own, relayed
# ---------------------------------------------------------------------------

def window_size(fd: int) -> bytes:
    try:
        return fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8)
    except OSError:
        return struct.pack("HHHH", 24, 80, 0, 0)


def run_interactive(run: Path, command: list) -> int:
    run = run.resolve()
    terminal = 0 if os.isatty(0) else None
    pid, master = pty.fork()
    if pid == 0:  # the child leads a new session whose terminal is the pty
        try:
            os.execvpe(command[0], command, clean_environment())
        except OSError as error:
            os.write(2, f"起動できません: {command[0]}: {error}\n".encode())
            os._exit(127)
    write_job(run, os.getpid(), "interactive")
    if terminal is not None:
        fcntl.ioctl(master, termios.TIOCSWINSZ, window_size(terminal))
    saved = termios.tcgetattr(terminal) if terminal is not None else None
    requested = []

    def stop(signum, _frame):
        requested.append(signum)

    def resize(_signum, _frame):
        if terminal is not None:
            try:
                fcntl.ioctl(master, termios.TIOCSWINSZ, window_size(terminal))
            except OSError:
                pass

    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, stop)
    signal.signal(signal.SIGWINCH, resize)
    status = None
    try:
        if terminal is not None:
            tty.setraw(terminal)
        sources = [master] + ([terminal] if terminal is not None else [])
        stopping_since = None
        while True:
            if requested and stopping_since is None:
                stopping_since = time.monotonic()
                signal_tree(pid, signal.SIGTERM)
            if stopping_since is not None and time.monotonic() - stopping_since > KILL_WAIT:
                signal_tree(pid, signal.SIGKILL)
                stopping_since = float("inf")
            try:
                ready, _, _ = select.select(sources, [], [], 0.2)
            except InterruptedError:
                continue
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    data = b""
                if not data:
                    break
                os.write(1, data)
            if terminal is not None and terminal in ready:
                data = os.read(terminal, 65536)
                if not data:
                    sources.remove(terminal)
                else:
                    os.write(master, data)
        _, status = os.waitpid(pid, 0)
    finally:
        if saved is not None:
            termios.tcsetattr(terminal, termios.TCSADRAIN, saved)
        try:
            os.close(master)
        except OSError:
            pass
        if status is None:  # leaving on an error: do not leave the session behind
            end_tree(pid, lambda: not start_ticks(pid), 5)
            try:
                _, status = os.waitpid(pid, 0)
            except ChildProcessError:
                status = 1 << 8
    code = exit_status(status)
    if requested and code == 0:
        code = 128 + requested[0]
    mark_ended(run, code)
    return code


# ---------------------------------------------------------------------------
# Batch: in the background, then archived
# ---------------------------------------------------------------------------

def final_run(run: Path) -> Path:
    """The batch wrapper renames RUN to RUN_<title> at the end."""
    if run.is_dir():
        return run
    matches = sorted(p for p in run.parent.glob(run.name + "_*") if p.is_dir())
    return matches[-1] if matches else run


def collector_record(run: Path, update: dict) -> None:
    """The same control file the Slurm collector keeps (history/jobs/*.json), for run lists."""
    if str(CORE) not in sys.path:
        sys.path.insert(0, str(CORE))
    try:
        import history
        import sessions
        run_id = sessions.manifest(run)["run_id"]
        path = history.control_path(run.parent, run_id)
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            record = {"run_id": run_id, "job_ref": "", "origin_host": socket.gethostname(),
                      "submitted_at": time.time(), "backend": "local"}
        record.update(update)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(record) + "\n")
        os.replace(temporary, path)
    except Exception:  # noqa: BLE001 - a list entry is a convenience, never a reason to fail
        pass


def detach(run: Path, command: list) -> int:
    """Start the batch run in the background and return at once (the child records itself)."""
    run = run.resolve()
    read, write = os.pipe()
    pid = os.fork()
    if pid:
        os.close(write)
        reply = os.read(read, 64)
        os.close(read)
        os.waitpid(pid, 0)
        if not reply:
            print("バッチ実行を開始できませんでした", file=sys.stderr)
            return 1
        print(f"このマシンでバッチ実行を始めました（pid {int(reply)}）。ログ: {run / 'live/slurm.out'}")
        return 0
    os.close(read)
    os.setsid()
    if os.fork():
        os._exit(0)
    # The runner itself: no terminal, logs in the run.
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    out = os.open(run / "live/slurm.out", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    err = os.open(run / "live/slurm.err", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(out, 1)
    os.dup2(err, 2)
    write_job(run, os.getpid(), "batch")
    collector_record(run, {"job_ref": f"local:{os.getpid()}", "status": "running"})
    os.write(write, str(os.getpid()).encode())
    os.close(write)
    os._exit(supervise_batch(run, command))


def supervise_batch(run: Path, command: list) -> int:
    child = subprocess.Popen(command, env=clean_environment(), start_new_session=True)
    requested = []

    def stop(signum, _frame):
        if not requested:
            requested.append(signum)

    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, stop)
    stopping = False
    while True:
        try:
            code = child.wait(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            pass
        if requested and not stopping:
            stopping = True
            # The wrapper's own traps run its cleanup (home, conversation end, status) on TERM.
            end_tree(child.pid, lambda: child.poll() is not None)
    code = code if code >= 0 else 128 - code
    final = final_run(run)
    if not (final / "live/session_finished.txt").exists():
        finish_for_wrapper(final, code)
    mark_ended(final, code)
    archived = archive(final)
    collector_record(final, {"status": "archived" if archived else "failed", "exit_code": code})
    return code


def finish_for_wrapper(run: Path, code: int) -> None:
    """The wrapper was killed before its own cleanup (it ignored SIGTERM until KILL): do that part here,
    as the Slurm side would find the job ended: no home left, the conversation's end recorded, a status."""
    cleanup = CORE / "process-cleanup.sh"
    files = safe_files()
    try:
        files.prepare_run(run)  # links the agent left at the names written below go first
    except (OSError, ValueError):
        return
    log = run_log(run, "home_cleanup.log")
    try:
        subprocess.run(["timeout", "--kill-after=2s", "15s", "bash", "-c", 'source "$1"; _agentrun_cleanup_home "$2"',
                        "bash", str(cleanup), str(run)], stderr=log, timeout=30)
        subprocess.run([sys.executable, str(CORE / "sessions.py"), "finalize", str(run), "--exit-code", str(code)],
                       stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        if log is not subprocess.DEVNULL:
            log.close()
    status = run / "live/status.json"
    try:
        current = json.loads(files.read_text(status, run, limit=65536))
    except (OSError, ValueError):
        current = {}
    if current.get("status") not in ("success", "failed", "cancelled", "timeout"):
        files.write(status, json.dumps({"status": "cancelled" if code in (137, 143) else "failed",
                                        "exit_code": str(code)}) + "\n", run, mode=0o644)
    files.write(run / "live/exit_code.txt", f"{code}\n", run, mode=0o644)
    files.write(run / "live/session_finished.txt", time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\n", run, mode=0o644)


def archive(run: Path) -> bool:
    """Save the conversation like the Slurm collector does when a batch job ends."""
    stream = run_log(run, "history_export.log")
    try:
        result = subprocess.run([sys.executable, str(CORE / "history.py"), "export", str(run)],
                                stdout=stream, stderr=stream, timeout=600)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        if stream is not subprocess.DEVNULL:
            stream.close()


# ---------------------------------------------------------------------------
# Stop
# ---------------------------------------------------------------------------

def stop(run: Path, wait: float) -> int:
    run = Path(run).resolve()
    current = state(run)
    if current == "none":
        print(f"{run.name} はこのマシン（ローカル版）で起動した run ではありません。", file=sys.stderr)
        return 2
    if current == "unknown":
        print(f"{run.name} は別のマシン（{(read_job(run) or {}).get('host')}）で動いています。そのマシンで止めてください。",
              file=sys.stderr)
        return 2
    if current == "ended":
        print(f"{run.name} は動いていません。")
        return 0
    pid = read_job(run)["pid"]
    # The runner turns SIGTERM into a stop of the whole session (and still saves the conversation).
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and state(run) == "running" and state(final_run(run)) == "running":
        time.sleep(0.5)
    if state(run) == "running":
        print(f"{run.name} を止めるよう伝えました。まだ後片付けをしています（pid {pid}）。")
    else:
        print(f"{run.name} を止めました。")
    return 0


def main(argv: list) -> int:
    if len(argv) >= 4 and argv[0] in ("run", "detach") and argv[2] == "--":
        run = Path(argv[1])
        if not (run / "live").is_dir():
            print(f"run のフォルダではありません: {run}", file=sys.stderr)
            return 2
        return run_interactive(run, argv[3:]) if argv[0] == "run" else detach(run, argv[3:])
    if len(argv) in (2, 4) and argv[0] == "stop":
        wait = float(argv[3]) if len(argv) == 4 and argv[2] == "--wait" else KILL_WAIT + 15
        return stop(Path(argv[1]), wait)
    if len(argv) == 2 and argv[0] == "state":
        print(state(Path(argv[1])))
        return 0
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
