"""Synthetic providers drive the actual CLI adapters, hooks, model selection and service."""
import threading
import unittest

from test_cross_review import FAKE as READER
from test_delegate_service import FAKE as WRITER, Fixture
from shared_lease import PROBE, parent_hook
from shared_turn import run_turn

MODELS = {"codex": "gpt-test", "claude": "opus", "antigravity": "fake-flash-low"}
# Share protocol emulation with the two existing suites. The reader never receives the writer conversation.
CATALOG = READER[READER.index("home=Path"):READER.index("assert os.environ['AGENTRUN_ROLE']")]
READER_SCRIPT = READER[:READER.index("repair=prompt")] + r"""
ident=str(uuid.uuid4())
mode='read'
manifest=json.loads(Path('manifest.json').read_text())
result=dict(status='done',summary=provider+' observed '+Path('source/README.md').read_text(),
            questions=[],commands_run=[],artifacts=[],notes='')
""" + READER[READER.index("if provider=='codex':\n    path=home"):READER.index("with (home/'calls.jsonl'")]
SCRIPT = WRITER.replace("if '--help' in args:", f"""
if os.environ['AGENTRUN_ROLE']=='reviewer':
    exec({READER_SCRIPT!r})
    sys.exit(0)
{CATALOG}
if '--help' in args:""")


class Team(Fixture):
    def setUp(self):
        super().setUp()
        self.binary.write_text(SCRIPT)
        payload = dict(tool_name="Bash", tool_input={"command": PROBE})
        parent_hook(payload, True, self.runs)
        parent_hook(payload, False, self.runs)


class SharedTurns(Team):
    def test_reader_and_writer(self):
        service = self.service()
        for role in ("read", "write"):
            record = {}
            result = run_turn(service, dict(agent="claude", model="opus", access=role),
                              dict(task="mode=write", acceptance="", timeout=10, paths=["README.md"]),
                              threading.Event(), record.update)
            self.assertEqual(result["status"], "done")
            self.assertEqual(record["before"] == record["after"], role == "read")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "uncommitted\n")
        self.assertIn("changed by claude", (self.workspace / "README.md").read_text())
