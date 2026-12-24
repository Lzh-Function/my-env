"""Optional resource reservations in a shared agentrun allocation."""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import os
import re
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

CLIENT = Path("/opt/agentrun/resource_client.py")
REPORT_INTERVAL = 5.0


@dataclass(frozen=True)
class Request:
    ram: int | None = None
    gpu: str | None = None
    ram_limit: int | None = None


def add_arguments(parser: argparse.ArgumentParser) -> None:
    memory = parser.add_mutually_exclusive_group()
    memory.add_argument("--ram", metavar="8G", type=ram_bytes, help="確保ジョブ内でピーク RAM を予約（K/M/G/T）")
    memory.add_argument("--ram-limit", metavar="8G", type=ram_bytes,
                        help="RAM を予約し、このコマンドのプロセスグループが上限を超えたら停止（PSS）")
    parser.add_argument("--gpu", metavar="auto|N", type=gpu_choice,
                        help="確保ジョブ内の GPU 1 枚を予約（自動選択またはローカル番号）")


def ram_bytes(value: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,18})([KMGT])", value.upper())
    if match:
        size = int(match[1]) << (10 * ("KMGT".index(match[2]) + 1))
        if size < 2**63:
            return size
    raise argparse.ArgumentTypeError("--ram は正の整数に K/M/G/T を付けて指定します（例 8G）")


def gpu_choice(value: str) -> str:
    if value == "auto" or re.fullmatch(r"0|[1-9][0-9]{0,3}", value):
        return value
    raise argparse.ArgumentTypeError("--gpu は auto または 0 から始まる GPU 番号を指定します")


@contextlib.contextmanager
def client():
    """Only the mounted runtime can provide the client. Older sessions may have none."""
    if os.environ.get("AGENTRUN_SHARED_JOB") != "1" or not CLIENT.is_file():
        yield None
        return
    # Resolve the client's own sibling imports against the read-only mount too.
    original = sys.path[:]
    sys.path.insert(0, str(CLIENT.parent))
    try:
        spec = importlib.util.spec_from_file_location("_procwatch_resource_client", CLIENT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        except (ImportError, OSError, SyntaxError):
            module = None
        yield module
    finally:
        sys.path[:] = original


@contextlib.contextmanager
def reserve(ram: int | None, gpu: str | None):
    """Reserve before changing a log or record. Only the supervisor keeps the lease."""
    with client() as runtime:
        if not callable(getattr(runtime, "reserve", None)):
            if ram is not None or gpu is not None:
                raise ValueError("--ram / --ram-limit / --gpu はリソース予約に対応した agentrun 確保ジョブで使えます。"
                                 "コマンドは起動していません。")
            yield (), {}
            return
        with contextlib.closing(runtime.reserve(ram, gpu)) as lease:
            if lease.note:
                print(lease.note, file=sys.stderr, flush=True)
            yield lease.fds, lease.environment


def _pss(folder: Path) -> tuple[int, int]:
    """One page walk for both the optional PSS limit and the anonymous usage credit."""
    pss, anon = None, 0
    for line in (folder / "smaps_rollup").read_bytes().splitlines():
        if line.startswith(b"Pss:"):
            pss = int(line.split()[1]) * 1024
        elif line.startswith(b"Pss_Anon:"):
            anon = int(line.split()[1]) * 1024
    if pss is None:
        raise ValueError("Pss unavailable")
    # Older kernels lack Pss_Anon. Zero grants no credit for those processes.
    return pss, min(pss, anon)


def _same_namespace() -> bool:
    return int(Path("/proc/self/stat").read_bytes().split()[0]) == os.getpid()


def check_monitor() -> None:
    """Avoid accounting against a /proc mount belonging to another PID namespace."""
    try:
        if _same_namespace() and _pss(Path("/proc/self"))[0] > 0:
            return
    except (OSError, ValueError, IndexError):
        pass
    raise ValueError("--ram-limit には同じ PID 名前空間の /proc と読み取り可能な smaps_rollup が必要です。")


def _member(folder: Path, group: int) -> tuple[int, int]:
    fields = (folder / "stat").read_bytes().rsplit(b")", 1)[1].split()
    if fields[0] == b"Z" or int(fields[2]) != group or int(fields[3]) != group:
        return 0, 0
    return int(fields[19]), int(fields[21])  # start ticks, resident pages


def _usage(group: int, limit: int) -> tuple[int, int]:
    """Use cheap RSS only to skip costly page walks. Never signal based on RSS."""
    if not _same_namespace():
        return 0, 0
    members = []
    pages = 0
    for folder in Path("/proc").iterdir():
        if not folder.name.isdigit():
            continue
        try:
            # Avoid opening any other session's files on a shared /proc mount.
            if os.getpgid(int(folder.name)) != group:
                continue
            ticks, resident = _member(folder, group)
        except (OSError, ValueError, IndexError):
            continue
        if ticks:
            members.append((folder, ticks))
            pages += resident
    if limit and pages * os.sysconf("SC_PAGE_SIZE") < limit * 0.8:
        return 0, 0
    # Count shared pages proportionally, including forked workers only once.
    total = anonymous = 0
    for folder, ticks in members:
        try:
            pss, anon = _pss(folder)
            if _member(folder, group)[0] == ticks:
                total += pss
                anonymous += anon
        except (OSError, ValueError, IndexError):
            continue  # exited, inaccessible or no longer in this job
    return total, anonymous


def _report(fd: int, anonymous: int) -> bool:
    """Send one optional update on a duplicate of the first reservation descriptor."""
    try:
        with socket.fromfd(fd, socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
            # fromfd assumes the supplied type. Check the actual kernel socket.
            if (channel.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET
                    or channel.getsockopt(socket.SOL_SOCKET, socket.SO_DOMAIN) != socket.AF_UNIX):
                return False
            channel.send(b'{"anon":' + str(anonymous).encode("ascii") + b'}',
                         socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)
        return True
    except (BlockingIOError, InterruptedError):
        return True  # skip this sample, never hold up the command
    except (AttributeError, OSError, ValueError):
        return False  # older runtime or disconnected hub


def wait(child: subprocess.Popen, limit: int, report_fd: int | None = None) -> tuple[int, int | None]:
    """An explicit limit applies only to this supervisor's new session and group."""
    next_report = time.monotonic() + REPORT_INTERVAL
    while True:
        timeout = 1 if limit else REPORT_INTERVAL if report_fd is not None else None
        try:
            return child.wait(timeout=timeout), None
        except InterruptedError:
            continue
        except subprocess.TimeoutExpired:
            pass
        group = child.pid
        reporting = report_fd is not None and time.monotonic() >= next_report
        if reporting:
            next_report = time.monotonic() + REPORT_INTERVAL
        try:
            observed, anonymous = _usage(group, 0 if reporting else limit)
            if child.poll() is not None:
                continue
            if reporting and not _report(report_fd, anonymous):
                report_fd = None
            if not limit or observed <= limit:
                continue
            if os.getpgid(group) != group or os.getsid(group) != group:
                continue
            os.killpg(group, signal.SIGTERM)
        except (OSError, ValueError, IndexError):
            continue
        # Keep the leader unreaped until escalation. Even if it exits on TERM,
        # its PID cannot be reused for an unrelated group during this grace.
        time.sleep(1)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, signal.SIGKILL)
        return child.wait(), observed
