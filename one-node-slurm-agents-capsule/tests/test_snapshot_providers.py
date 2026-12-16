"""The parent may change the live workspace during a captured provider turn."""
import json
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
from agent_cli import ProviderError, Reviewer
from shared_turn import supply
from test_delegate_service import RUNTIME, Fixture
from test_orchestrate import SCRIPT


class SnapshotProviders(Fixture):
    def setUp(self):
        super().setUp()
        self.binary.write_text(SCRIPT)
        self.stop = threading.Event()
        self.folder = self.root / "input"
        supply(self.folder, {"hashes": {"README.md": "digest"}}, {"source": {"README.md": b"captured"}})

    def peer(self, provider, *, snapshot=True, sandbox=True):
        base = self.root / f"{provider}-{snapshot}-{sandbox}"
        peer = Reviewer(provider, base / "home", base / "store", base / "runtime", self.worker_home,
                        RUNTIME / "install-agent.sh", self.root / "cache", binary=str(self.binary),
                        snapshot_only=snapshot)
        self.addCleanup(peer.close)
        if not sandbox:
            (peer.home / "sandbox-unavailable").touch()
        peer.prepare_input_transport(self.folder, self.stop)
        return peer

    def command(self, peer):
        with patch.object(peer, "execute", wraps=peer.execute) as execute:
            result, _, _ = peer.turn(self.folder, "Shell unavailable. Use capsule-input MCP.",
                                     {}, peer.runtime / "turn", None, 30, self.stop)
        self.assertEqual(result["summary"], peer.provider + " observed captured")
        command, cwd = execute.call_args.args[:2]
        self.assertEqual(cwd, self.folder)
        self.assertNotIn(str(self.workspace), " ".join(command))
        return command

    def test_codex_requires_only_the_input_server_even_with_a_working_sandbox(self):
        for sandbox in (True, False):
            with self.subTest(sandbox=sandbox):
                peer = self.peer("codex", sandbox=sandbox)
                self.assertEqual(peer.input_access["shell_sandbox_available"], sandbox)
                self.assertFalse(peer.input_access["shell_enabled"])
                self.assertTrue(peer.input_access["snapshot_only"])
                command = self.command(peer)
                for setting in ('sandbox_mode="read-only"', 'approval_policy="never"',
                                "features.shell_tool=false", "features.view_image=false",
                                "features.multi_agent=false", 'web_search="disabled"',
                                "mcp_servers.capsule-input.required=true"):
                    self.assertIn(setting, command)
                args = next(c.split("=", 1)[1] for c in command if c.startswith("mcp_servers.capsule-input.args="))
                self.assertEqual(json.loads(args)[-1], str(self.folder))
                keys = next(c.split("=", 1)[1] for c in command if c.startswith("mcp_servers.capsule-input.env_vars="))
                self.assertEqual(set(json.loads(keys)), {"AGENTRUN_DELEGATION_ID", "AGENTRUN_ROLE"})
        normal = self.peer("codex", snapshot=False)
        self.assertNotIn("features.shell_tool=false", self.command(normal))

    def test_claude_is_restricted_to_native_reads_in_the_captured_directory(self):
        command = self.command(self.peer("claude"))
        for flag in ("--restricted", "--safe-mode", "--strict-mcp-config"):
            self.assertIn(flag, command)
        self.assertNotIn("--add-dir", command)
        for flag in ("--tools", "--allowedTools"):
            self.assertEqual(command[command.index(flag) + 1], "Read,Glob,Grep")

    def test_agy_hook_confines_reads_and_denies_unrecognized_file_locations(self):
        peer = self.peer("antigravity")
        self.command(peer)
        hooks = json.loads((peer.home / ".gemini/config/hooks.json").read_text())
        command = shlex.split(hooks["agentrun-review"]["PreToolUse"][0]["hooks"][0]["command"])
        (self.folder / "link").symlink_to(self.workspace)

        def decision(tool, **args):
            raw = json.dumps({"toolCall": {"name": tool, "args": args}})
            result = subprocess.run(command, text=True, input=raw, capture_output=True, timeout=10, check=True)
            return json.loads(result.stdout)["decision"]

        self.assertEqual(decision("read_file", Path="source/README.md"), "allow")
        self.assertEqual(decision("list_dir", DirectoryPath=str(self.folder)), "allow")
        self.assertEqual(decision("grep_search", Query="text"), "allow")
        self.assertEqual(decision("grep_search", search_path="source", IncludeIgnoredFiles=False), "allow")
        self.assertEqual(decision("finish"), "allow")
        self.assertEqual(decision("read_file", Path=str(self.workspace / "README.md")), "deny")
        self.assertEqual(decision("read_file", FutureLocation="unknown"), "deny")
        self.assertEqual(decision("read_file", Path="link/README.md"), "deny")
        self.assertEqual(decision("grep_search", NewSearchPath=str(self.workspace)), "deny")
        self.assertEqual(decision("run_command", CommandLine="pwd"), "deny")

    def test_snapshot_cannot_be_resumed_redirected_or_replaced(self):
        peer = self.peer("claude")
        for folder, session in ((self.workspace, None), (self.folder, "previous")):
            with self.assertRaises(ProviderError):
                peer.turn(folder, "inspect", {}, peer.runtime / "turn", session, 30, self.stop)
        self.folder.rename(self.root / "previous")
        self.folder.mkdir()
        with self.assertRaises(ProviderError):
            peer.turn(self.folder, "inspect", {}, peer.runtime / "turn", None, 30, self.stop)

    def test_model_listing_keeps_the_initialization_message_and_can_be_cancelled(self):
        peer = self.peer("claude")
        peer.ensure(self.stop)
        self.binary.write_text("""#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
request = json.loads(sys.stdin.read())
if Path("hold").exists():
    Path("started").touch()
    time.sleep(60)
time.sleep(.4)
print(json.dumps(dict(type="control_response", response=dict(request_id=request["request_id"],
    subtype="success", response=dict(models=[dict(value="opus")])))))
""")
        self.assertEqual(peer.list_models(self.stop)[0]["id"], "opus")
        scratch = peer.runtime / "scratch/models"
        (scratch / "hold").touch()
        with patch("agent_cli.MODEL_LIST_TIMEOUT", 5), ThreadPoolExecutor(1) as pool:
            future = pool.submit(peer.list_models, self.stop)
            deadline = time.monotonic() + 3
            while not (scratch / "started").exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.stop.set()
            self.assertTrue((scratch / "started").exists())
            with self.assertRaises(InterruptedError):
                future.result(timeout=3)
        with patch("agent_cli.MODEL_LIST_TIMEOUT", .1), self.assertRaises(ProviderError) as error:
            peer.list_models(threading.Event())
        self.assertEqual(error.exception.kind, "model_list_unavailable")
