#!/usr/bin/env python3
"""Native Codex + real MCP, with a local Responses fixture; no model or real auth.

Run in an isolated container with no external network and mcp==1.26.0 installed:
  python native-codex-review-probe.py /path/to/codex /path/to/runtime/agentrun
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


MODEL = "gpt-6.3-astra"
SHELL_TOOLS = ["shell", "shell_command", "local_shell", "exec_command", "write_stdin"]


def read_request(request, path, number, no_shell):
    """Support function calls and the nested tools advertised to Astra."""
    advertised = list(request.get("tools", []))
    for extra in request["input"]:
        if extra.get("type") == "additional_tools":
            advertised.extend(extra["tools"])
    tools = [(group.get("name") if group.get("type") == "namespace" else None, tool)
             for group in advertised for tool in group.get("tools", [group])]
    if no_shell:
        assert not any(t.get("name", t.get("type")) in SHELL_TOOLS for _, t in tools)
    item = dict(id=f"fc_{number}", status="completed", call_id=f"call_{number}")
    if any(ns == "functions" and t.get("name") == "exec" and t.get("type") == "custom" for ns, t in tools):
        check = (f"if (ALL_TOOLS.some(t => {json.dumps(SHELL_TOOLS)}.includes(t.name))) "
                 "throw Error('Unexpected shell tool'); ") if no_shell else ""
        call = "text(await tools.mcp__capsule_input__read_file(" + json.dumps({"path": path}) + "))"
        return dict(item, type="custom_tool_call", namespace="functions", name="exec", input=check + call)
    readers = [(ns, t["name"]) for ns, t in tools if "read_file" in t.get("name", "")]
    assert len(readers) == 1, [t.get("name", t.get("type")) for _, t in tools]
    namespace, name = readers[0]
    if namespace:
        item["namespace"] = namespace
    return dict(item, type="function_call", name=name, arguments=json.dumps({"path": path}))


def main():
    for force_fallback in (False, True):
        exercise(force_fallback)


def exercise(force_fallback):
    binary, runtime = (Path(p).resolve() for p in sys.argv[1:])
    sys.path.insert(0, str(runtime))
    from agent_cli import Reviewer
    from review import MESSAGE_SCHEMA
    from review_snapshot import capture

    with tempfile.TemporaryDirectory(prefix="native-review-probe-") as temporary:
        root = Path(temporary)
        repo, run, home = root / "repo", root / "run", root / "worker-home"
        repo.mkdir()
        (run / "artifacts").mkdir(parents=True)
        (home / ".codex").mkdir(parents=True)
        (home / ".codex/auth.json").write_text('{"OPENAI_API_KEY":"local-probe-key"}')
        for args in (
            ("init", "-q"),
            ("config", "user.name", "Fixture"),
            ("config", "user.email", "fixture@example.invalid"),
        ):
            subprocess.run(
                ["git", "-C", str(repo), *args], check=True, capture_output=True
            )
        nonce = "EVIDENCE_" + root.name
        (repo / "code.py").write_text(f"value = '{nonce}'\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture"], check=True)
        brief = run / "artifacts/brief.md"
        brief.write_text("Review the source using capsule-input MCP.\n")
        directory = run / "input"
        if force_fallback:
            import task_review
            from shared_turn import supply
            from shared_workspace import evidence
            paths = ["code.py"]
            original, files = evidence(repo, paths)
            task_review.remember(run, original, files)
            (repo / "code.py").write_text(f"modified = '{nonce}'\n")
            current, files = evidence(repo, paths)
            manifest, sections = task_review.inputs(run, dict(original=original, expected=current, paths=paths),
                                                     current, files)
            supply(directory, manifest, sections)
        else:
            manifest = capture(repo, run, directory, "HEAD", [], str(brief), {})
        fake_bin = root / "bin"
        fake_bin.mkdir()
        requests, failures = [], []
        result = {
            "kind": "review_result",
            "target_id": manifest["target_id"],
            "summary": "Read evidence through snapshot-only MCP",
            "verdict": "approve",
            "coverage": "complete",
            "limitations": [],
            "checked_scope": ["source/code.py"],
            "praise": [],
            "questions": [],
            "findings": [],
            "prior_dispositions": [],
        }

        reads = ["manifest.json", "source/code.py"]
        schema = MESSAGE_SCHEMA
        if force_fallback:
            reads.insert(1, "before/code.py")
            result = dict(status="done", summary="Review", target_id=manifest["target_id"], questions=[],
                          verdict="approve", checked_paths=paths, findings=[])
            schema = task_review.SCHEMA

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                try:
                    body = self.rfile.read(int(self.headers["Content-Length"]))
                    request = json.loads(body)
                    requests.append(request)
                    number = len(requests)
                    if number > 4:
                        raise AssertionError("Unexpected extra model request")
                    if number == 2:
                        assert manifest["target_id"] in json.dumps(request["input"])
                    if number <= len(reads):
                        item = read_request(request, reads[number - 1], number,
                                            not peer.input_access["shell_sandbox_available"])
                    else:
                        contents = json.dumps(request["input"])
                        assert nonce in contents
                        if force_fallback:
                            assert "modified =" in contents and "value =" in contents
                        item = {
                            "id": "msg_final",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(result),
                                    "annotations": [],
                                }
                            ],
                        }
                    response = {
                        "id": f"resp_{number}",
                        "object": "response",
                        "created_at": 1,
                        "status": "completed",
                        "model": MODEL,
                        "output": [item],
                        "usage": {
                            "input_tokens": 1,
                            "output_tokens": 1,
                            "total_tokens": 2,
                        },
                    }
                    initial = {**item, "status": "in_progress"}
                    if item["type"] == "message":
                        initial["content"] = []
                    else:
                        field = "arguments" if item["type"] == "function_call" else "input"
                        initial[field] = ""
                    events = [
                        {
                            "type": "response.created",
                            "response": {
                                **response,
                                "status": "in_progress",
                                "output": [],
                            },
                        },
                        {
                            "type": "response.output_item.added",
                            "output_index": 0,
                            "item": initial,
                        },
                    ]
                    if item["type"] != "message":
                        kind = f"response.{item['type']}_{field}"
                        events += [
                            dict(type=kind + ".delta", item_id=item["id"], output_index=0, delta=item[field]),
                            dict(type=kind + ".done", item_id=item["id"], output_index=0, **{field: item[field]}),
                        ]
                    else:
                        events += [
                            {
                                "type": "response.content_part.added",
                                "item_id": item["id"],
                                "output_index": 0,
                                "content_index": 0,
                                "part": {
                                    "type": "output_text",
                                    "text": "",
                                    "annotations": [],
                                },
                            },
                            {
                                "type": "response.output_text.delta",
                                "item_id": item["id"],
                                "output_index": 0,
                                "content_index": 0,
                                "delta": item["content"][0]["text"],
                            },
                            {
                                "type": "response.output_text.done",
                                "item_id": item["id"],
                                "output_index": 0,
                                "content_index": 0,
                                "text": item["content"][0]["text"],
                            },
                        ]
                    events += [
                        {
                            "type": "response.output_item.done",
                            "output_index": 0,
                            "item": item,
                        },
                        {"type": "response.completed", "response": response},
                    ]
                    payload = "".join(
                        "event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n"
                        for e in events
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception as error:  # noqa: BLE001 -- return fixture assertion failures to the native client
                    failures.append(str(error))
                    print(
                        "Local Responses fixture error: " + str(error),
                        file=sys.stderr,
                        flush=True,
                    )
                    self.send_error(400, str(error)[:200])

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        # Explicit provider configuration avoids any default OpenAI/ChatGPT
        # discovery or websocket endpoint. The container has no external network.
        cli = fake_bin / "codex-probe"
        overrides = [
            "-c",
            'model_provider="local_probe"',
            "-c",
            'model_providers.local_probe.name="Local fixture"',
            "-c",
            "model_providers.local_probe.base_url="
            + json.dumps(f"http://127.0.0.1:{http.server_port}/v1"),
            "-c",
            'model_providers.local_probe.wire_api="responses"',
            "-c",
            'model_providers.local_probe.env_key="OPENAI_API_KEY"',
            "-c",
            "model_providers.local_probe.requires_openai_auth=false",
            "-c",
            "model_providers.local_probe.supports_websockets=false",
            "--disable",
            "api_key_model_discovery",
            "--disable",
            "enable_request_compression",
            "-c",
            "shell_environment_policy.set.PATH="
            + json.dumps(str(fake_bin) + ":/usr/local/bin:/usr/bin:/bin"),
        ]
        cli.write_text(
            f"#!{sys.executable}\nimport os,sys\nargs=sys.argv[1:]\n"
            f"if {force_fallback} and args[:1]==['sandbox'] and '--help' not in args:\n"
            "    sys.exit('bwrap: Cannot bind mount /oldroot/ on /newroot/: Invalid argument')\n"
            "count=3 if args[:2]==['exec','resume'] else 1 if args and args[0] in ('exec','sandbox') else 0\n"
            f"os.execv({str(binary)!r}, [{str(binary)!r}, *args[:count], *{overrides!r}, *args[count:]])\n"
        )
        cli.chmod(0o755)
        env = {
            "PATH": str(fake_bin) + ":/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(home),
            "OPENAI_API_KEY": "local-probe-key",
            "OPENAI_BASE_URL": f"http://127.0.0.1:{http.server_port}/v1",
        }
        peer = None
        try:
            with patch.dict(os.environ, env, clear=True):
                peer = Reviewer(
                    "codex",
                    root / "review-home",
                    root / "persisted",
                    root / "runtime",
                    home,
                    runtime / "install-agent.sh",
                    root / "cache",
                    binary=str(cli),
                    model=MODEL,
                )
                cancelled = threading.Event()
                peer.ensure(cancelled)
                peer.prepare_input_transport(directory, cancelled)
                if force_fallback:
                    assert peer.input_access["shell_sandbox_available"] is False
                prompt = "Read manifest.json and source/code.py with capsule-input MCP. Return only the supplied schema."
                answer, session, _elapsed = peer.turn(
                    directory,
                    prompt,
                    schema,
                    root / "turn",
                    None,
                    90,
                    cancelled,
                    model=MODEL,
                )
                assert not failures, failures
                assert answer == result, answer
                assert len(requests) == len(reads) + 1, len(requests)
                assert session
                variable = "modified" if force_fallback else "value"
                assert (repo / "code.py").read_text() == f"{variable} = '{nonce}'\n"
                print(
                    "NATIVE_CODEX_MCP_REVIEW_OK: native CLI read manifest and evidence; "
                    f"forced={force_fallback}; shell_sandbox_available={peer.input_access['shell_sandbox_available']}; "
                    "no external model/auth used"
                )
        except Exception:
            for log in root.rglob("stderr.log"):
                print(
                    str(log) + "\n" + log.read_text(errors="replace")[-8000:],
                    file=sys.stderr,
                )
            for request in requests:
                print("fixture request keys=" + repr(list(request)), file=sys.stderr)
            raise
        finally:
            if peer:
                peer.close()
            http.shutdown()
            http.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    main()
