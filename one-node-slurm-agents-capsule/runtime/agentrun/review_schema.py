"""Wire schema of the cross-provider review and the helpers that read and write its messages."""

import json


# Characters JSON leaves unescaped that line-splitting readers (str.splitlines, JavaScript) treat
# as line ends; events.jsonl keeps one event per line for them too.
LINE_BREAKS = {"\u2028": "\\u2028", "\u2029": "\\u2029", "\x85": "\\u0085"}


def object_schema(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


STRING = {"type": "string"}
STRINGS = {"type": "array", "items": STRING}
FINDING = object_schema(
    {
        "finding_id": STRING,
        "severity": {"type": "string", "enum": ["critical", "major", "minor", "nit"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "basis": {"type": "string", "enum": ["observed", "hypothesis"]},
        "evidence_method": {
            "type": "string",
            "enum": ["static_source", "provided_log"],
        },
        "file": STRING,
        "line": {"type": "integer", "minimum": 1},
        "message": STRING,
        "suggestion": STRING,
        "evidence": STRINGS,
    }
)
DISPOSITION = object_schema(
    {
        "finding_id": STRING,
        "status": {
            "type": "string",
            "enum": ["resolved", "withdrawn", "unresolved", "insufficient_evidence"],
        },
        "reason": STRING,
        "evidence": STRINGS,
    }
)
QUESTION = object_schema(
    {
        "question_id": STRING,
        "text": STRING,
        "evidence": {
            **STRINGS,
            "description": "Exact snapshot-relative file paths only. For environment/access failures use [] and explain in text and limitations.",
        },
    }
)
MESSAGE_SCHEMA = object_schema(
    {
        "kind": {"type": "string", "enum": ["question", "review_result"]},
        "target_id": STRING,
        "summary": STRING,
        "verdict": {
            "type": "string",
            "enum": ["none", "approve", "request_changes", "comment"],
        },
        "coverage": {"type": "string", "enum": ["complete", "incomplete"]},
        "limitations": STRINGS,
        "checked_scope": STRINGS,
        "praise": STRINGS,
        "questions": {"type": "array", "items": QUESTION},
        "findings": {"type": "array", "items": FINDING},
        "prior_dispositions": {"type": "array", "items": DISPOSITION},
    }
)
ANSWER_SCHEMA = object_schema(
    {
        "answers": {
            "type": "array",
            "items": object_schema(
                {"question_id": STRING, "answer": STRING, "evidence": STRINGS}
            ),
        },
        "questions": STRINGS,
        "include": STRINGS,
    }
)
RESPONSE_SCHEMA = object_schema(
    {
        "responses": {
            "type": "array",
            "items": object_schema(
                {
                    "finding_id": STRING,
                    "action": {
                        "type": "string",
                        "enum": ["fixed", "disputed", "deferred"],
                    },
                    "reason": STRING,
                    "evidence": STRINGS,
                }
            ),
        }
    }
)


def validate(value, schema, location="message", *, max_string=100000):
    """Check a wire value; each error names the exact place and what was expected there."""
    types = {"object": dict, "array": list, "string": str, "integer": int}
    if not isinstance(value, types[schema["type"]]) or isinstance(value, bool):
        raise ValueError(f"{location}: expected {schema['type']}, got {type(value).__name__}")  # noqa: TRY004 -- invalid wire-schema values
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{location}: {value!r} is not one of {', '.join(schema['enum'])}")
    if schema["type"] == "object":
        missing = [key for key in schema["required"] if key not in value]
        unexpected = sorted(set(value) - set(schema["required"]))
        if missing or unexpected:
            parts = ([f"missing field(s) {', '.join(missing)}"] if missing else []) + (
                [f"unknown field(s) {', '.join(unexpected)}"] if unexpected else [])
            raise ValueError(f"{location}: {'; '.join(parts)} (fields: {', '.join(schema['required'])})")
        for key, child in value.items():
            validate(child, schema["properties"][key], location + "." + key, max_string=max_string)
    elif schema["type"] == "array":
        if len(value) > 1000:
            raise ValueError(location + ": too many elements")
        for index, child in enumerate(value):
            validate(child, schema["items"], f"{location}[{index}]", max_string=max_string)
    elif schema["type"] == "string" and len(value) > max_string:
        raise ValueError(location + ": string too long")
    elif schema["type"] == "integer" and value < schema.get("minimum", value):
        raise ValueError(location + ": out of range")


def reply_defaults(message):
    """Only the answers are required in a worker reply; empty lists may be omitted."""
    if not isinstance(message, dict):
        return message
    message = {"questions": [], "include": [], **message}
    if isinstance(message.get("answers"), list):
        message["answers"] = [{"evidence": [], **a} if isinstance(a, dict) else a for a in message["answers"]]
    return message


def response_defaults(response):
    """A response to a finding may omit its evidence list."""
    if isinstance(response, dict) and isinstance(response.get("responses"), list):
        response = dict(response, responses=[{"evidence": [], **r} if isinstance(r, dict) else r
                                             for r in response["responses"]])
    return response


def json_value(value):
    """Agents sometimes send an object or a list as JSON text; read it as the value it spells."""
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def reply_message(params):
    """The reply's message from the forms agents use: message={...}, message as JSON text, a bare
    list of answers, or answers/include/questions passed next to it."""
    message = json_value(params.pop("message", None))
    if isinstance(message, list):
        message = {"answers": message}
    if message is None:
        message = {}
    if isinstance(message, dict):
        for key in ("answers", "include", "questions"):
            if key in params and key not in message:
                message[key] = params.pop(key)
            if key in message:
                message[key] = json_value(message[key])
    return message


def recheck_response(params):
    """The recheck's response: response={"responses": [...]}, the list itself, JSON text, or
    responses=[...] next to it. No findings to answer needs no response at all."""
    response = json_value(params.pop("response", None))
    responses = json_value(params.pop("responses", None))
    if isinstance(response, list):
        response = {"responses": response}
    if response is None:
        response = {"responses": [] if responses is None else responses}
    if isinstance(response, dict) and "responses" in response:
        response["responses"] = json_value(response["responses"])
    return response


def json_line(value):
    """One JSON document on one line, whatever its strings contain."""
    line = json.dumps(value, ensure_ascii=False)
    for character, escaped in LINE_BREAKS.items():
        line = line.replace(character, escaped)
    return line


def read_events(path):
    """events.jsonl records; only "\\n" ends a record (older files may hold U+2028 unescaped)."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().split("\n") if line.strip()]
