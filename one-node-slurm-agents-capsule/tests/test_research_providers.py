"""A research or data grant opens only that turn's private input reader."""
import asyncio
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime/agentrun"))
import research_data
import research_web
from agent_cli import CAPTURE_TOOLS, Delegate, ProviderError, Reviewer, process_identity
from shared_turn import supply
from test_cross_review import FAKE
from test_delegate_service import FAKE as WRITER
from test_delegate_service import RUNTIME, Fixture

# Use the same version, capability and read-only sandbox probes as the audit
# fixture. The turn itself records the generated native CLI arguments.
SCRIPT = FAKE[:FAKE.index("assert os.environ['AGENTRUN_ROLE']")] + """
assert os.environ['AGENTRUN_ROLE']=='reviewer'
provider=os.environ['AGENTRUN_AGENT']
result={'answer':'done'}
if provider=='codex':
    Path(args[args.index('-o')+1]).write_text(json.dumps(result))
    print(json.dumps({'type':'thread.started','thread_id':'fresh'}))
    print(json.dumps({'type':'turn.completed'}))
elif provider=='antigravity':
    print(json.dumps(dict(event='result',result=dict(status='SUCCESS',conversation_id='fresh',structured_output=result))))
else:
    print(json.dumps(dict(type='result',session_id='fresh',subtype='success',structured_output=result,
                          model='/data/sample.csv',usage={'output_tokens':7,'private':'row'})))
printable=dict(args=args,search=os.environ.get('ENABLE_TOOL_SEARCH'))
(home/'call.json').write_text(json.dumps(printable))
"""


class GrantedProviders(Fixture):
    def setUp(self):
        super().setUp()
        self.binary.write_text(SCRIPT)
        self.stop = threading.Event()
        self.private = self.root / "private"
        self.private.mkdir()
        self.folder = self.private / "input"
        supply(self.folder, {}, {})
        self.grant = self.private / "grants.json"
        self.grant.write_text(json.dumps({"version": 1, "web": True}))

    def peer(self, provider, *, snapshot=True):
        base = self.runs / (provider + str(snapshot))
        peer = Reviewer(provider, self.private / "home", self.private / "store", base / "runtime", self.worker_home,
                        RUNTIME / "install-agent.sh", self.root / "cache", binary=str(self.binary),
                        snapshot_only=snapshot)
        self.addCleanup(peer.close)
        peer.durable_exchange = base / "exchange"
        peer.input_grants = self.grant
        peer.input_tools = research_web.TOOLS
        return peer

    def call(self, peer):
        peer.prepare_input_transport(self.folder, self.stop)
        self.assertEqual(peer.input_access["additional_tools"], list(peer.input_tools))
        self.assertFalse(peer.input_access["shell_enabled"])
        self.assertNotIn(str(self.grant), json.dumps(peer.input_access))
        answer, _, _ = peer.turn(self.folder, "Synthetic grant", {}, self.private / "exchange", None, 30, self.stop)
        self.assertEqual(answer, {"answer": "done"})
        self.assertEqual(list(peer.durable_exchange.iterdir()), [peer.durable_exchange / "status.json"])
        for path in self.runs.rglob("*"):
            self.assertNotIn(path.name, ("stdout.jsonl", "stderr.log", "prompt.txt", "answer.json", "schema.json"))
        record = json.loads((peer.home / "call.json").read_text())
        args = record["args"]
        self.assertNotIn(str(self.workspace), " ".join(args))
        self.assertFalse(any("bypass" in flag or "skip-permissions" in flag for flag in args))
        return record, args

    def test_private_exchange_keeps_only_the_running_identity_and_final_status(self):
        peer = self.peer("claude")
        marker = "/data/private-synthetic-sample.csv"
        exchange = self.private / "exchange"
        status = peer.durable_exchange / "status.json"
        process_ids = []

        def running(*_):
            record = json.loads(status.read_text())
            self.assertEqual(record["status"], "running")
            self.assertEqual(process_identity(peer.process.pid),
                             {k: record[k] for k in ("pid", "start_ticks", "boot_id")})
            process_ids.append(record["pid"])

        command = [sys.executable, "-c", """
from pathlib import Path
import os, sys
prompt = sys.stdin.read()
print(prompt)
print(prompt, file=sys.stderr)
for key in ('TMPDIR', 'CLAUDE_CODE_TMPDIR'):
    (Path(os.environ[key])/key).write_text(prompt)
"""]
        peer.execute(command, self.folder, exchange, marker, 10, self.stop, running)
        self.assertEqual(json.loads(status.read_text())["status"], "success")
        self.assertIn(marker, (exchange / "stdout.jsonl").read_text())
        self.assertIn(marker, (exchange / "stderr.log").read_text())
        for name in ("TMPDIR", "CLAUDE_CODE_TMPDIR"):
            self.assertEqual((peer.home / "scratch/exchange" / name).read_text(), marker)
        with self.assertRaises(ProviderError) as failed:
            peer.execute(command[:-1] + [command[-1] + "\nsys.exit(1)"], self.folder, exchange / "repair",
                         "rate limit " + marker, 10, self.stop, running)
        self.assertEqual(failed.exception.kind, "rate_limit")
        self.assertNotIn(marker, str(failed.exception))
        self.assertEqual(len(set(process_ids)), 2)
        self.assertEqual(json.loads(status.read_text())["status"], "failed")
        self.assertEqual(list(peer.durable_exchange.iterdir()), [status])
        for path in self.runs.rglob("*"):
            if path.is_file():
                self.assertNotIn(marker, path.read_text())

    def test_cancelled_exchange_propagates_category_without_copying_diagnostics(self):
        peer = self.peer("claude")
        exchange = self.private / "exchange"
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        for error in (TimeoutError, InterruptedError, OSError):
            def cancel(*_args, failure=error):
                raise failure(str(self.private))

            with self.subTest(error=error), self.assertRaises(ProviderError if error is OSError else error) as caught:
                peer.execute(command, self.folder, exchange, "prompt", 10, self.stop, cancel)
            self.assertNotIn(str(self.private), str(caught.exception))
            self.assertIsNone(peer.process)
            self.assertEqual(json.loads((peer.durable_exchange / "status.json").read_text())["status"], "failed")
        with self.assertRaises(ProviderError):
            peer.execute(command, self.folder, peer.durable_exchange, "prompt", 10, self.stop)
        self.assertFalse((peer.durable_exchange / "prompt.txt").exists())
        for error in (InterruptedError, TimeoutError):
            failure = error(str(self.private))
            with patch.object(peer, "execute", side_effect=failure), self.assertRaises(error) as caught:
                peer.prepare_input_transport(self.folder, self.stop)
            self.assertNotIn(str(self.private), str(caught.exception))

    def test_direct_writer_with_references_keeps_canary_but_discards_provider_streams(self):
        self.binary.write_text(WRITER)
        peer = Delegate("codex", self.private / "home", self.private / "sessions", self.runs / "runtime",
                        self.worker_home, RUNTIME / "install-agent.sh", self.root / "cache", binary=str(self.binary))
        self.addCleanup(peer.close)
        peer.durable_exchange = self.runs / "exchange"
        canary = "agentrun-guard-canary-" + "1" * 32
        exchange = self.private / "exchange"
        marker = "/data/synthetic-ref.csv"
        result, session, _ = peer.turn(self.workspace, "true " + canary + "\n" + marker, {}, exchange, None, 30,
                                       self.stop, canary=canary, delegation_id="d-private", sandbox=True)
        self.assertEqual(result["status"], "done")
        self.assertTrue((peer.runtime / "canary" / canary).is_file())
        self.assertIn(peer.home / "scratch", peer.sandbox_roots(self.workspace))
        peer.turn(self.workspace, marker, {}, exchange / "repair", session, 30, self.stop, canary=None,
                  delegation_id="d-private", sandbox=True, repair=True)
        self.assertEqual(list(peer.durable_exchange.iterdir()), [peer.durable_exchange / "status.json"])
        for path in self.runs.rglob("*"):
            if path.is_file():
                content = path.read_bytes()
                self.assertNotIn(marker.encode(), content)
                self.assertNotIn(b"SECRET-TEXT", content)

    def test_codex_has_only_granted_tools_even_when_the_sandbox_is_available(self):
        peer = self.peer("codex")
        _, args = self.call(peer)
        for item in ("features.shell_tool=false", "features.view_image=false", 'web_search="disabled"',
                     "features.multi_agent=false", "features.plugins=false", "mcp_servers.capsule-input.required=true"):
            self.assertIn(item, args)
        options = {s.split("=", 1)[0]: s.split("=", 1)[1] for s in args if s.startswith("mcp_servers.")}
        self.assertTrue(all(k.startswith("mcp_servers.capsule-input.") for k in options))
        self.assertEqual(set(json.loads(options["mcp_servers.capsule-input.enabled_tools"])),
                         set(CAPTURE_TOOLS + research_web.TOOLS))
        self.assertEqual(json.loads(options["mcp_servers.capsule-input.args"]), peer.input_command[1:])

    def test_claude_private_mcp_keeps_login_and_has_no_builtin_tools(self):
        peer = self.peer("claude")
        record, args = self.call(peer)
        self.assertEqual(peer.last_metadata, {"model": None, "usage": {"output_tokens": 7}})
        for flag in ("--restricted", "--disable-slash-commands", "--strict-mcp-config"):
            self.assertIn(flag, args)
        for flag in ("--safe-mode", "--bare", "--add-dir"):
            self.assertNotIn(flag, args)
        self.assertEqual(record["search"], "false")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(set(args[args.index("--allowedTools") + 1].split(",")),
                         {"mcp__capsule-input__" + t for t in CAPTURE_TOOLS + research_web.TOOLS})
        servers = json.loads(Path(args[args.index("--mcp-config") + 1]).read_text())["mcpServers"]
        self.assertEqual(list(servers), ["capsule-input"])
        self.assertEqual(servers["capsule-input"]["args"], peer.input_command[1:])

    def test_agy_is_confined_to_one_server_and_individual_tools(self):
        peer = self.peer("antigravity")
        _, args = self.call(peer)
        settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
        tools = set(CAPTURE_TOOLS + research_web.TOOLS)
        self.assertEqual(set(settings["permissions"]["allow"]), {"mcp(capsule-input/" + t + ")" for t in tools})
        self.assertIn("command(*)", settings["permissions"]["deny"])
        config = peer.home / ".gemini/config"
        servers = json.loads((config / "mcp_config.json").read_text())["mcpServers"]
        self.assertEqual(list(servers), ["capsule-input"])
        server = servers["capsule-input"]
        self.assertEqual(server["args"], peer.input_command[1:])
        self.assertEqual(set(server["enabledTools"]), tools)
        self.assertEqual(server["tools"], {t: {"eager": True} for t in tools})
        hooks = json.loads((config / "hooks.json").read_text())
        command = shlex.split(hooks["agentrun-review"]["PreToolUse"][0]["hooks"][0]["command"])

        def decide(tool, **params):
            payload = json.dumps({"toolCall": {"name": tool, "args": params}})
            result = subprocess.run(command, input=payload, text=True, capture_output=True, check=True, timeout=10)
            return json.loads(result.stdout)["decision"]

        self.assertEqual(decide("finish"), "allow")
        self.assertEqual(decide("mcp_capsule-input_web_search", query="sample"), "allow")
        self.assertEqual(decide("call_mcp_tool", ServerName="capsule-input", ToolName="web_fetch",
                                Arguments={"url": "https://example.org"}), "allow")
        for name in ("mcp_capsule-input_web_search_more", "mcp_capsule-input_read_data", "mcp_other_web_search",
                     "web_search", "read_file", "read_url", "execute_url", "run_command", "write_file"):
            self.assertEqual(decide(name, Path="manifest.json"), "deny", name)
        for extra in (dict(ServerName="other"), dict(ToolName="read_data"), dict(serverName="other")):
            params = dict(ServerName="capsule-input", ToolName="web_search")
            self.assertEqual(decide("call_mcp_tool", **(params | extra)), "deny")

    def test_no_grant_for_resumed_audits_links_or_captured_files(self):
        hardlink = self.private / "hardlink"
        symlink = self.private / "symlink"
        os.link(self.grant, hardlink)
        symlink.symlink_to(self.grant)
        peer = self.peer("claude")
        for path in (hardlink, symlink, self.folder / "manifest.json"):
            peer.input_grants = path
            with self.subTest(path=path), self.assertRaises(ProviderError):
                peer.prepare_input_transport(self.folder, self.stop)
        with self.assertRaises(ProviderError):
            self.peer("claude", snapshot=False).prepare_input_transport(self.folder, self.stop)

    def test_false_preflight_roster_or_server_name_cannot_authorize_a_turn(self):
        peer = self.peer("claude")

        def check(_cmd, _directory, probe, *_args):
            probe.mkdir(parents=True, exist_ok=True)
            (probe / "stdout.jsonl").write_text(json.dumps(row) + "\nCAPSULE_REVIEW_INPUTS_READY\n")

        names = sorted(CAPTURE_TOOLS + research_web.TOOLS)
        for row in (dict(name="other", tools=names), dict(name="capsule-input", tools=names + ["extra"]),
                    dict(name="capsule-input", tools=names[:-1])):
            with patch.object(peer, "execute", side_effect=check), self.assertRaises(ProviderError):
                peer.prepare_input_transport(self.folder, self.stop)
            with self.assertRaises(ProviderError):
                peer.turn(self.folder, "probe", {}, peer.runtime / "turn", None, 30, self.stop)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "Requires mcp==1.26.0")
    def test_granted_data_mcp_reads_one_selection_and_pins_grant_between_preflight_and_launch(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        data = self.root / "dataset"
        data.mkdir()
        path = data / "test.csv"
        path.write_text("sample,amount\nok,1\n")
        (data / "other").write_text("inaccessible")
        plan = research_data.prepare([str(data)], [str(path)])
        self.grant.write_text(json.dumps({"version": 1, "data": plan}))
        peer = self.peer("claude")
        peer.input_tools = research_data.TOOLS
        _, args = self.call(peer)
        self.assertNotIn("web_search", " ".join(args))
        server = json.loads(Path(args[args.index("--mcp-config") + 1]).read_text())["mcpServers"]["capsule-input"]

        async def check():
            async with (stdio_client(StdioServerParameters(**server)) as (reader, writer),
                        ClientSession(reader, writer) as session):
                await session.initialize()
                self.assertEqual({tool.name for tool in (await session.list_tools()).tools},
                                 set(CAPTURE_TOOLS + research_data.TOOLS))
                call = await session.call_tool("read_data", {"path": str(path)})
                self.assertFalse(call.isError)
                self.assertIn("sample,amount", str(call.content))
                self.assertTrue((await session.call_tool("read_data", {"path": str(data / "other")})).isError)
                self.assertTrue((await session.call_tool("read_file", {"path": "../grants.json"})).isError)

        asyncio.run(check())
        self.grant.write_text(json.dumps({"version": 1, "web": True}))
        rejected = subprocess.run([*peer.input_command, "--check"], env=peer.env, cwd=self.folder,
                                  text=True, capture_output=True, timeout=30, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertNotIn("CAPSULE_REVIEW_INPUTS_READY", rejected.stdout)
