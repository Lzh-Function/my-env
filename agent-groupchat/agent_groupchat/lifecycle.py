"""`agentgroup lifecycle ACTION`: what `agentrun stop-all` / `resume-all` ask the group chat (the
manifest's "lifecycle" command). agentrun runs it with stdin from /dev/null: it never asks or attaches.

  running                     the groups running now: {"items": [...]} on stdout
  stranded                    the groups an unplanned end cut off (not running now, not resumed since)
  stop ID...                  stop those groups (the moderator first, then the sessions)
  resume --overlap JOB ID...  resume those groups inside job JOB, without attaching

An item is {"id": the group's folder (absolute), "title", "job", "partition", "runs": the member runs
the group continues from}; agentrun leaves those runs to the group. stop and resume print what they
do and exit 0 when every group was done, 1 when some were not, 2 on an error (entry() in cli).
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from pathlib import Path

from . import chat, launch
from .asker import agentrun_module
from .chat import Group


def groups() -> list[Group]:
    """Every group (groups/, then v1.0.0's overseer/groups/); none when no shared folder is set.

    Only real folders, as their resolved path: overseer/groups/ is writable from the sessions, and a
    link there could name another group (twice, through a path its container controls) or any folder."""
    if agentrun_module("overseer").shared_dir() is None:
        return []
    found, seen = [], set()
    for group in chat.groups_in(*launch.group_parents()):
        try:
            if group.folder.is_symlink():
                continue
            real = os.path.realpath(str(group.folder))
            if os.path.dirname(real) != os.path.realpath(str(group.folder.parent)):
                continue
        except (OSError, ValueError):
            continue
        if real not in seen:  # overseer/groups/ itself a link to groups/, say
            seen.add(real)
            found.append(Group(Path(real)))
    return found


def running(group: Group) -> bool:
    """The group's moderator or one of its sessions runs (its tmux session alone does not count:
    group.json may name a session another group has now)."""
    return group.moderated() or bool(launch.running_members(group))


def member_runs(group: Group) -> list[Path]:
    """The runs the group continues its models' conversations from (resolved, existing). Of a group
    still in overseer/groups/ (writable from the sessions) only runs in the overseer's run folder."""
    shared = launch.shared_folder() if launch.is_legacy(group) else None
    runs = []
    for agent in group.members:
        run = group.resume_run(agent)
        if run is None or not run.is_dir() or (shared is not None and not launch.is_overseer_run(run, shared)):
            continue
        run = run.resolve()
        if run not in runs:
            runs.append(run)
    return runs


def job_of(settings: dict) -> str:
    job = str(settings.get("job") or "")
    return job if re.fullmatch(r"\d+", job) else ""


def last_seen(group: Group) -> float:
    """When the group last showed life: the moderator's last heartbeat, or the last line of the record."""
    times = []
    try:
        times.append(float((group.folder / chat.HEARTBEAT).read_text()))
    except (OSError, ValueError):
        pass
    entries = group.entries()
    if entries and isinstance(entries[-1].get("at"), (int, float)):
        times.append(float(entries[-1]["at"]))
    return max(times) if times else 0.0


def item(group: Group, partition: str, when: float = 0.0) -> dict:
    settings = group.settings()
    title = f"{group.name}（{'・'.join(settings['members'])}）"
    if when:
        try:
            title += f" 最後の動き {datetime.fromtimestamp(when).strftime('%Y-%m-%d %H:%M')}"
        except (OverflowError, ValueError, OSError):
            pass
    return {"id": os.path.realpath(str(group.folder)), "title": title, "job": job_of(settings),
            "partition": partition, "runs": [str(run) for run in member_runs(group)]}


def unreadable(group: Group, error: Exception) -> None:
    print(f"グループ {group.name} を読めなかったので飛ばしました: {error}", file=sys.stderr)


def unique_items(items: list[dict]) -> list[dict]:
    """Each group once (by ID)."""
    seen, kept = set(), []
    for entry in items:
        if entry["id"] not in seen:
            seen.add(entry["id"])
            kept.append(entry)
    return kept


def unique_ids(ids: list[str]) -> list[str]:
    """Each ID once (by resolved path): a group is never stopped or resumed twice in one call."""
    seen, kept = set(), []
    for ident in ids:
        key = os.path.realpath(ident) if os.path.isabs(ident) else ident
        if key not in seen:
            seen.add(key)
            kept.append(ident)
    return kept


def list_running() -> list[dict]:
    found = groups()
    if not found:
        return []
    hold = launch.hold_module()
    try:
        holders = {record["job"]: record for record in hold.holders(hold.ALL_STATES)}
    except RuntimeError as error:
        print(f"確保ジョブを確かめられませんでした（パーティションは空にします）: {error}", file=sys.stderr)
        holders = {}
    items = []
    for group in found:
        try:
            if running(group):
                record = holders.get(job_of(group.settings()))
                items.append(item(group, record["partition"] if record else ""))
        except Exception as error:  # noqa: BLE001 - one group (a folder a session can write, too) never hides the others
            unreadable(group, error)
    return unique_items(items)


def slurm_answers(hold) -> None:
    """step_gone() takes a Slurm that does not answer for a step still running: every session cut
    off would look alive. So nothing is judged then."""
    try:
        hold.query(["squeue", "--noheader", "--user", str(os.getuid()), "--format=%A"])
    except RuntimeError as error:
        raise RuntimeError(f"Slurm が応答しないので、途中で切れたグループを確かめられません: {error}") from None


def cut_off(group: Group) -> bool:
    """The group was running when everything ended: its moderator's heartbeat is still there (the
    moderator removes it whenever it ends normally, on SIGTERM too), or a member's session did not
    clean up although its step has gone (its launcher on the login node died)."""
    from common_util import live

    if (group.folder / chat.HEARTBEAT).is_file():
        return True  # and not fresh: the group is not running (checked first)
    for agent in group.members:
        run = group.member_run(agent)
        if run is not None and live(run) and launch.step_gone(run):
            return True
    return False


def resumed(group: Group, hold) -> bool:
    """A member's conversation was continued since (a later run of it exists): the group was resumed,
    or the session was resumed on its own."""
    sessions = agentrun_module("sessions")
    for run in member_runs(group):
        try:
            sessions.manifest(run)
        except (OSError, ValueError):
            continue  # never got as far as saving its session: nothing continued it
        if hold.resumed_since(run):
            return True
    return False


def ended_partition(hold, job: str, ended: list) -> str:
    """The partition of the ended hold job JOB, from its folder's hold.json; "" when not found."""
    if not job:
        return ""
    for _folder, record in ended:
        if str(record.get("job")) == job:
            partition = str(record.get("partition") or "")
            return partition if hold.PARTITION_FORM.fullmatch(partition) else ""
    return ""


def list_stranded() -> list[dict]:
    found = groups()
    if not found:
        return []
    hold = launch.hold_module()
    slurm_answers(hold)
    ended = None
    items = []
    for group in found:
        try:
            # A group still in overseer/groups/ is not taken: its heartbeat and members/ could be
            # written from the sessions. agentrun group resume still resumes it by hand.
            if launch.is_legacy(group) or running(group) or not cut_off(group) or resumed(group, hold):
                continue
            if ended is None:
                ended = hold.ended_folders()
            items.append(item(group, ended_partition(hold, job_of(group.settings()), ended), last_seen(group)))
        except Exception as error:  # noqa: BLE001 - as in list_running
            unreadable(group, error)
    return unique_items(items)


def same_group(a: Path, b: Path) -> bool:
    return os.path.realpath(str(a)) == os.path.realpath(str(b))


def moved_to(path: Path, found: list[Group]) -> Group | None:
    """A group of overseer/groups/ that a resume moved to groups/ since its ID was noted (the old
    folder is now .moved-NAME there): the group in groups/ made from it, with the same name (or
    NAME-N) and, when the old group.json can be read, the same members and creation time."""
    if not same_group(path.parent, chat.legacy_parent(launch.shared_folder())):
        return None
    try:
        old = chat.read_json(path.parent / f".moved-{path.name}" / "group.json")
    except (OSError, ValueError):
        old = None
    parent = launch.groups_parent()
    candidates = [group for group in found if same_group(group.folder.parent, parent)
                  and re.fullmatch(re.escape(path.name) + r"(-\d+)?", group.name)]
    if isinstance(old, dict) and "created_at" in old:
        kept = []
        for group in candidates:
            try:
                settings = group.settings()
            except ValueError:
                continue
            if settings.get("created_at") == old["created_at"] and settings["members"] == old.get("members"):
                kept.append(group)
        candidates = kept
    return candidates[0] if len(candidates) == 1 else None


def locate(ident: str) -> Group | None:
    """The group an ID names: one of the known groups (an ID is never taken as any other folder)."""
    path = Path(ident).expanduser()
    if not path.is_absolute():
        return None
    found = groups()
    for group in found:
        if same_group(group.folder, path):
            return group
    return moved_to(path, found) if found else None


def stop(ids: list[str]) -> int:
    failed = 0
    for ident in unique_ids(ids):
        group = locate(ident)
        if group is None:
            print(f"グループが見つかりません: {ident}")
            failed += 1
            continue
        print(f"グループ {group.name} を止めます。", flush=True)
        try:
            launch.stop(group, yes=True)
            alive = launch.running_members(group)
            moderated = group.moderated()
        except (ValueError, RuntimeError, OSError) as error:
            print(f"グループ {group.name} を止められませんでした: {error}")
            failed += 1
            continue
        if alive or moderated:
            left = (["司会"] if moderated else []) + alive
            print(f"グループ {group.name} はまだ止まっていません: {', '.join(left)}")
            failed += 1
    return 1 if failed else 0


def resume(job: str, ids: list[str]) -> int:
    if not re.fullmatch(r"\d+", job):
        raise ValueError(f"--overlap にはジョブ ID を指定してください: {job}")
    failed = 0
    for ident in unique_ids(ids):
        group = locate(ident)
        if group is None:
            print(f"グループが見つかりません: {ident}")
            failed += 1
            continue
        try:
            if running(group):
                print(f"グループ {group.name} はもう動いているので、再開しませんでした。")
                continue
            print(f"グループ {group.name} を確保ジョブ {job} の中で再開します。", flush=True)
            # A group still in overseer/groups/ is moved to groups/ by resume, as by hand.
            code = launch.resume(group, job, "", True, False)
        except (ValueError, RuntimeError, OSError) as error:
            print(f"グループ {group.name} を再開できませんでした: {error}")
            failed += 1
            continue
        if code:
            failed += 1
    return 1 if failed else 0


__all__ = ["list_running", "list_stranded", "stop", "resume"]
