"""v1.0.5: agentrun stop-all / resume-all（全部止めて記録し、あとで全部再開する）を mock Slurm で確かめる。"""

import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from test_hold import HOLD, HoldBase
from test_overlap import LAUNCHER
from test_sessions import sessions

sys.path.insert(0, str(LAUNCHER.parent))
import extensions  # noqa: E402
import hold  # noqa: E402
import all_sessions  # noqa: E402
import tmux_windows  # noqa: E402

HELPER = LAUNCHER.with_name("all_sessions.py")

# squeue for every question agentrun asks: jobs (any --states, --name, --jobs, any --format) and
# steps (--steps, from TEST_SLURM_STEPS {"JOB.STEP": "name"}).
MOCK_SQUEUE = r'''#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
assert "--user" in args, args
def value(prefix):
    return next((a.split("=", 1)[1] for a in args if a.startswith(prefix)), None)
def after(flag):
    return args[args.index(flag) + 1] if flag in args else None
fmt = value("--format=") or "%A"
jobs = json.loads(open(os.environ["TEST_SLURM_JOBS"]).read())
steps_file = os.environ.get("TEST_SLURM_STEPS", "")
steps = json.loads(open(steps_file).read()) if steps_file and os.path.exists(steps_file) else {}
wanted = after("--jobs")
if "--steps" in args:
    for ident, name in steps.items():
        if wanted and ident.split(".", 1)[0] != wanted:
            continue
        if ident.split(".", 1)[0] in jobs:
            print(re.sub(r"%[A-Za-z]", lambda m: {"%i": ident, "%j": name}.get(m.group(0), ""), fmt))
    sys.exit(0)
if wanted and wanted not in jobs:
    print("slurm_load_jobs error: Invalid job id specified", file=sys.stderr)
    sys.exit(1)
states, name = value("--states="), after("--name")
for job, j in jobs.items():
    state = j.get("state", "RUNNING")
    if states and states != "all" and state not in states.split(","):
        continue
    if (name and j.get("name") != name) or (wanted and job != wanted):
        continue
    fields = {"%A": job, "%T": state, "%P": j.get("partition", "gpu"), "%C": str(j.get("cpus", 8)),
              "%b": "gres/gpu:2", "%l": "2:00:00", "%L": "1:50:00", "%M": "10:00", "%N": "node01",
              "%Z": j.get("workdir", "/nowhere"), "%j": j.get("name", "")}
    print(re.sub(r"%[A-Za-z]", lambda m: fields.get(m.group(0), ""), fmt))
'''

# scancel that logs, and (TEST_SCANCEL_ENDS=1) ends what it cancels the way the launcher would:
# the job leaves the queue, and each session of it (or of that step) saves and removes its home.
MOCK_SCANCEL = r'''#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
with open(os.environ["TEST_SCANCEL_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\n")
job, _, step = sys.argv[-1].partition(".")
path = Path(os.environ["TEST_SLURM_JOBS"])
jobs = json.loads(path.read_text())
if not step:
    jobs.pop(job, None)
    path.write_text(json.dumps(jobs))
if os.environ.get("TEST_SCANCEL_ENDS") == "1":
    for found in Path(os.environ["TEST_RUNS_ROOT"]).glob("**/live/slurm_job_id.txt"):
        run = found.parent.parent
        if found.read_text().strip() != job:
            continue
        if step and (run / "live/slurm_step_id.txt").read_text().strip() != step:
            continue
        (run / "live/exit_code.txt").write_text("143\n")
        shutil.rmtree(run / "home", ignore_errors=True)
'''

# An extension's lifecycle command: logs what it was asked (and that the record was there), lists
# TEST_LIFECYCLE_ITEMS / TEST_LIFECYCLE_STRANDED, stops (as a group stop would) and resumes.
LIFECYCLE = r'''#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
action = sys.argv[2]
records = list((Path.home() / ".agentrun/stop-all").glob("*.json"))
with open(os.environ["TEST_LIFECYCLE_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "root": os.environ.get("AGENTRUN_ROOT"),
                          "launcher": os.environ.get("AGENTRUN_LAUNCHER"), "stdin": sys.stdin.read(),
                          "record": bool(records)}) + "\n")
if os.environ.get("TEST_LIFECYCLE_BROKEN") == "1":
    print("this is not JSON")
    sys.exit(0)
if action in ("running", "stranded"):
    source = os.environ.get("TEST_LIFECYCLE_ITEMS" if action == "running" else "TEST_LIFECYCLE_STRANDED", "")
    print(open(source).read() if source and os.path.exists(source) else json.dumps({"items": []}))
elif action == "stop":
    with open(os.environ["TEST_SCANCEL_LOG"], "a") as log:
        log.write("lifecycle stop " + " ".join(sys.argv[3:]) + "\n")
    items = json.loads(open(os.environ["TEST_LIFECYCLE_ITEMS"]).read())["items"]
    for item in items:
        for run in item["runs"]:
            shutil.rmtree(Path(run) / "home", ignore_errors=True)
    print("グループを止めました。")
elif action == "resume":
    order = os.environ.get("TEST_ORDER_LOG")
    if order:
        with open(order, "a") as log:
            log.write("lifecycle " + " ".join(sys.argv[2:]) + "\n")
    print("tmux のセッション agentrun-group を作りました。tmux attach -t agentrun-group で開きます。")
'''


class AllSessionsBase(HoldBase):
    def setUp(self):
        super().setUp()
        for name, text in (("squeue", MOCK_SQUEUE), ("scancel", MOCK_SCANCEL)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.steps = self.root / "steps.json"
        self.steps.write_text("{}")
        self.lifecycle_log = self.root / "lifecycle.log"
        self.items = self.root / "items.json"
        self.stranded_items = self.root / "stranded.json"
        self.env.update(TEST_SLURM_STEPS=str(self.steps), TEST_RUNS_ROOT=str(self.root),
                        TEST_LIFECYCLE_LOG=str(self.lifecycle_log), TEST_LIFECYCLE_ITEMS=str(self.items),
                        TEST_LIFECYCLE_STRANDED=str(self.stranded_items),
                        AGENTRUN_EXTENSIONS_FILE=str(self.root / "extensions.json"))
        self.env.pop("AGENTRUN_SHARED_DIR", None)
        self.home = Path(self.env["HOME"])
        (self.folder / "hold.json").write_text(json.dumps({"job": HOLD, "partition": "gpu", "time": "1-00:00:00",
                                                           "submitted_at": time.time() - 600}))
        known = self.home / ".agentrun/hold-folders.txt"
        known.parent.mkdir(parents=True, exist_ok=True)
        known.write_text(f"{self.folder.resolve()}\n")

    def extension(self, items=()):
        folder = self.root / "fake group"
        (folder / "bin").mkdir(parents=True)
        (folder / "bin/life").write_text(LIFECYCLE)
        (folder / "bin/life").chmod(0o755)
        (folder / "agentrun-extension.json").write_text(json.dumps({"name": "fake-group",
                                                                     "lifecycle": "bin/life lifecycle"}))
        (self.root / "extensions.json").write_text(json.dumps({"extensions": [str(folder)]}))
        self.items.write_text(json.dumps({"items": list(items)}))
        return folder

    def set_steps(self, steps):
        self.steps.write_text(json.dumps(steps))

    def register(self, run):
        """The launch registry entry the launcher writes as it stages a session's credentials."""
        registry = self.home / ".agentrun/active-runs"
        registry.mkdir(parents=True, exist_ok=True)
        link = registry / Path(run).name
        if not os.path.lexists(link):
            link.symlink_to(Path(run).resolve(), target_is_directory=True)

    def session(self, name, job, step="0", agent="codex", overlap=False, overseer=False, group="", batch="",
                registered=True):
        run = self.root / ".agent-runs" / name
        sessions.init(run, agent, str(self.second), "assist")
        if registered:
            self.register(run)
        (run / "live").mkdir(exist_ok=True)
        (run / "home").mkdir(exist_ok=True)
        (run / "live/slurm_job_id.txt").write_text(job + "\n")
        (run / "live/slurm_step_id.txt").write_text(step + "\n")
        (run / "live/exit_code.txt").write_text("")
        capsule = [f"run_id: {name}", "mode: assist", f"agent: {agent}"]
        if overlap:
            capsule.append(f"overlap_job: {job}")
        capsule.append(f"overseer: {'true' if overseer or group else 'false'}")
        (run / "capsule.yaml").write_text("\n".join(capsule) + "\n")
        if overseer or group:
            marker = {"version": 1, "shared": str(self.root / "shared")}
            if group:
                marker["group"] = group
            (run / "overseer.json").write_text(json.dumps(marker))
        if batch == "hold":
            (run / "live/hold_job.txt").write_text(job + "\n")
        elif batch == "own":
            from history_export import archive_key
            jobs = self.root / "central-history/jobs"
            jobs.mkdir(parents=True, exist_ok=True)
            (jobs / (archive_key(run.parent, name) + ".json")).write_text(json.dumps({"job_ref": job}))
        return run.resolve()

    def everything(self):
        """A hold job with a session and a group chat's member, a session of its own job, one overlapped
        onto a job of the person's, two batch runs and a job agentrun does not know."""
        jobs = {HOLD: {"name": "agentrun-hold", "state": "RUNNING", "partition": "gpu", "cpus": 8,
                       "workdir": str(self.folder)},
                "9001": {"name": "my-own-job"}, "8100": {"name": "train"}}
        held = self.session("20261201_090000_assist_codex_held", HOLD, step="3")
        member = self.session("20261201_090100_assist_claude_member", HOLD, step="4", agent="claude",
                              group=str(self.root / "shared/groups/g1"))
        own = self.session("20261201_090200_assist_codex_own", "8001")
        jobs["8001"] = {"name": f"agentrun-{own.name}"}
        boss = self.session("20261201_090300_assist_claude_boss", "8002", agent="claude", overseer=True)
        jobs["8002"] = {"name": f"agentrun-{boss.name}"}
        lap = self.session("20261201_090400_assist_codex_lap", "9001", step="2", overlap=True)
        queued = self.session("20261201_090500_experiment_codex_queued", HOLD, step="5", batch="hold")
        batch = self.session("20261201_090600_experiment_codex_batch", "8003", batch="own")
        jobs["8003"] = {"name": "agentrun-experiment-codex"}
        self.set_jobs(jobs)
        self.set_steps({f"{HOLD}.3": f"agentrun-{held.name}", f"{HOLD}.4": f"agentrun-{member.name}",
                        f"{HOLD}.5": f"agentrun-{queued.name}", "9001.2": f"agentrun-{lap.name}",
                        "8001.0": f"agentrun-{own.name}", "8002.0": f"agentrun-{boss.name}"})
        group = {"id": str(self.root / "shared/groups/g1"), "title": "g1 (claude)", "job": HOLD, "partition": "gpu",
                 "runs": [str(member)]}
        self.extension([group])
        return {"held": held, "member": member, "own": own, "boss": boss, "lap": lap, "queued": queued,
                "batch": batch, "group": group}

    def tool(self, *args, expected=0, timeout=60):
        result = subprocess.run(["python3", str(HELPER), *map(str, args)], capture_output=True, text=True,
                                env=self.env, cwd=self.root, timeout=timeout, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def lifecycle_calls(self):
        if not self.lifecycle_log.exists():
            return []
        return [json.loads(line) for line in self.lifecycle_log.read_text().splitlines()]

    def records(self):
        return sorted((self.home / ".agentrun/stop-all").glob("*.json"))


class StopAllTests(AllSessionsBase):
    def test_the_plan_lists_everything_and_a_dry_run_changes_nothing(self):
        runs = self.everything()
        output = self.tool("stop", "--dry-run").stdout
        self.assertIn("拡張が動かしているもの 1 件", output)
        self.assertIn("[fake-group] g1 (claude)（job 7001）", output)
        self.assertIn("確保ジョブ 1 件", output)
        self.assertIn(f"job {HOLD}  partition=gpu  制限時間 1-00:00:00", output)
        self.assertIn(runs["held"].name, output.split("専用のジョブ")[0])
        self.assertNotIn(runs["member"].name, output)  # the extension stops it
        self.assertIn("専用のジョブで動いている対話セッション 2 件", output)
        self.assertIn(f"job 8001  {runs['own'].name}", output)
        self.assertIn("ほかのジョブに overlap している対話セッション 1 件", output)
        self.assertIn(f"job 9001 の step 2  {runs['lap'].name}", output)
        self.assertIn("一括実行（--submit）2 件（止めません", output)
        self.assertIn(f"{runs['queued'].name}（確保ジョブ {HOLD}", output)
        self.assertIn(f"{runs['batch'].name}（ジョブ 8003", output)
        self.assertIn("job 8100  train", output)
        self.assertNotIn("job 9001  my-own-job", output)  # the job the overlapped session is in
        self.assertIn("--dry-run", output)
        self.assertEqual(self.records(), [])
        self.assertFalse(self.scancel_log.exists())
        self.assertEqual([call["argv"] for call in self.lifecycle_calls()], [["lifecycle", "running"]])

    def test_without_a_terminal_it_asks_for_yes_and_nothing_found_is_not_an_error(self):
        self.everything()
        result = self.tool("stop", expected=2)
        self.assertIn("stop-all: 確認のため端末から実行するか、--yes を付けてください", result.stderr)
        self.assertEqual(self.records(), [])
        self.assertFalse(self.scancel_log.exists())
        # Nothing running: said so, no record.
        self.set_jobs({})
        (self.root / "extensions.json").unlink()
        output = self.tool("stop").stdout
        self.assertIn("止めるものはありません", output)
        self.assertEqual(self.records(), [])

    def test_the_record_is_written_first_then_everything_stops_in_order_and_is_waited_for(self):
        runs = self.everything()
        self.env["TEST_SCANCEL_ENDS"] = "1"
        output = self.tool("stop", "--yes", "--wait", "30").stdout
        # The record, private to the person.
        records = self.records()
        self.assertEqual(len(records), 1)
        self.assertEqual(stat.S_IMODE(records[0].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(records[0].parent.stat().st_mode), 0o700)
        self.assertIn(f"止める前の記録: {records[0]}", output)
        self.assertIn("agentrun resume-all を実行すると再開します", output)
        record = json.loads(records[0].read_text())
        self.assertIsNone(record["resumed_at"])
        self.assertEqual(record["hold_jobs"], [{"job": HOLD, "partition": "gpu", "time": "1-00:00:00",
                                                "folder": str(self.folder.resolve())}])
        kinds = {Path(entry["run"]).name: (entry["kind"], entry["job"], entry["overseer"], entry["hold_folder"])
                 for entry in record["sessions"]}
        self.assertEqual(kinds, {runs["held"].name: ("hold", HOLD, False, str(self.folder.resolve())),
                                 runs["own"].name: ("own", "8001", False, None),
                                 runs["boss"].name: ("own", "8002", True, None),
                                 runs["lap"].name: ("overlap", "9001", False, None)})
        self.assertEqual(record["extensions"], [dict(runs["group"], extension="fake-group")])
        self.assertEqual(sorted(Path(entry["run"]).name for entry in record["batch"]),
                         sorted([runs["queued"].name, runs["batch"].name]))
        # The extension first (and only after the record was there), then the hold job, then the
        # sessions of their own jobs, then the overlapped step. Batch runs are not stopped.
        stop = [call for call in self.lifecycle_calls() if call["argv"][1] == "stop"]
        self.assertEqual(stop[0]["argv"], ["lifecycle", "stop", runs["group"]["id"]])
        self.assertTrue(stop[0]["record"])
        self.assertEqual(stop[0]["root"], str(LAUNCHER.parents[2]))
        self.assertEqual(stop[0]["launcher"], str(LAUNCHER))
        self.assertEqual(stop[0]["stdin"], "")
        self.assertEqual(self.scancel_log.read_text().splitlines(),
                         [f"lifecycle stop {runs['group']['id']}", HOLD, "8001", "8002", "9001.2"])
        self.assertIn("  グループを止めました。", output)
        self.assertIn("後片付けが終わりました", output)
        for name in ("held", "member", "own", "boss", "lap"):
            self.assertFalse((runs[name] / "home").exists(), name)
        self.assertTrue((runs["batch"] / "home").exists())

    def test_a_job_slurm_does_not_name_after_its_run_is_not_cancelled(self):
        own = self.session("20261201_090200_assist_codex_own", "8001")
        self.set_jobs({"8001": {"name": "someone-elses-job"}})
        self.env["TEST_SCANCEL_ENDS"] = "1"
        result = self.tool("stop", "--yes", "--wait", "5", expected=1)
        self.assertIn(f"job 8001 は {own.name} のジョブとして Slurm に見つからないので、止めません", result.stdout)
        self.assertIn(f"止められなかったもの: {own.name}", result.stdout)
        self.assertFalse(self.scancel_log.exists())
        self.assertTrue((own / "home").exists())
        self.assertNotIn("後片付けが終わっていない", result.stdout)  # a session not stopped is not waited for

    def test_waiting_can_be_skipped_and_a_session_still_cleaning_up_is_named(self):
        own = self.session("20261201_090200_assist_codex_own", "8001")
        self.set_jobs({"8001": {"name": f"agentrun-{own.name}"}})
        output = self.tool("stop", "--yes", "--wait", "0").stdout
        self.assertIn("待ちません（--wait 0）", output)
        self.assertEqual(self.scancel_log.read_text(), "8001\n")
        self.set_jobs({"8001": {"name": f"agentrun-{own.name}"}})
        began = time.monotonic()
        result = self.tool("stop", "--yes", "--wait", "1", expected=1)
        self.assertLess(time.monotonic() - began, 20)
        self.assertIn(f"後片付けが終わっていないセッションがあります: {own.name}", result.stdout)

    def test_an_extension_that_does_not_answer_is_left_out_with_a_message(self):
        own = self.session("20261201_090200_assist_codex_own", "8001")
        self.set_jobs({"8001": {"name": f"agentrun-{own.name}"}})
        self.extension([])
        self.env["TEST_LIFECYCLE_BROKEN"] = "1"
        output = self.tool("stop", "--dry-run").stdout
        self.assertIn("拡張 fake-group の状態を確かめられませんでした", output)
        self.assertIn(f"job 8001  {own.name}", output)

    def test_slurm_must_answer(self):
        (self.bin / "squeue").write_text("#!/bin/sh\necho 'slurm_load_jobs error: Unable to contact slurm controller' >&2\n"
                                         "exit 1\n")
        result = self.tool("stop", "--yes", expected=2)
        self.assertIn("stop-all: Slurm に問い合わせできないので", result.stderr)
        result = self.tool("resume", "--yes", "--dry-run", expected=2)
        self.assertIn("resume-all: Slurm に問い合わせできないので" if shutil.which("tmux") else
                      "resume-all: tmux が見つかりません", result.stderr)


class WindowCommandTests(AllSessionsBase):
    """What resume-all's windows run is what the launcher accepts, from the folder the window starts in."""

    def test_resume_and_overseer_resume_take_the_run_path_and_no_hold(self):
        from test_sessions import codex_history
        shared = self.root / "shared"
        (shared / "overseer/.agent-runs").mkdir(parents=True)
        self.env["AGENTRUN_SHARED_DIR"] = str(shared)
        own = self.session("20261201_090200_assist_codex_own", "8001")
        boss = shared / "overseer/.agent-runs/20261201_090300_assist_codex_boss"
        sessions.init(boss, "codex", str(shared / "overseer"), "assist")
        # An overseer run, as the launcher marks one (overseer.json and capsule.yaml agree).
        (boss / "overseer.json").write_text(json.dumps({"version": 1, "shared": str(shared)}))
        (boss / "capsule.yaml").write_text(f"run_id: {boss.name}\nmode: assist\nagent: codex\noverseer: true\n")
        self.assertTrue(all_sessions.overseer_of(boss)[0])
        for run in (own, boss):
            codex_history(sessions.state_dir(run, sessions.manifest(run)), text=f"最後の発言 {run.name}")
        for run, words in ((own, ["resume", str(own), "--no-hold"]),
                           # resume-all's window for an overseer run: a plain resume (the launcher
                           # decides it resumes as an overseer, and asks when it cannot trust the run).
                           (boss, ["resume", str(boss.resolve()), "--no-hold"]),
                           (boss, ["overseer", "resume", str(boss.resolve()), "--no-hold"])):
            # The window's folder is the run's launch folder (run.parent.parent); --preview stops before
            # the terminal is needed.
            result = subprocess.run([str(LAUNCHER), *words, "--preview"], cwd=run.parent.parent, env=self.env,
                                    capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"最後の発言 {run.name}", result.stdout)


class LifecycleManifestTests(AllSessionsBase):
    def test_the_lifecycle_command_is_checked_like_a_hook_and_run_with_the_command_environment(self):
        folder = self.extension()
        manifest = extensions.load_manifest(folder)
        self.assertEqual(manifest["lifecycle"], ["bin/life", "lifecycle"])
        data = json.loads((folder / "agentrun-extension.json").read_text())
        for bad, words in (("../outside lifecycle", "相対パス"), ("bin/missing", "見つかりません"), ("", "空です"),
                           ("'unclosed", "読めません")):
            (folder / "agentrun-extension.json").write_text(json.dumps(dict(data, lifecycle=bad)))
            with self.assertRaises(ValueError) as caught:
                extensions.load_manifest(folder)
            self.assertIn(words, str(caught.exception))
        (folder / "agentrun-extension.json").write_text(json.dumps(dict(data, lifecycle=["bin/life"])))
        with self.assertRaises(ValueError):
            extensions.load_manifest(folder)
        (folder / "agentrun-extension.json").write_text(json.dumps(data))
        (folder / "bin/life").chmod(0o644)
        with self.assertRaises(ValueError) as caught:
            extensions.load_manifest(folder)
        self.assertIn("実行権限", str(caught.exception))
        (folder / "bin/life").chmod(0o755)
        # Without the key (an extension made before v1.0.5), nothing changes.
        (folder / "agentrun-extension.json").write_text(json.dumps({"name": "fake-group"}))
        self.assertEqual(extensions.load_manifest(folder)["lifecycle"], [])
        (folder / "agentrun-extension.json").write_text(json.dumps(data))
        with mock.patch.dict(os.environ, self.env):
            rc, output = extensions.run_lifecycle(extensions.load_manifest(folder), "running", [], Path("/r"),
                                                  Path("/r/agentrun"))
        self.assertEqual((rc, json.loads(output)), (0, {"items": []}))
        call = self.lifecycle_calls()[-1]
        self.assertEqual((call["root"], call["launcher"], call["stdin"]), ("/r", "/r/agentrun", ""))
        # A lifecycle command that hangs is stopped.
        (folder / "bin/life").write_text("#!/bin/sh\nexec sleep 30\n")
        began = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            extensions.run_lifecycle(extensions.load_manifest(folder), "running", [], Path("/r"), Path("/r/a"),
                                     timeout=1)
        self.assertLess(time.monotonic() - began, 10)

    def test_the_items_must_have_the_agreed_shape(self):
        self.assertEqual(all_sessions.parse_items('{"items": [{"id": "/g", "runs": ["/r"], "job": "12"}]}'),
                         [{"id": "/g", "title": "/g", "job": "12", "partition": "", "runs": ["/r"]}])
        for bad in ("[]", '{"items": {}}', '{"items": [{"title": "x"}]}', '{"items": [{"id": "/g", "runs": ["rel"]}]}',
                    "not json"):
            with self.assertRaises(ValueError, msg=bad):
                all_sessions.parse_items(bad)


class ResumeAllTests(AllSessionsBase):
    def fake_root(self):
        """A stand-in for agentrun that records what each window ran (as in test_hold)."""
        fake = self.root / "fake-root"
        launcher = fake / "runtime/agentrun/agentrun"
        launcher.parent.mkdir(parents=True)
        self.order = self.root / "windows.log"
        launcher.write_text("#!/bin/bash\nprintf '%s|%s|%s|%s\\n' \"$PWD\" \"$*\" \"${_AGENTRUN_RESUME_CONFIRMED:-}\" "
                            "\"${_AGENTRUN_IN_WINDOW:-}\" >> " + shlex.quote(str(self.order)) + "\n")
        launcher.chmod(0o755)
        self.env["TEST_ORDER_LOG"] = str(self.order)
        return fake

    def tmux_env(self):
        sockets = self.root / "tmux"
        sockets.mkdir()
        env = dict(self.env, TMUX_TMPDIR=str(sockets), SHELL="/bin/sh")
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        (self.home / ".hushlogin").touch()
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], env=env, capture_output=True)
        return env

    def resume(self, env, fake, **options):
        output = io.StringIO()
        # The windows still start one after another, a fraction of a second apart instead of 3 s.
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(hold, "ROOT", fake), \
                mock.patch.object(hold, "WINDOW_STAGGER", 0.2), contextlib.redirect_stdout(output):
            os.chdir(self.root)
            self.addCleanup(os.chdir, Path(__file__).parent)
            rc = all_sessions.resume_all(yes=True, attach=False, **options)
        return rc, output.getvalue()

    def windows(self, env):
        return subprocess.run(["tmux", "list-windows", "-t", "=agentrun", "-F", "#{window_name}"], env=env,
                              capture_output=True, text=True).stdout.splitlines()

    def logged(self, count, seconds=25):
        deadline = time.time() + seconds
        while time.time() < deadline and len(self.order.read_text().splitlines() if self.order.exists() else []) < count:
            time.sleep(0.2)
        return self.order.read_text().splitlines()

    def waiting_tab(self, run, name, kind="session"):
        body = [f'tmux set-option -p -t "$TMUX_PANE" @agentrun_last_run {shlex.quote(str(run))}',
                *tmux_windows.session_body(self.root, ["true"])]
        script = tmux_windows.write_script(body, name="session")
        window = tmux_windows.add_window(name, self.root, script, kind=kind, repo=self.second)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if tmux_windows.tmux("show-options", "-pqv", "-t", window, "@agentrun_finished").strip():
                return window
            time.sleep(.05)
        self.fail("The previous tab never reached its Enter prompt")

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_resume_all_replaces_only_matching_finished_tabs_without_name_suffixes(self):
        runs = self.everything()
        self.env["TEST_SCANCEL_ENDS"] = "1"
        self.tool("stop", "--yes", "--wait", "30")
        self.set_jobs({"8100": {"name": "train"}})
        fake, env = self.fake_root(), self.tmux_env()
        with mock.patch.dict(os.environ, env, clear=True):
            tmux_windows.ensure_session(self.root)
            old = [self.waiting_tab(runs["held"], "second repo·codex"),
                   self.waiting_tab(runs["own"], "second repo·codex-2"),
                   self.waiting_tab(runs["boss"], "監督·claude", "overseer")]
            self.waiting_tab(runs["member"], "unrelated")
            self.waiting_tab(runs["own"], "group", "group")
            self.waiting_tab(runs["own"], "editor", "editor")
            active = self.waiting_tab(runs["held"], "active")
            tmux_windows.mark(active, runs["held"])
            split = self.waiting_tab(runs["held"], "split")
            tmux_windows.tmux("split-window", "-d", "-t", split, "sleep 60")
            linked = self.waiting_tab(runs["own"], "linked")
            tmux_windows.tmux("new-session", "-d", "-s", "other")
            tmux_windows.tmux("link-window", "-s", linked, "-t", "=other:")
            before = self.windows(env)
            rc, text = self.resume(env, fake, dry_run=True)
            self.assertEqual(rc, 0, text)
            self.assertEqual(self.windows(env), before)
            with mock.patch.object(all_sessions, "confirm", return_value=False):
                rc, text = self.resume(env, fake)
            self.assertEqual(rc, 0, text)
            self.assertEqual(self.windows(env), before)
            rc, text = self.resume(env, fake)
            self.assertEqual(rc, 0, text)
            self.assertEqual(len(self.logged(5)), 5)
            ids = tmux_windows.tmux("list-windows", "-t", "=agentrun", "-F", "#{window_id}").splitlines()
            self.assertTrue(set(old).isdisjoint(ids), ids)
            self.assertCountEqual(self.windows(env), before + ["second repo·codex-3"])

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_failed_reopen_preserves_old_tab_and_rechecks_pane_before_closing(self):
        runs = self.outage()
        fake, env = self.fake_root(), self.tmux_env()
        with mock.patch.dict(os.environ, env, clear=True):
            tmux_windows.ensure_session(self.root)
            previous = self.waiting_tab(runs["crashed"], "existing")
            with mock.patch.object(hold, "open_resume_windows", side_effect=RuntimeError("launch failed")):
                rc, text = self.resume(env, fake, scan=True)
            self.assertEqual(rc, 1, text)
            self.assertIn("existing", self.windows(env))
            panes = tmux_windows.finished_panes([runs["crashed"]])[str(runs["crashed"])]
            tmux_windows.tmux("respawn-pane", "-k", "-t", previous, "sleep 60")
            tmux_windows.close_finished(panes)
            self.assertIn("existing", self.windows(env))
            self.assertFalse(tmux_windows.finished_panes([runs["crashed"]]))

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_only_the_ordinary_assist_windows_receive_the_role_override(self):
        runs = self.everything()
        self.env["TEST_SCANCEL_ENDS"] = "1"
        self.tool("stop", "--yes", "--wait", "30")
        self.set_jobs({"8100": {"name": "train"}})
        fake = self.fake_root()
        rc, text = self.resume(self.tmux_env(), fake, role="orchestrator", switches={runs["held"].name: "claude"})
        self.assertEqual(rc, 0, text)
        self.assertEqual(text.count("[role: orchestrator]"), 3)
        self.assertCountEqual(self.logged(5), [
            f"lifecycle resume --overlap 7777 {runs['group']['id']}",
            f"{self.root}|resume {runs['held'].name} --overlap 7777 --agent claude --role orchestrator|1|1",
            f"{self.root}|resume {runs['own']} --no-hold --role orchestrator|1|1",
            f"{self.root}|resume {runs['boss']} --no-hold|1|1",
            f"{self.root}|resume {runs['lap']} --no-hold --role orchestrator|1|1"])

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_after_stop_all_everything_comes_back_in_one_hold_job_and_tmux_windows(self):
        runs = self.everything()
        # The group chat's other member: no extension item covers it, so it is only listed.
        stray = self.session("20261201_090700_assist_codex_stray", "8004", group=str(self.root / "shared/groups/g2"))
        jobs = json.loads(self.jobs.read_text())
        jobs["8004"] = {"name": f"agentrun-{stray.name}"}
        self.set_jobs(jobs)
        self.env["TEST_SCANCEL_ENDS"] = "1"
        self.tool("stop", "--yes", "--wait", "30")
        path = self.records()[0]
        self.set_jobs({"8100": {"name": "train"}})  # the shutdown ended every job
        fake = self.fake_root()
        env = self.tmux_env()
        rc, text = self.resume(env, fake, dry_run=True)
        self.assertEqual(rc, 0, text)
        self.assertIn(f"stop-all の記録から再開します: {path}", text)
        self.assertIn("拡張が再開するもの 1 件", text)
        self.assertIn("グループチャットのセッション（agentrun group resume で再開します）", text)
        self.assertIn(stray.name, text.split("グループチャットのセッション")[1])
        self.assertIn("ほかのジョブに overlap していた対話セッション 1 件", text)
        self.assertIsNone(json.loads(path.read_text())["resumed_at"])
        self.assertFalse(self.sbatch_log.exists())
        rc, text = self.resume(env, fake)
        self.assertEqual(rc, 0, text)
        # One hold job like the old one, next to it; the extension's items go first, into it.
        args = json.loads(self.sbatch_log.read_text())
        new_folder = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--chdir=")))
        self.assertEqual(new_folder.parent, self.folder.parent)
        self.assertIn("#SBATCH --time=1-00:00:00\n", (new_folder / "hold.sbatch").read_text())
        self.assertIn("  tmux のセッション agentrun-group を作りました。", text)
        self.assertIn("tmux のセッション agentrun に 4 個の窓を作りました", text)
        self.assertIn("agentrun attach（または tmux attach -t agentrun）で開きます。", text)
        # Named as hold resume names them, one each, staggered across all of them (the overseer as one).
        self.assertEqual(self.windows(env), ["shell", "second repo·codex", "second repo·codex-2", "監督·claude",
                                             "second repo·codex-3"])
        lines = self.logged(5)
        self.assertEqual(lines[0], f"lifecycle resume --overlap 7777 {runs['group']['id']}")
        self.assertEqual(sorted(lines[1:]), sorted([
            f"{self.root}|resume {runs['held'].name} --overlap 7777|1|1",
            f"{self.root}|resume {runs['own']} --no-hold|1|1",
            # An overseer too: the launcher decides that itself (and asks when it cannot trust the run).
            f"{self.root}|resume {runs['boss']} --no-hold|1|1",
            f"{self.root}|resume {runs['lap']} --no-hold|1|1"]))
        # The old hold job's folder knows its session was resumed (a later hold resume leaves it).
        self.assertEqual(json.loads((self.folder / "resumed.json").read_text()),
                         {"runs": sorted([str(runs["held"]), str(runs["member"])]), "job": "7777"})
        record = json.loads(path.read_text())
        self.assertIsNotNone(record["resumed_at"])
        self.assertEqual(record["results"][str(runs["own"])], "resumed")
        self.assertEqual(record["results"]["extension:fake-group:" + runs["group"]["id"]], "resumed")
        self.assertNotIn(str(runs["member"]), record["results"])
        self.assertNotIn(str(stray), record["results"])
        # The window scripts (this terminal's environment) removed themselves.
        self.assertEqual(list((self.home / ".agentrun/stop-all/windows").glob("*.sh")), [])
        # A second resume-all finds nothing left.
        rc, text = self.resume(env, fake)
        self.assertEqual(rc, 0, text)
        self.assertIn("再開するものはありません", text)
        self.assertEqual(len(self.windows(env)), 5)

    def ended_hold(self):
        """A hold job that ended without stop-all, with a session it cut off (signed member entry)."""
        folder = self.root / ".agent-runs/.hold/20261130_090000"
        for sub in ("queue", "started", "members"):
            (folder / sub).mkdir(parents=True)
        (folder / "hold.json").write_text(json.dumps({"job": "6001", "partition": "gpu", "time": "1-00:00:00",
                                                       "submitted_at": time.time() - 3600}))
        with (self.home / ".agentrun/hold-folders.txt").open("a") as stream:
            stream.write(f"{folder.resolve()}\n")
        with mock.patch.dict(os.environ, self.env):
            key = hold.make_key(folder)
        run = self.session("20261130_090100_assist_codex_cut", "6001", step="3")
        (run / "live/exit_code.txt").write_text("143\n")
        (folder / "members" / hold.entry_name(run)).write_text(json.dumps(hold.signed_entry(key, "member", run)))
        return folder, run

    def outage(self):
        folder, cut = self.ended_hold()
        crashed = self.session("20261130_090200_assist_claude_crashed", "6100", agent="claude")  # launcher died
        finished = self.session("20261130_090300_assist_codex_done", "6101")
        (finished / "live/exit_code.txt").write_text("0\n")  # its launcher finished; only home was left
        again = self.session("20261130_090400_assist_codex_again", "6102")
        newer = self.root / ".agent-runs/20261130_120000_resume-assist_codex_x"
        sessions.init(newer, "codex", str(self.second), "assist")
        data = sessions.manifest(newer)
        data["session_key"] = sessions.manifest(again)["session_key"]  # resumed by hand since
        sessions.save(newer, data)
        running = self.session("20261130_090500_assist_codex_running", "6200")
        self.set_jobs({"6200": {"name": f"agentrun-{running.name}"}})  # still in Slurm
        stranded = {"id": str(self.root / "shared/groups/g1"), "title": "g1 (codex)", "job": "6001",
                    "partition": "gpu", "runs": []}
        self.extension([])
        self.stranded_items.write_text(json.dumps({"items": [stranded]}))
        return {"folder": folder, "cut": cut, "crashed": crashed, "finished": finished, "again": again,
                "running": running, "group": stranded}

    @unittest.skipUnless(shutil.which("tmux"), "resume-all needs tmux on the login host")
    def test_without_a_record_what_an_outage_cut_off_is_found_with_dates(self):
        runs = self.outage()
        output = self.tool("resume", "--dry-run").stdout
        self.assertIn("stop-all の記録がない（または --scan）ので、途中で切れたように見えるセッションを探しました", output)
        self.assertIn("[fake-group] g1 (codex)（job 6001）", output)
        self.assertIn("確保ジョブで動いていた対話セッション 1 件", output)
        self.assertIn(runs["cut"].name, output)
        self.assertIn("専用のジョブで動いていた対話セッション 1 件", output)
        self.assertIn(runs["crashed"].name, output)
        self.assertIn("最終更新 ", output)
        self.assertIn(f"{runs['again'].name}: あとの run で再開されています", output)
        for name in ("finished", "running"):
            self.assertNotIn(runs[name].name, output)
        self.assertEqual(self.records(), [])
        self.assertEqual([call["argv"] for call in self.lifecycle_calls()], [["lifecycle", "stranded"]])

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_scan_can_turn_off_orchestration_for_a_mix_of_saved_roles(self):
        runs = self.outage()
        (runs["cut"] / "launch.json").write_text(json.dumps({"role": "orchestrator"}))
        preview = self.tool("resume", "--scan", "--dry-run").stdout
        self.assertEqual(preview.count("[role: orchestrator]"), 1)
        self.assertEqual(preview.count("[role: worker]"), 1)
        fake = self.fake_root()
        rc, text = self.resume(self.tmux_env(), fake, scan=True, role="worker")
        self.assertEqual(rc, 0, text)
        self.assertEqual(text.count("[role: worker]"), 2)
        self.assertCountEqual(self.logged(3), [
            f"lifecycle resume --overlap 7777 {runs['group']['id']}",
            f"{self.root}|resume {runs['cut'].name} --overlap 7777 --role worker|1|1",
            f"{self.root}|resume {runs['crashed']} --no-hold --role worker|1|1"])

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_after_an_outage_the_cut_sessions_resume_once(self):
        runs = self.outage()
        fake = self.fake_root()
        env = self.tmux_env()
        rc, text = self.resume(env, fake, scan=True)
        self.assertEqual(rc, 0, text)
        lines = self.logged(3)
        self.assertEqual(lines[0], f"lifecycle resume --overlap 7777 {runs['group']['id']}")
        self.assertEqual(sorted(lines[1:]), sorted([f"{self.root}|resume {runs['cut'].name} --overlap 7777|1|1",
                                                    f"{self.root}|resume {runs['crashed']} --no-hold|1|1"]))
        scan = self.records()
        self.assertEqual(len(scan), 1)
        record = json.loads(scan[0].read_text())
        self.assertEqual(record["mode"], "scan")
        self.assertIsNotNone(record["resumed_at"])
        # Again: nothing new (the crashed run is still there until its resumed run continues it). The
        # extension no longer lists the group: its member runs were continued (as the group chat's
        # `stranded` leaves out a group resumed since).
        self.stranded_items.write_text(json.dumps({"items": []}))
        rc, text = self.resume(env, fake)
        self.assertEqual(rc, 0, text)
        self.assertIn("再開するものはありません", text)
        self.assertIn(f"{runs['crashed'].name}: 前の agentrun resume-all で再開済みです", text)

    @unittest.skipUnless(shutil.which("tmux"), "resume-all needs tmux on the login host")
    def test_a_run_continued_since_the_record_is_left_out(self):
        own = self.session("20261201_090200_assist_codex_own", "8001")
        newer = self.root / ".agent-runs/20261202_090000_resume-assist_codex_y"
        sessions.init(newer, "codex", str(self.second), "assist")
        data = sessions.manifest(newer)
        data["session_key"] = sessions.manifest(own)["session_key"]
        sessions.save(newer, data)
        directory = self.home / ".agentrun/stop-all"
        directory.mkdir(parents=True, mode=0o700)
        (directory / "20261201_100000.json").write_text(json.dumps({
            "version": 1, "stopped_at": time.time() - 86400, "resumed_at": None, "hold_jobs": [],
            "sessions": [{"run": str(own), "run_id": own.name, "kind": "own", "job": "8001", "step": "0",
                          "overseer": False, "hold_folder": None},
                         {"run": str(self.root / "gone"), "run_id": "gone", "kind": "own", "job": "1", "step": "",
                          "overseer": False, "hold_folder": None}],
            "extensions": [], "batch": [], "results": {}}))
        output = self.tool("resume", "--dry-run").stdout
        self.assertIn(f"{own.name}: あとの run で再開されています", output)
        self.assertIn("gone: 実行フォルダが見つからないか、再開できる run ではありません", output)
        self.assertIn("再開するものはありません", output)
        record = directory / "20261201_100000.json"
        self.assertIsNone(json.loads(record.read_text())["resumed_at"])  # a dry run changes nothing
        # Nothing to resume: the record is done with, and the next resume-all looks for cut-off sessions.
        self.tool("resume")
        self.assertIsNotNone(json.loads(record.read_text())["resumed_at"])
        self.assertIn("stop-all の記録がない", self.tool("resume", "--dry-run").stdout)
        # A record that is not one is refused.
        bad = self.root / "bad.json"
        bad.write_text(json.dumps({"version": 1, "sessions": [{"run": 1}]}))
        self.assertIn("記録の形が正しくありません", self.tool("resume", "--from", bad, "--dry-run", expected=2).stderr)
        self.assertIn("一緒に指定できません", self.tool("resume", "--from", bad, "--scan", expected=2).stderr)



class StopAllCheckTests(AllSessionsBase):
    """What stop-all takes for a session, and what it does when one run cannot be read or checked."""

    def test_a_session_overlapped_onto_a_batch_job_is_stopped_not_taken_for_the_batch_run(self):
        # `agentrun assist --overlap 8003` onto a batch job named agentrun-assist-codex: the job's name
        # is the batch run's, not the overlapped session's.
        batch = self.session("20261201_090600_assist_codex_batch", "8003", batch="own")
        lap = self.session("20261201_090700_assist_codex_lap", "8003", step="2", overlap=True)
        self.set_jobs({"8003": {"name": "agentrun-assist-codex"}})
        self.set_steps({"8003.0": "batch", "8003.2": f"agentrun-{lap.name}"})
        output = self.tool("stop", "--yes", "--wait", "0").stdout
        self.assertIn("ほかのジョブに overlap している対話セッション 1 件", output)
        self.assertIn("一括実行（--submit）1 件", output)
        self.assertIn(batch.name, output.split("一括実行")[1])
        record = json.loads(self.records()[0].read_text())
        self.assertEqual([(entry["run"], entry["kind"]) for entry in record["sessions"]], [(str(lap), "overlap")])
        self.assertEqual(self.scancel_log.read_text().splitlines(), ["8003.2"])  # the batch job goes on

    def test_one_run_that_cannot_be_read_does_not_stop_the_others(self):
        own = self.session("20261201_090200_assist_codex_own", "8001")
        evil = self.session("20261201_090300_assist_codex_evil", "8002")
        (evil / "launch.json").write_text("[" * 60000)  # json.loads raises RecursionError (not a ValueError)
        broken = self.session("20261201_090350_assist_codex_broken", "8003")
        (broken / "session.json").write_text("[" * 60000)  # read as no session.json: not a run to stop
        odd = self.session("20261201_090400_assist_codex_odd", "8004")
        (odd / "overseer.json").write_text("[" * 60000)  # a container can write it in an ordinary run
        self.set_jobs({"8001": {"name": f"agentrun-{own.name}"}, "8002": {"name": f"agentrun-{evil.name}"},
                       "8003": {"name": f"agentrun-{broken.name}"}, "8004": {"name": f"agentrun-{odd.name}"}})
        result = self.tool("stop", "--yes", "--wait", "0", expected=1)
        self.assertIn("セッションのように見えても確かめられなかったもの 1 件（止めません）", result.stdout)
        self.assertIn(f"{evil.name}: 状態を読めませんでした", result.stdout)
        self.assertIn(f"止められなかったもの: {evil.name}", result.stdout)
        self.assertEqual(sorted(self.scancel_log.read_text().splitlines()), ["8001", "8004"])
        record = json.loads(self.records()[0].read_text())
        self.assertEqual(sorted((Path(entry["run"]).name, entry["overseer"]) for entry in record["sessions"]),
                         [(own.name, False), (odd.name, False)])

    def test_a_session_overlapped_onto_a_job_stopped_before_it_is_stopped_with_it(self):
        own = self.session("20261201_090200_assist_codex_own", "8001")
        lap = self.session("20261201_090300_assist_codex_lap", "8001", step="2", overlap=True)
        self.set_jobs({"8001": {"name": f"agentrun-{own.name}"}})
        self.set_steps({"8001.0": f"agentrun-{own.name}", "8001.2": f"agentrun-{lap.name}"})
        # scancel 8001 ends the step too; both launchers are still saving their conversations.
        output = self.tool("stop", "--yes", "--wait", "0").stdout
        self.assertEqual(self.scancel_log.read_text().splitlines(), ["8001"])
        self.assertIn(f"{lap.name} の重ねていたジョブ 8001 は止まったので、このセッションも止まりました", output)
        self.assertIn("止めたセッション 2 件の後片付け", output)  # both are waited for
        self.assertNotIn("止められなかったもの", output)

    def test_a_job_that_has_ended_is_gone(self):
        with mock.patch.dict(os.environ, self.env):
            self.set_jobs({"9001": {"name": "train"}, "9002": {"name": "x", "state": "CANCELLED"},
                           "9003": {"name": "y", "state": "COMPLETING"}})
            self.assertFalse(all_sessions.job_gone("9001"))
            self.assertTrue(all_sessions.job_gone("9002"))
            self.assertTrue(all_sessions.job_gone("9003"))
            self.assertTrue(all_sessions.job_gone("9004"))  # squeue: Invalid job id

    def test_only_sessions_agentrun_registered_and_slurm_names_after_the_run_are_taken(self):
        own = self.session("20261201_090200_assist_codex_own", "8001")
        # A folder a container could have made in a runs folder: never registered by the launcher.
        planted = self.session("20261201_090300_assist_codex_planted", "8002", registered=False)
        # Registered, but the hold job's step it names is another run's.
        held = self.session("20261201_090400_assist_codex_held", HOLD, step="3")
        self.set_jobs({"8001": {"name": f"agentrun-{own.name}"}, "8002": {"name": f"agentrun-{planted.name}"},
                       HOLD: {"name": "agentrun-hold", "state": "RUNNING", "partition": "gpu",
                              "workdir": str(self.folder)}})
        self.set_steps({f"{HOLD}.3": "agentrun-20261201_000000_assist_codex_someone"})
        plan = self.tool("stop", "--dry-run").stdout
        self.assertIn("セッションのように見えても確かめられなかったもの 2 件（止めません）", plan)
        self.assertIn(f"{planted.name}: agentrun が起動を記録したセッション（~/.agentrun/active-runs）ではない", plan)
        self.assertIn(f"{held.name}: job {HOLD} の step 3 は {held.name} のステップとして Slurm に見つからない", plan)
        result = self.tool("stop", "--yes", "--wait", "0", expected=1)
        record = json.loads(self.records()[0].read_text())
        self.assertEqual([entry["run"] for entry in record["sessions"]], [str(own)])  # never recorded
        self.assertEqual(self.scancel_log.read_text().splitlines(), [HOLD, "8001"])
        self.assertIn("止められなかったもの: ", result.stdout)


class ResumeAllCheckTests(AllSessionsBase):
    """resume-all with several records, races with another resume, and runs it cannot vouch for."""

    fake_root, tmux_env, resume = ResumeAllTests.fake_root, ResumeAllTests.tmux_env, ResumeAllTests.resume
    windows, logged = ResumeAllTests.windows, ResumeAllTests.logged

    def write_record(self, name, **record):
        directory = self.home / ".agentrun/stop-all"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = {"version": 1, "stopped_at": time.time() - 86400, "resumed_at": None, "hold_jobs": [],
                "sessions": [], "extensions": [], "batch": [], "results": {}}
        data.update(record)
        (directory / name).write_text(json.dumps(data))
        return directory / name

    @staticmethod
    def own_entry(run, job="8001", kind="own"):
        return {"run": str(run), "run_id": run.name, "kind": kind, "job": job, "step": "0", "overseer": False,
                "hold_folder": None}

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_every_record_not_resumed_yet_is_resumed_once(self):
        first = self.session("20261201_090200_assist_codex_first", "8001")
        second = self.session("20261201_090300_assist_claude_second", "8002", agent="claude")
        group = {"extension": "fake-group", "id": str(self.root / "shared/groups/g1"), "title": "g1", "job": HOLD,
                 "partition": "gpu", "runs": []}
        self.extension([])
        # The first stop-all could not stop SECOND; the second one stopped it (and saw FIRST again).
        older = self.write_record("20261201_100000.json", sessions=[self.own_entry(first)], extensions=[group])
        newer = self.write_record("20261201_100500.json", sessions=[self.own_entry(second, "8002"),
                                                                    self.own_entry(first)], extensions=[group])
        resumed = self.write_record("20261101_100000.json", resumed_at=time.time() - 86400 * 30,
                                    sessions=[self.own_entry(first)])
        fake = self.fake_root()
        env = self.tmux_env()
        rc, text = self.resume(env, fake)
        self.assertEqual(rc, 0, text)
        self.assertIn(f"stop-all の記録から再開します: {older}", text)
        self.assertIn(f"stop-all の記録から再開します: {newer}", text)
        self.assertNotIn(str(resumed), text)
        self.assertIn("まだ再開していない記録が 2 件", text)
        lines = self.logged(3)
        self.assertEqual(lines[0], f"lifecycle resume --overlap 7777 {group['id']}")  # once
        self.assertEqual(sorted(lines[1:]), sorted([f"{self.root}|resume {first} --no-hold|1|1",
                                                    f"{self.root}|resume {second} --no-hold|1|1"]))
        time.sleep(1)
        self.assertEqual(len(self.order.read_text().splitlines()), 3)
        for path in (older, newer):
            record = json.loads(path.read_text())
            self.assertIsNotNone(record["resumed_at"], path)
            self.assertEqual(record["results"][str(first)], "resumed")
        # --from still takes one record (here: everything in it was resumed).
        rc, text = self.resume(env, fake, choice=str(older), dry_run=True)
        self.assertIn(f"{first.name}: この記録で再開済みです", text)
        self.assertIn("再開するものはありません", text)

    def test_a_second_resume_all_is_refused_before_it_chooses_anything(self):
        self.write_record("20261201_100000.json",
                          sessions=[self.own_entry(self.session("20261201_090200_assist_codex_own", "8001"))])
        import fcntl
        directory = self.home / ".agentrun/stop-all"
        with (directory / "resume.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another resume-all, at its prompt
            for args in (["--yes"], ["--yes", "--from", self.root / "missing.json"]):
                result = self.tool("resume", *args, expected=2)
                self.assertIn("resume-all: 別の agentrun resume-all が再開しているところです", result.stderr)
                self.assertNotIn("stop-all の記録から再開します", result.stdout)
        self.assertIn("stop-all の記録から再開します", self.tool("resume", "--dry-run").stdout)

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_runs_resumed_by_another_resume_while_it_asked_are_left_out(self):
        held = self.session("20261201_090000_assist_codex_held", HOLD, step="3")
        own = self.session("20261201_090200_assist_codex_own", "8001")
        folder = self.folder.resolve()
        path = self.write_record(
            "20261201_100000.json",
            hold_jobs=[{"job": HOLD, "partition": "gpu", "time": "1-00:00:00", "folder": str(folder)}],
            sessions=[dict(self.own_entry(held, HOLD, "hold"), step="3", hold_folder=str(folder)),
                      self.own_entry(own)])

        def meanwhile(question, yes):
            # While this one asks, `agentrun hold resume` resumes HELD and OWN is resumed by hand.
            (folder / "resumed.json").write_text(json.dumps({"runs": [str(held)], "job": "7778"}))
            newer = self.root / ".agent-runs/20261202_090000_resume-assist_codex_z"
            sessions.init(newer, "codex", str(self.second), "assist")
            data = sessions.manifest(newer)
            data["session_key"] = sessions.manifest(own)["session_key"]
            sessions.save(newer, data)
            return True

        fake = self.fake_root()
        env = self.tmux_env()
        with mock.patch.object(all_sessions, "confirm", side_effect=meanwhile):
            rc, text = self.resume(env, fake)
        self.assertEqual(rc, 0, text)
        self.assertIn(f"{held.name} は再開しませんでした: ほかの再開（agentrun hold resume など）で再開済みです", text)
        self.assertIn(f"{own.name} は再開しませんでした: あとの run で再開されています", text)
        self.assertEqual(self.windows(env), ["shell"])
        self.assertFalse(self.order.exists())
        record = json.loads(path.read_text())
        self.assertIsNotNone(record["resumed_at"])
        self.assertEqual((record["results"][str(held)], record["results"][str(own)]),
                         ("already resumed", "already resumed"))
        self.assertEqual(json.loads((folder / "resumed.json").read_text())["runs"], [str(held)])

    @unittest.skipUnless(shutil.which("tmux"), "resume-all needs tmux on the login host")
    def test_after_an_outage_only_registered_runs_are_resumed_and_a_broken_one_is_listed(self):
        crashed = self.session("20261130_090200_assist_claude_crashed", "6100", agent="claude")
        planted = self.session("20261130_090300_assist_codex_planted", "6101", registered=False)
        broken = self.session("20261130_090400_assist_codex_broken", "6102")
        (broken / "launch.json").write_text("[" * 60000)  # RecursionError while its job is checked
        unreadable = self.session("20261130_090500_assist_codex_unreadable", "6103")
        (unreadable / "session.json").write_text("[" * 60000)  # its siblings are still resumed
        self.extension([])
        output = self.tool("resume", "--dry-run").stdout
        self.assertIn("専用のジョブで動いていた対話セッション 1 件", output)
        self.assertIn(crashed.name, output.split("セッションのように見えても")[0])
        self.assertIn("セッションのように見えても確かめられなかったもの 2 件（再開しません）", output)
        self.assertIn(f"{planted.name}: agentrun が起動を記録したセッション（~/.agentrun/active-runs）ではない", output)
        self.assertIn(f"{broken.name}: 状態を読めませんでした", output)

    @unittest.skipUnless(shutil.which("tmux"), "resume-all needs tmux on the login host")
    def test_a_group_resumed_by_an_earlier_record_is_offered_again_when_cut_off_again(self):
        group = {"id": str(self.root / "shared/groups/g1"), "title": "g1 (codex)", "job": "6001", "partition": "gpu",
                 "runs": []}
        # September: a planned stop-all / resume-all resumed the group.
        self.write_record("20260901_100000.json", resumed_at=time.time() - 86400 * 90,
                          extensions=[dict(group, extension="fake-group", job="5001")],
                          results={"extension:fake-group:" + group["id"]: "resumed"})
        # December: an outage cut it off again; the group chat lists it (nothing resumed it since).
        self.extension([])
        self.stranded_items.write_text(json.dumps({"items": [group, group]}))
        output = self.tool("resume", "--dry-run").stdout
        self.assertIn("拡張が再開するもの 1 件", output)
        self.assertIn("[fake-group] g1 (codex)（job 6001）", output)
        self.assertNotIn("前の agentrun resume-all で再開済みです", output)


if __name__ == "__main__":
    unittest.main()
