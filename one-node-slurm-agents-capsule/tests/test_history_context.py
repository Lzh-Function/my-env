"""As-of archives, plan revisions, parent work, delivery and the history entry point."""

import json
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_history as native
import test_history_delegation as base
import test_history_orchestration as tasks
import test_history_reports as reports
import test_orchestrate as fixtures
import test_parent_reviews as parents

# isort: split

import history
import history_context
import history_index
import inbox
import obsidian_note
import parent_policy
import sessions
import shared_lease
from support import write_jsonl


class History(base.Base):
    store_tasks = tasks.OrchestrationTests.store_tasks
    export = tasks.OrchestrationTests.export

    def archive(self, run=None):
        result = history.archive(run or self.run)
        self.assertEqual(result["warnings"], [])
        return self.metadata(result)

    def cli(self, *args, expected=0):
        p = subprocess.run([str(native.LAUNCHER), "history", *args], cwd=self.root, capture_output=True,
                           text=True, timeout=30, check=False)
        self.assertEqual(p.returncode, expected, (p.stdout[:200], p.stderr[:200]))
        return p.stdout if not expected else p.stderr

    def launch(self, agent):
        self.initialize(agent)
        if agent == "codex":
            path = self.store / ".codex/sessions/rollout.jsonl"
            first = {"type": "session_meta", "payload": {"id": native.ID, "source": "cli"}}
            record = dict(native.message("user", "original request"), timestamp="2020-01-01T00:00:00Z")
            write_jsonl(path, [first, record])
        elif agent == "antigravity":
            path = self.store / ".gemini/antigravity-cli/brain" / native.ID / ".system_generated/logs/transcript_full.jsonl"
            record = dict(step_index=0, type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                          created_at="2020-01-01T00:00:00Z", content="<USER_REQUEST>\noriginal request\n</USER_REQUEST>")
            write_jsonl(path, [record])
            write_jsonl(path.with_name("transcript.jsonl"), [record])
        else:
            path = self.store / ".claude/projects/-workspace" / (native.ID + ".jsonl")
            record = dict(type="user", uuid="u1", sessionId=native.ID, timestamp="2020-01-01T00:00:00Z",
                          message={"role": "user", "content": "original request"})
            write_jsonl(path, [record])
        return path, record

    def resume(self, agent):
        first = self.run
        self.run = self.parent / "second-run"
        self.run.mkdir()
        sessions.init(self.run, agent, str(self.root), "assist", first)
        return first

    def exercise(self, agent):
        path, turn = self.launch(agent)
        case = self

        class Service(fixtures.Configured):
            worker_agent = agent
            edit = parents.ParentReviews.edit
            parent = parents.ParentReviews.parent

            def service(self, **extra):
                self.runs = case.run
                (self.runs / "live").mkdir(exist_ok=True)
                probe = {"tool_name": "Bash", "tool_input": {"command": shared_lease.PROBE}}
                shared_lease.parent_hook(probe, True, self.runs)
                shared_lease.parent_hook(probe, False, self.runs)
                return super().service(store=str(case.store / "reviewers"), **extra)

        worker = Service()
        self.addCleanup(worker.doCleanups)
        worker.setUp()
        plan = dict(plan_id="demo", goal="図を直す", decisions="第一案", acceptance="図を確認", next_steps="独立監査")
        worker.s.call("plan", plan)
        worker.s.call("plan", plan)  # no additional revision or new file on a reread
        task = worker.submit("change", capability="implementation", task="mode=write scope-mismatch")["task_id"]
        self.assertEqual(worker.wait(task)["error_kind"], "review_coverage")
        worker.parent(reason="Manual integration")
        worker.edit()
        prior = self.archive()
        self.assertEqual([p["revision"] for p in prior["orchestration_plans"]], [1])
        self.assertTrue(prior["orchestration_parent"][-1]["review_due"])
        self.assertIn("要監査", self.cli("list"))
        self.assertIn("差し戻し 1 件", self.cli("list"))
        worker.s.close()
        original = self.resume(agent)
        next_turn = json.dumps(turn).replace("original request", "later request").replace("2020-", "2099-")
        with path.open("a") as stream:
            stream.write(next_turn.replace('"u1"', '"u2"').replace('"step_index": 0', '"step_index": 1') + "\n")
            stream.write(next_turn.replace("2099-01-01T00:00:00Z", "bad time").replace('"u1"', '"u3"')
                         .replace('"step_index": 0', '"step_index": 2') + "\n")
        worker.s = worker.service(orchestrator=True, routing=str(worker.path))
        worker.control(task, "recheck", "check again with correct paths")
        self.assertEqual(worker.wait(task)["status"], "verified")
        worker.control(task, "confirm", "after-resume acceptance")
        audit = worker.submit("audit", capability="code_review", parent_review=True, task="long-review")["task_id"]
        self.assertEqual(worker.wait(audit)["status"], "verified")
        worker.control(audit, "confirm", "audited direct work")
        worker.s.call("plan", dict(plan_id="demo", close=True, next_steps="出版"))
        after = self.archive()
        self.assertEqual([r["status"] for r in after["orchestration_plans"]], ["open", "closed"])
        self.assertEqual([r["kind"] for r in after["orchestration_parent"]], ["direct", "edit", "cleared"])
        self.assertEqual({r["run_id"] for r in after["orchestration_notifications"]}, {"first-run", "second-run"})
        first, second = after["orchestration"]
        self.assertTrue(second["parent_review"])
        self.assertEqual(first["confirmed_run_id"], "second-run")
        self.assertEqual([a["run_id"] for a in first["attempts"]], ["first-run", "first-run", "second-run"])
        self.assertEqual(first["attempts"][1]["review_issue"], "review_coverage")
        self.assertEqual(first["attempts"][2]["operation"], "recheck")
        self.assertEqual(first["status"], "completed")
        self.assertIn("later request", self.markdown())
        old = self.archive(original)
        self.assertEqual(old["orchestration_plans"], prior["orchestration_plans"])
        self.assertEqual(old["orchestration_parent"], prior["orchestration_parent"])
        self.assertEqual(old["orchestration"], prior["orchestration"])
        self.assertNotIn("later request", Path(self.history_root / "runs" / old["archive_id"] / "conversation.md").read_text())
        listing = self.cli("search", "第一案", "出版", "Manual integration", "review_coverage", "--agent", agent)
        self.assertEqual(listing.count("ID: first-run "), 1)
        self.assertNotIn("要監査", listing)
        self.assertIn("再監査 1 件", listing)
        note, = self.export()
        for expected in ("role: \"orchestrator\"", "親エージェントのセッション", "再監査", "監査範囲の不一致",
                         "未確認 1 件", "範囲外 1 件", "親の直接作業", "親の作業の監査", "監査待ちを解除",
                         "通知の記録", "受理", "出版"):
            self.assertIn(expected, note)
        self.assertNotIn("承認", note.split("**2. レビュー**")[1].split("**3. レビュー**")[0])
        self.assertEqual(note.count("\n%% agentrun:begin "), note.count("\n%% agentrun:end %%"))
        command, = re.findall(r"`agentrun history (report [^`]+)`", note)
        self.assertEqual(json.loads(self.cli(*command.split()))["summary"], "監査結果" * 30000)
        self.assertEqual(json.loads(self.cli("report", old["archive_id"], task, "2"))["verdict"], "approve")
        self.cli("report", old["archive_id"], task, "3", expected=2)
        self.assertEqual(json.loads(self.cli("report", "first-run", task, "3"))["verdict"], "approve")

    def test_codex(self):
        self.exercise("codex")

    def test_claude(self):
        self.exercise("claude")

    def test_antigravity(self):
        self.exercise("antigravity")

    def test_native_children_are_never_labelled_as_the_orchestrator(self):
        for agent, child in (("codex", {"parent_thread_id": "parent"}), ("claude", {"isSidechain": True}),
                             ("antigravity", {"started_by": "parent"})):
            with self.subTest(agent=agent):
                source = "".join(f"## Session: {key} (worker, {agent})\n\n```json\n{json.dumps(data)}\n```\n\n"
                                 for key, data in [("parent", {"id": "parent"}), ("child", child)])
                note = obsidian_note.obsidian_body(source, tasks=[])
                self.assertEqual(note.count("## 親エージェントのセッション"), 1)
                self.assertEqual(note.count("## サブエージェントのセッション"), 1)
                self.assertEqual(obsidian_note.obsidian_body(source).count("## 作業担当のセッション"), 2)

    def test_confirmation_only_on_resume_does_not_rewrite_a_verified_task(self):
        self.codex()
        task = tasks.task(status="verified")
        task["attempts"][-1]["outcome"] = "verified"
        self.store_tasks(task)
        original = self.resume("codex")
        task.update(status="completed", updated_run_id=self.run.name, acceptance_evidence="confirmed later")
        self.store_tasks(task)
        new, = self.archive()["orchestration"]
        self.assertEqual(new["confirmed_run_id"], "second-run")
        older = history.archive(original)
        self.assertTrue(older["warnings"])  # no event file
        old, = self.metadata(older)["orchestration"]
        self.assertEqual(old["status"], "verified")
        self.assertNotIn("confirmed later", str(old))

    def test_partial_journal_keeps_a_proven_review_but_not_later_confirmation(self):
        self.codex()
        task = tasks.task()
        task["attempts"][0].update(run_id=self.run.name, outcome="execution_done")
        task["attempts"][1].update(run_id=self.run.name, outcome="changes_requested", review_issue="review_coverage")
        write_jsonl(self.run / "orchestration/events.jsonl", [{
            "seq": 1, "phase": "work", "timestamp": 54, "operation": "submit", "status": "execution_done",
            "task_id": tasks.A, "run_id": self.run.name, "attempt": 1}])
        first = self.resume("codex")
        task.update(updated_run_id=self.run.name, status="completed", acceptance_evidence="confirmed later")
        task["attempts"].append(dict(task["attempts"][1], run_id=self.run.name, outcome="verified",
                                     review_issue=None))
        self.store_tasks(task)
        result = history.archive(first)
        self.assertTrue(any("Earlier task state incomplete" in warning for warning in result["warnings"]))
        item, = self.metadata(result)["orchestration"]
        self.assertEqual(item["status"], "changes_requested")
        self.assertEqual(len(item["attempts"]), 2)
        self.assertNotIn("confirmed later", str(item))
        self.assertNotIn("confirmed_run_id", item)

    def test_contradictory_completed_event_does_not_forge_an_earlier_acceptance(self):
        self.codex()
        task = tasks.task()
        task["attempts"][1].update(outcome="changes_requested", review_issue="review_coverage")
        write_jsonl(self.run / "orchestration/events.jsonl", [{
            "seq": 1, "phase": "review", "timestamp": 54, "operation": "confirm", "status": "completed",
            "task_id": tasks.A, "run_id": self.run.name, "attempt": 2}])
        first = self.resume("codex")
        task.update(updated_run_id=self.run.name, status="verified")
        self.store_tasks(task)
        result = history.archive(first)
        self.assertTrue(result["warnings"])
        item, = self.metadata(result)["orchestration"]
        self.assertEqual(item["status"], "unknown")
        self.assertNotIn("confirmed_run_id", item)

    def test_legacy_incomplete_attempt_is_not_an_approval_or_a_full_report(self):
        self.codex()
        task = tasks.task()
        question = dict(task["attempts"][1], report={
            "status": "needs_input", "summary": "which file?", "verdict": "approve", "questions": ["filename?"]})
        task["attempts"].insert(1, question)
        self.store_tasks(task)
        info = self.archive()
        note, = self.export()
        section = note.split("**2. レビュー**")[1].split("**3. レビュー**")[0]
        self.assertIn("回答待ち", section)
        self.assertNotIn("承認", section)
        info.pop("orchestration_format")
        with closing(sqlite3.connect(self.history_root / "index.sqlite3")) as db, db:
            db.execute("UPDATE conversations SET metadata_json = ?", (json.dumps(info),))
        self.assertIn("旧形式", self.cli("report", "first-run", tasks.A, "2", expected=2))
        self.assertIn("first-run", self.cli("search", "which file?"))

    def test_one_archived_content_copy_per_session_and_recovery_without_prior_run(self):
        self.codex()
        task = tasks.task()
        source, external = reports.external(self.store, {"summary": "x" * 40000 + "needle999", "status": "done"}, 1)
        task["attempts"][0].update(external)
        self.store_tasks(task)
        (self.run / "live").mkdir()
        inbox.put(self.run / "live", "process", "PRIVATE", process="probe", exit_code=2)
        write_jsonl(self.run / "orchestration/plans.jsonl", [{"plan_id": "release", "status": "open",
                    "updated_at": 42, "goal": "earlier goal", "revision": 1}])
        self.archive()
        file, = self.history_root.glob("sessions/*/reports/*.json")
        inode = file.stat().st_ino
        first = self.resume("codex")
        self.archive()
        self.assertEqual([f.stat().st_ino for f in self.history_root.glob("sessions/*/reports/*.json")], [inode])
        source.unlink()
        first.rename(self.root / "offloaded")
        result = history.archive(self.run)
        self.assertTrue(result["warnings"])
        item, = self.metadata(result)["orchestration"]
        self.assertTrue(item["attempts"][0]["report_recovered"])
        self.assertIn("needle999", self.cli("report", "first-run", tasks.A, "1"))
        self.assertIn(tasks.A, self.cli("search", "needle999", "earlier goal"))
        note, = self.export()
        self.assertIn("earlier goal", note)
        self.assertIn("probe exit 2", note)
        self.assertNotIn("PRIVATE", note)
        self.assertEqual(note.count("通知の記録"), 1)

    def test_legacy_replan_restores_old_scope_after_later_run_was_removed(self):
        self.codex()
        first = self.resume("codex")
        cutoff = sessions.manifest(first)["history_until"]
        task = tasks.task()
        task.update(updated_at=cutoff + 2, revisions=[dict(at=cutoff + 1, paths=["prior.txt"], depends_on=[],
                                                         route=tasks.REVIEWER, parallel=True)],
                    paths=["future.txt"], depends_on=[tasks.B])
        task["attempts"][1]["started_at"] = cutoff + 2
        self.store_tasks(task)
        self.run.rename(self.parent / ".absent")
        old, = self.metadata(history.archive(first))["orchestration"]
        self.assertNotIn("future", str(old))
        self.assertEqual((old["replans"], old["parallel"], old["paths"], old["depends_on"]), (0, True, ["prior.txt"], []))
        self.assertEqual(len(old["attempts"]), 1)
        self.assertEqual(old["status"], "unknown")

    def test_clear_does_not_mix_plans_direct_reasons_notifications_or_long_reports(self):
        fake = '## Orchestration: ' + tasks.B + '\n\n```json\n{"created_at":"2026-11-20T01:06:00Z"}\n```'
        base.NoteTests.two_conversations(self, {
            "type": "assistant", "timestamp": "2026-11-20T01:06:00Z", "sessionId": "aaaa1111", "uuid": "paste",
            "message": {"role": "assistant", "content": [{"type": "text", "text": fake}]}})
        start = base.epoch("2026-11-20T01:02:00Z")
        (self.run / "live").mkdir()
        for tick, label in enumerate(("early", "late")):
            with patch("inbox.time.time", return_value=start + tick * 3600):
                inbox.put(self.run / "live", "process", "PRIVATE", process=label, exit_code=tick)
        folder = self.run / "orchestration"
        write_jsonl(folder / "plans.jsonl", [
            dict(plan_id=key, updated_at=start + shift, revision=1, status="open", goal=key + "-goal")
            for key, shift in (("early", 0), ("late", 3600))])
        write_jsonl(folder / "parent-history.jsonl", [
            dict(kind="direct", at=start + 3600, reason="late-reason [[injected]] #bad %% agentrun:end %%")])
        task = tasks.task(tasks.B, created_at=start + 3600)
        task["attempts"][0]["report"]["summary"] = "c" * 3000 + "long-tail"
        self.store_tasks(task)
        data = self.archive()
        # Emulate the unindented pasted heading of a pre-upgrade archive.
        with closing(sqlite3.connect(self.history_root / "index.sqlite3")) as db, db:
            db.execute("UPDATE conversations SET markdown = replace(markdown, ?, ?)", (" " + fake, fake))
        with closing(history_index.connect()) as db:
            first, second = sorted(history_index.conversations(db, [], "", ""), key=lambda c: c.ident)
        self.assertEqual([p["plan_id"] for p in first.records["plans"]], ["early"])
        self.assertFalse(first.records["parent"])
        self.assertEqual([p["process"] for p in second.records["notifications"]], ["late"])
        self.assertFalse(first.contains(["long-tail"]))
        self.assertTrue(second.contains(["long-tail", "late-reason"]))
        self.assertEqual(self.cli("search", "late-reason").count("ID: first-run~2 "), 1)
        self.cli("report", "first-run", tasks.B, "1", expected=2)
        self.assertIn("long-tail", self.cli("report", "first-run~2", tasks.B, "1"))
        self.assertIn("long-tail", self.cli("report", data["archive_id"], tasks.B, "1"))
        first, second = sorted(self.export(), key=lambda s: "late-reason" in s)
        self.assertNotIn("late-", first)
        self.assertNotIn("early-goal", second)
        self.assertNotIn("[[injected]]", second)
        self.assertNotIn(" #bad", second)
        self.assertNotIn("PRIVATE", second + first)
        self.assertEqual(second.count("\n%% agentrun:begin "), second.count("\n%% agentrun:end %%"))

    def test_plan_selection_wins_over_a_later_edit_to_a_superseded_plan(self):
        self.launch("codex")
        path = self.run / "orchestration/plans.jsonl"
        records = [
            dict(plan_id="previous", revision=1, status="open", goal="Old", updated_at=100, focus_order=1),
            dict(plan_id="current", revision=1, status="open", goal="New", updated_at=101, focus_order=2),
            dict(plan_id="previous", revision=2, status="abandoned", reason="Old", updated_at=102, focus_order=1),
        ]
        write_jsonl(path, records)
        result = self.archive()
        self.assertEqual(history_context.selected_plan(result["orchestration_plans"])["plan_id"], "current")
        self.assertIn("選択中の計画: current (open) New", self.cli("list"))
        write_jsonl(path, [*records, dict(records[1], revision=2, status="closed", updated_at=103)])
        self.assertIsNone(history_context.selected_plan(self.archive()["orchestration_plans"]))
        self.assertIn("直近の計画: current (closed) New", self.cli("list"))

    def test_no_native_transcript_and_corrupt_optional_sources_keep_public_plan_history(self):
        self.initialize()
        folder = self.store / "reviewers/orchestration"
        folder.mkdir(parents=True)
        (folder / "plans.json").write_text(json.dumps({"original": dict(
            updated_at=42, goal="legacy-goal", status="abandoned", revision=2, reason="No data", task="PRIVATE")}))
        (folder / "parent-work.json").write_text(json.dumps(dict(
            reason="Initial integration", edits=1, revision="a" * 32, review_due=True, substantial=True,
            paths=["file.tex"], partial=True, sources=["PRIVATE"], request="PRIVATE")))
        (folder / "parent-exclusions.jsonl").write_text(json.dumps(dict(
            revision="a" * 32, excluded_artifacts={"doc.pdf": "built from TeX"}, at=43)) + "\n")
        other = self.root / "linked"
        other.write_text('{"plan_id":"PRIVATE","revision":1,"goal":"PRIVATE","status":"open","updated_at":42}\n')
        local = self.run / "orchestration"
        local.mkdir()
        os.link(other, local / "plans.jsonl")
        (local / "parent-history.jsonl").write_text('{bad json\n{"kind":1}\n')
        result = history.archive(self.run)
        self.assertTrue(result["warnings"])
        self.assertNotIn("PRIVATE", self.markdown())
        note, = self.export()
        for text in ("legacy-goal", "中止理由", "No data", "Initial integration", "built from TeX", "要監査"):
            self.assertIn(text, note)
        self.assertIn("[orchestrator]", self.cli("search", "legacy-goal"))
        (folder / "plans.json").unlink()
        (folder / "plans.json").symlink_to(other)
        with patch.object(history_context, "JOURNAL_LIMIT", 10):
            self.assertTrue(history.archive(self.run)["warnings"])
        self.assertNotIn("PRIVATE", self.markdown())

    def test_report_command_preserves_whitespace_and_rejects_paths_or_invalid_attempts(self):
        self.codex()
        task = tasks.task()
        body = "first  line\n    second line\n"
        task["attempts"][0]["report"].update(summary=body)
        self.store_tasks(task)
        self.archive()
        self.assertEqual(json.loads(self.cli("report", "first-run", tasks.A, "1"))["summary"], body)
        for args in (("first-run", tasks.A, "0"), ("first-run", tasks.A, "2", "--agent", "antigravity"),
                     ("first-run", tasks.A, "1", "--repo", "absent"), ("../first-run", tasks.A, "1"),
                     ("first-run", "../task", "1"), ("first-run", tasks.A, "1/../2")):
            self.cli("report", *args, expected=2)

    def test_note_updates_never_write_through_old_temporary_names_or_linked_folders(self):
        self.codex()
        self.archive()
        self.export()
        vault = self.root / "notes"
        note, = vault.glob("*.md")
        sentinel = self.root / "private"
        sentinel.write_text("unchanged")
        note.with_name("." + note.name + ".tmp").symlink_to(sentinel)
        self.archive()
        self.export()
        self.assertFalse(note.is_symlink())
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sentinel.read_text(), "unchanged")
        state = vault / ".agentrun-export.json"
        rows = json.loads(state.read_text())
        (vault / "moved").symlink_to(self.root, target_is_directory=True)
        next(iter(rows.values()))["file"] = "moved/outside.md"
        state.write_text(json.dumps(rows))
        self.cli("export-md", str(vault), expected=2)
        self.assertFalse((self.root / "outside.md").exists())


class Journals(fixtures.Configured):
    parent = parents.ParentReviews.parent
    edit = parents.ParentReviews.edit

    def test_bad_journal_cannot_block_task_control_or_parent_edits(self):
        target = self.root / "real"
        target.write_text("unchanged")
        for name in ("plans.jsonl", "parent-history.jsonl", "events.jsonl"):
            (self.runs / "orchestration" / name).symlink_to(target)
        self.assertEqual(self.s.call("plan", {"plan_id": "x", "goal": "first"})["revision"], 1)
        self.parent(reason="Manual inspection")
        self.edit()
        self.assertTrue(self.parent()["review_due"])
        for n in range(2):
            key = self.submit("inspect-" + str(n))["task_id"]
            self.assertEqual(self.wait(key)["status"], "verified")
            self.assertTrue(any(key in f.read_text() for f in (self.runs / "live/inbox").glob("*.json")))
            self.control(key, "confirm")
            events = self.runs / "orchestration/events.jsonl"
            events.unlink()
            os.link(target, events)
        self.assertEqual(target.read_text(), "unchanged")

    def test_request_changes_are_not_edit_events_and_no_prompts_or_command_text_are_logged(self):
        for request in ("PRIVATE QUERY 1", "PRIVATE QUERY 2"):
            parent_policy.begin(self.runs, request, store=self.s.store)
            self.parent(reason="Manual maintenance")
            self.edit()
        raw = (self.runs / "orchestration/parent-history.jsonl").read_text()
        self.assertNotIn("PRIVATE", raw)
        self.assertNotIn("xxxx", raw)
        self.assertEqual([json.loads(line)["kind"] for line in raw.splitlines()], ["direct", "edit"] * 2)
        self.assertNotIn("request", raw)
