"""The moderator's link to the real sessions: agentrun's inbox (a turn is one message of kind
"group") and its overseer module (the reply is read from the session's conversation record).

Not named sessions.py: agentrun_modules() puts runtime/agentrun on sys.path, which has its own."""

from __future__ import annotations

import importlib
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .chat import Group
from .replies import error_kind

TURN_TIMEOUT = 30 * 60
READY_TIMEOUT = 15 * 60
# Claude's StopFailure error types (agentrun's session_log hook records them).
STOP_FAILURES = {"rate_limit": "limit", "authentication_failed": "login", "oauth_org_not_allowed": "login",
                 "account_on_hold": "login", "billing_error": "login", "cloud_credential_error": "login"}


class Unavailable(Exception):
    """The model's session is not there (ended, or never started)."""


class Failed(Exception):
    """The model's turn ended without a reply (its CLI reported an error)."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def agentrun_modules():
    root = os.environ.get("AGENTRUN_ROOT")
    if not root:
        raise SystemExit("AGENTRUN_ROOT が設定されていません（agentrun group から起動してください）")
    runtime = str(Path(root) / "runtime/agentrun")
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    import inbox
    import overseer

    return inbox, overseer


def agentrun_module(name: str):
    """One of agentrun's runtime modules (overseer, hold...), with runtime/agentrun on sys.path."""
    agentrun_modules()
    return importlib.import_module(name)


class SessionAsker:
    """Ask one model through its session's inbox and read the reply from its conversation record."""

    def __init__(self, group: Group, turn_timeout: float = TURN_TIMEOUT, ready_timeout: float = READY_TIMEOUT,
                 status=None):
        self.group = group
        self.turn_timeout = turn_timeout
        self.ready_timeout = ready_timeout
        self.status = status or (lambda text: None)
        self.last = None  # the message sent last: {"agent", "id", "run"}
        self.sent_by = {}  # the message sent last to each model
        self.inbox, self.overseer = agentrun_modules()

    def session(self, agent: str, on_wait) -> Path:
        """The model's run folder once its session is up and has answered its start prompt."""
        deadline = time.monotonic() + self.ready_timeout
        told = False
        while True:
            run = self.group.member_run(agent)
            if run is not None and (run / "live/session_finished.txt").exists():
                raise Unavailable(f"{run.name} は終わっています")
            if run is not None and self.inbox.stopped_at(run / "live") > 0:
                return run
            if time.monotonic() >= deadline:
                raise Unavailable("起動を待ちましたが、入力待ちになりませんでした")
            if not told:
                self.status(f"{agent} のセッションが入力待ちになるのを待っています")
                told = True
            on_wait()
            time.sleep(2)

    def __call__(self, agent: str, text: str, on_wait) -> str:
        return self.receive(self.send(agent, text, on_wait), on_wait)

    def send(self, agent: str, text: str, on_wait) -> dict:
        """Put the message in the model's inbox (once its session is up); the handle to receive with."""
        self.last = None  # nothing sent yet (a /skip while the session starts gives up no message)
        run = self.session(agent, on_wait)
        try:
            message = self.inbox.put(run / "live", "group", text, **{"from": "group:" + self.group.name})
        except (self.inbox.InboxError, OSError) as error:
            raise Unavailable(str(error)) from None
        self.last = {"agent": agent, "id": message["id"], "run": str(run),
                     "deadline": time.monotonic() + self.turn_timeout}
        self.sent_by[agent] = self.last  # several may be out at once (a blind round)
        return self.last

    def receive(self, sent: dict, on_wait) -> str:
        """The model's reply to a message sent (several may be awaited one after another: each has
        its own deadline from when it was sent)."""
        timeout = max(0.0, sent.get("deadline", time.monotonic() + self.turn_timeout) - time.monotonic())
        try:
            return self.overseer.wait_reply(Path(sent["run"]), sent["id"], timeout, on_wait=on_wait)
        except self.overseer.TurnFailed as error:
            raise Failed(STOP_FAILURES.get(error.error, "error")) from None
        except ValueError as error:
            raise Unavailable(str(error)) from None

    def delivered(self, sent: dict) -> float | None:
        """When a message reached the model (None while it waits in the inbox)."""
        message = self.inbox.state(Path(sent["run"]) / "live", sent["id"])
        value = message.get("delivered_at") if message else None
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def late(self, pending: dict, until: float | None = None) -> tuple[bool, str | None]:
        """A turn given up earlier: (done, its reply). Done when the model ended a turn after the
        message reached it (its reply, possibly none) or the message is gone; not yet otherwise.
        With `until` (when the next message reached the model), only what it wrote before that."""
        run = Path(pending["run"])
        live = run / "live"
        message = self.inbox.state(live, pending["id"])
        if message is None:
            return True, None
        delivered = message.get("delivered_at")
        if not isinstance(delivered, (int, float)):
            return False, None
        if until is None and self.inbox.stopped_at(live) <= delivered:
            return False, None
        failed, _error = self.inbox.failed_at(live)
        if delivered < failed and (until is None or failed < until):
            until = failed  # what it wrote before the turn failed is still its reply
        overseer = self.overseer
        after = datetime.fromtimestamp(delivered - 2, timezone.utc)
        before = datetime.fromtimestamp(until, timezone.utc) if until is not None else None
        turns = overseer.turns(overseer.Run(run, overseer.sessions.manifest(run)), False)
        texts = [text for moment, role, text in turns if role == "Assistant" and moment is not None
                 and moment >= after and (before is None or moment < before) and text.strip() != "."]
        text = "\n\n".join(texts)
        return True, (text if text.strip() and error_kind(text) is None else None)

    def unconfirmed(self, agent: str) -> bool:
        """The relay could not confirm that the message just sent left the model's input box."""
        last = self.sent_by.get(agent)
        if not last:
            return False
        return last["id"] in self.inbox.unconfirmed(Path(last["run"]) / "live")

    def activity(self, agent: str) -> float:
        run = self.group.member_run(agent)
        return self.overseer.activity(run) if run is not None else 0.0

    def quota(self, agent: str):
        run = self.group.member_run(agent)
        return self.overseer.rate_limits(run) if run is not None else None
