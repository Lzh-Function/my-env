#!/usr/bin/env python3
"""Hold a node with an idle Slurm job, and run agentrun sessions as steps inside it.

`agentrun hold start` submits a job that takes everything the partition's node offers (all
CPUs, all memory, all GPUs) and does nothing but wait. Interactive sessions then join it with
`srun --jobid --overlap`, so closing one session no longer ends the others. Batch runs are
queued in the hold job's folder; the job itself starts each one as a step, so they do not
depend on any process on the login host.

The hold job's folder (its working directory, shared with the compute node like the run
folders) holds hold.sbatch, hold.json, queue/ (batch runs waiting to start), started/ and
hold.out (the job's log). The dispatcher also keeps sessions.json, the sessions on the job a
moment ago: after the job ends, `agentrun hold resume` resumes the interactive ones it cut off
in a new hold job, one tmux window each.

The folder may be seen from inside a session's container (under /workspace), so nothing in it
is taken on trust: every queue/ and members/ entry carries an HMAC made on the login host with
the hold job's own key (~/.agentrun/hold-keys/, given to the dispatcher in its environment),
and the dispatcher starts a queued run only when the entry and the run's scripts check out.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# Core modules (sessions, common_util, ...) live in runtime/agentrun.
CORE = Path(__file__).resolve().parents[2] / "agentrun"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

import common_util  # noqa: E402
import safe_files  # noqa: E402
import sessions  # noqa: E402
from common_util import JOB_ID, live, registered_runs  # noqa: E402

NAME = "agentrun-hold"
FIELDS = ("job", "state", "partition", "cpus", "tres", "limit", "left", "elapsed", "workdir")
ROOT = Path(__file__).resolve().parents[3]


def label(text):
    return " ".join(sessions.safe_text(str(text)).split())


def text(value):
    """Terminal-safe single line that keeps the column spacing (label() would collapse it)."""
    return sessions.safe_text(str(value)).replace("\n", " ")


def query(args, timeout=10):
    # Caller display filters (and sbatch defaults) must not hide or reshape jobs.
    return common_util.query(args, timeout, ("SQUEUE_", "SINFO_", "SBATCH_"))


def gpus_in(text):
    # squeue %b / sinfo %G print gpu:8, gpu:a100:8, gres/gpu:8 or gpu:a100:8(S:0-1); N/A without GPUs.
    return sum(int(n) for n in re.findall(r"gpu(?::[^:,(]+)?:(\d+)", text or ""))


def holders(states="RUNNING,PENDING"):
    """The user's hold jobs, oldest first."""
    if not shutil.which("squeue"):
        return []
    output = query(["squeue", "--noheader", "--user", str(os.getuid()), "--name", NAME, f"--states={states}",
                    "--format=%A|%T|%P|%C|%b|%l|%L|%M|%Z"])
    found = []
    for line in output.splitlines():
        values = [value.strip() for value in line.split("|", len(FIELDS) - 1)]
        if len(values) == len(FIELDS) and JOB_ID.fullmatch(values[0]):
            record = dict(zip(FIELDS, values))
            record["gpus"] = gpus_in(record["tres"])
            found.append(record)
    return sorted(found, key=lambda record: int(record["job"]))


def holder(job):
    for record in holders("RUNNING,PENDING,CONFIGURING,SUSPENDED"):
        if record["job"] == job:
            return record
    return None


def describe(record):
    gpus = f" / GPU {record['gpus']}" if record["gpus"] else ""
    if record["state"] == "RUNNING":
        when = f"経過 {record['elapsed']} / 上限 {record['limit']}（残り {record['left']}）"
    else:
        when = f"割り当て待ち（{record['state']}）/ 上限 {record['limit']}"
    return text(f"job {record['job']}  partition={record['partition']}  CPU {record['cpus']}{gpus}  {when}")


def default_partition():
    for line in query(["sinfo", "--noheader", "--format=%P"]).splitlines():
        if line.strip().endswith("*"):
            return line.strip().rstrip("*")
    return ""


def partition_resources(partition):
    """CPUs, memory (MB), GPUs and time limit of the partition's largest node."""
    args = ["sinfo", "--noheader", "--Node", "--format=%N|%c|%m|%G"]
    if partition:
        args[1:1] = ["--partition", partition]
    best = None
    for line in query(args).splitlines():
        values = [value.strip() for value in line.split("|")]
        if len(values) != 4 or not values[1].isdigit():
            continue
        node = (int(values[1]), int(values[2]) if values[2].isdigit() else 0, gpus_in(values[3]), values[0])
        best = node if best is None or node[:3] > best[:3] else best
    if best is None:
        raise ValueError(f"パーティション {partition or '（既定）'} のノードが見つかりません")
    limit_args = ["sinfo", "--noheader", "--format=%l"] + (["--partition", partition] if partition else [])
    limits = [line.strip() for line in query(limit_args).splitlines() if line.strip()]
    return {"cpus": best[0], "mem": best[1], "gpus": best[2], "node": best[3], "limit": limits[0] if limits else ""}


def hold_base():
    configured = os.environ.get("AGENTRUN_HOLD_DIR")
    # The folder must be visible from the compute node; run folders already are.
    return Path(configured).expanduser() if configured else Path.cwd() / ".agent-runs" / ".hold"


# ---------------------------------------------------------------------------
# Signed entries: the login host's agentrun is the only writer the hold job trusts
# ---------------------------------------------------------------------------

KEY_ENV = "AGENTRUN_HOLD_KEY"  # the hold job's key, in the dispatcher's environment only
ENTRY_LIMIT = 64 * 1024
# What the dispatcher runs outside the container: their contents are signed with the queue entry.
SIGNED_FILES = ("submit.sbatch", "apptainer_exec.sh")
KEY_FORM = re.compile(r"[0-9a-f]{64}")
# submit.sbatch's SHA-256 as the launcher recorded it when it wrote the file (optional; checked by enqueue).
SUBMIT_DIGEST_ENV = "AGENTRUN_SUBMIT_SHA256"
PARTITION_FORM = re.compile(r"[A-Za-z0-9_.,+-]*")
TIME_FORM = re.compile(r"[0-9]+(?:-[0-9]+)?(?::[0-9]+){0,2}|UNLIMITED|infinite|INFINITE")


def private_dir(*names):
    """A folder under ~/.agentrun that only this user can open (and no container sees)."""
    path = Path.home() / ".agentrun"
    for name in names:
        path = path / name
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def digest(folder):
    return hashlib.sha256(os.path.realpath(str(folder)).encode()).hexdigest()[:32]


def key_path(folder):
    return Path.home() / ".agentrun/hold-keys" / f"{digest(folder)}.key"


def make_key(folder):
    key = secrets.token_hex(32)
    directory = private_dir("hold-keys")
    safe_files.write(directory / key_path(folder).name, key + "\n", directory)
    return key


def folder_key(folder):
    """The hold job's key; None for a hold job made before entries were signed."""
    try:
        value = key_path(folder).read_text().strip()
    except OSError:
        return None
    return value if KEY_FORM.fullmatch(value) else None


def mac(key, kind, fields):
    message = json.dumps({"kind": kind, **fields}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hmac.new(bytes.fromhex(key), message.encode(), hashlib.sha256).hexdigest()


def signed_entry(key, kind, run, **fields):
    entry = {"run": str(run), "nonce": secrets.token_hex(16), **fields}
    entry["mac"] = mac(key, kind, entry)
    return entry


def entry_run(entry, key, kind):
    """The run an entry names; ValueError unless it is signed with the key (None: the old, unsigned form)."""
    if not isinstance(entry, dict) or not isinstance(entry.get("run"), str) or not entry["run"].startswith("/"):
        raise ValueError("run のパスがありません")
    if key is not None:
        fields = {name: value for name, value in entry.items() if name != "mac"}
        claimed = entry.get("mac")
        if not isinstance(claimed, str) or not hmac.compare_digest(claimed, mac(key, kind, fields)):
            raise ValueError("ログインノードの agentrun が書いたものではありません（署名が合いません）")
    return Path(entry["run"])


def read_entry(path):
    """A queue, started or members entry (JSON; an old members entry is the run's path as text)."""
    raw = safe_files.read(path, path.parent, ENTRY_LIMIT)
    if len(raw) > ENTRY_LIMIT:
        raise ValueError("大きすぎます")
    text = raw.decode("utf-8")
    try:
        return json.loads(text)
    except ValueError:
        return {"run": text.strip()}


def run_files(run):
    """sha256 of the scripts the dispatcher would run, for those the run has."""
    found = {}
    for name in SIGNED_FILES:
        try:
            found[name] = hashlib.sha256(safe_files.read(run / name, run)).hexdigest()
        except FileNotFoundError:
            continue
    return found


def entry_name(run):
    """queue/ and members/ name: the run's name and its path, so runs of two projects never meet."""
    run = Path(run)
    return f"{run.name}-{hashlib.sha256(str(run).encode()).hexdigest()[:8]}"


def queue_items(folder, run):
    """Where the run's queue entry is: the current name, and the run's bare name of earlier versions."""
    queue = Path(folder) / "queue"
    return [queue / f"{entry_name(run)}.json", queue / f"{Path(run).name}.json"]


def entries(folder, key):
    """The runs that joined (members/) or were started (started/), whose entries check out."""
    found = []
    for sub, kind, pattern in (("members", "member", "*"), ("started", "queue", "*.json")):
        try:
            paths = sorted((Path(folder) / sub).glob(pattern))
        except OSError:
            continue
        for path in paths:
            if path.name.startswith("."):
                continue
            try:
                found.append(entry_run(read_entry(path), key, kind))
            except (OSError, ValueError, UnicodeError):
                continue
    return found


def script(folder, partition, resources, time_limit):
    # hold.json (where resume takes them from) can be edited in the folder: one line each, plain.
    if not PARTITION_FORM.fullmatch(partition or ""):
        raise ValueError(f"パーティション名として使えない文字があります: {label(partition)}")
    if time_limit and not TIME_FORM.fullmatch(time_limit):
        raise ValueError(f"制限時間の形式が正しくありません: {label(time_limit)}")
    lines = ["#!/usr/bin/env bash", f"#SBATCH --job-name={NAME}"]
    if partition:
        lines.append(f"#SBATCH --partition={partition}")
    lines += ["#SBATCH --nodes=1", "#SBATCH --ntasks=1", f"#SBATCH --cpus-per-task={resources['cpus']}",
              "#SBATCH --mem=0", "#SBATCH --exclusive"]
    if resources["gpus"]:
        lines.append(f"#SBATCH --gres=gpu:{resources['gpus']}")
    if time_limit:
        lines.append(f"#SBATCH --time={time_limit}")
    # The log path goes on sbatch's command line: #SBATCH lines cannot hold quotes or spaces.
    lines += ["",
              "# Holds the node and starts queued batch runs as steps; agentrun hold stop ends it.",
              f"exec python3 {sh_quote(str(Path(__file__).resolve()))} dispatch {sh_quote(str(folder))} --signed", ""]
    return "\n".join(lines)


def sh_quote(text):
    return "'" + text.replace("'", "'\\''") + "'"


def known_folders_file():
    return Path.home() / ".agentrun/hold-folders.txt"


def start(partition, time_limit, wait=True, base=None):
    """Submit a hold job; returns its ID once it runs (or at once without wait), "" if waiting stopped."""
    partition = partition or os.environ.get("AGENTRUN_SLURM_PARTITION", "") or default_partition()
    for record in holders():
        if record["partition"] == partition:
            raise ValueError(f"パーティション {partition} には確保ジョブがあります: {describe(record)}"
                             "（agentrun hold status で確認、hold stop で解放できます）")
    resources = partition_resources(partition)
    if not time_limit and resources["limit"] not in ("", "infinite", "UNLIMITED"):
        time_limit = resources["limit"]
    folder = ((base or hold_base()) / datetime.now().strftime("%Y%m%d_%H%M%S")).absolute()
    text_of_script = script(folder, partition, resources, time_limit)
    for sub in ("queue", "started"):
        (folder / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    (folder / "hold.sbatch").write_text(text_of_script)
    # The key reaches the dispatcher through the job's environment (sbatch exports it); the
    # folder only ever holds what it signs.
    env = common_util.slurm_env(("SQUEUE_", "SINFO_", "SBATCH_"))
    env[KEY_ENV] = make_key(folder)
    args = ["sbatch", "--parsable", f"--chdir={folder}", f"--output={folder}/hold.out",
            f"--error={folder}/hold.out", str(folder / "hold.sbatch")]
    try:
        submitted = common_util.slurm_query(args, env=env, timeout=30)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"sbatch に問い合わせできません: {error}") from error
    if submitted.returncode:
        raise RuntimeError(f"sbatch が失敗しました: {submitted.stderr.strip()[:300]}")
    job = submitted.stdout.strip().split(";", 1)[0]
    if not JOB_ID.fullmatch(job):
        raise ValueError("sbatch が想定外の job ID を返しました。squeue で確認してください")
    (folder / "hold.json").write_text(json.dumps({
        "job": job, "partition": partition, "cpus": resources["cpus"], "mem_mb": resources["mem"],
        "gpus": resources["gpus"], "node": resources["node"], "time": time_limit or "（上限なし）",
        "submitted_at": time.time()}, ensure_ascii=False, indent=1) + "\n")
    gpus = f"、GPU {resources['gpus']}" if resources["gpus"] else ""
    print(f"確保ジョブを投入しました: job {job}（partition={partition or '既定'}、CPU {resources['cpus']}、"
          f"メモリ全部{gpus}、制限時間 {time_limit or '上限なし'}）")
    print(f"確保ジョブのフォルダ: {folder}")
    try:  # where `agentrun hold resume` finds it after the job ended, from any directory
        known = known_folders_file()
        known.parent.mkdir(parents=True, exist_ok=True)
        with known.open("a", encoding="utf-8") as handle:
            handle.write(f"{folder.resolve()}\n")
    except OSError:
        pass
    return job if not wait or wait_running(job) else ""


def wait_running(job, timeout=None):
    """Wait until the hold job runs; Ctrl+C stops waiting but leaves the job queued."""
    began, shown = time.monotonic(), ""
    try:
        while True:
            record = holder(job)
            if record is None:
                raise ValueError(f"確保ジョブ {job} が見つかりません（終了したか、取り消されました）")
            if record["state"] == "RUNNING":
                print(f"確保ジョブ {job} が動き始めました。agentrun assist などは、この中で起動します。")
                return True
            if record["state"] != shown:
                print(f"確保ジョブ {job} の割り当てを待っています（{record['state']}）。Ctrl+C で待つのをやめられます"
                      "（ジョブは待ち行列に残ります）", flush=True)
                shown = record["state"]
            if timeout is not None and time.monotonic() - began > timeout:
                return False
            time.sleep(2)
    except KeyboardInterrupt:
        print(f"\n待つのをやめました。確保ジョブ {job} は待ち行列に残っています（agentrun hold status で確認）")
        return False


def print_fields(record):
    for key in ("job", "state", "partition", "cpus", "gpus", "limit", "left", "workdir"):
        print(record[key])


def select(partition="", need_running=True):
    """The hold job a launch should use: exit 0 and its fields, 3 none, 4 several, 5 only waiting ones.

    On a one-node cluster a hold job takes the node whatever the partition, so a single hold
    job is used for every launch; the partition only chooses between several.
    """
    records = holders()
    running = [record for record in records if record["state"] == "RUNNING"]
    usable = running if need_running else records
    if len(usable) > 1 and partition:
        usable = [record for record in usable if record["partition"] == partition] or usable
    if len(usable) == 1:
        print_fields(usable[0])
        return 0
    if len(usable) > 1:
        for record in usable:
            print(describe(record), file=sys.stderr)
        return 4
    if records:
        for record in records:
            print(describe(record), file=sys.stderr)
        return 5
    return 3


def is_holder(job):
    return holder(job) is not None


def enqueue(job, run):
    """Queue a prepared batch run; the hold job starts it as a step."""
    record = holder(job)
    if record is None:
        raise ValueError(f"job {job} は確保ジョブではありません（agentrun hold status で確認できます）")
    folder = Path(record["workdir"])
    queue = folder / "queue"
    if not queue.is_dir():
        raise ValueError(f"確保ジョブ {job} のフォルダが見つかりません: {folder}")
    run = run.resolve()
    key = folder_key(folder)
    if key is None:
        # A hold job from an earlier version: its dispatcher still reads the unsigned form.
        print(f"[WARN] 確保ジョブ {job} は以前の版の agentrun で作られたため、投入に署名できません。"
              "agentrun hold stop で解放し、hold start で作り直すことをおすすめします", file=sys.stderr)
        entry = {"run": str(run), "queued_at": time.time()}
        item = queue / f"{run.name}.json"
    else:
        files = run_files(run)
        # The launcher's own record of submit.sbatch, when it passes one: the text signed here must be
        # the one it wrote, not one changed between preparing and queueing.
        expected = os.environ.get(SUBMIT_DIGEST_ENV, "").strip().lower()
        if expected and files.get("submit.sbatch") != expected:
            raise ValueError(f"{run.name}/submit.sbatch は、準備したあとで書き換えられています（SHA-256 が記録と一致しません）。"
                             "安全のため投入しません")
        entry = signed_entry(key, "queue", run, queued_at=time.time(), files=files)
        item = queue_items(folder, run)[0]
    safe_files.write(item, json.dumps(entry) + "\n", folder)
    safe_files.write(run / "live/hold_job.txt", job + "\n", run, mode=0o644)
    print(f"確保ジョブ {job} に投入しました。空きを待たずに、ジョブの中ですぐ始まります"
          + ("" if record["state"] == "RUNNING" else f"（確保ジョブが動き始めたら始まります: {record['state']}）"))


def now_text():
    return datetime.now().isoformat(timespec="seconds")


def set_aside(item, failed):
    """Move an entry the dispatcher will not start out of queue/ (into failed/, or away)."""
    try:
        failed.mkdir(exist_ok=True, mode=0o700)
        item.replace(failed / item.name)
    except OSError:
        try:
            item.unlink()
        except OSError:
            pass


class Refused(ValueError):
    """An entry the dispatcher will not start. finish: the run is the one the login host signed, and it
    will never start from this entry, so it is marked as ended (not when it already started once)."""

    def __init__(self, message, finish=False):
        super().__init__(message)
        self.finish = finish


def started_before(item, folder, run, nonce):
    """The entry was started already: by this dispatcher (seen), or by one before it (a requeued hold
    job restarts the dispatcher with an empty seen), as started/ and the run's own files show."""
    if any(read(run / name) for name in ("live/slurm_step_id.txt", "live/session_finished.txt")):
        return True
    started = folder / "started"
    try:
        paths = [started / item.name] + sorted(path for path in started.glob("*.json") if path.name != item.name)
    except OSError:
        paths = [started / item.name]
    for path in paths:
        try:
            done = read_entry(path)
        except (OSError, ValueError, UnicodeError):
            continue
        if isinstance(done, dict) and (done.get("nonce") == nonce or done.get("run") == str(run)):
            return True
    return False


def claim(item, folder, key, signed, seen):
    """The run of a queue entry and the signed digest of its submit.sbatch (None: the old, unsigned
    form), the entry moved to started/; None (the entry set aside) when it must not start.

    signed: the hold job was made by a version that signs its entries; only those signed with its
    key start, and only while the run's scripts are the ones signed (never the same entry twice,
    even after the hold job was requeued).
    """
    run = None
    try:
        if signed and key is None:
            raise Refused("署名を確かめる鍵がありません")
        entry = read_entry(item)
        run = entry_run(entry, key, "queue")
        digest_of_submit = None
        if key is not None:
            nonce = entry.get("nonce")
            if not isinstance(nonce, str) or nonce in seen or started_before(item, folder, run, nonce):
                raise Refused("一度始めた投入がもう一度置かれました")
            files = entry.get("files")
            if not isinstance(files, dict) or not isinstance(files.get("submit.sbatch"), str) \
                    or not re.fullmatch(r"[0-9a-f]{64}", files["submit.sbatch"]):
                raise Refused("投入に submit.sbatch の SHA-256 がありません", finish=True)
            if run_files(run) != files:
                raise Refused("submit.sbatch か apptainer_exec.sh が、投入のあとで変わっています", finish=True)
            seen.add(nonce)
            digest_of_submit = files["submit.sbatch"]
        elif not (run / "submit.sbatch").is_file():
            raise Refused(f"run が見つかりません: {run}")
        item.replace(folder / "started" / item.name)
        return run, digest_of_submit
    except Exception as error:  # noqa: BLE001 - one bad entry must never stop the hold job
        print(f"{now_text()} 投入を受け付けませんでした: {label(item.name)}: {label(error)}", flush=True)
        set_aside(item, folder / "failed")
        if isinstance(error, Refused) and error.finish and run is not None:
            # The signature checked out, so this is the user's own run: tell its listings and its
            # history collector that it will not start, instead of leaving it waiting.
            try:
                finish_without_start(run, f"確保ジョブが受け付けませんでした: {error}")
            except (OSError, ValueError) as failure:
                print(f"{now_text()} {label(run.name)} に終了を書けませんでした: {label(failure)}", flush=True)
        return None


def step_command(run, digest_of_submit, cpus):
    """The srun that starts a claimed run. A signed one runs through lib/run_checked.sh, which reads
    submit.sbatch once and runs it only if it is still the signed text (no swap after the check)."""
    command = ["srun", "--overlap", "--nodes=1", "--ntasks=1", f"--cpus-per-task={cpus}",
               f"--job-name=agentrun-{run.name}"[:120],
               f"--output={run}/live/slurm.out", f"--error={run}/live/slurm.err"]
    if digest_of_submit is None:  # a hold job of an earlier version (unsigned entries)
        return command + ["bash", str(run / "submit.sbatch")]
    return command + ["bash", str(ROOT / "runtime/agentrun/lib/run_checked.sh"), digest_of_submit,
                      str(run / "submit.sbatch")]


def dispatch(folder, signed=False):
    """Inside the hold job: start each queued run as a step, until the job ends.

    The dispatcher is the batch script itself: if it ended, the hold job and every session on it
    would end too. So nothing a single entry or a single round does may get out of here.
    """
    queue = folder / "queue"
    children = []
    stopping = False
    seen = set()
    # Out of the environment before any step starts: the runs it starts must not inherit it.
    key = os.environ.pop(KEY_ENV, "").strip() or None
    if key is not None and not KEY_FORM.fullmatch(key):
        key = None
    if key is None and signed:
        key = folder_key(folder)  # a compute node that shares the home folder

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    shown, next_comment = None, 0.0
    cpus = os.environ.get("SLURM_CPUS_PER_TASK") or os.environ.get("SLURM_CPUS_ON_NODE") or "1"
    print(f"{now_text()} 確保ジョブ {os.environ.get('SLURM_JOB_ID', '')} を開始しました"
          f"（{os.environ.get('SLURMD_NODENAME', '')}、CPU {cpus}）", flush=True)
    if signed and key is None:
        print(f"{now_text()} 投入の署名を確かめる鍵が届いていません（{KEY_ENV}）。一括実行の投入は始めません。"
              "対話セッションは使えます", flush=True)
    while not stopping:
        try:
            try:
                items = sorted(queue.glob("*.json"))
            except OSError as error:
                print(f"{now_text()} queue/ を読めませんでした: {error}", flush=True)
                items = []
            for item in items:
                claimed = claim(item, folder, key, signed, seen)
                if claimed is None:
                    continue
                run, digest_of_submit = claimed
                command = step_command(run, digest_of_submit, cpus)
                try:
                    children.append((subprocess.Popen(command, stdin=subprocess.DEVNULL), run.name))
                except OSError as error:
                    print(f"{now_text()} 開始できませんでした: {label(run.name)}: {error}", flush=True)
                    continue
                print(f"{now_text()} 開始: {label(run.name)}", flush=True)
            for process, name in list(children):
                if process.poll() is not None:
                    children.remove((process, name))
                    print(f"{now_text()} 終了: {label(name)}（exit={process.returncode}）", flush=True)
            if time.monotonic() >= next_comment:
                note_sessions(folder, key)
                try:
                    shown = show_sessions(os.environ.get("SLURM_JOB_ID", ""), shown, folder, key)
                except Exception as error:  # the comment is a convenience; the dispatcher keeps running
                    print(f"確保ジョブのコメントを作れませんでした: {error!r}", flush=True)
                next_comment = time.monotonic() + COMMENT_EVERY
        except Exception as error:  # noqa: BLE001 - see the docstring
            print(f"{now_text()} ディスパッチャで想定外のエラーがありました（続けます）: {error!r}", flush=True)
        time.sleep(2)
    for process, _ in children:
        process.terminate()


COMMENT_EVERY = 30  # seconds between refreshes of the hold job's comment
COMMENT_LIMIT = 250


def comment_text(runs):
    """ASCII, one item per session: dashboards and `squeue -O comment` show it as is."""
    items = []
    for run in runs:
        try:
            manifest = sessions.manifest(run)
            kind = "batch" if read(run / "live/hold_job.txt") else "interactive"
            repo = Path(manifest["repo"]).name or manifest["repo"]
            items.append(f"{repo}({manifest['agent']},{kind})")
        except (OSError, ValueError, KeyError):
            items.append(run.name)
    body = " ".join(re.sub(r"[^A-Za-z0-9._,()/-]+", "_", item) for item in items) or "none"
    text = f"agentrun sessions {len(items)}: {body}"
    return text if len(text) <= COMMENT_LIMIT else text[:COMMENT_LIMIT - 3] + "..."


def join(job, run):
    """Note an interactive session in its hold job's folder, which the dispatcher on the node can read."""
    record = holder(job)
    if record is None:
        return  # an ordinary job given with --overlap: nothing to note
    folder = Path(record["workdir"])
    run = run.resolve()
    key = folder_key(folder)
    if key is None:  # a hold job from an earlier version: its dispatcher reads the run's path as text
        safe_files.write(folder / "members" / run.name, str(run) + "\n", folder, mode=0o644)
    else:
        safe_files.write(folder / "members" / entry_name(run), json.dumps(signed_entry(key, "member", run)) + "\n",
                         folder)


# entries() and stranded() look the key up from the folder unless one is given.
LOOKUP = object()


def members_of(folder, key=LOOKUP):
    """The live sessions of a hold job, from its own folder: interactive ones that joined, batch ones it started.

    The launch registry in the user's home is not used here: a compute node may not share that home.
    """
    found = {}
    for run in entries(folder, folder_key(folder) if key is LOOKUP else key):
        if live(run) and run.resolve() not in found:
            found[run.resolve()] = run
    return list(found.values())


def note_sessions(folder, key=LOOKUP):
    """sessions.json: the sessions on this job now. After the job ends it tells which ones it cut off."""
    try:
        runs = [str(run.resolve()) for run in members_of(folder, key)]
        safe_files.write(folder / "sessions.json", json.dumps({"at": time.time(), "runs": runs}) + "\n", folder,
                         mode=0o644)
    except Exception as error:  # only a record; the dispatcher keeps running
        print(f"sessions.json を書けませんでした: {error!r}", flush=True)


def show_sessions(job, shown, folder, key=LOOKUP):
    """Keep the hold job's comment listing its sessions; returns what is shown now."""
    if not job:
        return shown
    try:
        wanted = comment_text(members_of(folder, key))
    except OSError:
        return shown
    if wanted != shown:
        try:
            result = subprocess.run(["scontrol", "update", f"JobId={job}", f"Comment={wanted}"],
                                    capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            # A busy slurmctld must not stop the dispatcher (and with it the hold job and its sessions).
            print(f"確保ジョブのコメントを更新できませんでした: {error}", flush=True)
            return shown
        if result.returncode != 0:
            print(f"確保ジョブのコメントを更新できませんでした: {result.stderr.strip()}", flush=True)
            return shown
    return wanted


def runs_on(job):
    """Sessions that run (or wait to run) in this job: the launch registry and this folder's runs."""
    found = {}
    candidates = registered_runs() + sessions.runs(Path.cwd() / ".agent-runs")
    for run in candidates:
        if not run.is_dir() or run.resolve() in found or not live(run):
            continue
        ids = {read(run / "live/slurm_job_id.txt"), read(run / "live/hold_job.txt")}
        if job in ids:
            found[run.resolve()] = run
    return list(found.values())


def read(path):
    """A short file in a run or hold folder; "" when missing, a link, not a regular file, or unreadable.

    A session can write in those folders: its links and FIFOs must not send this anywhere or hang it."""
    path = Path(path)
    try:
        return safe_files.read(path, path.parent, 4096)[:4096].decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        return ""


def session_line(run, record):
    manifest = sessions.manifest(run)
    step = read(run / "live/slurm_step_id.txt")
    queued = record and any(item.is_file() for item in queue_items(record["workdir"], run))
    refused = record and not queued and not_started_entry(record["workdir"], run) is not None
    kind = "バッチ" if read(run / "live/hold_job.txt") else "対話"
    where = ("開始待ち" if queued else "受け付けられませんでした（hold.out を確認し、agentrun hold cancel で取り消せます）"
             if refused else (f"step {step}" if step else "起動中"))
    return text(f"{run.name}  {manifest['agent']} {manifest['mode']}  {kind}  {where}  repo={manifest['repo']}")


def status():
    records = holders("RUNNING,PENDING,CONFIGURING,SUSPENDED")
    if not records:
        print("確保ジョブはありません（agentrun hold start で作れます）。")
        return
    for record in records:
        print(describe(record))
        print(text(f"  フォルダ: {record['workdir']}"))
        members = runs_on(record["job"])
        if not members:
            print("  載っているセッション: なし")
        for run in members:
            try:
                print("  - " + session_line(run, record))
            except (ValueError, OSError, KeyError):
                print("  - " + label(run.name))


def finish_without_start(run, reason):
    """Mark a batch run that never started, so its history collector and listings move on."""
    safe_files.write(run / "live/status.json", json.dumps({"status": "cancelled", "reason": reason}, ensure_ascii=False)
                     + "\n", run, mode=0o644)
    safe_files.write(run / "live/session_finished.txt", now_text() + "\n", run, mode=0o644)
    shutil.rmtree(run / "home", ignore_errors=True)


def take_back(folder, run):
    """Remove the run's entry from the hold job's queue: "queue" when it was waiting there, "failed"
    when the dispatcher had set it aside unstarted (failed/), "" when there was none."""
    for item in queue_items(folder, run):
        try:
            item.unlink()
            return "queue"
        except FileNotFoundError:
            continue
    if not_started_entry(folder, run) is not None:
        for item in failed_items(folder, run):
            try:
                item.unlink()
                return "failed"
            except FileNotFoundError:
                continue
    return ""


def failed_items(folder, run):
    """Where the dispatcher puts the run's entry when it does not start it (same names as queue/)."""
    return [Path(folder) / "failed" / item.name for item in queue_items(folder, run)]


def not_started_entry(folder, run):
    """The run's entry in failed/, when the run never started (no step, nothing in started/); else None.

    A replayed entry of a run that did start is also set aside in failed/: that one must not make the
    running run look unstarted."""
    if read(Path(run) / "live/slurm_step_id.txt"):
        return None
    if any((Path(folder) / "started" / item.name).exists() for item in queue_items(folder, run)):
        return None
    return next((item for item in failed_items(folder, run) if item.is_file()), None)


NOT_ACCEPTED = "確保ジョブが受け付けませんでした"


def ended_folder_of(job):
    """The folder of the ended hold job with this ID, or None."""
    for folder, record in ended_folders():
        if str(record.get("job")) == job:
            return folder
    return None


def step_belongs(job, step, run):
    """Whether Slurm lists step JOB.STEP under the name the dispatcher gives this run's step."""
    output = query(["squeue", "--noheader", "--user", str(os.getuid()), "--steps", "--jobs", job, "--format=%i %j"])
    expected = f"agentrun-{run.name}"[:120]
    return any(line.split(None, 1) == [f"{job}.{step}", expected] for line in output.splitlines())


def cancel(run):
    run = run.resolve()
    if not live(run):
        print(f"{run.name} は動いていません。")
        return
    job = read(run / "live/slurm_job_id.txt") or read(run / "live/hold_job.txt")
    if job and not shutil.which("squeue"):
        raise ValueError("squeue が見つからないので、確保ジョブの状態を確かめられません")
    record = holder(job) if job else None
    step = read(run / "live/slurm_step_id.txt")
    folder = Path(record["workdir"]) if record else (ended_folder_of(job) if job else None)
    found = take_back(folder, run) if folder is not None else ""
    if found == "queue":
        finish_without_start(run, "開始前に取り消しました")
        print(f"{run.name} を開始前に取り消しました。")
        return
    if found == "failed":
        # The dispatcher set the entry aside (no key, a changed script): it will never start.
        finish_without_start(run, NOT_ACCEPTED)
        print(f"{run.name} を取り消しました（確保ジョブはこの投入を受け付けていませんでした。理由は "
              f"{folder}/hold.out にあります）。")
        return
    if record is None and read(run / "live/hold_job.txt") and not step:
        # The hold job ended (scancel, its time limit) before it started this run: it never will.
        finish_without_start(run, "確保ジョブが終わったため開始しませんでした")
        print(f"{run.name} を取り消しました（確保ジョブ {job} は終わっていて、開始していませんでした）。")
        return
    if not (JOB_ID.fullmatch(job or "") and JOB_ID.fullmatch(step)):
        raise ValueError(f"{run.name} の Slurm ステップがわかりません（まだ起動中か、確保ジョブの外で動いています）")
    # live/ is the agent's to write: the IDs there are only believed when Slurm agrees that this
    # job is one of the person's hold jobs and that the step carries this run's name.
    if record is None:
        raise ValueError(f"{run.name} の記録にある job {job} は、動いている確保ジョブではありません")
    if not step_belongs(job, step, run):
        raise ValueError(f"job {job} の step {step} は {run.name} のものではないので、止めません")
    query(["scancel", f"{job}.{step}"])
    print(f"{run.name}（job {job} の step {step}）を止めました。確保ジョブとほかのセッションはそのままです。")


def stop(job, yes):
    records = holders("RUNNING,PENDING,CONFIGURING,SUSPENDED")
    if not job:
        if len(records) != 1:
            for record in records:
                print(describe(record))
            raise ValueError("確保ジョブがありません" if not records else "どの確保ジョブを解放するか job ID で指定してください")
        job = records[0]["job"]
    record = next((item for item in records if item["job"] == job), None)
    if record is None:
        raise ValueError(f"job {job} は確保ジョブではありません")
    members = runs_on(job)
    print(describe(record))
    for run in members:
        try:
            print("  - " + session_line(run, record))
        except (ValueError, OSError, KeyError):
            print("  - " + label(run.name))
    if members and not yes:
        if not sys.stdin.isatty():
            raise ValueError(f"載っているセッションが {len(members)} 件あります。止めてよければ --yes を付けてください")
        answer = input(f"載っているセッション {len(members)} 件も終了します。解放しますか？ [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("解放しませんでした。")
            return
    query(["scancel", job])
    for run in members:
        found = take_back(record["workdir"], run)
        if found:
            finish_without_start(run, "確保ジョブを解放したため開始しませんでした" if found == "queue" else NOT_ACCEPTED)
    print(f"確保ジョブ {job} を解放しました。")


# ---------------------------------------------------------------------------
# After a hold job ended: resume the interactive sessions it cut off, one tmux window each
# ---------------------------------------------------------------------------

def known_folders():
    """The hold folders agentrun made, from ~/.agentrun/hold-folders.txt (which no container sees)."""
    try:
        lines = known_folders_file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [Path(line.strip()) for line in lines if line.strip()]


def trusted_folder(path, known):
    """A folder this user's agentrun made: it has a key, or is on the list (an earlier version's)."""
    return folder_key(path) is not None or os.path.realpath(str(path)) in known


def read_record(folder):
    record = json.loads(safe_files.read_text(Path(folder) / "hold.json", folder, ENTRY_LIMIT))
    if not isinstance(record, dict):
        raise ValueError("hold.json is not an object")
    return record


def ended_folders():
    """Folders of hold jobs this user started (newest first), from the list in ~ and the usual place.

    A folder in the usual place counts only when agentrun made it (it has a key, or is on the
    list): a session that sees the place could leave a hold folder of its own there.
    """
    known_paths = known_folders()
    known = {os.path.realpath(str(path)) for path in known_paths}
    paths = list(known_paths)
    base = hold_base()
    if base.is_dir():
        paths += [p for p in base.iterdir() if p.is_dir() and not p.is_symlink()]
    found = {}
    for path in paths:
        if not trusted_folder(path, known):
            continue
        try:
            found.setdefault(path.resolve(), read_record(path))
        except (OSError, ValueError, UnicodeError):
            continue
    return sorted(found.items(), key=lambda item: submitted_at(item[1]), reverse=True)


def submitted_at(record):
    try:
        return float(record.get("submitted_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def had_sessions(folder):
    return any((folder / "members").glob("*")) or any((folder / "started").glob("*.json"))


def active_holders():
    """{job ID: real path of its folder} of the hold jobs not ended yet."""
    return {record["job"]: os.path.realpath(record["workdir"])
            for record in holders("RUNNING,PENDING,CONFIGURING,SUSPENDED")}


def last_ended(choice=""):
    """The hold job to resume from: the newest ended one that had sessions, or the one given (job ID or folder)."""
    active = active_holders()
    if choice and Path(choice).expanduser().is_dir():
        folder = Path(choice).expanduser().resolve()
        try:
            record = read_record(folder)
        except (OSError, ValueError, UnicodeError):
            raise ValueError(f"確保ジョブのフォルダではありません: {folder}") from None
        if str(record.get("job")) in active or str(folder) in active.values():
            raise ValueError(f"このフォルダの確保ジョブ（job {label(record.get('job'))}）はまだ動いています。"
                             "終わってから再開します（今すぐ止めるなら agentrun hold stop）")
        if not trusted_folder(folder, {os.path.realpath(str(p)) for p in known_folders()}):
            print("[WARN] agentrun が記録していない確保ジョブのフォルダです。一覧のセッションを確かめてから再開してください",
                  file=sys.stderr)
        return folder, record
    for folder, record in ended_folders():
        if choice and str(record.get("job")) != choice:
            continue
        if str(record.get("job")) in active or str(folder) in active.values():
            if choice:
                raise ValueError(f"確保ジョブ {choice} はまだ動いています")
            continue
        if not choice and not had_sessions(folder):
            continue  # e.g. one cancelled while it waited for its node
        return folder, record
    raise ValueError(f"確保ジョブ {choice} のフォルダが見つかりません" if choice else
                     "セッションの載っていた終わった確保ジョブが見つかりません"
                     "（確保ジョブを作ったディレクトリで実行するか、--from で指定してください）")


def resume_state(folder, create=True):
    """~/.agentrun/hold-resume/<folder>/: the windows hold resume opened for this hold job, their
    scripts and their exit marks. Kept outside the hold folder, which a session may see."""
    if not create:
        return Path.home() / ".agentrun/hold-resume" / digest(folder)
    return private_dir("hold-resume", digest(folder))


# A window whose `agentrun resume` has not returned within this time is taken as lost (tmux ended).
WINDOW_PENDING = 24 * 3600


def opened_windows(folder):
    """{run path: {"opened": time, "mark": exit mark file name}} of the windows already opened."""
    try:
        data = json.loads((resume_state(folder, create=False) / "windows.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {run: entry for run, entry in data.items() if isinstance(entry, dict)} if isinstance(data, dict) else {}


def window_pending(folder, entry, now):
    """The window was opened and its `agentrun resume` has not returned yet."""
    mark = entry.get("mark")
    opened = entry.get("opened")
    if not isinstance(mark, str) or "/" in mark or not isinstance(opened, (int, float)):
        return False
    return not (resume_state(folder, create=False) / mark).exists() and now - opened < WINDOW_PENDING


def resumed_since(run):
    """True when a later run continues the same conversation (resumed by hand, or by an earlier hold resume)."""
    try:
        key = sessions.manifest(run)["session_key"]
    except (OSError, ValueError):
        return True  # not resumable
    for sibling in run.parent.iterdir():
        # Real run folders only: `latest` is a link to the newest run.
        if sibling.name > run.name and sibling.is_dir() and not sibling.is_symlink() and not sibling.name.startswith("."):
            try:
                if sessions.manifest(sibling)["session_key"] == key:
                    return True
            except (OSError, ValueError):
                continue
    return False


def stranded(folder, key=LOOKUP, active=()):
    """(interactive, batch) runs the hold job cut off.

    The dispatcher writes sessions.json every 30 s with the sessions on the job. A session counts
    when it is in the last one, or ended (its exit code was written) after it: both times come
    from the shared file system, so the clocks of the node and the login host do not matter.
    Sessions that ended with exit 0, never started a step, still run in a hold job (active), were
    resumed again since, or wait in a window an earlier hold resume opened are left out. A hold
    job from before sessions.json falls back to every session that joined it.

    Only runs whose members/ or started/ entry checks out are considered; sessions.json, which
    anyone who sees the folder could edit, only narrows them down.
    """
    snapshot_file = folder / "sessions.json"
    try:
        listed = {str(Path(p)) for p in json.loads(safe_files.read_text(snapshot_file, folder, 1024 * 1024))
                  .get("runs") or []}
        at = snapshot_file.stat().st_mtime
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        listed, at = None, 0.0
    joined = entries(folder, folder_key(folder) if key is LOOKUP else key)
    windows = opened_windows(folder)
    now = time.time()
    interactive, batch, seen = [], [], set()
    for run in joined:
        if not run.is_dir() or run.resolve() in seen:
            continue
        seen.add(run.resolve())
        code = run / "live/exit_code.txt"
        if listed is not None and str(run) not in listed and str(run.resolve()) not in listed:
            try:
                if code.stat().st_mtime < at:
                    continue  # ended before the job's last note of its sessions
            except OSError:
                continue
        if read(code) == "0" or not read(run / "live/slurm_step_id.txt") or read(run / "live/slurm_job_id.txt") in active:
            continue
        entry = windows.get(str(run.resolve()))
        if (entry and window_pending(folder, entry, now)) or resumed_since(run):
            continue
        (batch if read(run / "live/hold_job.txt") else interactive).append(run)
    return interactive, batch


def window_names(runs):
    names, used = [], {}
    for run in runs:
        try:
            data = sessions.manifest(run)
            base = f"{Path(data['repo']).name}-{data['agent']}"
        except (OSError, ValueError, KeyError):
            base = run.name
        base = re.sub(r"[^A-Za-z0-9._-]+", "_", base)[:40] or "session"
        used[base] = used.get(base, 0) + 1
        names.append(base if used[base] == 1 else f"{base}-{used[base]}")
    return names


# Not carried into the windows: they belong to this terminal, or tmux sets them itself.
LOCAL_ENV = {"TMUX", "TMUX_PANE", "TERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION", "COLORTERM", "SHLVL", "PWD",
             "OLDPWD", "_", "COLUMNS", "LINES"}


def window_script(run, job, delay, mark=None):
    """The script one tmux window runs: this terminal's environment, then agentrun resume in the
    run's launch folder, then a shell. A running tmux server keeps the environment it started with
    (perhaps inside an old allocation), so its Slurm variables are dropped first.

    The script holds this terminal's environment, so it lives in a private folder (see
    open_windows) and removes itself as it starts; bash keeps reading it from the open file.
    When `agentrun resume` returns, it leaves its exit code in mark for the next hold resume."""
    launcher = ROOT / "runtime/agentrun/agentrun"
    lines = ["#!/usr/bin/env bash",
             'rm -f -- "$0"',
             "for _name in $(compgen -e); do case \"$_name\" in SLURM_*|SRUN_*|SBATCH_*|SALLOC_*) unset \"$_name\" ;; esac; done"]
    lines += [f"export {key}={shlex.quote(value)}" for key, value in sorted(os.environ.items())
              if key not in LOCAL_ENV and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)]
    lines += [f"sleep {delay}",
              f"cd {shlex.quote(str(run.parent.parent))} || exit 1",
              f"printf '%s\\n' {shlex.quote('再開: ' + run.name)}",
              f"_AGENTRUN_RESUME_CONFIRMED=1 {shlex.quote(str(launcher))} resume {shlex.quote(run.name)} --overlap {job}"]
    if mark is not None:
        lines.append(f"printf '%s\\n' \"$?\" > {shlex.quote(str(mark))}")
    lines += ["printf '\\n%s\\n' 'このセッションは終わりました。窓を閉じるには exit を入力します。'",
              'exec "${SHELL:-/bin/bash}"', ""]
    return "\n".join(lines)


def tmux_session_name():
    result = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True)
    taken = set(result.stdout.split()) if result.returncode == 0 else set()
    name, number = "agentrun-resume", 1
    while name in taken:
        number += 1
        name = f"agentrun-resume-{number}"
    return name


def resume_all(choice="", yes=False, attach=True):
    if not shutil.which("tmux"):
        raise ValueError("tmux が見つかりません。ログインノードに tmux が必要です")
    folder, record = last_ended(choice)
    import fcntl
    # One hold resume at a time per ended job, so no session is resumed twice.
    with (resume_state(folder) / "resume.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("この確保ジョブのセッションは、別の agentrun hold resume が再開しているところです") from None
        rc, name = open_windows(folder, record, yes)
    if not name:
        return rc
    if not attach or not sys.stdin.isatty():
        print(f"tmux attach -t {name} で開きます。")
        return 0
    if os.environ.get("TMUX"):
        return subprocess.run(["tmux", "switch-client", "-t", name]).returncode
    os.execvp("tmux", ["tmux", "attach", "-t", name])


def reusable_holder(partition):
    """The hold job resume should use, like select(): one of the partition, else the only one; None: start one."""
    records = sorted(holders("RUNNING,PENDING"), key=lambda r: (r["state"] != "RUNNING", int(r["job"])))
    same = [r for r in records if not partition or r["partition"] == partition]
    if same:
        return same[0]
    if len(records) == 1:
        # On a one-node cluster a hold job of another partition takes the same node: a second one would wait forever.
        print(text(f"partition {partition} の確保ジョブはないので、動いている確保ジョブ {records[0]['job']}"
                   f"（partition={records[0]['partition']}）を使います。"))
        return records[0]
    if records:
        for record in records:
            print(describe(record), file=sys.stderr)
        raise ValueError(f"partition {partition} の確保ジョブがなく、ほかの partition の確保ジョブが複数あります。"
                         "使わないものを agentrun hold stop で解放してから、もう一度実行してください")
    return None


def open_windows(folder, record, yes):
    """Choose, confirm, get a hold job and open the windows; returns (exit code, tmux session or None)."""
    active = active_holders()
    interactive, batch = stranded(folder, active=set(active))
    partition = str(record.get("partition") or "")
    limit = str(record.get("time") or "")
    limit = "" if limit == "（上限なし）" else limit
    print(text(f"終わった確保ジョブ: job {record.get('job')}  partition={partition or '既定'}  制限時間 {limit or '上限なし'}"))
    print(text(f"  フォルダ: {folder}"))
    if folder_key(folder) is None:
        print("  （以前の版の agentrun で作った確保ジョブなので、載っていたセッションの記録を署名で確かめられません）")
    names = window_names(interactive)
    if interactive:
        print(f"途中で切れた対話セッション {len(interactive)} 件を、同じ設定で再開します:")
        for run, name in zip(interactive, names):
            try:
                _, _, line = sessions.describe(run)
            except Exception:
                line = run.name
            print(text(f"  - [{name}] {line}"))
    if batch:
        print(f"一括実行で途中で切れたもの {len(batch)} 件（再開しません。必要なら agentrun resume で対話として再開できます）:")
        for run in batch:
            print(text(f"  - {run.name}（{run.parent.parent}）"))
    if not interactive:
        print("再開する対話セッションはありません。")
        return 0, None
    if not yes:
        if not sys.stdin.isatty():
            raise ValueError("確認のため端末から実行するか、--yes を付けてください")
        answer = input("確保ジョブを用意して、tmux でまとめて再開しますか？ [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("再開しませんでした。")
            return 0, None
    current = reusable_holder(partition)
    if current:
        job = current["job"]
        print(f"今ある確保ジョブ {job} を使います。")
        if current["state"] != "RUNNING" and not wait_running(job):
            return 1, None
    else:
        job = start(partition, limit, base=folder.parent)
        if not job:
            print("確保ジョブが動き始めてから、もう一度 agentrun hold resume を実行してください。")
            return 1, None
    name = tmux_session_name()
    state = resume_state(folder)
    windows = opened_windows(folder)
    for index, (run, window) in enumerate(zip(interactive, names)):
        # Staggered: each launch stages files and calls Slurm.
        stem = f"{name}-{window}-{secrets.token_hex(4)}"
        script = state / f"{stem}.sh"
        mark = state / f"{stem}.exit"
        safe_files.write(script, window_script(run, job, index * 3, mark), state, mode=0o700)
        # The window command is short and plain: tmux runs it with the user's login shell (bash, zsh, tcsh, fish).
        command = "bash " + shlex.quote(str(script))
        args = (["tmux", "new-session", "-d", "-s", name, "-n", window, command] if index == 0 else
                ["tmux", "new-window", "-d", "-t", f"{name}:", "-n", window, command])
        result = subprocess.run(args, capture_output=True, text=True)
        if result.returncode:
            script.unlink(missing_ok=True)
            raise RuntimeError(f"tmux の窓を作れませんでした: {result.stderr.strip()}")
        # Left out of the next hold resume while it starts; once `agentrun resume` returned, only
        # a newer run of the same conversation keeps it out (one that failed to start comes back).
        windows[str(run.resolve())] = {"opened": time.time(), "mark": mark.name, "job": job}
        safe_files.write(state / "windows.json", json.dumps(windows, ensure_ascii=False) + "\n", state)
    print(f"tmux のセッション {name} に {len(interactive)} 個の窓を作りました（窓の切り替えは Ctrl-b n / Ctrl-b w、"
          f"抜けるのは Ctrl-b d、戻るのは tmux attach -t {name}）。")
    return 0, name


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("start")
    p.add_argument("--partition", default="")
    p.add_argument("--time", default="")
    p.add_argument("--no-wait", action="store_true")
    sub.add_parser("status")
    sub.add_parser("list")
    p = sub.add_parser("stop")
    p.add_argument("job", nargs="?", default="")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("cancel")
    p.add_argument("run", type=Path)
    p = sub.add_parser("select")
    p.add_argument("--partition", default="")
    p.add_argument("--any", action="store_true", help="a hold job still waiting for its node also counts")
    p = sub.add_parser("is-holder")
    p.add_argument("job")
    p = sub.add_parser("info")
    p.add_argument("job")
    p = sub.add_parser("enqueue")
    p.add_argument("job")
    p.add_argument("run", type=Path)
    p = sub.add_parser("wait")
    p.add_argument("job")
    p = sub.add_parser("join")
    p.add_argument("job")
    p.add_argument("run", type=Path)
    p = sub.add_parser("dispatch")
    p.add_argument("folder", type=Path)
    p.add_argument("--signed", action="store_true", help="the hold job signs its entries (hold.sbatch of this version)")
    p = sub.add_parser("resume")
    p.add_argument("--from", dest="choice", default="", help="job ID or folder of the ended hold job")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--no-attach", action="store_true")
    p = sub.add_parser("partition")
    p.add_argument("--partition", default="")
    args = parser.parse_args()
    if args.action == "start":
        # Exit 1: submitted, but not running yet (waiting was stopped).
        return 0 if start(args.partition, args.time, wait=not args.no_wait) else 1
    elif args.action == "status":
        status()
    elif args.action == "list":
        for record in holders():
            print(f"{record['job']}\t{record['state']}\t{describe(record)}")
    elif args.action == "stop":
        stop(args.job, args.yes)
    elif args.action == "cancel":
        cancel(args.run)
    elif args.action == "select":
        return select(args.partition, need_running=not args.any)
    elif args.action == "is-holder":
        return 0 if is_holder(args.job) else 1
    elif args.action == "info":
        record = holder(args.job)
        if record is None:
            raise ValueError(f"job {args.job} は確保ジョブではありません")
        print_fields(record)
    elif args.action == "enqueue":
        enqueue(args.job, args.run)
    elif args.action == "wait":
        return 0 if wait_running(args.job) else 1
    elif args.action == "join":
        join(args.job, args.run)
    elif args.action == "dispatch":
        dispatch(args.folder, signed=args.signed)
    elif args.action == "resume":
        return resume_all(args.choice, args.yes, attach=not args.no_attach)
    elif args.action == "partition":
        partition = args.partition or os.environ.get("AGENTRUN_SLURM_PARTITION", "") or default_partition()
        resources = partition_resources(partition)
        for value in (partition, resources["cpus"], resources["mem"], resources["gpus"], resources["limit"], resources["node"]):
            print(value)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as error:
        print("hold: " + label(str(error)), file=sys.stderr)
        sys.exit(2)
