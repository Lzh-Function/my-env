"""v1.0.6: the names of agentrun's tmux tabs and `--name` for sessions.

Tabs read "<folder>·<agent>" (with the parent folder when another window shows the same folder
name for another repository), "<name>·<agent>" for a named session and "監督·..." for an overseer;
the host marks each window's kind (@agentrun_kind) and repository (@agentrun_repo), and colours
overseer and group tabs. Names live on the host (~/.agentrun/run-names.json) and become the
conversation's history title. The tmux tests run a tmux server of their own (TMUX_TMPDIR).
"""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
LAUNCHER = ROOT / "runtime/agentrun/agentrun"
sys.path.insert(0, str(ROOT / "runtime/agentrun"))
sys.path.insert(0, str(TESTS))

import run_names  # noqa: E402
import sessions  # noqa: E402
import tmux_windows  # noqa: E402


class Home(unittest.TestCase):
    """A HOME and a history folder of the test's own."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agentrun names ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("TMUX", "TMUX_PANE", "AGENTRUN_TMUX") and not key.startswith("SLURM_")}
        self.env.update(HOME=str(self.home), AGENTRUN_HISTORY_DIR=str(self.root / "history"))
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_in(self, repo, name, agent="codex"):
        run = Path(repo) / ".agent-runs" / name
        run.parent.mkdir(parents=True, exist_ok=True)
        sessions.init(run, agent, str(repo), "assist")
        return run

    def resumed(self, source, name):
        """A run that resumes SOURCE's conversation, as the launcher writes it (session.json)."""
        run = self.run_in(sessions.manifest(source)["repo"], name)
        data = sessions.manifest(run)
        data.update(session_key=sessions.manifest(source)["session_key"], parent_run_id=source.name)
        sessions.save(run, data)
        return run


class LabelTests(unittest.TestCase):
    def test_window_names_keep_printable_unicode_and_fit_the_tab(self):
        self.assertEqual(tmux_windows.clean_name("実験\t#1\x07  ノート​"), "実験 1 ノート")
        self.assertEqual(tmux_windows.clean_name("\x1b#"), "session")
        long = tmux_windows.clean_name("あ" * 30)  # 60 columns
        self.assertEqual(long, "あ" * 19 + "…")  # 39 columns: one more wide character would not fit
        self.assertTrue(long.endswith("…"))
        self.assertEqual(tmux_windows.file_stem("x/sim a·codex"), "x_sim_a_codex")
        self.assertEqual(tmux_windows.file_stem("監督·claude"), "claude")

    def test_labels_of_sessions_overseers_and_the_group_chat(self):
        label = tmux_windows.window_label
        self.assertEqual(label("/w/a/sim-a", "codex"), "sim-a·codex")
        # Another window shows "sim" for another repository: the parent folder tells them apart.
        self.assertEqual(label("/w/b/sim", "codex", others=["/w/a/sim"]), "b/sim·codex")
        self.assertEqual(label("/w/a/sim", "claude", others=["/w/a/sim"]), "sim·claude")
        # A name replaces the folder part (and is cut so the agent stays visible).
        self.assertEqual(label("/w/b/sim", "codex", name="損失の調査", others=["/w/a/sim"]), "損失の調査·codex")
        named = label("/w/sim", "antigravity", name="x" * 60)
        self.assertTrue(named.endswith("…·antigravity"))
        self.assertLessEqual(tmux_windows.display_width(named), tmux_windows.WIDTH)
        self.assertEqual(label("/s/overseer", "claude", "overseer"), "監督·claude")
        self.assertEqual(label("/s/overseer", "claude", "overseer", name="週次"), "監督·週次")
        self.assertEqual(label("/s", "claude", "group"), "group·chat")


class StoreTests(Home):
    def test_names_are_cleaned_and_limited(self):
        self.assertEqual(run_names.clean("  実験\tA\n  第2回 \x00"), "実験 A 第2回")
        self.assertEqual(run_names.clean("   "), "")
        self.assertEqual(run_names.clean("あ" * 60), "あ" * 60)
        with self.assertRaisesRegex(ValueError, "60 文字まで"):
            run_names.clean("あ" * 61)
        result = subprocess.run([sys.executable, str(ROOT / "runtime/agentrun/run_names.py"), "clean", "x" * 61],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("60 文字まで", result.stderr)

    def test_a_name_is_kept_on_the_host_and_becomes_the_conversations_title(self):
        import history_index
        repo = self.root / "repo"
        first = self.run_in(repo, "20261204_100000_assist_codex_a")
        self.assertEqual(run_names.assign(first, "損失の調査"), "損失の調査")
        store = self.home / ".agentrun/run-names.json"
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(store.parent.stat().st_mode), 0o700)
        self.assertEqual(run_names.get(first), "損失の調査")
        self.assertEqual(run_names.get(str(first) + "/."), "損失の調査")  # by the resolved folder
        # The title is where `agentrun history` looks for it: the key of the conversation the run
        # starts, which every resume of it shares.
        row = {"run_id": first.name, "run_parent": str(first.parent.resolve()), "session_key": first.name,
               "metadata_json": "{}", "markdown": ""}
        self.assertEqual(history_index.Conversation([row]).label(), "損失の調査")
        titles = json.loads((self.root / "history/titles.json").read_text())
        self.assertEqual(titles[history_index.Conversation([row]).key]["run_id"], first.name)
        # A resume takes the name with it (hold resume and resume-all windows show it) ...
        second = self.resumed(first, "20261204_110000_resume-assist_codex_b")
        self.assertEqual(run_names.assign(second, None, first), "損失の調査")
        self.assertEqual(run_names.get(second), "損失の調査")
        # ... and a name given on resume replaces it, for the tab and the conversation alike.
        third = self.resumed(second, "20261204_120000_resume-assist_codex_c")
        run_names.assign(third, "勾配の確認", second)
        self.assertEqual(run_names.get(third), "勾配の確認")
        later = dict(row, run_id=third.name)
        self.assertEqual(history_index.Conversation([row, later]).label(), "勾配の確認")
        # --name '' on a resume takes the name away (the title this name gave goes too) ...
        fourth = self.resumed(third, "20261204_130000_resume-assist_codex_d")
        run_names.assign(fourth, "", third)
        self.assertEqual(run_names.get(fourth), "")
        self.assertNotIn(history_index.Conversation([row]).key, json.loads((self.root / "history/titles.json").read_text()))
        # ... and nothing is inherited from a run without a name.
        fifth = self.resumed(fourth, "20261204_140000_resume-assist_codex_e")
        self.assertEqual(run_names.assign(fifth, None, fourth), "")
        self.assertEqual(run_names.get(fifth), "")

    def test_a_run_folder_renamed_at_the_sessions_end_keeps_its_name(self):
        # The launcher's finish code renames the folder to <run ID>_<run_title.txt> (batch runs).
        repo = self.root / "repo"
        run = self.run_in(repo, "20261204_100000_assist_codex")
        run_names.assign(run, "データ前処理")
        renamed = run.parent / (run.name + "_cleaned-dataset-pipeline")
        run.rename(renamed)
        self.assertEqual(run_names.get(renamed), "データ前処理")
        later = self.resumed(renamed, "20261204_110000_resume-assist_codex")
        self.assertEqual(run_names.assign(later, None, renamed), "データ前処理")
        self.assertEqual(run_names.get(later), "データ前処理")
        # Only that run: another folder starting with the same name, whose session.json gives
        # another run ID (mktemp's suffix for a launch in the same second), is not it.
        other = self.run_in(repo, run.name + "_Ab12Cd")
        self.assertEqual(run_names.get(other), "")
        # While the named folder is still there, a look-alike folder is not it either.
        named = self.run_in(repo, "20261204_120000_assist_codex")
        run_names.assign(named, "元")
        twin = self.run_in(repo, named.name + "_x")
        data = sessions.manifest(twin)
        data["run_id"] = named.name
        sessions.save(twin, data)
        self.assertEqual(run_names.get(twin), "")

    def test_names_starting_with_a_dash_are_names(self):
        tool = [sys.executable, str(ROOT / "runtime/agentrun/run_names.py")]
        result = subprocess.run([*tool, "clean", "--", "-試作"], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, "-試作\n"), result.stderr)
        run = self.run_in(self.root / "repo", "20261204_100000_assist_codex")
        script = ('source "$1"; ensure_default_gh_env_file() { :; }; parse_run_args --name "$2"; '
                  'assign_session_name "$3"; printf "<%s>\n" "$SESSION_NAME"')
        result = subprocess.run(["bash", "-c", script, "bash", str(LAUNCHER), "-wip", str(run)], cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], "<-wip>", result.stdout)
        self.assertEqual(run_names.get(run), "-wip")
        # The wizard's check of the answer.
        result = subprocess.run(["bash", "-c", 'source "$1"; wizard_valid_name "$2"', "bash", str(LAUNCHER), "-wip"],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, "-wip\n"), result.stderr)

    def test_the_history_title_a_person_chose_stays_when_a_name_is_removed(self):
        import history_index
        run = self.run_in(self.root / "repo", "20261204_100000_assist_codex_a")
        run_names.assign(run, "仮の名前")
        key = run_names.conversation_of(run)[0]
        titles = {key: {"title": "あとで付けた題", "run_id": run.name}}
        (self.root / "history/titles.json").write_text(json.dumps(titles, ensure_ascii=False))
        again = self.resumed(run, "20261204_110000_resume-assist_codex_b")
        run_names.assign(again, "", run)
        self.assertEqual(history_index.load_titles()[key]["title"], "あとで付けた題")

    def test_the_hold_resume_windows_use_the_stored_names(self):
        import hold
        a, b = self.root / "a/sim", self.root / "b/sim"
        plain = self.run_in(a, "20261204_100000_assist_codex_a")
        other = self.run_in(b, "20261204_100100_assist_codex_b")
        named = self.run_in(b, "20261204_100200_assist_claude_c", agent="claude")
        run_names.assign(named, "実験 B")
        boss = self.run_in(self.root / "shared/overseer", "20261204_100300_assist_claude_d", agent="claude")
        (boss / "overseer.json").write_text(json.dumps({"version": 1, "shared": str(self.root / "shared")}))
        (boss / "capsule.yaml").write_text(f"run_id: {boss.name}\nagent: claude\noverseer: true\n")
        fake = self.run_in(self.root / "repo", "20261204_100400_assist_codex_e")
        (fake / "overseer.json").write_text("{}")  # without capsule.yaml's mark: an ordinary session
        with mock.patch.object(tmux_windows, "window_repos", return_value=[]):
            names = hold.window_names([plain, other, named, boss, fake, plain])
        # The last: a/sim again, now beside b/sim's window.
        self.assertEqual(names, ["sim·codex", "b/sim·codex", "実験 B·claude", "監督·claude", "repo·codex",
                                 "a/sim·codex"])
        self.assertEqual(hold.window_facts(boss)[0], "overseer")
        self.assertEqual(hold.window_facts(fake)[0], "session")


class PsTests(Home):
    def test_ps_shows_the_name_and_the_windows_full_repository_path(self):
        import active
        repo = self.root / "deep/folder/repo"
        run = self.run_in(repo, "20261204_100000_assist_codex")
        jobs = {"9001": {"job": "9001", "state": "RUNNING", "partition": "gpu", "nodes": "n1", "cpus": "8",
                         "elapsed": "1:00", "limit": "2:00:00", "tres": "", "workdir": "", "name": "agentrun-hold"}}
        item = {"run": run, "agent": "codex", "mode": "assist", "repo": str(repo), "overlap": True, "updated": "",
                "batch": False, "step": "3", "queued": False, "task": "", "name": "損失の調査"}
        places = {str(run.resolve()): ("@4", "agentrun:2", "損失の調査·codex", str(repo))}
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            active.show(jobs, {"9001": [item]}, [], places)
        self.assertIn("名前: 損失の調査", shown.getvalue())
        self.assertIn(f"窓の repo: {repo}", shown.getvalue())


class LauncherOptionTests(Home):
    def test_assist_overseer_and_resume_take_name(self):
        script = ('source "$1"; ensure_default_gh_env_file() { :; }; parse_run_args --name "$2"; '
                  'printf "<%s>%s\\n" "$SESSION_NAME" "$SESSION_NAME_GIVEN"')
        result = subprocess.run(["bash", "-c", script, "bash", str(LAUNCHER), "  実験\tA  "], cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.stdout.splitlines()[-1], "<実験 A>1", result.stderr)
        result = subprocess.run(["bash", "-c", script, "bash", str(LAUNCHER), "x" * 61], cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("60 文字まで", result.stderr)
        result = subprocess.run([str(LAUNCHER), "resume", "--name", "x", "--list"], cwd=self.root,
                                capture_output=True, text=True)
        self.assertNotIn("知らないオプション", result.stderr)
        result = subprocess.run([str(LAUNCHER), "resume", "--name", "x" * 61, "--list"], cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        # Not saved in templates.
        result = subprocess.run([str(LAUNCHER), "template", "save", "t", "--name", "実験", "--no-secrets"],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--name はテンプレートに保存しません", result.stderr)
        self.assertNotIn("実験", (self.home / ".agentrun/templates/t.json").read_text())


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class KindTests(Home):
    """Window kinds and tab colours, against a tmux server of the test's own."""

    def setUp(self):
        super().setUp()
        sockets = self.root / "tmux"
        sockets.mkdir()
        (self.home / ".hushlogin").touch()
        os.environ.update(TMUX_TMPDIR=str(sockets), SHELL="/bin/bash")
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], env=dict(os.environ), capture_output=True)

    def option(self, window, name):
        return tmux_windows.tmux("show-options", "-wqv", "-t", window, name).strip()

    def test_kinds_repositories_and_colours_are_set_on_the_windows_only(self):
        tmux_windows.ensure_session(self.root)
        tmux_windows.tmux("set-option", "-gw", "window-status-format", "<#I #W>")  # as a ~/.tmux.conf would
        repo = self.root / "a/sim"
        repo.mkdir(parents=True)
        script = tmux_windows.write_script(["sleep 60"], name="t")
        session = tmux_windows.add_window("sim·codex", self.root, script, kind="session", repo=repo)
        script = tmux_windows.write_script(["sleep 60"], name="t")
        overseer = tmux_windows.add_window("監督·claude", self.root, script, kind="overseer", repo=self.root)
        script = tmux_windows.write_script(["sleep 60"], name="t")
        group = tmux_windows.add_window("group·chat", self.root, script)
        tmux_windows.set_kind(group, "group")
        self.assertEqual([self.option(w, "@agentrun_kind") for w in (session, overseer, group)],
                         ["session", "overseer", "group"])
        self.assertEqual(self.option(session, "@agentrun_repo"), str(repo.resolve()))
        # The person's own format, coloured: yellow for the overseer, cyan for the group chat.
        self.assertEqual(self.option(overseer, "window-status-format"), "#[fg=black,bg=yellow]<#I #W>#[default]")
        self.assertTrue(self.option(overseer, "window-status-current-format").startswith("#[fg=black,bg=yellow,bold]"))
        self.assertTrue(self.option(group, "window-status-format").startswith("#[fg=black,bg=cyan]"))
        self.assertEqual(self.option(session, "window-status-format"), "")  # its own option: not set
        self.assertEqual(tmux_windows.tmux("show-options", "-gwv", "window-status-format").strip(), "<#I #W>")
        self.assertEqual(tmux_windows.window_repos(), [str(repo.resolve())])
        self.assertEqual(sorted(tmux_windows.taken_names()), sorted(["shell", "sim·codex", "監督·claude", "group·chat"]))
        with self.assertRaises(ValueError):
            tmux_windows.set_kind(group, "other")
        # Windows are still found by the run they show, never by their name.
        tmux_windows.mark(session, self.root / "run")
        self.assertEqual(tmux_windows.windows()[os.path.realpath(str(self.root / "run"))][::2],
                         (session, "sim·codex"))
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            tmux_windows.status()
        self.assertIn(f"sim·codex  （{repo.resolve()}）", shown.getvalue())
        # A repository with control characters (an older run's session.json, which its container
        # could write) reaches neither the window option nor the terminal.
        tmux_windows.tmux("set-option", "-w", "-t", session, "@agentrun_repo", "/x\x1b]0;owned\x07")
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            tmux_windows.status()
        self.assertNotIn("\x1b", shown.getvalue())
        self.assertNotIn("\x07", shown.getvalue())
        tmux_windows.set_kind(session, "session", repo="/y\x1b[31m")
        self.assertEqual(self.option(session, "@agentrun_repo"), "/y[31m")

    def test_the_launchers_overseer_window_is_named_and_marked_as_an_overseer(self):
        # What `agentrun overseer` gives tmux_windows.py session (session_window_args): the kind
        # from OVERSEER (set before overseer.json is written), the agent from capsule.yaml.
        workspace = self.root / "shared/overseer"
        run = workspace / ".agent-runs/20261204_100000_assist_claude"
        run.mkdir(parents=True)
        (run / "capsule.yaml").write_text("run_id: x\nagent: claude\noverseer: true\n")
        script = ('source "$1"; OVERSEER=1; session_window_args "$2" "$3"; '
                  'tmux_tool session --run "$2" --cwd "$3" "${SESSION_WINDOW_ARGS[@]}" -- sleep 60')
        result = subprocess.run(["bash", "-c", script, "bash", str(LAUNCHER), str(run), str(workspace)],
                                cwd=self.root, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        listing = tmux_windows.tmux("list-windows", "-t", tmux_windows.TARGET, "-F",
                                    "#{window_id}\t#{window_name}").splitlines()
        window, name = listing[-1].split("\t")
        self.assertEqual(name, "監督·claude")
        self.assertEqual(self.option(window, "@agentrun_kind"), "overseer")
        self.assertTrue(self.option(window, "window-status-format").startswith("#[fg=black,bg=yellow]"))


if __name__ == "__main__":
    unittest.main()
