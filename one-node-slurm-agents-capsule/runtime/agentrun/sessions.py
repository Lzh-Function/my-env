#!/usr/bin/env python3
"""永続セッションの管理。認証情報を含む home 全体は保存しない。"""

import argparse
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import time
import unicodedata

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import safe_files  # noqa: E402


MOUNTS = {
    "codex": (".codex/sessions", ".codex/archived_sessions", ".codex/sqlite"),
    "claude": (".claude/projects", ".claude/file-history", ".claude/todos",
               ".claude/tasks", ".claude/plans"),
    # agy keeps each conversation's steps in conversations/<id>.db and its transcript and
    # artifacts in brain/<id>/; cache maps workspaces to projects for --conversation.
    "antigravity": (".gemini/antigravity-cli/conversations", ".gemini/antigravity-cli/brain",
                    ".gemini/antigravity-cli/annotations", ".gemini/antigravity-cli/implicit",
                    ".gemini/antigravity-cli/cache"),
}
AGY_LOG = ".system_generated/logs/transcript.jsonl"
# agy wraps what the person typed with context it adds for the model.
AGY_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)
NATIVE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


MAX_JSON = 4 * 1024 * 1024


def read_bytes(path, limit):
    """A regular file's bytes, at most limit + 1. Run folders are /runs (read-write) in the
    container: a link at the name is not followed and a FIFO there never blocks the reader."""
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("通常のファイルではありません: " + str(path))
        return stream.read(limit + 1)


def read_json(path):
    try:
        raw = read_bytes(path, MAX_JSON)
        return json.loads(raw.decode("utf-8")) if len(raw) <= MAX_JSON else {}
    except (OSError, ValueError, UnicodeError, RecursionError):  # RecursionError: deeply nested JSON
        return {}


def manifest(run):
    data = read_json(run / "session.json")
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("保存済みセッション情報がありません（導入前の run は再開できません）")
    if (any(not isinstance(data.get(key), str) for key in ("agent", "repo", "mode", "run_id", "session_key"))
            or data["agent"] not in MOUNTS or not NATIVE_ID.fullmatch(data["session_key"])):
        raise ValueError("セッション情報が不正です")
    return data


def state_dir(run, data):
    return run.parent / ".sessions" / data["session_key"]


def save(run, data):
    # The run folder is /runs in the container: written through a fresh temporary file, never
    # through a link the agent left there (session.json.tmp, session.json).
    safe_files.write(run / "session.json", json.dumps(data, ensure_ascii=False, indent=2) + "\n", run)


def init(run, agent, repo, mode, source=None, switched_from=None):
    """Write RUN's session.json. SOURCE: the run whose conversation RUN resumes. SWITCHED_FROM: the run
    whose settings RUN keeps while it starts a new conversation with another agent (resume --agent)."""
    if agent not in MOUNTS:
        raise ValueError("Unsupported agent: " + str(agent))
    if source and switched_from:
        raise ValueError("source and switched_from exclude each other")
    data = {"version": 1, "run_id": run.name, "session_key": run.name, "created_at": time.time(),
            "agent": agent, "repo": str(Path(repo).resolve()), "mode": mode,
            "launcher_cwd": str(Path.cwd().resolve())}
    if switched_from:
        old = manifest(switched_from)
        data["switched_from"] = {"run_id": old["run_id"], "agent": old["agent"]}
    if source:
        old = manifest(source)
        session = discover(source, old)
        if not session:
            raise ValueError("再開可能な会話履歴がありません")
        # 強制終了で finalize が走らなかった元 run の ID もここで確定する。
        old.update(native_id=session["id"], native_cli=session["cli"])
        # The next launch writes into the same native transcript and coordinator
        # store. A later export of the source must stop at the first resume.
        old.setdefault("history_until", data["created_at"])
        save(source, old)
        data.update(session_key=old["session_key"], parent_run_id=old["run_id"],
                    native_id=session["id"], native_cli=session["cli"])
    store = state_dir(run, data)
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    store.chmod(0o700)
    store.parent.chmod(0o700)
    for rel in MOUNTS[agent]:
        (store / rel).mkdir(parents=True, exist_ok=True, mode=0o700)
        # Apptainer の bind 先をあらかじめ作っておく。
        (run / "home" / rel).mkdir(parents=True, exist_ok=True)
    if agent == "antigravity":
        # agy keeps its first-run state in the persisted cache; without it every new run
        # opens on the theme picker, as Claude Code would without hasCompletedOnboarding.
        onboarding = store / ".gemini/antigravity-cli/cache/onboarding.json"
        # The cache is the CLI's folder in the container: a link left there is not written through.
        if not onboarding.exists() and not onboarding.is_symlink():
            safe_files.write(onboarding, json.dumps({"consumerOnboardingComplete": True,
                                                     "enterpriseOnboardingComplete": False,
                                                     "onboardingComplete": True}, indent=2) + "\n",
                             store, mode=0o644)
    # Reviewer transcripts are disjoint from worker discovery/resume paths.
    (store / "reviewers").mkdir(parents=True, exist_ok=True, mode=0o700)
    save(run, data)


def jsonl(path, head=False):
    # 大きい履歴でも末尾だけ読む。kill による最後の不完全な行は無視する。
    try:
        with path.open("rb") as stream:
            if head:
                raw = stream.read(65536)
            else:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - 262144))
                if size > 262144:
                    stream.readline()
                raw = stream.read()
        for line in raw.splitlines():
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    yield value
            except (ValueError, UnicodeError):
                continue
    except OSError:
        return


def text_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content
                         if isinstance(part, dict) and part.get("type", "text")
                         in ("text", "input_text", "output_text"))
    return ""


def messages(path, cli):
    result = []
    for entry in jsonl(path):
        if not isinstance(entry, dict):
            continue
        if cli == "antigravity":
            kind = entry.get("type")
            if kind not in ("USER_INPUT", "PLANNER_RESPONSE") or not isinstance(entry.get("content"), str):
                continue
            text = entry["content"]
            if kind == "USER_INPUT":
                found = AGY_REQUEST.search(text)
                text = found.group(1) if found else text
            if text.strip():
                result.append({"role": "user" if kind == "USER_INPUT" else "assistant", "text": text})
            continue
        if cli == "codex":
            # event_msg と response_item は重複するので、正式な message のみ使う。
            if entry.get("type") != "response_item":
                continue
            item = entry.get("payload", {})
        else:
            item = entry.get("message", entry)
        if not isinstance(item, dict):
            continue
        role = item.get("role", entry.get("type", ""))
        if role not in ("user", "assistant"):
            continue
        if cli == "codex" and (item.get("type", "message") != "message"
                               or item.get("phase") == "analysis" or item.get("channel") == "analysis"):
            continue
        text = text_content(item.get("content", item.get("text", "")))
        if text.strip():
            result.append({"role": role, "text": text})
    return result[-6:]


def subagent(cli, entry):
    """Whether the first record of a history file shows a conversation the CLI started for itself
    (a Codex subagent, a Claude sidechain), not the one the person talks to (as
    history_index.subagent_parent decides)."""
    if cli == "codex":
        meta = entry.get("payload")
        if not isinstance(meta, dict):
            return False
        source = meta.get("source")
        return bool(meta.get("parent_thread_id")) or (isinstance(source, dict) and "subagent" in source)
    return entry.get("isSidechain") is True


def history_files(store, agent):
    """(path, cli, first record) of each Codex/Claude history file in the store."""
    if agent == "codex":
        paths, cli = store.glob(".codex/*sessions/**/*.jsonl"), "codex"
    elif agent == "claude":
        paths, cli = store.glob(".claude/projects/*/*.jsonl"), "claude"
    else:
        raise ValueError("Unsupported agent: " + str(agent))
    for path in paths:
        for entry in jsonl(path, head=True):
            if cli == "codex" and entry.get("type") == "session_meta":
                yield path, cli, entry
                break
            if cli == "claude" and entry.get("sessionId"):
                yield path, cli, entry
                break


def ident_of(cli, entry):
    if cli == "codex":
        meta = entry.get("payload", {})
        ident = meta.get("id", meta.get("session_id", "")) if isinstance(meta, dict) else ""
    else:
        ident = entry.get("sessionId", "")
    return ident if isinstance(ident, str) and NATIVE_ID.fullmatch(ident) else ""


def history_candidates(store, agent):
    if agent == "antigravity":
        return agy_candidates(store)
    candidates = []
    for path, cli, entry in history_files(store, agent):
        ident = ident_of(cli, entry)
        # A subagent's or sidechain's conversation is never the run's own: finalize would
        # otherwise record it when it happens to be the last file written.
        if ident and not subagent(cli, entry):
            candidates.append({"id": ident, "cli": cli, "path": path,
                               "mtime": path.stat().st_mtime})
    return candidates


def subagent_parent(store, agent, ident):
    """For an ID that is only a subagent's (Codex) or a sidechain's (Claude) conversation in the
    store, the ID of the conversation that started it ("" when not recorded); None otherwise.
    Runs finalized before subagents were left out may have recorded such an ID as their own."""
    if agent == "antigravity":
        return None
    found = None
    for _, cli, entry in history_files(store, agent):
        if ident_of(cli, entry) != ident:
            continue
        if not subagent(cli, entry):
            return None  # the person's own conversation is there too
        meta = entry.get("payload") if cli == "codex" else None
        parent = meta.get("parent_thread_id") if isinstance(meta, dict) else ""
        found = parent if isinstance(parent, str) and NATIVE_ID.fullmatch(parent) else ""
    return found


def agy_started_by_person(log):
    """Whether a conversation began with typed (or launch) input, not as a subagent's task."""
    for entry in jsonl(log, head=True):
        return entry.get("type") != "USER_INPUT" or entry.get("source") in (None, "USER_EXPLICIT")
    return True


def agy_candidates(store):
    """agy conversations: conversations/<id>.db, with the transcript in brain/<id>/ when written."""
    root = store / ".gemini/antigravity-cli"
    found = {}
    for path in root.glob("conversations/*.db"):
        found[path.stem] = [path]
    for path in root.glob("brain/*/" + AGY_LOG):
        found.setdefault(path.parents[2].name, []).append(path)
    candidates = []
    for ident, paths in found.items():
        if not NATIVE_ID.fullmatch(ident):
            continue
        log = next((path for path in paths if path.name == "transcript.jsonl"), None)
        if log is not None and not agy_started_by_person(log):
            continue  # a subagent's conversation: it cannot be resumed as the run's own
        candidates.append({"id": ident, "cli": "antigravity", "path": log,
                           "mtime": max(path.stat().st_mtime for path in paths)})
    return candidates


def discover(run, data, latest=False, cache=None, preview=True):
    store = state_dir(run, data)
    key = (store, data['agent'])
    if cache is None:
        candidates = history_candidates(*key)
    else:
        if key not in cache:
            cache[key] = history_candidates(*key)
        candidates = cache[key]
    if latest and data.get("native_id"):
        candidates = [c for c in candidates if c["mtime"] >= data.get("created_at", 0)
                      or (c["id"] == data["native_id"] and c["cli"] == data["native_cli"])]
    elif data.get("native_id"):
        recorded = [c for c in candidates if c["id"] == data["native_id"]
                    and c["cli"] == data["native_cli"]]
        if not recorded and data.get("native_cli") == data["agent"]:
            parent = subagent_parent(store, data["agent"], data["native_id"])
            if parent is not None:
                # The run recorded a subagent's conversation (before they were left out): resume
                # the conversation that started it, or else the run's latest own one.
                recorded = [c for c in candidates if c["id"] == parent] or [
                    c for c in candidates if c["mtime"] >= data.get("created_at", 0)]
        candidates = recorded
    if not candidates:
        return None
    selected = dict(max(candidates, key=lambda c: c["mtime"]))
    selected["messages"] = []
    if preview and selected['path']:
        key = ('messages', selected['path'], selected['cli'])
        if cache is not None and key in cache:
            selected['messages'] = cache[key]
        else:
            selected['messages'] = messages(selected['path'], selected['cli'])
            if cache is not None:
                cache[key] = selected['messages']
    return selected


def _live_id(run, name, pattern):
    """A Slurm ID the run's session recorded in live/NAME, read without following links; "" when
    it is missing, unreadable or not of the form PATTERN."""
    try:
        value = safe_files.read_text(run / "live" / name, run, limit=64).strip()
    except (OSError, ValueError, UnicodeError):
        return ""
    return value if re.fullmatch(pattern, value) else ""


def job_of(run):
    """The Slurm job a run's session ran in (live/slurm_job_id.txt), read without following links."""
    return _live_id(run, "slurm_job_id.txt", r"[0-9]+(?:_[0-9]+)?")


def step_of(run):
    """The Slurm step a session of a shared (hold or --overlap) job ran as, or ""."""
    return _live_id(run, "slurm_step_id.txt", r"[0-9]+")


def hold_job_of(run):
    """The hold job a batch run was queued in (live/hold_job.txt), or ""."""
    return _live_id(run, "hold_job.txt", r"[0-9]+")


def shared(run):
    """Whether the run joined a job that outlives its session (a hold job, --overlap)."""
    if os.path.lexists(str(run / "live/hold_job.txt")):
        return True
    try:
        import run_settings
        try:
            data = json.loads(run_settings.read(run / "launch.json", run))
        except (OSError, ValueError):
            data = {}
        return bool(run_settings.shared_job(run, data if isinstance(data, dict) else {}))
    except (ImportError, OSError, ValueError):
        return False


def _ask_slurm(what, name, *args):
    """common_util.NAME(*ARGS) (looked up at call time), or None after saying that WHAT could not
    be checked when Slurm cannot be asked."""
    try:
        import common_util
        return getattr(common_util, name)(*args)
    except (RuntimeError, OSError, ImportError, ValueError) as error:
        print("resume: " + what + "を確認できませんでした（" + safe_text(str(error)) + "）", file=sys.stderr)
        return None


def running_jobs():
    """Running Slurm job IDs, or None when Slurm cannot be asked."""
    output = _ask_slurm("実行中のジョブ", "squeue_running", "%A")
    if output is None:
        return None
    return {line.strip() for line in output.splitlines() if line.strip()}


def running_steps():
    """job.step IDs of the running Slurm steps, or None when Slurm cannot be asked."""
    output = _ask_slurm("実行中のステップ", "running_steps")
    if output is None:
        return None
    return {line.strip() for line in output.splitlines() if line.strip()}


def queued_jobs():
    """{job ID: job name} of the jobs waiting to start or running, or None when Slurm cannot be asked."""
    output = _ask_slurm("開始待ちのジョブ", "queued_jobs")
    if output is None:
        return None
    jobs = {}
    for line in output.splitlines():
        job, _, name = line.strip().partition("|")
        if job:
            jobs[job] = name
    return jobs


def submitted_job(run, data):
    """The job a batch run was submitted as, from the history collector's record (outside the run),
    or "". It is known before the job starts and writes live/slurm_job_id.txt."""
    try:
        from history_export import archive_key, history_root
        path = history_root() / "jobs" / (archive_key(run.parent, data["run_id"]) + ".json")
        with path.open(encoding="utf-8") as handle:
            info = json.loads(handle.read(65536))
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        return ""
    if not isinstance(info, dict) or info.get("hold"):
        return ""
    job = str(info.get("job_ref", "")).split(";", 1)[0]
    return job if re.fullmatch(r"[0-9]+", job) else ""


def waiting_job(run, data, queued):
    """The queued job of a run whose session has not started yet (live/slurm_job_id.txt is still
    empty): an interactive srun is named agentrun-<run name>, a batch job is found by the ID sbatch
    returned. "" when none is queued."""
    name = ("agentrun-" + run.name)[:120]
    for job, job_name in queued.items():
        if job_name == name:
            return job
    job = submitted_job(run, data)
    return job if job and job in queued else ""


def unique(paths):
    seen, result = set(), []
    for path in paths:
        key = os.path.realpath(str(path))
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def running_with(run, data):
    """Runs in this runs folder that continue the same conversation (session_key) and are running
    now: two CLIs writing the same history at once would mix or break it. A run whose state cannot
    be checked (Slurm unreachable) is not counted, with a warning.

    A session on a shared job (hold, --overlap) is running while its step is: the job itself goes
    on after the session (and after a launcher that died and left the run's home behind). A run of
    its own job that has not started yet counts while that job is queued (waiting_job)."""
    from common_util import live

    found, cached = [], {}

    def ask(kind):
        if kind not in cached:
            cached[kind] = {"steps": running_steps, "queued": queued_jobs}.get(kind, running_jobs)()
        return cached[kind]

    for other in unique([run] + runs(run.parent)):
        if not live(other):
            continue
        try:
            other_data = manifest(other)
            if other_data["session_key"] != data["session_key"]:
                continue
        except (ValueError, OSError, KeyError):
            continue
        is_shared = shared(other)
        # A batch run queued in a hold job has no job ID of its own yet: the hold job stands for it.
        job = job_of(other) or (hold_job_of(other) if is_shared else "")
        if not job:
            # Its own job has not started yet (srun or sbatch waiting for resources): it will run
            # this conversation as soon as it starts.
            queued = None if is_shared else ask("queued")
            waiting = waiting_job(other, other_data, queued) if queued else ""
            if waiting:
                found.append(f"{other.name}（job {waiting}、開始待ちまたは実行中）")
            continue
        step = step_of(other) if is_shared else ""
        if step:
            steps = ask("steps")
            if steps is not None and (job + "." + step) in steps:
                found.append(f"{other.name}（job {job} の step {step}）")
        else:
            jobs = ask("jobs")
            if jobs is not None and job in jobs:
                found.append(f"{other.name}（job {job}）")
    return found


def refuse_if_running(run, data):
    busy = running_with(run, data)
    if busy:
        raise ValueError("この会話はまだ実行中の run で使われています: " + "、".join(safe_text(b) for b in busy)
                         + "。同じ会話を 2 つのセッションで同時に書くと履歴が壊れるので、その run が終わってから再開してください")


def safe_text(text):
    # 会話中の ANSI/制御コードを端末コマンドとして実行させない。
    return "".join(c for c in text if c == "\n" or not unicodedata.category(c).startswith("C"))


def safe_label(value):
    """safe_text on one line, with every run of whitespace collapsed to one space."""
    return " ".join(safe_text(str(value)).split())


def safe_line(value):
    """safe_text on one line that keeps the column spacing (safe_label would collapse it)."""
    return safe_text(str(value)).replace("\n", " ")


def describe(run, cache=None):
    try:
        data = manifest(run)
        session = discover(run, data, cache=cache)
        reason = "再開可能" if session else "会話履歴なし"
        recent = session["messages"] if session else []
        snippet = (recent[-1]["role"] + ": " + recent[-1]["text"]) if recent else "末尾の発言なし"
        return data, session, f'{safe_text(data["run_id"])}  {data["agent"]}  [{reason}]  ' + " ".join(safe_text(snippet).split())[:120]
    except (ValueError, OSError, TypeError, AttributeError) as error:
        return None, None, f"{safe_text(run.name)}  [再開不可: {safe_text(str(error))}]"


def runs(parent):
    return sorted((p for p in parent.iterdir() if p.is_dir() and not p.is_symlink()
                   and not p.name.startswith(".")), key=lambda p: p.name, reverse=True) if parent.is_dir() else []


def choices(parent, available_only=False):
    """Keep the newest launch of each native conversation, including after rename."""
    cache = {}
    candidates = [(path, describe(path, cache)) for path in runs(parent)]

    def recency(item):
        path, (data, _, _) = item
        timestamp = data.get("created_at", 0) if data else 0
        if not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
            timestamp = 0
        return timestamp, data["run_id"] if data else path.name

    seen = set()
    result = []
    for path, info in sorted(candidates, key=recency, reverse=True):
        data, session, _ = info
        if available_only and not session:
            continue
        if data:
            key = (data["agent"], data["repo"], session["cli"], session["id"]) if session else (
                data["agent"], data["repo"], "unavailable", data["session_key"])
            if key in seen:
                continue
            seen.add(key)
        result.append((path, info))
    return result


def resolve(parent, target):
    path = Path(target)
    if path.is_dir():
        return path.resolve()
    if (parent / target).is_dir():
        return (parent / target).resolve()
    matches = []
    for path in runs(parent):
        data = read_json(path / "session.json")
        if isinstance(data, dict) and data.get("run_id") == target:
            matches.append(path)
    if len(matches) == 1:
        return matches[0]
    raise ValueError("run ID が見つかりません: " + target)


def command(run):
    data = manifest(run)
    ident = data.get("native_id")
    cli = data.get("native_cli")
    if cli != data["agent"]:
        raise ValueError("Session CLI does not match its agent")
    if not ident or not NATIVE_ID.fullmatch(ident):
        raise ValueError("再開用の会話 ID がありません")
    if cli == "codex":
        cmd = ["codex", "resume", ident, "--dangerously-bypass-approvals-and-sandbox",
               "--dangerously-bypass-hook-trust", "--cd", "/workspace",
               "-c", 'sqlite_home="/home/sandbox/.codex/sqlite"']
    elif cli == "claude":
        cmd = ["claude", "--resume", ident, "--dangerously-skip-permissions"]
    elif cli == "antigravity":
        cmd = ["agy", "--conversation", ident, "--dangerously-skip-permissions"]
    else:
        raise ValueError("未対応の CLI: " + str(cli))
    return "cd /workspace && " + shlex.join(cmd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "mounts", "command", "finalize", "list", "pick", "choices", "resolve", "preview", "fields"))
    parser.add_argument("path", type=Path)
    parser.add_argument("args", nargs="*")
    parser.add_argument("--exit-code", type=int)
    parser.add_argument("--switched-from", type=Path)
    args = parser.parse_args()
    run = args.path.resolve()
    if args.action == "init":
        init(run, *args.args[:3], source=Path(args.args[3]).resolve() if len(args.args) > 3 else None,
             switched_from=args.switched_from.resolve() if args.switched_from else None)
    elif args.action == "mounts":
        data = manifest(run) if (run / "session.json").is_file() else {
            "agent": args.args[0], "session_key": run.name}
        for rel in MOUNTS[data["agent"]]:
            print(str(state_dir(run, data) / rel) + "\t/home/sandbox/" + rel)
        print(str(state_dir(run, data) / "reviewers") + "\t/reviewer-sessions")
    elif args.action == "command":
        print(command(run))
    elif args.action == "finalize":
        data = manifest(run)
        if args.exit_code is not None:
            code = args.exit_code
            # live/ is writable from the container: no link there is read or written through.
            safe_files.write(run / 'live/exit_code.txt', f'{code}\n', run, mode=0o644)
            try:
                status = json.loads(safe_files.read_text(run / 'live/status.json', run, limit=65536))
            except (OSError, ValueError, UnicodeError):
                status = {}
            if not isinstance(status, dict):
                status = {}
            status.update(status='success' if code == 0 else 'timeout' if code == 124 else 'failed',
                          exit_code=code, agent=data['agent'], mode=data['mode'])
            try:
                status['job_id'] = safe_files.read_text(run / 'live/slurm_job_id.txt', run, limit=256).strip()
            except (OSError, ValueError, UnicodeError):
                pass
            safe_files.write(run / 'live/status.json', json.dumps(status) + '\n', run, mode=0o644)
        session = discover(run, data, latest=True, preview=False)
        if session:
            data.update(native_id=session["id"], native_cli=session["cli"])
            save(run, data)
    elif args.action == "fields":
        data = manifest(run)
        if not discover(run, data):
            raise ValueError("再開可能な会話履歴がありません")
        # resume (CLI and wizard) reads the fields before its confirmation: refuse here, before
        # a second session is started on the same conversation files.
        refuse_if_running(run, data)
        for key in ("agent", "repo", "mode"):
            value = data[key]
            if "\n" in value or "\r" in value:
                raise ValueError("セッション情報に不正な改行があります")
            print(value)
    elif args.action == "resolve":
        print(resolve(run, args.args[0]))
    elif args.action == "preview":
        data, session, label = describe(run)
        print(label)
        for item in session["messages"] if session else []:
            print("\n[" + item["role"] + "]\n" + safe_text(item["text"]))
    elif args.action == "list":
        for _, info in choices(run):
            print(info[2])
    elif args.action in ("pick", "choices"):
        candidates = choices(run, available_only=True)
        if not candidates:
            raise ValueError("再開可能な run がありません。導入後に開始した会話が対象です")
        if args.action == "choices":
            for _, info in candidates:
                print(info[2])
            return
        if not sys.stdin.isatty():
            raise ValueError("選択には端末が必要です。resume --list または resume RUN_ID を使ってください")
        for n, (_, info) in enumerate(candidates, 1):
            print(f"{n:>3}. {info[2]}", file=sys.stderr)
        while True:
            print("番号または run ID（q で終了）: ", end="", file=sys.stderr, flush=True)
            answer = sys.stdin.readline().strip()
            if not answer or answer == "q":
                raise ValueError("選択を中止しました")
            for n, (path, info) in enumerate(candidates, 1):
                if answer in (str(n), info[0]["run_id"], path.name):
                    print(path)
                    return
            # Explicit historical IDs retain their own saved launch settings.
            try:
                path = resolve(run, answer)
            except ValueError:
                path = None
            if path is not None and describe(path)[1]:
                print(path)
                return
            print("一覧の番号か run ID を入力してください", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        print("resume: " + safe_text(str(error)), file=sys.stderr)
        sys.exit(2)
