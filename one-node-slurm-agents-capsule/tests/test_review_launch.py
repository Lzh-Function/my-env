"""Exercise the actual capsule supervisor without Slurm or a model request."""

import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import tomllib
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import test_cross_review as fixtures  # first: it puts the runtime on sys.path
import review_launch
from review_launch import (
    update_antigravity_mcp_environment,
    update_codex_mcp_environment,
    update_review_mcp,
)


class Terminal(io.StringIO):
    def isatty(self):
        return True


class StopDelegationsTests(unittest.TestCase):
    """What the end of the session prints about delegation (review_launch.stop_delegations)."""

    def stop(self, outcome, announce=True):
        def end_session():
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        terminal = Terminal()
        with patch.dict(sys.modules, {"delegate": types.SimpleNamespace(end_session=end_session)}), \
                patch.object(sys, "stderr", terminal):
            review_launch.stop_delegations(announce)
        return terminal.getvalue()

    def test_interrupted_delegations_are_only_counted_the_host_lists_them(self):
        output = self.stop([
            {"id": "d-20261208-120000-aaaaaa", "agent": "codex", "title": "Fix \x1b[31mtests\n",
             "patch": "/runs/artifacts/delegations/d-20261208-120000-aaaaaa/result.patch"},
            {"id": "d-20261208-120000-bbbbbb", "agent": "claude", "title": "t", "patch": None}])
        lines = output.splitlines()
        self.assertTrue(lines[0].startswith("  委任サービスを停止しています… 完了（"), lines)
        # The container's /runs paths mean nothing on the host: delegations_view.py session-end names them there.
        self.assertEqual(lines[1:], ["  委任した作業 2 件を中断しました（パッチは終了後に表示します）"])
        self.assertNotIn("/runs/", output)

    def test_nothing_interrupted_unused_failed_and_batch(self):
        self.assertEqual(self.stop([]).count("\n"), 1)
        self.assertIn("使っていません", self.stop(None))
        failed = self.stop(RuntimeError("the delegation service still holds its lock"))
        self.assertIn(" 失敗\nagentrun: 委任サービスを停止できませんでした: RuntimeError: the delegation service still "
                      "holds its lock\n", failed)
        # Nobody watches a batch run's terminal: nothing but a failure is written.
        self.assertEqual(self.stop([{"id": "d-1", "agent": "codex", "title": "t", "patch": None}], announce=False), "")


class ReviewLaunchTests(unittest.TestCase):
    def test_antigravity_mcp_server_is_replaced_without_losing_other_servers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".gemini/config/mcp_config.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"mcpServers": {
                "cross-review": {"command": "/opt/agentrun/agent-review", "args": ["mcp"]},
                "other": {"command": "keep-other"}}}))
            for socket in ("/tmp/first/review.sock", "/tmp/second/review.sock"):
                server = {"command": "/opt/agentrun/agent-review", "args": ["mcp"],
                          "env": {"AGENT_REVIEW_SOCKET": socket, "UV_CACHE_DIR": "/cache/uv"}}
                update_antigravity_mcp_environment(path, server)
                config = json.loads(path.read_text())
                self.assertEqual(config["mcpServers"]["cross-review"], server)
                self.assertEqual(config["mcpServers"]["other"], {"command": "keep-other"})
            path.write_text("not json")  # a broken file is replaced rather than stopping the run
            update_antigravity_mcp_environment(path, server)
            self.assertEqual(json.loads(path.read_text()), {"mcpServers": {"cross-review": server}})

    def test_review_mcp_keeps_the_delegate_server(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review-mcp.json"
            delegate = {"command": "/opt/agentrun/agent-delegate", "args": ["mcp"]}
            path.write_text(json.dumps({"mcpServers": {
                "cross-review": {"command": "/opt/agentrun/agent-review", "args": ["mcp"]}, "delegate": delegate}}))
            server = {"command": "/opt/agentrun/agent-review", "args": ["mcp"],
                      "env": {"AGENT_REVIEW_SOCKET": "/tmp/review.sock", "UV_CACHE_DIR": "/cache/uv"}}
            update_review_mcp(path, server)
            self.assertEqual(json.loads(path.read_text()),
                             {"mcpServers": {"cross-review": server, "delegate": delegate}})
            path.unlink()  # an overseer's or an older run's layout: only cross-review
            update_review_mcp(path, server)
            self.assertEqual(json.loads(path.read_text()), {"mcpServers": {"cross-review": server}})
            path.write_text("[]")
            with self.assertRaises(ValueError):
                update_review_mcp(path, server)

    def test_codex_mcp_environment_is_replaced_without_losing_preferences(self):
        for original in (
            '[mcp_servers.cross-review.env]\nAGENT_REVIEW_SOCKET = "old"\nEXTRA = "keep"\n',
            '[mcp_servers."cross-review".env]\nAGENT_REVIEW_SOCKET = "old"\nEXTRA = "keep"\n',
            'env = { AGENT_REVIEW_SOCKET = "old", EXTRA = "keep" }\n',
            'env.AGENT_REVIEW_SOCKET = "old"\nenv.EXTRA = "keep"\n',
        ):
            with (
                self.subTest(original=original),
                tempfile.TemporaryDirectory() as directory,
            ):
                path = Path(directory) / "config.toml"
                path.write_text(
                    'model = "saved-model"\nmodel_reasoning_effort = "low"\n'
                    'developer_instructions = """\n[mcp_servers.cross-review.env]\nkeep this instruction\n"""\n'
                    '[mcp_servers.cross-review]\ncommand = "agent-review"\n'
                    + original
                    + '\n[[entries]]\nname = "keep-array-item"\n[mcp_servers.other]\ncommand = "keep-other"\n'
                )
                for socket in ("/tmp/first/review.sock", "/tmp/second/review.sock"):
                    update_codex_mcp_environment(
                        path,
                        {"AGENT_REVIEW_SOCKET": socket, "UV_CACHE_DIR": "/cache/uv"},
                    )
                    config = tomllib.loads(path.read_text())
                    self.assertEqual(config["model"], "saved-model")
                    self.assertEqual(config["model_reasoning_effort"], "low")
                    self.assertEqual(
                        config["developer_instructions"],
                        "[mcp_servers.cross-review.env]\nkeep this instruction\n",
                    )
                    self.assertEqual(config["entries"], [{"name": "keep-array-item"}])
                    self.assertEqual(
                        config["mcp_servers"]["other"]["command"], "keep-other"
                    )
                    self.assertEqual(
                        config["mcp_servers"]["cross-review"]["env"],
                        {
                            "AGENT_REVIEW_SOCKET": socket,
                            "UV_CACHE_DIR": "/cache/uv",
                            "EXTRA": "keep",
                        },
                    )

    def delegation_service(self, fixture, runtime):
        """A stand-in for a delegation service that is still running at the end of the session: it holds
        the service lock (its PID in it), records the SIGTERM it gets and exits without ending the
        delegation it left running, which end_session then ends."""
        runtime.mkdir(mode=0o700)
        (runtime / "config.json").write_text(json.dumps({
            "worker_home": str(fixture.home), "workspace": str(fixture.repo), "runs": str(fixture.run),
            "store": str(fixture.root / "store"), "installer": "/bin/true", "cache": str(fixture.root / "cache"),
            "worker_agent": "claude", "interactive": False, "binaries": {}}))
        directory = fixture.run / "delegations/d-20261208-120000-abcdef"
        directory.mkdir(parents=True)
        (directory / "state.json").write_text(json.dumps({
            "id": directory.name, "agent": "codex", "title": "t", "base": "0" * 40, "status": "running",
            "created_at": 1.0, "error": None, "turns": [{"number": 1, "kind": "start", "status": "running"}]}))
        holder = ("import fcntl, os, signal, sys, time\n"
                  "lock = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
                  "fcntl.flock(lock, fcntl.LOCK_EX)\n"
                  "os.write(lock, (str(os.getpid()) + '\\n').encode())\n"
                  "def stop(*_):\n"
                  "    open(sys.argv[2], 'w').write('SIGTERM')\n"
                  "    sys.exit(0)\n"
                  "signal.signal(signal.SIGTERM, stop)\n"
                  "print('ready', flush=True)\n"
                  "time.sleep(120)\n")
        process = subprocess.Popen([sys.executable, "-c", holder, str(runtime / "service.lock"),
                                    str(fixture.root / "service-stopped")], stdout=subprocess.PIPE, text=True,
                                   start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.assertEqual(process.stdout.readline().strip(), "ready")
        process.stdout.close()
        return process, directory

    def scenario(self, crash=False, review_env=None, delegation=False):
        fixture = fixtures.CrossReviewTests(
            "test_idempotency_and_stale_question_rejection"
        )
        fixture.setUp()
        # Never the container's real delegation service: end_session stops whatever holds this folder's lock.
        delegate_runtime = fixture.root / "delegate-runtime"
        if delegation:
            holder, directory = self.delegation_service(fixture, delegate_runtime)
        if review_env is not None:
            (fixture.run / "launch.json").write_text(json.dumps({"review_env": review_env}))
        if crash:
            fixture.brief.write_text("timeout")
        self.addCleanup(fixture.doCleanups)
        (fixture.run / "session.json").write_text(
            '{"mode":"assist","run_id":"launcher-test","session_key":"session-test"}'
        )
        (fixture.home / ".claude").mkdir(exist_ok=True)
        binary = fixture.root / "bin"
        binary.mkdir()
        installer = fixture.root / "fake-installer.sh"
        installer.write_text(
            '#!/bin/sh\nset -eu\nmkdir -p "$HOME/.local/bin"\ncp '
            + shlex.quote(str(fixture.binary))
            + ' "$HOME/.local/bin/codex"\nchmod +x "$HOME/.local/bin/codex"\n'
        )
        curl = binary / "curl"
        curl.write_text(
            f'#!{sys.executable}\nimport shutil,sys\nshutil.copyfile({str(installer)!r},sys.argv[sys.argv.index("-o")+1])\n'
        )
        curl.chmod(0o755)
        worker = fixture.root / "worker.py"
        worker.write_text(f"""
import json, os, signal, subprocess, sys, time
from pathlib import Path
client={str(fixtures.RUNTIME / "agent-review")!r}
supervisor=os.getppid()
children=Path(f'/proc/{{supervisor}}/task/{{supervisor}}/children').read_text().split()
services=[int(p) for p in children if int(p)!=os.getpid()]
assert len(services)==1, services
service_args=Path(f'/proc/{{services[0]}}/cmdline').read_bytes().decode().rstrip('\\0').split('\\0')
review_config=json.loads(Path(service_args[-2]).read_text())
service_fds=Path(f'/proc/{{services[0]}}/fd')
assert os.readlink(service_fds/'0')=='/dev/null'
assert os.readlink(service_fds/'1')=={str(fixture.run / "live/review_service.log")!r}
assert os.readlink(service_fds/'2')==os.readlink(service_fds/'1')
def call(*args):
    value=subprocess.run([sys.executable,client,*args],capture_output=True,text=True,check=True)
    return json.loads(value.stdout)
state=call('run','--request-id','start','--brief',{str(fixture.brief)!r})
if {crash!r}:
    deadline=time.monotonic()+30  # the reviewer starts slowly on a loaded machine (CI, the pseudo-cluster)
    while time.monotonic()<deadline:
        records=list((Path({str(fixture.run)!r})/'reviews'/state['review_thread_id']/state['review_id']/'turns').glob('*/status.json'))
        active=[json.loads(p.read_text()) for p in records if json.loads(p.read_text()).get('pid')]
        if active:
            commandline=Path(f'/proc/{{active[0]["pid"]}}/cmdline').read_bytes()
            if b'_launch' not in commandline and b'--json' in commandline:break
        time.sleep(.02)
    assert active
    state['reviewer_pid']=active[0]['pid']
    os.kill(services[0],signal.SIGKILL)
else:
    for _ in range(15):
        state=call('events',state['review_id'],'--after',str(state['cursor']),'--wait-seconds','1')
        if state['status']=='waiting_reply':break
    assert state['status']=='waiting_reply',state
Path({str(fixture.root / "worker-state.json")!r}).write_text(json.dumps(dict(state,socket=os.environ['AGENT_REVIEW_SOCKET'],review_config=review_config)))
sys.exit(42)
""")
        env = dict(
            os.environ,
            HOME=str(fixture.home),
            PATH=str(binary) + ":" + os.environ["PATH"],
            SLURM_JOB_END_TIME="1",
            AGENTRUN_DELEGATE_RUNTIME=str(delegate_runtime),
        )
        result = subprocess.run(
            [
                sys.executable,
                str(fixtures.RUNTIME / "review_launch.py"),
                "--agent",
                "claude",
                "--run-dir",
                str(fixture.run),
                "--workspace",
                str(fixture.repo),
                "--reviewer-store",
                str(fixture.root / "persisted"),
                "--cache-dir",
                str(fixture.root / "cache"),
                "--",
                sys.executable,
                str(worker),
            ],
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        if delegation:
            # The service got SIGTERM, and the delegation it left running was ended with its changes.
            self.assertEqual((fixture.root / "service-stopped").read_text(), "SIGTERM")
            self.assertEqual(holder.wait(timeout=10), 0)
            state = json.loads((directory / "state.json").read_text())
            self.assertEqual((state["status"], state["error"]["kind"]), ("interrupted", "service_stopped"))
            self.assertEqual(state["turns"][0]["status"], "interrupted")
            log = (fixture.run / "delegations/service.log").read_text()
            self.assertIn("end of session: stopping the delegation service (process " + str(holder.pid) + ")", log)
            # The host's end-of-session summary reads what was interrupted (no work copy: no patch).
            summary = json.loads((fixture.run / "delegations/session_end.json").read_text())
            self.assertEqual(summary["interrupted"], [{"id": directory.name, "agent": "codex", "title": "t",
                                                       "patch": None}])
        else:
            self.assertFalse((fixture.run / "delegations").exists())
        worker_state = json.loads((fixture.root / "worker-state.json").read_text())
        state = json.loads(
            (
                fixture.run / "reviews" / worker_state["review_thread_id"] / worker_state["review_id"] / "state.json"
            ).read_text()
        )
        self.assertEqual(state["status"], "failed" if crash else "cancelled")
        request = json.loads(
            (
                fixture.run / "reviews" / worker_state["review_thread_id"] / worker_state["review_id"] / "request.json"
            ).read_text()
        )
        self.assertEqual(request["parent_run"], "launcher-test")
        self.assertEqual(request["parent_session_key"], "session-test")
        self.assertFalse(Path(worker_state["socket"]).exists())
        if not crash:
            self.assertTrue(list((fixture.root / "persisted/codex").glob("**/*.jsonl")))
        else:
            process = Path("/proc") / str(worker_state["reviewer_pid"]) / "stat"
            self.assertTrue(
                not process.exists()
                or process.read_text().rsplit(")", 1)[1].split()[0] == "Z"
            )
        self.assertFalse(
            (fixture.run / "artifacts/agent-cli.json").exists(),
            "Reviewer overwrote worker metadata",
        )
        self.assertTrue(
            (
                fixture.run
                / "reviews/runtime/codex/installation/artifacts/agent-cli.json"
            ).is_file()
        )
        config = json.loads(
            (fixture.run / "container_config/review-mcp.json").read_text()
        )
        self.assertEqual(
            config["mcpServers"]["cross-review"]["env"]["AGENT_REVIEW_SOCKET"],
            worker_state["socket"],
        )
        self.assertNotIn("job_deadline", worker_state["review_config"])
        return worker_state

    def test_saved_review_options_reach_container_supervisor(self):
        state = self.scenario(review_env={
            "AGENT_REVIEW_CODEX_MODEL": "fixture-model",
            "AGENT_REVIEW_CODEX_EFFORT": "low",
            "AGENT_REVIEW_ANTIGRAVITY_MODEL": "fixture-flash-high",
            "AGENT_REVIEW_ACTIVE_TIMEOUT": "600",
            "AGENT_REVIEW_MAX_EXCHANGES": "1",
            "AGENT_REVIEW_THREAD_TIMEOUT": "1",
        })
        config = state["review_config"]
        # Settings are kept per reviewer; the worker's own provider is never a reviewer.
        self.assertEqual(config["reviewer_settings"], {"codex": {"model": "fixture-model", "effort": "low"},
                                                       "antigravity": {"model": "fixture-flash-high"}})
        self.assertEqual(config["active_timeout"], 600)
        self.assertNotIn("max_exchanges", config)
        self.assertNotIn("thread_timeout", config)

    def test_installer_dialogue_and_parent_exit_preserve_native_history(self):
        self.scenario()

    def test_service_sigkill_recovers_recorded_reviewer_process(self):
        self.scenario(crash=True)

    def test_the_end_of_the_session_stops_the_delegation_service(self):
        self.scenario(delegation=True)


if __name__ == "__main__":
    unittest.main()
