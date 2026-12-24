"""Cooperative accounting for one signed hold job, on the compute node.

A slow GPU query must not delay step dispatch, memory admission or release.
The hub never runs session commands, reads logs or sends signals to processes.
"""

import json
import os
import secrets
import selectors
import socket
import threading
import time

import common_util
import hold_entries
import resource_policy as policy
import resource_sampler
import safe_files
import task_gpu


def members(folder, key, job):
    """Only signed, live steps of this allocation. Never follow a link supplied by a run."""
    result = {}
    for run in hold_entries.entries(folder, key):
        try:
            if not common_util.live(run) or run.is_symlink():
                continue
            if safe_files.read_text(run / "live/slurm_job_id.txt", run, 32).strip() != job:
                continue
            step = safe_files.read_text(run / "live/slurm_step_id.txt", run, 32).strip()
            if not policy.STEP.fullmatch(step):
                continue
            manifest = policy.load(run, "session.json", 1024 * 1024)
            agent = manifest.get("agent")
            result[step] = (run, agent if agent in policy.AGENTS else None)
        except (OSError, ValueError, RecursionError):
            continue
    return result


def activity(run):
    try:
        data = policy.load(run, policy.ACTIVITY, 1024)
        if policy.fresh(data.get("at")):
            return {k: policy.count(data.get(k), 10 ** 6) for k in policy.COUNTERS}
    except (OSError, ValueError, RecursionError):
        pass
    return dict.fromkeys(policy.COUNTERS)


class Allocation:
    """All changes to memberships, samples and reservations are serialized by the caller."""

    def __init__(self, job):
        self.job = job
        self.at = 0
        self.sample = {}
        self.tickets = {}
        self.holders = {}
        self.baseline = {}
        self.usage = {}
        self.startup = {}

    def update(self, sample, at, participants):
        self.sample, self.at = sample, at
        old = self.tickets
        self.tickets = {}
        for step, (run, _) in participants.items():
            if step in old and old[step][0] == run:
                self.tickets[step] = old[step]
            else:
                self.tickets[step] = (run, secrets.token_hex(24))

    def owner(self, ticket):
        if isinstance(ticket, str) and policy.TICKET.fullmatch(ticket):
            for step, (_, current) in self.tickets.items():
                if secrets.compare_digest(current, ticket):
                    return step
        return None

    def used(self, step, now):
        if now is not None and "anon_by_step" in now:
            return now["anon_by_step"].get(step)
        return self.sample["steps"].get(step, {}).get("memory_anon")

    def consumed(self, handle, value):
        # A supervisor reports only its own process group's proportional
        # anonymous memory. Its claim is independently bounded again below.
        if (handle in self.holders and self.holders[handle][1] and handle not in self.startup
                and policy.count(value) is not None):
            self.usage[handle] = (time.monotonic(), value)

    def summary(self, now=None):
        # Give unbudgeted starts two sampling intervals to become visible.
        # Their process and optional GPU stay registered after this expires.
        for handle, expiry in list(self.startup.items()):
            if expiry <= time.monotonic():
                step, _, gpu, kind = self.holders[handle]
                self.release(handle)
                self.holders[handle] = (step, 0, gpu, kind)
        ram, measured, devices, processes = {}, {}, {}, {}
        current = time.monotonic()
        for handle, (step, amount, gpu, kind) in self.holders.items():
            ram[step] = ram.get(step, 0) + amount
            if handle in self.usage:
                at, usage = self.usage[handle]
                if current - at <= 3 * policy.INTERVAL:
                    measured[step] = measured.get(step, 0) + min(amount, usage)
            if gpu:
                devices[gpu] = step
            if kind == "process":
                processes[step] = processes.get(step, 0) + 1
        outstanding = 0
        for step, amount in ram.items():
            # Credit only the measured part of each live reservation AND never
            # more than the anonymous growth in the step. Unrelated processes,
            # stale reports and transient launches cannot spend this budget.
            before, used = self.baseline.get(step), self.used(step, now)
            if step in self.baseline and before is None:
                self.baseline[step] = used
            growth = max(0, used - before) if before is not None and used is not None else 0
            outstanding += amount - min(measured.get(step, 0), growth)
        sample = self.sample if now is None else dict(self.sample, **now)
        result = {k: sample.get(k) for k in ("cpu_total", "cpu_cores", "memory_total", "memory_used",
                                            "memory_available", "memory_psi")}
        result.update(version=1, at=self.at, job=self.job, steps={}, gpus=None, **policy.capacity(sample, outstanding))
        for step, row in sample["steps"].items():
            item = {k: row.get(k) for k in ("cpu_cores", "memory_used", "agent", *policy.COUNTERS)}
            item["memory_reserved"] = ram.get(step, 0)
            if step in processes:
                item["processes"] = max(item.get("processes") or 0, processes[step])
            result["steps"][step] = item
        if sample.get("gpus") is not None:
            result["gpus"] = []
            for index, row in enumerate(sample["gpus"]):
                card = {k: row.get(k) for k in ("busy", "utilization", "memory_used", "memory_total", "steps")}
                card.update(index=index, reserved_by=devices.get(row["uuid"]))
                result["gpus"].append(card)
        return result

    def release(self, handle):
        self.usage.pop(handle, None)
        self.startup.pop(handle, None)
        record = self.holders.pop(handle, None)
        if record and record[1]:
            step = record[0]
            if not any(s == step and amount and key not in self.startup
                       for key, (s, amount, _, _) in self.holders.items()):
                self.baseline.pop(step, None)

    def request(self, handle, message, memory):
        step = self.owner(message.get("ticket"))
        if step is None or not policy.fresh(self.at):
            return {"error": "stale"}
        info = self.summary(memory)
        if message.get("op") == "status":
            return {"status": dict(info, self=step)}
        kind = message.get("op")
        amount, gpu = message.get("ram"), message.get("gpu")
        if (kind not in ("process", "delegate") or handle in self.holders
                or (kind == "delegate" and (not gpu or amount is not None))
                or (amount is not None and not policy.count(amount))
                or (gpu is not None and (not isinstance(gpu, str) or not task_gpu.UUID.fullmatch(gpu)))):
            return {"error": "invalid"}
        if len(self.holders) >= 2048:
            return {"error": "capacity"}
        if gpu:
            if any(record[2] == gpu for record in self.holders.values()):
                return {"error": "gpu"}
            # The step rechecks the CUDA mask, live compute owners and local
            # per-UUID lock. The host sample may be several seconds older.
            cards = self.sample.get("gpus")
            if cards is not None and not any(card["uuid"] == gpu for card in cards):
                return {"error": "gpu"}
        if kind != "delegate":
            free = info["memory_headroom"]
            if policy.blocked(info, amount):
                return {"error": "memory", "available": free}
            if free is None and amount:
                return {"error": "unknown"}
            if free is not None and amount is None:
                amount = policy.startup_memory(info)
                self.startup[handle] = time.monotonic() + 2 * policy.INTERVAL
            elif amount and step not in self.baseline:
                self.baseline[step] = self.used(step, memory)
        self.holders[handle] = (step, amount or 0, gpu, kind)
        return {"ok": True, "pressure": info["pressure"]}


class Hub:
    def __init__(self, folder, key, job, sampler=None):
        self.folder, self.key, self.job = folder, key, job
        self.pool = Allocation(job)
        self.sampler = sampler or resource_sampler.Sampler()
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.changed = threading.Event()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            self.listener.bind(policy.address(job))
            self.listener.listen(64)
            self.listener.setblocking(False)
        except BaseException:
            self.listener.close()
            raise

    def start(self):
        for target in (self.serve, self.collect):
            threading.Thread(target=target, daemon=True, name="hold-" + target.__name__).start()
        return self

    def stop(self):
        self.stopped.set()
        self.changed.set()

    def refresh(self):
        active = members(self.folder, self.key, self.job)
        at = time.time()
        sample = self.sampler.sample(active)
        for step, row in sample["steps"].items():
            run, agent = active[step]
            row.update(activity(run), agent=agent)
        with self.lock:
            self.pool.update(sample, at, active)
            summary = self.pool.summary()
            recipients = list(self.pool.tickets.items())
        for step, (run, ticket) in recipients:
            try:
                raw = json.dumps(dict(summary, self=step, ticket=ticket), separators=(",", ":"))
                if len(raw) <= policy.LIMIT:
                    safe_files.write(run / policy.STATE, raw, run, create_dirs=False)
            except (ValueError, OSError):
                continue
        safe_files.write(self.folder / "resources.json", json.dumps(summary), self.folder)

    def collect(self):
        warned = False
        while not self.stopped.is_set():
            started = time.monotonic()
            try:
                self.refresh()
                warned = False
            except Exception as error:  # the hold and its queue must outlive a failed collector
                if not warned:
                    print("hold resource sampling unavailable:", type(error).__name__, flush=True)
                    warned = True
            self.changed.wait(max(0, policy.INTERVAL - (time.monotonic() - started)))
            self.changed.clear()
            # Coalesce bursts of launches and bound the rate of GPU probes.
            self.stopped.wait(max(0, 1 - (time.monotonic() - started)))

    def _close(self, selector, client):
        selector.unregister(client)
        with self.lock:
            self.pool.release(client)
        client.close()

    def _event(self, selector, entry):
        client = entry.fileobj
        if client is self.listener:
            conn, _ = client.accept()
            try:
                if len(selector.get_map()) >= 2112 or not policy.same_user(conn):
                    conn.close()
                    return
                conn.setblocking(False)
                selector.register(conn, selectors.EVENT_READ, time.monotonic() + 2)
            except Exception:
                conn.close()
                raise
            return
        # The connection owns the reservation. A budgeted process supervisor
        # can report anonymous memory, but cannot change the reservation.
        if entry.data is None:
            packet = client.recv(129)
            if not packet:
                self._close(selector, client)
                return
            try:
                message = json.loads(packet) if len(packet) <= 128 else None
                if isinstance(message, dict):
                    with self.lock:
                        self.pool.consumed(client, message.get("anon"))
            except (ValueError, RecursionError):
                pass
            return
        try:
            data = client.recv(1025)
            if len(data) > 1024:
                raise ValueError("Too large")
            message = json.loads(data)
            if not isinstance(message, dict):
                raise ValueError("Invalid request")
            if message == {"op": "refresh"}:
                # Only a nudge. Membership and all destinations come from signed
                # entries on disk, and the reply contains no allocation data.
                self.changed.set()
                client.send(b"ready")
                self._close(selector, client)
                return
            # Recheck RAM on each launch, independent of the slower GPU inventory.
            with self.lock:
                step = self.pool.owner(message.get("ticket"))
                budgets = set(self.pool.baseline)
            if step is None:
                raise ValueError("Unknown session")
            memory = self.sampler.memory(budgets | {step})
            with self.lock:
                answer = self.pool.request(client, message, memory)
            client.send(json.dumps(answer, separators=(",", ":")).encode())
            if answer.get("ok"):
                selector.modify(client, selectors.EVENT_READ, None)
                return
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            pass
        self._close(selector, client)

    def serve(self):
        with selectors.DefaultSelector() as selector, self.listener:
            selector.register(self.listener, selectors.EVENT_READ)
            try:
                while not self.stopped.is_set():
                    # Return finished jobs' reservations before handling new launches.
                    for entry, _ in sorted(selector.select(.25), key=lambda event: event[0].data is not None):
                        try:
                            self._event(selector, entry)
                        except Exception:
                            if entry.fileobj is not self.listener and entry.fileobj.fileno() >= 0:
                                self._close(selector, entry.fileobj)
                    now = time.monotonic()
                    for entry in list(selector.get_map().values()):
                        if entry.data is not None and entry.data < now:
                            self._close(selector, entry.fileobj)
            finally:
                for entry in list(selector.get_map().values()):
                    if entry.fileobj is not self.listener:
                        self._close(selector, entry.fileobj)


def start(folder, key):
    """Old, unsigned hold jobs are never allowed to supply host write targets."""
    job = os.environ.get("SLURM_JOB_ID", "")
    if not key or not policy.STEP.fullmatch(job):
        return None
    try:
        return Hub(folder, key, job).start()
    except Exception as error:
        print("hold resource service unavailable:", type(error).__name__, flush=True)
        return None
