"""Capsule side of one hold's resource service. No Slurm calls or polling by models."""

import errno
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path

import resource_policy as policy
import task_gpu

UNAVAILABLE = ("Shared resource service unavailable. Check agent-resources in a current hold. "
               "No command started and no resource was reserved.")
READ_ERRORS = (OSError, ValueError, TypeError, RecursionError, OverflowError)


def announce():
    """Hint to the hold to refresh its signed members during CLI startup. No paths or credentials."""
    if os.environ.get("AGENTRUN_SHARED_JOB") != "1":
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(.25)
            client.connect(policy.address(os.environ.get("SLURM_JOB_ID")))
            if policy.same_user(client):
                client.send(b'{"op":"refresh"}')
                return client.recv(8) == b"ready"
    except READ_ERRORS:
        pass
    return False


def _record(run, env=None):
    env = os.environ if env is None else env
    if env.get("AGENTRUN_SHARED_JOB") != "1":
        return None
    job, step = env.get("SLURM_JOB_ID", ""), env.get("SLURM_STEP_ID", "")
    if not policy.STEP.fullmatch(job) or not policy.STEP.fullmatch(step):
        return None
    try:
        raw = policy.load(Path(run or env.get("AGENTRUN_DIR", "/runs")), policy.STATE)
        data = policy.public(raw, job, step)
        ticket = raw.get("ticket")
        if data and isinstance(ticket, str) and policy.TICKET.fullmatch(ticket):
            return data, ticket
    except READ_ERRORS:
        pass
    return None


def snapshot(run=None):
    """Only a bounded file read on the hook path."""
    record = _record(run)
    return record[0] if record else None


def _request(record, **message):
    data, ticket = record
    client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        client.settimeout(1)
        client.connect(policy.address(data["job"]))
        if not policy.same_user(client):
            raise ValueError(UNAVAILABLE)
        packet = json.dumps(dict(message, ticket=ticket)).encode()
        if client.send(packet) != len(packet):
            raise ValueError(UNAVAILABLE)
        packet = client.recv(policy.LIMIT + 1)
        if len(packet) > policy.LIMIT:
            raise ValueError(UNAVAILABLE)
        answer = json.loads(packet)
        if not isinstance(answer, dict):
            raise ValueError(UNAVAILABLE)
        return client, answer
    except BaseException:
        client.close()
        raise


def query(run=None, env=None):
    """Refresh memory and reservations on demand. Use a recent sample if busy."""
    record = _record(run, env)
    if not record:
        return None
    data = record[0]
    try:
        client, answer = _request(record, op="status")
        with client:
            if isinstance(answer.get("status"), dict):
                return policy.public(answer["status"], data["job"], data["self"]) or data
    except READ_ERRORS:
        pass
    return data


class Reservation:
    """Only the supervisor inherits these descriptors. Never shutdown duplicated sockets."""

    def __init__(self, *sockets, gpu=None, note=""):
        self.sockets = sockets
        self.fds = tuple(sock.fileno() for sock in sockets)
        self.environment = {"CUDA_VISIBLE_DEVICES": gpu, "NVIDIA_VISIBLE_DEVICES": gpu} if gpu else {}
        self.note = note

    def close(self):
        for sock in self.sockets:
            sock.close()


def track_device(key, run):
    """Report a direct writer's existing local lock. Telemetry cannot block delegation."""
    record = _record(run)
    if record:
        try:
            client, answer = _request(record, op="delegate", gpu=key)
            if answer.get("ok") is True:
                return Reservation(client)
            client.close()
        except READ_ERRORS:
            pass
    return Reservation()


def _devices(gpu):
    if gpu is None:
        return [None]
    count = task_gpu.device_count()
    if not count or (gpu != "auto" and not re.fullmatch(r"0|[1-9][0-9]{0,3}", str(gpu))):
        raise ValueError("No such GPU in this step. No command started.")
    try:
        return task_gpu.candidates(count, None if gpu == "auto" else int(gpu))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("Cannot verify GPU visibility and availability. No command started.") from exc


def _failure(error, free):
    if error == "memory":
        amount = str(free // policy.MIB) if policy.count(free) is not None else "unknown"
        return (f"Shared RAM is under pressure or reserved ({amount} MiB headroom). "
                "Reduce parallelism or report the shortfall. No command started. Nothing queued.")
    if error == "unknown":
        return "Cannot verify available RAM. No command started."
    if error == "capacity":
        return "Too many active reservations. No command started."
    return UNAVAILABLE


def _degraded(data=None):
    """Honor both the last fresh budget and pressure visible inside the capsule."""
    if data and policy.blocked(data):
        raise ValueError(_failure("memory", data["memory_headroom"]))
    try:
        import resource_sampler
        info = resource_sampler.Sampler().memory()
        info.update(policy.capacity(info, (data or {}).get("memory_reserved") or 0))
    except Exception:
        info = {}
    if policy.blocked(info):
        raise ValueError(_failure("memory", info["memory_headroom"]))
    return Reservation(note="Resource service unavailable. Starting without a RAM reservation.")


def reserve(ram=None, gpu=None):
    """Claim memory and a verified GPU together, or release both on every error."""
    if ram is not None and not policy.count(ram):
        raise ValueError("Expected a positive RAM reservation in bytes.")
    explicit = ram is not None or gpu is not None
    record = _record(None)
    monitored = os.environ.get("AGENTRUN_RESOURCE_HOLD") == "1"
    if not record and monitored and announce():
        # Only on a cold launch or stale file, never in the model's hooks.
        for _ in range(policy.INTERVAL * 10 if explicit else 5):
            time.sleep(.1)
            record = _record(None)
            if record:
                break
    if not record:
        if explicit:
            raise ValueError(UNAVAILABLE)
        return _degraded() if monitored else Reservation()
    for key in _devices(gpu):
        device = None
        if key:
            try:
                device = task_gpu.lock_device(key)
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    continue
                raise ValueError("Cannot lock GPU. No command started.") from exc
        try:
            try:
                client, answer = _request(record, op="process", ram=ram, gpu=key)
            except READ_ERRORS as exc:
                if explicit:
                    raise ValueError(UNAVAILABLE) from exc
                return _degraded(record[0])
            if answer.get("ok") is True:
                note = "Shared RAM is low. Keep this job small." if answer.get("pressure") == "low" else ""
                result = Reservation(client, device, gpu=key, note=note) if device else Reservation(client, note=note)
                device = None
                return result
            client.close()
            error = answer.get("error")
            if error == "gpu" and gpu == "auto":
                continue
            if error == "stale" and not explicit:
                return _degraded(record[0])
            if error != "gpu":
                raise ValueError(_failure(error, answer.get("available")))
        finally:
            if device:
                device.close()
    raise ValueError("No idle GPU available for this selection. No command started.")
