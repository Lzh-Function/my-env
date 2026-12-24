#!/usr/bin/env python3
"""Confine Antigravity to one captured input or its explicitly granted MCP tools."""

import json
import sys
from pathlib import Path

READ_TOOLS = {
    "read_file", "view_file", "view_file_outline", "view_code_item", "view_content_chunk",
    "view_image", "list_dir", "find_by_name", "grep_search",
}
# finish submits the --json-schema answer and has no side effects.
ANSWER_TOOLS = {"finish"}
# agy 1.5 hands hooks read_file with "Path"; the other keys cover older and listing tools.
PATH_KEYS = ("Path", "file_path", "path", "AbsolutePath", "TargetFile", "SearchPath", "SearchDirectory",
             "DirectoryPath", "FilePath")
LIST_KEYS = ("paths", "files", "ImagePaths")


def decide(payload, root, *, snapshot_only=False, input_tools=()):
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        raise ValueError("toolCall is missing")
    tool, args = call.get("name"), call.get("args", {})
    if tool in ANSWER_TOOLS:
        return
    if input_tools:
        if snapshot_only and isinstance(args, dict):
            # Check the whole name. Eager tools are directly named and older
            # clients can route the same calls through the lazy dispatcher.
            if tool in ("mcp_capsule-input_" + name for name in input_tools):
                return
            if (tool == "call_mcp_tool" and args.get("ServerName") == "capsule-input"
                    and args.get("ToolName") in input_tools
                    and args.keys() <= {"ServerName", "ToolName", "Arguments"}):
                return
        raise ValueError("the reviewer may only use its granted capsule-input tools")
    if tool not in READ_TOOLS or not isinstance(args, dict):
        raise ValueError(f"the reviewer may only read its input ({tool})")
    paths = [args[key] for key in PATH_KEYS if key in args]
    for key in LIST_KEYS:
        if key in args:
            if not isinstance(args[key], list):
                raise ValueError("path list is malformed")
            paths.extend(args[key])
    if snapshot_only:
        # Listing and search may default to cwd. Never authorize a file read
        # if a new tool version supplied a location we cannot interpret.
        for key in args.keys() - set(PATH_KEYS + LIST_KEYS):
            value = args[key]
            if (isinstance(value, (str, list))
                    and key.casefold().endswith(("path", "paths", "file", "files", "directory", "directories"))):
                paths.extend(value if isinstance(value, list) else [value])
        if not paths and tool not in {"list_dir", "find_by_name", "grep_search", "view_content_chunk"}:
            raise ValueError("expected a captured input path")
    for value in paths:
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError("path is malformed")
        path = Path(value).expanduser()
        target = path if path.is_absolute() else root / path
        if snapshot_only:
            from safe_files import no_links

            if not value or ".." in path.parts or not no_links(target, root):
                raise ValueError("expected a path inside the captured input")
        elif not target.resolve().is_relative_to(root):
            raise ValueError("the reviewer may only read its input: " + value)


def main():
    result = {"decision": "allow"}
    try:
        root = Path(sys.argv[1]).resolve()
        raw = sys.stdin.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError("hook input is too large")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("hook input must be a JSON object")
        tools = ()
        if "--input-tools" in sys.argv[2:]:
            tools = tuple(sys.argv[sys.argv.index("--input-tools") + 1].split(","))
            if not all(tools):
                raise ValueError("empty input tool name")
        decide(payload, root, snapshot_only="--snapshot-only" in sys.argv[2:], input_tools=tools)
    except Exception as error:  # noqa: BLE001 -- any failure denies the tool call
        result = {"decision": "deny", "reason": "agentrun review policy: " + str(error)}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
