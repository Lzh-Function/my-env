"""Provider-specific, isolated execution of a peer agent CLI (the cross-review reviewer and the delegate).
ProviderCLI holds what any role shares; Reviewer adds the read-only audit and Delegate the guarded work in a
private copy of the repository. Never falls back to the worker."""

import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from functools import wraps
from pathlib import Path

import delegate_config
import safe_files
from review_snapshot import atomic_json, digest

# Each provider can be the worker; the others review its work.
PROVIDERS = ("codex", "claude", "antigravity")
DEFAULT_REVIEWER = {"codex": "claude", "claude": "codex", "antigravity": "codex"}
CREDENTIALS = {
    "codex": (".codex/auth.json",),
    "claude": (".claude/.credentials.json",),
    "antigravity": (".gemini/antigravity-cli/antigravity-oauth-token",
                    ".gemini/antigravity-cli/installation_id"),
}
REVIEW_HOOK = Path(__file__).resolve().with_name("review_hook.py")
CAPTURE_TOOLS = ("list_files", "read_file", "search_text", "view_image", "view_pdf_page", "read_pdf_text")
IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
# Model names change with CLI updates, so only check that they are safe arguments.
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}$")
EFFORT_NAME = re.compile(r"^[a-z]{1,16}$")
MODEL_LIST_TIMEOUT = 90
# The token a delegate's first shell command carries; the guard hook records it under $AGENTRUN_DIR/canary.
CANARY = re.compile(r"^agentrun-guard-canary-[0-9a-f]{8,64}$")
# Job context a delegate's commands need (Slurm allocation, GPUs, time zone, uv cache); never sockets.
DELEGATE_ENV = ("TZ", "AGENTRUN_TIMEZONE", "AGENTRUN_SHARED_JOB", "CUDA_VISIBLE_DEVICES",
                "NVIDIA_VISIBLE_DEVICES", "UV_CACHE_DIR")
# What a delegate started with gpu=false sees instead: no CUDA device, and no device for the NVIDIA runtime.
NO_GPU_ENV = {"CUDA_VISIBLE_DEVICES": "", "NVIDIA_VISIBLE_DEVICES": "void"}
# A delegate CLI process runs at least this nice and this oom_score_adj (raised only, never lowered), so that
# the session's own processes keep the CPU and the OOM killer takes the delegate first (see confine).
DELEGATE_NICE = 10
DELEGATE_OOM_SCORE_ADJ = 500
PR_SET_PDEATHSIG = 1  # prctl option (linux/prctl.h)
# The procwatch extension's commands, where agentrun mounts the extension (extensions.MOUNT) when a session has
# it. A delegate then gets procwatch with a records folder of its own (Delegate._extra_env, procwatch_bin).
PROCWATCH_BIN = "/opt/agentrun-extensions/agent-procwatch/bin"
# The folder a delegate's turn works in (its work copy, or /workspace for an in_place delegation), for the
# guard hook (delegate_guard.py), which allows writes there.
DELEGATE_WORKDIR = "AGENTRUN_DELEGATE_WORKDIR"
# A Codex delegate's workspace-write sandbox (Delegate.probe_sandbox): the bubblewrap that Codex's Linux sandbox
# needs, and the marker its self-test prints once it could write inside its writable roots and not outside them.
BWRAP = "/usr/bin/bwrap"
SANDBOX_OK = "AGENTRUN_DELEGATE_SANDBOX_OK"
SANDBOX_TEST = (
    "import errno, pathlib, sys\n"
    "inside, extra, outside, token = sys.argv[1:5]\n"
    "for root in (inside, extra):\n"
    "    (pathlib.Path(root) / token).write_text('inside')\n"
    "try:\n"
    "    (pathlib.Path(outside) / token).write_text('escaped')\n"
    "except OSError as error:\n"
    "    if error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):\n"
    "        raise\n"
    "else:\n"
    "    raise SystemExit('The sandbox allowed a write outside its writable roots')\n"
    "print('" + SANDBOX_OK + "')\n"
)
BASE_ENV = {
    "PATH",
    "LANG",
    "LC_ALL",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "NODE_EXTRA_CA_CERTS",
}


class ProviderError(ValueError):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def private_diagnostics(operation):
    """Keep the failure category without echoing private filenames, tool output or malformed replies."""
    @wraps(operation)
    def call(self, *args, **kwargs):
        if self.durable_exchange is None:
            return operation(self, *args, **kwargs)
        try:
            return operation(self, *args, **kwargs)
        except InterruptedError:
            raise InterruptedError("Private CLI operation interrupted") from None
        except TimeoutError:
            raise TimeoutError("Private CLI operation timed out") from None
        except (OSError, ValueError, TypeError, LookupError, AttributeError, RecursionError) as error:
            kind = getattr(error, "kind", "execution_error")
            raise ProviderError(kind, f"{self.LABEL} failed ({kind}). Private CLI output is discarded.") from None
    return call


def failure_kind(text):
    text = text.lower()
    if any(p in text for p in ("rate limit", "rate_limit", "usage limit", "quota")):
        return "rate_limit"
    if any(
        p in text
        for p in ("invalid model selection", "not recognized as a known model", "issue with the selected model",
                  "model_not_found", "model not found", "unknown model", "invalid model",
                  "model is not supported", "does not support the model")
    ):
        return "invalid_model"
    if any(
        p in text
        for p in ("unauthorized", "authentication", "invalid api key", "login required",
                  "failed to authenticate", "oauth session expired",
                  "not logged in", "please log in", "please run /login", "invalid_grant",
                  "refresh_token_reused", "refresh_token_expired", "token_expired",
                  "token has expired", "refresh token has already been used",
                  "refresh token was already used", "refresh token has expired")
    ):
        return "authentication"
    # ECONNREFUSED and "connection refused" say nothing about the model's response.
    if re.search(r"\b(?:refusal|refused)\b", re.sub(r"\bconnection (?:was )?refused\b", "", text)):
        return "refusal"
    return "provider_failed"


def error_text(record):
    """Keep provider diagnostics without counting CLI telemetry as a model decision."""
    # Claude Code includes subagent_stats.refused even when all its counters are zero.
    # Both streaming delegates and JSON reviewers return this result envelope.
    if record.get("type") == "result":
        record = {k: v for k, v in record.items() if k != "subagent_stats"}
    return json.dumps(record)


def error_records(path):
    """Error records among the last stdout lines of a CLI run, as JSON text: Antigravity reports
    authentication and model errors on stdout, and Claude may exit 0 with is_error."""
    found = []
    for line in path.read_text(errors="replace").splitlines()[-200:]:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        nested = record.get("result") if isinstance(record, dict) else None
        if isinstance(record, dict) and (
                record.get("type") in ("error", "turn.failed") or record.get("is_error")
                or record.get("status") == "ERROR"
                or isinstance(nested, dict) and nested.get("status") == "ERROR"):
            found.append(error_text(record))
    return found


def stop(process):
    if process is None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    # Also terminate surviving descendants when the leader has already exited.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def process_identity(pid):
    path = Path("/proc") / str(pid)
    if path.stat().st_uid != os.getuid():
        raise ValueError("Peer CLI process owner changed")
    fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
    return {
        "pid": pid,
        "start_ticks": fields[19],
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }


def cleanup_recorded_processes(root):
    """Recover our live process groups after a service crash without trusting PID alone."""
    paths = list(Path(root).glob("review-*/turns/*/status.json"))
    paths += list(Path(root).glob("thread-*/review-*/turns/*/status.json"))
    paths += list(Path(root).glob("runtime/*/*/status.json"))
    groups = []
    for path in paths:
        data = json.loads(path.read_text())
        if data.get("status") != "running" or not isinstance(data.get("pid"), int):
            continue
        try:
            if process_identity(data["pid"]) != {
                k: data[k] for k in ("pid", "start_ticks", "boot_id")
            }:
                continue
            os.killpg(data["pid"], signal.SIGTERM)
            groups.append(data["pid"])
        except (ProcessLookupError, FileNotFoundError):
            continue
    deadline = time.monotonic() + 2
    while groups and time.monotonic() < deadline:
        remaining = []
        for pid in groups:
            try:
                os.killpg(pid, 0)
                remaining.append(pid)
            except ProcessLookupError:
                pass
        groups = remaining
        if groups:
            time.sleep(0.05)
    for pid in groups:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def procwatch_bin():
    """PROCWATCH_BIN when the procwatch extension is mounted in this container (its procwatch is an executable
    file), else None."""
    program = os.path.join(PROCWATCH_BIN, "procwatch")
    return PROCWATCH_BIN if os.path.isfile(program) and os.access(program, os.X_OK) else None


def environment(home, runtime, provider, role):
    env = {k: v for k, v in os.environ.items() if k in BASE_ENV}
    for key in tuple(env):
        if (
            provider != "claude"
            and (key.startswith("ANTHROPIC_") or key == "CLAUDE_CODE_OAUTH_TOKEN")
        ) or (
            provider != "codex"
            and (key.startswith("OPENAI_") or key == "CODEX_API_KEY")
        ):
            del env[key]
    env.update(
        HOME=str(home),
        CODEX_HOME=str(home / ".codex"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_CACHE_HOME=str(home / ".cache"),
        XDG_DATA_HOME=str(home / ".local/share"),
        AGENTRUN_ROLE=role,
        AGENTRUN_AGENT=provider,
        AGENTRUN_DIR=str(runtime),
        CLAUDE_CODE_TMPDIR=str(runtime / "scratch"),
        CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
        DISABLE_AUTOUPDATER="1",
        ENABLE_CLAUDEAI_MCP_SERVERS="false",
        PYTHONNOUSERSITE="1",
    )
    return env


def prepare_home(home, persisted, provider, worker_home):
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    persisted.mkdir(parents=True, exist_ok=True, mode=0o700)
    mounts = {
        "codex": (".codex/sessions", ".codex/archived_sessions", ".codex/sqlite"),
        "claude": (
            ".claude/projects",
            ".claude/file-history",
            ".claude/todos",
            ".claude/tasks",
            ".claude/plans",
        ),
        "antigravity": (".gemini/antigravity-cli/cache", ".gemini/antigravity-cli/brain"),
    }
    for relative in mounts[provider]:
        link = home / relative
        target = persisted / relative
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.exists():
            link.symlink_to(target, target_is_directory=True)
    for relative in CREDENTIALS[provider]:
        source, target = worker_home / relative, home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        # Do not overwrite refreshed credentials in the dedicated reviewer HOME.
        if source.is_file() and not source.is_symlink() and not target.exists():
            shutil.copyfile(source, target)
            target.chmod(0o600)
    if provider == "claude":
        atomic_json(home / ".claude.json", {"hasCompletedOnboarding": True})
    return has_credentials(home, provider, os.environ)


def has_credentials(home, provider, env):
    """Whether provider can authenticate from home: its login file there or, for Codex and Claude,
    an API key or token in env. Antigravity has only the login."""
    if (Path(home) / CREDENTIALS[provider][0]).is_file():
        return True
    if provider == "codex":
        return bool(env.get("OPENAI_API_KEY") or env.get("CODEX_API_KEY"))
    if provider == "claude":
        return bool(env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN")
                    or env.get("CLAUDE_CODE_OAUTH_TOKEN"))
    return False


def replace_bytes(target, raw):
    """Replace target with raw atomically, through a private (0600) file beside it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.chmod(temporary, 0o600)
            stream.write(raw)
            stream.flush()
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def parse_models(provider, output):
    """Normalize each CLI's model list; account details and other fields are dropped."""
    models = []
    if provider == "codex":
        for item in json.loads(output)["models"]:
            if item.get("visibility") != "list":
                continue
            levels = [level["effort"] for level in item.get("supported_reasoning_levels") or []]
            models.append({"id": item["slug"], "name": item.get("display_name") or item["slug"],
                           "description": item.get("description") or "", "efforts": levels,
                           "default_effort": item.get("default_reasoning_level")})
    elif provider == "claude":
        for line in output.splitlines():
            record = json.loads(line) if line.strip().startswith("{") else None
            response = (record or {}).get("response") or {}
            if (record or {}).get("type") != "control_response" or response.get("request_id") != "agentrun-models":
                continue
            if response.get("subtype") != "success":
                raise ValueError(str(response.get("error") or "initialize failed"))
            for item in response["response"]["models"]:
                models.append({"id": item["value"], "name": item.get("displayName") or item["value"],
                               "description": item.get("description") or "",
                               "resolved": item.get("resolvedModel"),
                               "efforts": list(item.get("supportedEffortLevels") or []),
                               "default_effort": None})
            break
        else:
            raise ValueError("initialize response was not returned")
    else:
        for line in output.splitlines():
            if not line.strip():
                continue
            ident, separator, name = line.partition("\t")
            if not separator:
                raise ValueError("expected ID<TAB>name lines")
            models.append({"id": ident.strip(), "name": name.strip(), "description": "",
                           "efforts": [], "default_effort": None})
    for item in models:
        if not MODEL_NAME.fullmatch(item["id"]) or any(not EFFORT_NAME.fullmatch(e) for e in item["efforts"]):
            raise ValueError("unsafe model or effort name")
    return models


CLAUDE_PROJECT_LIMIT = 200  # longer project folder names Claude Code shortens with a hash: not supported here


def claude_project(directory):
    """The folder (under ~/.claude/projects) where Claude Code keeps the conversations started in directory: its
    path with every character other than an ASCII letter or digit replaced by '-'."""
    name = re.sub(r"[^A-Za-z0-9]", "-", str(directory))
    if len(name) > CLAUDE_PROJECT_LIMIT:
        raise ValueError("Claude Code names the conversation folder of a working directory this long otherwise: "
                         + str(directory))
    return name


CLAUDE_PROJECT = re.compile(r"[A-Za-z0-9-]{1," + str(CLAUDE_PROJECT_LIMIT) + "}")  # a claude_project() name


def carry_claude_conversation(projects, session_id, source, directory):
    """Make the Claude Code conversation session_id, as kept in the project folder `source` (claude_project of
    the working directory of the delegation it continues), resumable (--resume) from directory. Claude Code
    looks for a conversation only in the project folder of its working directory, so the transcript
    projects/<source>/<session_id>.jsonl is copied there, replacing a stale copy another delegation left
    there; nothing is copied when source is that folder. No link is followed, at projects or below it.
    Returns source when it copied (None when nothing was copied); ValueError when that transcript is missing."""
    if not IDENT.fullmatch(session_id):
        raise ValueError("Invalid native session ID")
    if not isinstance(source, str) or not CLAUDE_PROJECT.fullmatch(source):
        raise ValueError("Invalid Claude Code project folder: " + repr(source))
    name, target = session_id + ".jsonl", claude_project(directory)
    if source == target:
        return None  # already resumable from directory
    missing = ValueError("No Claude Code conversation " + session_id + " is kept in " + str(Path(projects) / source))
    folder_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        root = os.open(str(projects), folder_flags)
    except FileNotFoundError:
        raise missing from None
    try:
        try:
            source_folder = os.open(source, folder_flags, dir_fd=root)
        except (FileNotFoundError, NotADirectoryError):
            raise missing from None
        try:
            source_file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=source_folder)
        except FileNotFoundError:
            raise missing from None
        finally:
            os.close(source_folder)
        with os.fdopen(source_file, "rb") as reader:
            if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
                raise ValueError("The Claude Code transcript of " + session_id + " is not a regular file")
            try:
                os.mkdir(target, 0o700, dir_fd=root)
            except FileExistsError:
                pass
            destination = os.open(target, folder_flags, dir_fd=root)
            try:
                temporary = "." + name + "." + uuid.uuid4().hex + ".tmp"
                output = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=destination)
                try:
                    with os.fdopen(output, "wb") as writer:
                        shutil.copyfileobj(reader, writer, 1024 * 1024)
                    os.replace(temporary, name, src_dir_fd=destination, dst_dir_fd=destination)
                except BaseException:
                    try:
                        os.unlink(temporary, dir_fd=destination)
                    except FileNotFoundError:
                        pass
                    raise
            finally:
                os.close(destination)
        return source
    finally:
        os.close(root)


def antigravity_answer(text):
    """agy 1.4 may put the schema-checked result first in `response`; ignore the text after it."""
    if not isinstance(text, str):
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except ValueError:
        return None
    return value


class ProviderCLI:
    """One peer agent CLI in its own HOME: credentials, installation, execution and model listing.
    A subclass names its role, lists the CLI flags it requires and builds its own turns."""

    ROLE = None  # AGENTRUN_ROLE of the CLI process
    LABEL = None  # English name in error messages
    LABEL_JA = None  # Japanese name in diagnostics
    OUTPUT_LIMIT = 32 * 1024 * 1024  # bytes one execution may leave in its turn directory
    CONFINED = False  # whether execute() runs the CLI through confine() (the delegate)

    def __init__(
        self,
        provider,
        home,
        persisted,
        runtime,
        worker_home,
        installer,
        cache,
        binary=None,
        model=None,
        effort=None,
    ):
        if None in (self.ROLE, self.LABEL, self.LABEL_JA):
            raise TypeError("ProviderCLI subclasses must set ROLE, LABEL and LABEL_JA")
        self.provider, self.home, self.runtime = provider, Path(home), Path(runtime)
        self.durable_exchange = None
        self.runtime.mkdir(parents=True, exist_ok=True)
        if not prepare_home(self.home, Path(persisted), provider, Path(worker_home)):
            raise ProviderError(
                "missing_authentication",
                f"{self.LABEL} authentication is unavailable: " + provider,
            )
        self.env = environment(self.home, self.runtime, provider, self.ROLE)
        self.binary, self.installer, self.cache = binary, installer, cache
        self.model, self.effort = model, effort
        self.worker_home = Path(worker_home)
        self.credential_baseline = {
            relative: (self.home / relative).read_bytes() if (self.home / relative).is_file() else None
            for relative in CREDENTIALS[provider]
        }
        self.process = None
        self.temporary = None
        self.checked = False
        self.version = None  # what the installed CLI's --version printed (set by ensure)
        # Model listing and reviews must not install or probe the CLI concurrently.
        self.setup_lock = threading.Lock()
        self.last_metadata = {}
        self.last_session_id = None
        self.last_exit_code = None
        self.input_command = None
        self.input_access = None
        self.env["UV_CACHE_DIR"] = os.environ.get(
            "UV_CACHE_DIR", str(Path(cache).parent / "uv")
        )
        atomic_json(self.runtime / "empty-mcp.json", {"mcpServers": {}})
        if provider == "codex":
            temporary = self.home / ".codex/tmp"
            if not temporary.exists():
                self.temporary = Path(
                    tempfile.mkdtemp(prefix="review-codex-", dir="/tmp")
                )
                temporary.symlink_to(self.temporary)
        self.env.update(self._extra_env())

    def _extra_env(self):
        """Variables this role adds to the CLI environment, taken from the service's own."""
        return {}

    def _warning(self, message, error):
        detail = str(error) if self.durable_exchange is None else type(error).__name__
        print(self.LABEL_JA + message + ": " + detail, file=sys.stderr)

    def _remember_metadata(self, metadata):
        if self.durable_exchange is None:
            self.last_metadata = dict(json.loads((self.runtime / "cli.json").read_text()), **metadata)
            return
        # Shared turns retain only the resolved model and numeric token counts.
        # Reject arbitrary strings, file paths and untrusted object keys here.
        model, usage = metadata.get("model"), metadata.get("usage")
        self.last_metadata = {
            "model": model if isinstance(model, str) and MODEL_NAME.fullmatch(model) else None,
            "usage": {k: usage[k] for k in ("input_tokens", "output_tokens", "tokens")
                      if isinstance(usage, dict) and type(usage.get(k)) is int},
        }

    def _new_credential(self, path, raw, relative):
        """Whether raw, read from path, is a credential worth copying: changed since the last
        synchronization, not empty and, for a JSON file, a complete non-empty object (a partially
        written file is checked again later). Malformed JSON raises ValueError."""
        if raw == self.credential_baseline[relative] or not raw.strip():
            return False
        if path.suffix == ".json":
            value = json.loads(raw)
            if not isinstance(value, dict) or not value:
                return False
        return True

    def adopt_credentials(self):
        # A login or import after launch updates the worker HOME; take it unless this
        # reviewer refreshed its own copy since the last synchronization.
        for relative in CREDENTIALS[self.provider]:
            source, target = self.worker_home / relative, self.home / relative
            if not source.is_file() or source.is_symlink() or target.is_symlink():
                continue
            try:
                raw = source.read_bytes()
                if not self._new_credential(source, raw, relative):
                    continue
                current = target.read_bytes() if target.is_file() else None
                if current not in (None, self.credential_baseline[relative], raw):
                    continue  # the reviewer's own refresh is published by sync_credentials
                if current != raw:
                    replace_bytes(target, raw)
                self.credential_baseline[relative] = raw
            except (OSError, ValueError) as error:
                self._warning("の認証の更新に失敗しました", error)

    def sync_credentials(self):
        # Publish only refreshed credentials through the existing run-HOME sync.
        # Authentication never belongs in persisted transcript directories.
        for relative in CREDENTIALS[self.provider]:
            credential = self.home / relative
            if not credential.is_file() or credential.is_symlink():
                continue
            try:
                raw = credential.read_bytes()
                if not self._new_credential(credential, raw, relative):
                    continue
                target = self.worker_home / relative
                if hasattr(self, "refresh_lock"):
                    # Another parallel turn may already have published a newer login.
                    with self.refresh_lock:
                        if target.is_symlink() or not target.is_file():
                            continue
                        if target.read_bytes() != self.credential_baseline[relative]:
                            # Discard this stale refresh. A reused catalog peer can adopt
                            # the winning parent login on its next ensure().
                            self.credential_baseline[relative] = raw
                            continue
                        replace_bytes(target, raw)
                else:
                    replace_bytes(target, raw)
                self.credential_baseline[relative] = raw
            except (OSError, ValueError) as error:
                self._warning("の認証の同期に失敗しました", error)

    def required_flags(self):
        """Flags the installed CLI's --help must list for this role."""
        raise NotImplementedError

    def close(self):
        stop(self.process)
        self.sync_credentials()
        if self.temporary:
            shutil.rmtree(self.temporary, ignore_errors=True)
            (self.home / ".codex/tmp").unlink(missing_ok=True)

    def _scratch(self):
        # A direct writer can use its own HOME but cannot write adjacent to
        # it in the coordinator's .team-* directory.
        return (self.runtime if self.durable_exchange is None else self.home) / "scratch"

    def _probes(self):
        if self.durable_exchange is None:
            return self.runtime
        folder = self.home / "probes"
        folder.mkdir(exist_ok=True)
        return folder

    @private_diagnostics
    def execute(self, command, directory, turn, prompt, timeout, cancelled, on_tick=None):
        """Run command in directory with prompt on stdin, recording it under turn; return the elapsed
        seconds. on_tick(elapsed_seconds, stdout_size, stdout_mtime) is called while the process runs
        and may raise to stop it."""
        if self.durable_exchange is not None and turn.resolve().is_relative_to(self.durable_exchange.resolve()):
            raise ProviderError("execution_error", "The exchange must be temporary")
        turn.mkdir(parents=True, exist_ok=True)
        (turn / "prompt.txt").write_text(prompt)
        started = time.monotonic()
        scratch = self._scratch() / turn.name
        scratch.mkdir(parents=True, exist_ok=True)
        child_env = dict(self.env, CLAUDE_CODE_TMPDIR=str(scratch))
        if self.durable_exchange is not None:
            child_env["TMPDIR"] = str(scratch)

        def status(record):
            # A private peer runs its probes, exchange and any repair in
            # sequence. Publish only its current PID record for crash cleanup.
            if self.durable_exchange is not None:
                safe_files.write(self.durable_exchange / "status.json", json.dumps(record),
                                 self.durable_exchange.parent)
            else:
                atomic_json(turn / "status.json", record)

        status({"status": "prepared", "created_at": time.time()})
        with (
            (turn / "stdout.jsonl").open("w") as stdout,
            (turn / "stderr.log").open("w") as stderr,
            (turn / "prompt.txt").open("rb") as stdin,
        ):
            gate = turn / "launch-ready"
            gate.unlink(missing_ok=True)
            guarded = [
                sys.executable,
                str(Path(__file__).resolve()),
                "_launch_confined" if self.CONFINED else "_launch",
                str(os.getpid()),
                str(gate),
                *command,
            ]
            self.process = subprocess.Popen(
                guarded,
                cwd=directory,
                env=child_env,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            try:
                identity = process_identity(self.process.pid)
                status(dict(identity, status="running", created_at=time.time()))
                # No provider starts until its identity has been persisted.
                gate.touch()
                last_sync = started
                while self.process.poll() is None:
                    if time.monotonic() - last_sync >= 1:
                        self.sync_credentials()
                        last_sync = time.monotonic()
                    if cancelled.is_set():
                        raise InterruptedError("Review cancelled")
                    if timeout is not None and time.monotonic() - started > timeout:
                        raise TimeoutError(f"{self.LABEL} execution deadline exceeded")
                    if (
                        sum(p.stat().st_size for p in turn.glob("*") if p.is_file())
                        > self.OUTPUT_LIMIT
                    ):
                        raise ValueError(f"{self.LABEL} output exceeds size limit")
                    if on_tick is not None:
                        output = (turn / "stdout.jsonl").stat()
                        on_tick(time.monotonic() - started, output.st_size, output.st_mtime)
                    time.sleep(0.05)
                code = self.process.returncode
                if code:
                    stdout.flush()
                    stderr.flush()
                    diagnostic = (turn / "stderr.log").read_text(errors="replace")[
                        -65536:
                    ]
                    for record in error_records(turn / "stdout.jsonl"):
                        diagnostic += "\n" + record
                    raise ProviderError(
                        failure_kind(diagnostic),
                        f"{self.LABEL} process failed (exit {code}); see {turn.name}/stderr.log",
                    )
            finally:
                stop(self.process)
                self.sync_credentials()
                self.last_exit_code = self.process.returncode
                status(
                    {
                        "status": "success"
                        if self.process.returncode == 0
                        else "failed",
                        "exit_code": self.process.returncode,
                        "elapsed_seconds": time.monotonic() - started,
                    },
                )
                self.process = None
        return time.monotonic() - started

    @private_diagnostics
    def ensure(self, cancelled):
        with self.setup_lock:
            self.adopt_credentials()
            self._ensure(cancelled)

    def _ensure(self, cancelled):
        if not self.binary:
            location = self.runtime / "installation"
            metadata = location / "artifacts/agent-cli.json"
            if not metadata.exists():
                try:
                    self.execute(
                        [
                            "bash",
                            str(self.installer),
                            self.provider,
                            str(location),
                            str(self.cache),
                        ],
                        self.home,
                        self._probes() / "install",
                        "",
                        800,
                        cancelled,
                    )
                except ProviderError as error:
                    raise ProviderError("installation_failed", str(error)) from error
            info = json.loads(metadata.read_text())
            if info["agent"] != self.provider or not Path(
                info["path"]
            ).resolve().is_relative_to(Path(self.cache).resolve()):
                raise ProviderError(
                    "installation_failed", f"{self.LABEL} installation metadata is invalid"
                )
            self.binary = info["path"]
        if not self.checked:
            flags = self.required_flags()
            probes = (
                (
                    [self.binary, "exec", "--help"],
                    [self.binary, "exec", "resume", "--help"],
                )
                if self.provider == "codex"
                else ([self.binary, "--help"],)
            )
            for number, arguments in enumerate(probes):
                probe = self._probes() / f"probe-help-{number}"
                self.execute(arguments, self.home, probe, "", 15, cancelled)
                # agy prints its usage to stderr.
                help_text = (probe / "stdout.jsonl").read_text() + (probe / "stderr.log").read_text(errors="replace")
                if any(flag not in help_text for flag in flags):
                    raise ProviderError(
                        "unsupported_cli",
                        f"Installed {self.LABEL.lower()} lacks required restriction/continuation flags",
                    )
            probe = self._probes() / "probe-version"
            self.execute(
                [self.binary, "--version"], self.home, probe, "", 15, cancelled
            )
            version = (probe / "stdout.jsonl").read_text().strip()
            self.version = version
            atomic_json(
                self.runtime / "cli.json",
                {
                    "provider": self.provider,
                    "path": self.binary,
                    "version": version,
                    "model_requested": self.model,
                },
            )
            self.checked = True

    @private_diagnostics
    def list_models(self, cancelled):
        """Return the models the installed CLI offers now; reject unexpected formats."""
        self.ensure(cancelled)
        stdin = None
        if self.provider == "codex":
            command = [self.binary, "debug", "models"]
        elif self.provider == "antigravity":
            command = [self.binary, "models"]
        else:
            # Send only the SDK initialize request; without user input no model call is made.
            command = [self.binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                       "--verbose", "--setting-sources", "", "--settings", str(self.home / ".claude/settings.json"),
                       "--strict-mcp-config", "--mcp-config", str(self.runtime / "empty-mcp.json"),
                       "--disable-slash-commands"]
            stdin = json.dumps({"type": "control_request", "request_id": "agentrun-models",
                                "request": {"subtype": "initialize"}}) + "\n"
        scratch = self._scratch() / "models"
        scratch.mkdir(parents=True, exist_ok=True)
        if cancelled.is_set():
            raise InterruptedError("Model listing cancelled")
        env = dict(self.env, CLAUDE_CODE_TMPDIR=str(scratch))
        if self.durable_exchange is not None:
            env["TMPDIR"] = str(scratch)
        with subprocess.Popen(command, cwd=scratch, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as process:
            try:
                deadline = time.monotonic() + MODEL_LIST_TIMEOUT
                while not cancelled.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ProviderError("model_list_unavailable", "Model listing timed out")
                    try:
                        stdout, stderr = process.communicate(stdin, timeout=min(.25, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        # communicate retains buffered I/O across timeouts. Send
                        # Claude's initialization request exactly once.
                        stdin = None
                else:
                    raise InterruptedError("Model listing cancelled")
            finally:
                stop(process)
                self.sync_credentials()
        if cancelled.is_set():
            raise InterruptedError("Model listing cancelled")
        if process.returncode:
            kind = failure_kind(stderr[-65536:] + stdout[-65536:])
            raise ProviderError(kind if kind != "provider_failed" else "model_list_unavailable",
                                f"Model listing failed (exit {process.returncode})")
        try:
            models = parse_models(self.provider, stdout)
        except (KeyError, TypeError, ValueError) as error:
            raise ProviderError("model_list_unavailable", "Unexpected model list format: " + str(error)) from error
        if not models:
            raise ProviderError("model_list_unavailable", "The CLI returned no models")
        return models


class Reviewer(ProviderCLI):
    """The read-only cross-review auditor."""

    ROLE = "reviewer"
    LABEL = "Reviewer"
    LABEL_JA = "監査担当"

    def __init__(self, *args, snapshot_only=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.snapshot_only = snapshot_only
        self.snapshot_root = None
        self.input_grants = None
        self.input_tools = ()
        self._mcp_tools = ()
        atomic_json(
            self.home / ".claude/settings.json",
            {"disableAllHooks": True, "autoMemoryEnabled": False},
        )
        if self.provider == "codex":
            (self.home / ".codex/config.toml").write_text(
                'sandbox_mode = "read-only"\napproval_policy = "never"\n'
                + "sqlite_home = "
                + json.dumps(str(self.home / ".codex/sqlite"))
                + "\n"
            )

    def required_flags(self):
        if self.provider == "codex":
            return ("--json", "--output-schema", "--ignore-user-config", "--ignore-rules")
        if self.provider == "antigravity":
            return ("--output-format", "--json-schema", "--conversation", "--settings",
                    "--disable-slash-commands", "--print-timeout", "--input-format")
        return ("--restricted", "--safe-mode", "--tools", "--strict-mcp-config",
                "--permission-prompts", "--json-schema")

    @staticmethod
    def _snapshot_identity(directory):
        root = Path(directory)
        try:
            info = root.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ProviderError("input_reader_unavailable", "Expected a captured input directory")
            return root.resolve(strict=True), info.st_dev, info.st_ino
        except OSError as error:
            raise ProviderError("input_reader_unavailable", "Captured input directory unavailable") from error

    @private_diagnostics
    def prepare_input_transport(self, directory, cancelled):
        self.snapshot_root = None
        self.input_command = self.input_access = None
        self._mcp_tools = ()
        snapshot = self._snapshot_identity(directory) if self.snapshot_only else None
        granted = self.input_grants is not None
        if granted != bool(self.input_tools) or (granted and not snapshot):
            raise ProviderError("input_reader_unavailable",
                                "A tool grant requires a fresh captured turn and a tool list")
        if self.provider != "codex" and not granted:
            self.snapshot_root = snapshot
            return
        script = str(Path(__file__).with_name("review_inputs.py"))
        self.input_command = (
            [sys.executable, script, str(directory)]
            if importlib.util.find_spec("mcp") is not None
            else [
                "uv",
                "run",
                "--no-project",
                "--python",
                "/usr/bin/python3",
                "--with",
                "mcp==1.26.0",
                "python",
                script,
                str(directory),
            ]
        )
        probes = self._probes()
        check = probes / "probe-inputs"
        try:
            if granted:
                tools = CAPTURE_TOOLS + tuple(self.input_tools)
                if (not all(isinstance(t, str) and IDENT.fullmatch(t) for t in tools)
                        or len(set(tools)) != len(tools)):
                    raise ValueError("Invalid input tools")
                grant = Path(self.input_grants).absolute()
                if grant.resolve().is_relative_to(snapshot[0]):
                    raise ValueError("Input grants cannot be part of the snapshot")
                raw = safe_files.read(grant, grant.anchor, 1024 * 1024, single_link=True)
                self.input_command += ["--grants", str(grant), "--grant-digest", digest(raw)]
            self.execute(
                [*self.input_command, "--check"], directory, check, "", 120, cancelled
            )
            lines = (check / "stdout.jsonl").read_text().splitlines()
            if not lines or lines[-1] != "CAPSULE_REVIEW_INPUTS_READY":
                raise ValueError("Input reader did not confirm readiness")
            if granted:
                expected = {"name": "capsule-input", "tools": sorted(tools)}
                if len(lines) != 2 or json.loads(lines[0]) != expected:
                    raise ValueError("MCP server does not match this turn's grant")
                self._mcp_tools = tools
        except (InterruptedError, TimeoutError):
            raise
        except (ProviderError, ValueError, OSError) as error:
            raise ProviderError(
                "input_reader_unavailable",
                f"Read-only input MCP failed its preflight; see {check}/stderr.log",
            ) from error
        if self.provider != "codex":
            self.input_access = {"transport": "capsule-input MCP", "read_only": True, "snapshot_only": True,
                                 "shell_enabled": False, "additional_tools": list(self.input_tools)}
            self.snapshot_root = snapshot
            return
        # This diagnostic never weakens the CLI policy. MCP reads are confined
        # to the captured input even when the OS cannot create an inner sandbox.
        probe = probes / "probe-sandbox"
        self.execute(
            [self.binary, "sandbox", "--help"],
            self.home,
            probe / "help",
            "",
            15,
            cancelled,
        )
        help_text = (probe / "help/stdout.jsonl").read_text()
        command = [self.binary, "sandbox"]
        if re.search(r"(?m)^\s+linux\s", help_text):
            command.append("linux")
        code = (
            "import errno, json, pathlib, sys; "
            "root=pathlib.Path(sys.argv[1]); json.loads((root/'manifest.json').read_text()); "
            "target=root/('.capsule-write-probe-' + sys.argv[2]); "
            "\ntry: target.open('x').close()"
            "\nexcept OSError as error:"
            "\n if error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS): raise"
            "\n print('CAPSULE_REVIEW_SANDBOX_READ_ONLY_OK')"
            "\nelse:"
            "\n target.unlink(); raise SystemExit('Sandbox allowed writes to review inputs')\n"
        )
        command += [
            "-c",
            'sandbox_mode="read-only"',
            "--",
            sys.executable,
            "-I",
            "-c",
            code,
            str(directory),
            uuid.uuid4().hex,
        ]
        try:
            self.execute(command, directory, probe / "read", "", 15, cancelled)
            available = (
                "CAPSULE_REVIEW_SANDBOX_READ_ONLY_OK"
                in (probe / "read/stdout.jsonl").read_text()
            )
            if not available:
                raise ProviderError(
                    "sandbox_probe_failed",
                    "Sandbox probe returned no read-only confirmation",
                )
        except ProviderError as error:
            diagnostic = (probe / "read/stderr.log").read_text(errors="replace").lower()
            # A permissive sandbox or a missing success marker is never a mount failure.
            unavailable = any(word in diagnostic for word in (
                "bwrap:", "bubblewrap", "unshare failed", "failed to unshare",
                "creating new namespace", "user namespaces are not enabled",
            ))
            if error.kind == "sandbox_probe_failed" or "sandbox allowed writes" in diagnostic or not unavailable:
                raise ProviderError(
                    "sandbox_probe_failed",
                    f"Cannot verify the read-only sandbox; see {probe}/read/stderr.log",
                ) from error
            available = False
        self.input_access = {
            "transport": "capsule-input MCP",
            "read_only": True,
            "shell_sandbox_available": available,
        }
        if self.durable_exchange is None:
            self.input_access["sandbox_diagnostic"] = str(probe)
        if self.snapshot_only:
            # The probe describes the host. A working read-only shell could
            # still observe unrelated files changing in the live workspace.
            self.input_access.update(snapshot_only=True, shell_enabled=False)
            if granted:
                self.input_access["additional_tools"] = list(self.input_tools)
            self.snapshot_root = snapshot

    def _write_input_mcp(self):
        """One server in this turn's private HOME. No project, user or parent servers."""
        server = {"command": self.input_command[0], "args": self.input_command[1:],
                  "env": {k: self.env[k] for k in ("UV_CACHE_DIR", "AGENTRUN_ROLE", "AGENTRUN_DELEGATION_ID")
                          if k in self.env}}
        if self.provider == "antigravity":
            # Eager tools need no native file permission to consult cached schemas.
            server.update(enabledTools=list(self._mcp_tools), tools={t: {"eager": True} for t in self._mcp_tools})
            path = self.home / ".gemini/config/mcp_config.json"
        else:
            path = self.home / ".claude/agentrun-mcp.json"
        atomic_json(path, {"mcpServers": {"capsule-input": server}})
        return path

    @private_diagnostics
    def turn(self, directory, prompt, schema, turn, session_id, timeout, cancelled,
             model=None, effort=None, on_tick=None):
        if self.snapshot_only and (session_id is not None or self.snapshot_root is None
                                   or self._snapshot_identity(directory) != self.snapshot_root):
            raise ProviderError("input_reader_unavailable", "A fresh turn requires its prepared snapshot")
        self.last_session_id = session_id
        self.last_exit_code = None
        self.ensure(cancelled)
        schema_path = turn / "schema.json"
        turn.mkdir(parents=True, exist_ok=True)
        atomic_json(schema_path, schema)
        if session_id and not IDENT.fullmatch(session_id):
            raise ValueError("Invalid native session ID")
        if self.provider == "codex":
            if self.input_command is None:
                raise ProviderError(
                    "input_reader_unavailable", "Read-only input MCP was not prepared"
                )
            command = [self.binary, "exec"]
            if session_id:
                command += ["resume", session_id]
            command += [
                "--json",
                "--ignore-user-config",
                "--ignore-rules",
                "--skip-git-repo-check",
                "-c",
                'sandbox_mode="read-only"',
                "-c",
                'approval_policy="never"',
                "-c",
                "mcp_servers.capsule-input.command="
                + json.dumps(self.input_command[0], ensure_ascii=False),
                "-c",
                "mcp_servers.capsule-input.args="
                + json.dumps(self.input_command[1:], ensure_ascii=False),
                "-c",
                "mcp_servers.capsule-input.startup_timeout_sec=120",
                "-c",
                "mcp_servers.capsule-input.env.UV_CACHE_DIR="
                + json.dumps(self.env["UV_CACHE_DIR"], ensure_ascii=False),
                "-c",
                "sqlite_home=" + json.dumps(str(self.home / ".codex/sqlite")),
                "-c",
                "project_doc_max_bytes=0",
                "--output-schema",
                str(schema_path),
                "-o",
                str(turn / "answer.json"),
            ]
            if self.snapshot_only or (self.input_access and not self.input_access["shell_sandbox_available"]):
                command += ["-c", "features.shell_tool=false", "-c", "mcp_servers.capsule-input.required=true"]
            if self.snapshot_only:
                # In particular, Codex's native view_image accepts host paths.
                # Images and PDFs remain available through the rooted MCP server.
                command += ["-c", "features.view_image=false", "-c", "features.multi_agent=false",
                            "-c", "features.multi_agent_v2=false", "-c", "features.plugins=false",
                            "-c", "features.image_generation=false", "-c", "features.goals=false",
                            "-c", 'web_search="disabled"']
                # Codex filters the MCP environment. Preserve ownership so a
                # surviving input reader can be swept after an interrupted CLI.
                command += ["-c", 'mcp_servers.capsule-input.env_vars=["AGENTRUN_DELEGATION_ID","AGENTRUN_ROLE"]']
                if self._mcp_tools:
                    command += ["-c", "mcp_servers.capsule-input.enabled_tools=" + json.dumps(self._mcp_tools)]
            if model:
                command += ["--model", model]
            if effort:
                command += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
            command += ["-"]
        elif self.provider == "antigravity":
            # Native file reads by default. A granted turn has only the named
            # tools on its private server, with an independent PreToolUse check.
            settings = {
                "toolPermission": "request-review",
                "allowNonWorkspaceAccess": False,
                "enableTerminalSandbox": True,
                "permissions": {
                    "allow": ["read_file(" + str(directory.resolve()) + ")"],
                    "deny": ["command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "mcp(*)"],
                    "ask": [],
                },
            }
            if self._mcp_tools:
                self._write_input_mcp()
                settings["permissions"]["allow"] = ["mcp(capsule-input/" + t + ")" for t in self._mcp_tools]
                settings["permissions"]["deny"].remove("mcp(*)")
                settings["permissions"]["deny"].append("read_file(*)")
            settings_path = self.home / ".gemini/antigravity-cli/settings.json"
            atomic_json(settings_path, settings)
            hook = " ".join(shlex.quote(part) for part in
                            ("/usr/bin/python3", "-Es", str(REVIEW_HOOK), str(directory.resolve())))
            if self.snapshot_only:
                hook += " --snapshot-only"
            if self._mcp_tools:
                hook += " --input-tools " + shlex.quote(",".join(self._mcp_tools))
            atomic_json(self.home / ".gemini/config/hooks.json", {"agentrun-review": {"PreToolUse": [
                {"matcher": ".*", "hooks": [{"type": "command", "command": hook, "timeout": 30}]}]}})
            command = [self.binary, "--input-format", "stream-json", "--output-format", "stream-json",
                       "--json-schema", str(schema_path), "--settings", str(settings_path),
                       "--disable-slash-commands", "--print-timeout", "0"]
            if session_id:
                command += ["--conversation", session_id]
            if model:
                command += ["--model", model]
            if effort:
                command += ["--effort", effort]
        else:
            config = self.runtime / "empty-mcp.json"
            allowed = tools = "Read,Glob,Grep"
            if self._mcp_tools:
                # --safe-mode suppresses even explicitly configured MCP servers.
                # --bare would also disable login credentials. Use restricted
                # mode, no built-ins, one strict config and explicit approvals.
                config = self._write_input_mcp()
                tools = ""
                allowed = ",".join("mcp__capsule-input__" + t for t in self._mcp_tools)
                self.env["ENABLE_TOOL_SEARCH"] = "false"
            command = [
                self.binary,
                "--print",
                "--restricted",
                *([] if self._mcp_tools else ["--safe-mode"]),
                "--disable-slash-commands",
                "--tools",
                tools,
                "--allowedTools",
                allowed,
                "--permission-mode",
                "dontAsk",
                "--permission-prompts",
                "none",
                "--setting-sources",
                "",
                "--settings",
                str(self.home / ".claude/settings.json"),
                "--strict-mcp-config",
                "--mcp-config",
                str(config),
                "--output-format",
                "stream-json" if on_tick else "json",
                "--json-schema",
                json.dumps(schema),
            ]
            if on_tick:
                # Orchestrator readers and audits report activity between tool calls too.
                command += ["--verbose"]
            if session_id:
                command += ["--resume", session_id]
            if model:
                command += ["--model", model]
            if effort:
                command += ["--effort", effort]
        cli_prompt = (json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
                      if self.provider == "antigravity" else prompt)
        elapsed = self.execute(command, directory, turn, cli_prompt, timeout, cancelled, on_tick)
        raw = (turn / "stdout.jsonl").read_text()
        if self.provider == "codex":
            records = [json.loads(line) for line in raw.splitlines() if line.strip()]
            sessions = [
                r.get("thread_id") for r in records if r.get("type") == "thread.started"
            ]
            if (
                sessions
                and isinstance(sessions[-1], str)
                and IDENT.fullmatch(sessions[-1])
            ):
                self.last_session_id = sessions[-1]
            if not any(r.get("type") == "turn.completed" for r in records):
                raise ProviderError(
                    failure_kind(raw[-65536:]), "Codex did not complete its turn"
                )
            ident = sessions[-1] if sessions else session_id
            result = json.loads((turn / "answer.json").read_text())
            metadata = {
                "input_access": self.input_access,
                "model": next(
                    (
                        r["model"]
                        for r in reversed(records)
                        if isinstance(r.get("model"), str)
                    ),
                    None,
                ),
                "usage": next(
                    (
                        r["usage"]
                        for r in reversed(records)
                        if isinstance(r.get("usage"), dict)
                    ),
                    None,
                ),
            }
        elif self.provider == "antigravity":
            records = [json.loads(line) for line in raw.splitlines() if line.strip()]
            results = [r["result"] for r in records if r.get("event") == "result" and isinstance(r.get("result"), dict)]
            if len(results) != 1:
                raise ProviderError("invalid_output_or_input", "Antigravity returned no unique final result")
            envelope = results[0]
            native = envelope.get("conversation_id")
            if isinstance(native, str) and IDENT.fullmatch(native):
                self.last_session_id = native
            if envelope.get("status") != "SUCCESS":
                raise ProviderError(failure_kind(str(envelope.get("error", ""))),
                                    "Antigravity did not complete its turn")
            ident = native
            result = envelope.get("structured_output")
            if result is None:
                result = antigravity_answer(envelope.get("response"))
            if not isinstance(result, dict):
                raise ProviderError("invalid_output_or_input", "Antigravity returned no structured result")
            metadata = {key: envelope.get(key) for key in ("model", "usage", "duration_seconds", "num_turns")}
        else:
            if on_tick:
                records = (json.loads(line) for line in raw.splitlines() if line.strip())
                finals = [r for r in records if isinstance(r, dict) and r.get("type") == "result"]
                if len(finals) != 1:
                    raise ProviderError("invalid_output_or_input", "Claude returned no unique final result")
                envelope = finals[0]
            else:
                envelope = json.loads(raw)
            if isinstance(envelope.get("session_id"), str) and IDENT.fullmatch(
                envelope["session_id"]
            ):
                self.last_session_id = envelope["session_id"]
            if envelope.get("is_error") or envelope.get("subtype") != "success":
                raise ProviderError(
                    failure_kind(error_text(envelope)[-65536:]),
                    "Claude returned an unsuccessful final response",
                )
            ident = envelope.get("session_id")
            result = envelope.get("structured_output")
            metadata = {
                # The final envelope names the resolved model only through modelUsage.
                "model": envelope.get("model") or next(iter(envelope.get("modelUsage") or {}), None),
                "usage": envelope.get("usage"),
                "model_usage": envelope.get("modelUsage"),
                "estimated_cost_usd": envelope.get("total_cost_usd"),
            }
        if (
            not isinstance(ident, str)
            or not IDENT.fullmatch(ident)
            or (session_id and ident != session_id)
        ):
            raise ValueError("Missing or mismatched reviewer session ID")
        self._remember_metadata(metadata)
        return result, ident, elapsed


class Delegate(ProviderCLI):
    """A guarded worker that carries out a delegated task in a private copy of the repository.
    The guard hooks are written into its configuration before every turn, and a turn counts only
    when the hooks recorded the turn's canary."""

    ROLE = "delegate"
    LABEL = "Delegate"
    LABEL_JA = "委任先"
    OUTPUT_LIMIT = 512 * 1024 * 1024
    # The CLI dies with the thread that started it (Delegations runs a turn on one thread from the launch until
    # the CLI has ended), and runs at a lower CPU and OOM priority.
    CONFINED = True

    def __init__(self, *args, gpu=True, **kwargs):
        """gpu=False hides the GPUs from the delegate (NO_GPU_ENV); by default it sees the service's."""
        if not isinstance(gpu, bool):
            raise TypeError("gpu must be True or False")
        self.gpu = gpu  # read by _extra_env, which the base class calls
        self.config_baseline = None  # fingerprint of the last turn's configuration (see turn)
        super().__init__(*args, **kwargs)
        # Model listing names this file; turns use the per-turn settings from delegate_config.
        atomic_json(self.home / ".claude/settings.json", {"autoMemoryEnabled": False})

    def _extra_env(self):
        env = {key: value for key, value in os.environ.items()
               if key.startswith("SLURM_") or key in DELEGATE_ENV}
        if not self.gpu:
            env.update(NO_GPU_ENV)
        env.update(self.procwatch_env())
        return env

    def procwatch_env(self):
        """The variables that give the delegate procwatch when the extension is mounted (procwatch_bin), else {}:
        its bin on PATH, and the records folder RUNTIME/processes, which the guard requires procwatch to use. The
        session's own PROCWATCH_NOTIFY_INBOX (the requesting agent's inbox) is never passed. The CLI runs no
        procwatch hook (delegate_config registers only the guards), and PROCWATCH_ON_STOP=off says so to any that
        would: the delegate's prompt tells it to wait for its processes, and what procwatch started for a delegation
        is stopped when its turn ends anyway (the service's sweep for AGENTRUN_DELEGATION_ID). PROCWATCH_SCOPE=all:
        every record in the folder is the delegation's own."""
        folder = procwatch_bin()
        if folder is None:
            return {}
        path = os.environ.get("PATH") or os.defpath
        if folder not in path.split(os.pathsep):
            path += os.pathsep + folder
        return {"PATH": path, "PROCWATCH_DIR": str(self.runtime / "processes"), "PROCWATCH_SCOPE": "all",
                "PROCWATCH_ON_STOP": "off"}

    def required_flags(self):
        if self.provider == "codex":
            return ("--json", "--output-schema", "--dangerously-bypass-approvals-and-sandbox",
                    "--dangerously-bypass-hook-trust", "--skip-git-repo-check")
        if self.provider == "antigravity":
            return ("--dangerously-skip-permissions", "--output-format", "--input-format", "--json-schema",
                    "--conversation", "--print-timeout", "--settings")
        return ("--dangerously-skip-permissions", "--output-format", "--json-schema", "--setting-sources",
                "--settings", "--strict-mcp-config", "--resume", "--plugin-dir")

    def sandbox_roots(self, directory):
        """The folders a sandboxed Codex turn working in directory may write, made when missing: directory, the
        scratch folder, the uv cache and the delegate HOME's .cache and .local (packages, interpreters,
        tool caches), and procwatch's records folder when the delegate has procwatch (procwatch_env). Codex's
        workspace-write adds /tmp and TMPDIR itself. The HOME's .codex, which holds the guard configuration, is not
        among them."""
        roots = [Path(directory), self._scratch(), Path(self.env["UV_CACHE_DIR"]), self.home / ".cache",
                 self.home / ".local"]
        if "PROCWATCH_DIR" in self.env:
            roots.append(Path(self.env["PROCWATCH_DIR"]))
        if not all(root.is_absolute() for root in roots):
            raise ValueError("Sandbox writable roots must be absolute paths: " + ", ".join(map(str, roots)))
        for root in roots[1:]:
            root.mkdir(parents=True, exist_ok=True)
        return roots

    def _help_text(self, arguments, folder, cancelled):
        """What `arguments --help` printed (stdout and stderr), or "" when it failed: the command is missing. A
        TimeoutError is raised (the CLI was slow, which says nothing about the command)."""
        try:
            self.execute([*arguments, "--help"], self.home, folder, "", 15, cancelled)
        except ProviderError:
            return ""
        return (folder / "stdout.jsonl").read_text(errors="replace") + (folder / "stderr.log").read_text(
            errors="replace")

    @private_diagnostics
    def probe_sandbox(self, cancelled):
        """Whether Codex's workspace-write sandbox works here: {"sandbox": "workspace-write", "reason": None}, or
        {"sandbox": "none", "reason": why not}; a step that timed out (a slow start on a loaded node) adds
        "transient": True, since a later probe may find the sandbox working. Call ensure() first; the records are
        kept in a new folder runtime/probe-sandbox-*/ that the reason names.

        The CLI must have a Linux sandbox command (`codex sandbox [OPTIONS] -- COMMAND` as in codex-cli 0.174, whose
        --help lists --config; or `codex sandbox linux`, or `codex debug landlock` in older versions, whose --help
        also lists --full-auto); bubblewrap (BWRAP) must create a user namespace
        with a read-only root; and the command's self-test (SANDBOX_TEST), run with the settings of a turn
        (delegate_config.codex_sandbox), must write in its working folder and in another writable root and fail
        to write outside them, which is also checked from here."""
        if self.provider != "codex":
            raise ValueError("Only a Codex delegate has a workspace-write sandbox")
        probe = Path(tempfile.mkdtemp(prefix="probe-sandbox-", dir=str(self._probes())))
        try:
            return self._probe_sandbox(probe, cancelled)
        except TimeoutError as error:
            return {"sandbox": "none", "reason": "the sandbox probe timed out (" + str(error) + "); see " + str(probe),
                    "transient": True}

    def _probe_sandbox(self, probe, cancelled):
        """probe_sandbox's steps, with their records in probe; a TimeoutError of any step is raised."""
        base = None
        required = ("--full-auto", "--config")
        sandbox_help = self._help_text([self.binary, "sandbox"], probe / "sandbox", cancelled)
        if re.search(r"(?m)^\s+linux\b", sandbox_help):
            base = [self.binary, "sandbox", "linux"]
        elif re.search(r"(?m)^Usage: codex sandbox \[OPTIONS\] \[COMMAND\]", sandbox_help):
            # codex-cli 0.174 runs the command itself under the Linux sandbox (no "linux" subcommand and no
            # --full-auto); the -c settings of codex_sandbox select workspace-write.
            base = [self.binary, "sandbox"]
            required = ("--config",)
        elif re.search(r"(?m)^\s+landlock\b", self._help_text([self.binary, "debug"], probe / "debug", cancelled)):
            base = [self.binary, "debug", "landlock"]
        if base is None:
            return {"sandbox": "none", "reason": "the installed Codex CLI has no Linux sandbox command (codex "
                    "sandbox [COMMAND], codex sandbox linux, codex debug landlock); see " + str(probe)}
        text = sandbox_help if len(base) == 2 else self._help_text(base, probe / "help", cancelled)
        missing = [flag for flag in required if flag not in text]
        if missing:
            return {"sandbox": "none", "reason": "codex " + " ".join(base[1:]) + " --help does not list "
                    + ", ".join(missing) + "; see " + str(probe / "help")}
        if not os.path.isfile(BWRAP) or not os.access(BWRAP, os.X_OK):
            return {"sandbox": "none", "reason": "bubblewrap (" + BWRAP + "), which Codex's Linux sandbox needs, "
                    "is not installed"}
        try:
            self.execute([BWRAP, "--unshare-user", "--ro-bind", "/", "/", "--dev", "/dev", "true"], self.home,
                         probe / "bwrap", "", 15, cancelled)
        except ProviderError:
            return {"sandbox": "none", "reason": "bubblewrap cannot create a sandbox in this container; see "
                    + str(probe / "bwrap/stderr.log")}
        folders = [probe / "self-test" / name for name in ("inside", "extra", "outside")]
        for folder in folders:
            folder.mkdir(parents=True)
        token = ".agentrun-sandbox-" + uuid.uuid4().hex
        command = [*base, "--full-auto"] if "--full-auto" in required else list(base)
        for setting in delegate_config.codex_sandbox(folders[:2]):
            command += ["-c", setting]
        command += ["--", sys.executable, "-I", "-c", SANDBOX_TEST, *map(str, folders), token]
        record = probe / "self-test/run"
        try:
            self.execute(command, folders[0], record, "", 60, cancelled)
            confirmed = SANDBOX_OK in (record / "stdout.jsonl").read_text(errors="replace")
        except ProviderError:
            confirmed = False
        written = all((folder / token).is_file() for folder in folders[:2])
        if not confirmed or not written or os.path.lexists(str(folders[2] / token)):
            return {"sandbox": "none", "reason": "the Codex sandbox self-test did not confine its writes to its "
                    "writable roots; see " + str(record)}
        return {"sandbox": "workspace-write", "reason": None}

    @private_diagnostics
    def turn(self, directory, prompt, schema, turn, session_id, timeout, cancelled, *, canary, delegation_id,
             model=None, effort=None, on_tick=None, repair=False, sandbox=False):
        """Run one turn in directory and return (its final answer, native session ID, elapsed seconds). The
        answer is what the CLI gave as its structured result (None when it gave none); the caller checks it
        against schema. prompt must ask for the shell command `true <canary>`; without the hook's record of it
        the turn fails with guards_inactive.

        repair=True runs a repair exchange instead: a resumed conversation (session_id) asked only for the
        answer again, after the turn's answer did not match schema. Its prompt asks for no command, so canary
        must be None and none is checked; the turn's own exchange was.

        sandbox=True (Codex only; see probe_sandbox) runs the CLI in its workspace-write sandbox, writing only
        to sandbox_roots(directory), /tmp and TMPDIR, with network access and approvals never, instead of with
        --dangerously-bypass-approvals-and-sandbox. The guard hooks and the canary are the same either way.

        The configuration delegate_config.write produces is fingerprinted right after it is written;
        config_changes() compares it with what is there later."""
        self.last_session_id = session_id
        self.last_exit_code = None
        self.config_baseline = None
        directory = Path(directory)
        if repair:
            if canary is not None or not session_id:
                raise ValueError("A repair exchange resumes a conversation and has no canary")
        elif not isinstance(canary, str) or not CANARY.fullmatch(canary):
            raise ValueError("Invalid guard canary")
        if not isinstance(delegation_id, str) or not IDENT.fullmatch(delegation_id):
            raise ValueError("Invalid delegation ID")
        if session_id and not IDENT.fullmatch(session_id):
            raise ValueError("Invalid native session ID")
        if model and not MODEL_NAME.fullmatch(model):
            raise ValueError("Invalid model name")
        if effort and not EFFORT_NAME.fullmatch(effort):
            raise ValueError("Invalid effort name")
        if not isinstance(sandbox, bool) or (sandbox and self.provider != "codex"):
            raise ValueError("Only a Codex delegate runs in a sandbox")
        self.ensure(cancelled)
        turn.mkdir(parents=True, exist_ok=True)
        schema_path = turn / "schema.json"
        atomic_json(schema_path, schema)
        roots = self.sandbox_roots(directory) if sandbox else None
        delegate_config.write(self.provider, self.home, self.runtime, directory)
        self.config_baseline = delegate_config.fingerprint(self.provider, self.home, self.runtime)
        # A record left by an earlier turn must not vouch for this one.
        mark = None if repair else self.runtime / "canary" / canary
        if mark is not None:
            mark.unlink(missing_ok=True)
        self.env["AGENTRUN_DELEGATION_ID"] = delegation_id
        self.env[DELEGATE_WORKDIR] = str(directory)
        if self.provider == "codex":
            command = [self.binary, "exec"]
            if session_id:
                command += ["resume", session_id]
            # The generated $CODEX_HOME/config.toml carries the hooks, so the user config is read. Every Codex
            # delegation shares that file, so the sandbox (or none) is given here only.
            command += ["--json"]
            if roots is None:
                command += ["--dangerously-bypass-approvals-and-sandbox"]
            else:
                for setting in delegate_config.codex_sandbox(roots):
                    command += ["-c", setting]
            command += ["--dangerously-bypass-hook-trust",
                        "--skip-git-repo-check", "-c", "sqlite_home=" + json.dumps(str(self.home / ".codex/sqlite")),
                        "--output-schema", str(schema_path), "-o", str(turn / "answer.json")]
            if model:
                command += ["--model", model]
            if effort:
                command += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
            command += ["-"]
        elif self.provider == "antigravity":
            command = [self.binary, "--dangerously-skip-permissions", "--input-format", "stream-json",
                       "--output-format", "stream-json", "--json-schema", str(schema_path),
                       "--settings", str(self.runtime / delegate_config.ANTIGRAVITY_SETTINGS),
                       "--print-timeout", "0"]
            if session_id:
                command += ["--conversation", session_id]
            if model:
                command += ["--model", model]
            if effort:
                command += ["--effort", effort]
        else:
            command = [self.binary, "--print", "--dangerously-skip-permissions", "--output-format", "stream-json",
                       "--verbose", "--json-schema", json.dumps(schema), "--setting-sources", "",
                       "--settings", str(self.runtime / delegate_config.CLAUDE_SETTINGS), "--strict-mcp-config",
                       "--mcp-config", str(self.runtime / delegate_config.EMPTY_MCP),
                       "--plugin-dir", str(self.runtime / delegate_config.CLAUDE_PLUGIN)]
            if session_id:
                command += ["--resume", session_id]
            if model:
                command += ["--model", model]
            if effort:
                command += ["--effort", effort]
        cli_prompt = (json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
                      if self.provider == "antigravity" else prompt)
        try:
            elapsed = self.execute(command, directory, turn, cli_prompt, timeout, cancelled, on_tick)
        except BaseException:
            # A non-zero exit, a stop from on_tick or a cancel: the CLI may already have reported its
            # session, which reply and retry continue.
            try:
                self._note_session(self._reported_session(self._records(turn)))
            except OSError as error:  # the turn's own failure is what the caller reports
                self._warning("のセッション ID を読めませんでした", error)
            raise
        records = self._records(turn)
        parse = {"codex": self._codex_result, "antigravity": self._antigravity_result,
                 "claude": self._claude_result}[self.provider]
        result, ident, metadata = parse(turn, records)
        if not isinstance(ident, str) or not IDENT.fullmatch(ident) or (session_id and ident != session_id):
            raise ProviderError("invalid_output_or_input", "Missing or mismatched delegate session ID")
        if mark is not None and (not mark.is_file() or mark.is_symlink()):
            raise ProviderError("guards_inactive", "The guard hooks did not record this turn's canary")
        self._remember_metadata(metadata)
        return result, ident, elapsed

    def config_changes(self):
        """What changed in the configuration delegate_config.write produced for the last turn since it was
        written ([{path, change}], see delegate_config.changes), or None when that turn wrote none."""
        if self.config_baseline is None:
            return None
        return delegate_config.changes(self.config_baseline,
                                       delegate_config.fingerprint(self.provider, self.home, self.runtime))

    @staticmethod
    def _records(turn):
        records = []
        for line in (turn / "stdout.jsonl").read_text(errors="replace").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue  # a CLI may print plain text lines between its records
            if isinstance(record, dict):
                records.append(record)
        return records

    def _reported_session(self, records):
        """The native session the CLI reported in records so far, as the result parsers read it, or None."""
        if self.provider == "codex":
            sessions = [r.get("thread_id") for r in records if r.get("type") == "thread.started"]
        elif self.provider == "claude":
            sessions = [r.get("session_id") for r in records
                        if r.get("type") == "result" or (r.get("type") == "system" and r.get("subtype") == "init")]
        else:
            sessions = [r["result"].get("conversation_id") for r in records
                        if r.get("event") == "result" and isinstance(r.get("result"), dict)]
        return sessions[-1] if sessions else None

    def _note_session(self, ident):
        """Keep a native session the CLI reported, even for a failed turn, so that it can be resumed."""
        if isinstance(ident, str) and IDENT.fullmatch(ident):
            self.last_session_id = ident

    def _failure(self, turn, message, detail=""):
        diagnostic = (turn / "stderr.log").read_text(errors="replace")[-65536:] + detail
        diagnostic += "".join("\n" + record for record in error_records(turn / "stdout.jsonl"))
        return ProviderError(failure_kind(diagnostic), f"{message}; see {turn.name}/stdout.jsonl")

    def _codex_result(self, turn, records):
        sessions = [r.get("thread_id") for r in records if r.get("type") == "thread.started"]
        if sessions:
            self._note_session(sessions[-1])
        # Codex also reports retried stream errors; only a completed turn without turn.failed counts.
        if any(r.get("type") == "turn.failed" for r in records) or not any(
                r.get("type") == "turn.completed" for r in records):
            raise self._failure(turn, "Codex did not complete its turn")
        answer = turn / "answer.json"
        try:
            result = json.loads(answer.read_text())
        except (OSError, ValueError):
            result = None  # no answer: the caller's schema check rejects it
        metadata = {
            "model": next((r["model"] for r in reversed(records) if isinstance(r.get("model"), str)), None),
            "usage": next((r["usage"] for r in reversed(records) if isinstance(r.get("usage"), dict)), None),
        }
        return result, sessions[-1] if sessions else self.last_session_id, metadata

    def _antigravity_result(self, turn, records):
        results = [r["result"] for r in records if r.get("event") == "result" and isinstance(r.get("result"), dict)]
        if len(results) != 1:
            raise ProviderError("invalid_output_or_input", "Antigravity returned no unique final result")
        envelope = results[0]
        self._note_session(envelope.get("conversation_id"))
        if envelope.get("status") != "SUCCESS":
            raise ProviderError(failure_kind(str(envelope.get("error", ""))), "Antigravity did not complete its turn")
        result = envelope.get("structured_output")
        if result is None:
            result = antigravity_answer(envelope.get("response"))
        metadata = {key: envelope.get(key) for key in ("model", "usage", "duration_seconds", "num_turns")}
        return result, envelope.get("conversation_id"), metadata

    def _claude_result(self, turn, records):
        started = next((r for r in records if r.get("type") == "system" and r.get("subtype") == "init"), {})
        self._note_session(started.get("session_id"))
        finals = [r for r in records if r.get("type") == "result"]
        if not finals:
            raise self._failure(turn, "Claude returned no final result")
        envelope = finals[-1]
        self._note_session(envelope.get("session_id"))
        if envelope.get("is_error") or envelope.get("subtype") != "success":
            raise self._failure(turn, "Claude returned an unsuccessful final response", "\n" + error_text(envelope))
        metadata = {
            "model": envelope.get("model") or started.get("model")
            or next(iter(envelope.get("modelUsage") or {}), None),
            "usage": envelope.get("usage"),
            "model_usage": envelope.get("modelUsage"),
            "estimated_cost_usd": envelope.get("total_cost_usd"),
        }
        return envelope.get("structured_output"), envelope.get("session_id"), metadata

def confine():
    """Run in a delegate CLI's process before the CLI itself (`_launch_confined`): have the kernel SIGKILL it
    when the thread that started it ends (PR_SET_PDEATHSIG; it survives the exec of the CLI, but the CLI's own
    children do not inherit it), and raise its nice to DELEGATE_NICE and its oom_score_adj to
    DELEGATE_OOM_SCORE_ADJ (never lowered; children inherit both). OSError when PR_SET_PDEATHSIG cannot be set.
    A priority that cannot be raised is reported on stderr (the turn's stderr.log) and tolerated: it is a
    courtesy to the other processes of the job, not a safeguard."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0) != 0:
        number = ctypes.get_errno()
        raise OSError(number, "prctl(PR_SET_PDEATHSIG) failed: " + os.strerror(number))
    try:
        if os.getpriority(os.PRIO_PROCESS, 0) < DELEGATE_NICE:
            os.setpriority(os.PRIO_PROCESS, 0, DELEGATE_NICE)
    except OSError as error:
        print("agentrun: the delegate's nice could not be raised to " + str(DELEGATE_NICE) + ": " + str(error),
              file=sys.stderr, flush=True)
    path = Path("/proc/self/oom_score_adj")
    try:
        if int(path.read_text()) < DELEGATE_OOM_SCORE_ADJ:
            path.write_text(str(DELEGATE_OOM_SCORE_ADJ))
    except (OSError, ValueError) as error:
        print("agentrun: the delegate's oom_score_adj could not be raised to " + str(DELEGATE_OOM_SCORE_ADJ)
              + ": " + str(error), file=sys.stderr, flush=True)


if __name__ == "__main__":
    if len(sys.argv) < 5 or sys.argv[1] not in ("_launch", "_launch_confined"):
        sys.exit(2)
    parent, gate = int(sys.argv[2]), Path(sys.argv[3])
    if sys.argv[1] == "_launch_confined":
        try:
            confine()
        except OSError as error:
            print("agentrun: " + str(error), file=sys.stderr, flush=True)
            sys.exit(125)
    # Checked after confine() too: a parent that ended before PR_SET_PDEATHSIG was set sends no signal.
    deadline = time.monotonic() + 10
    while not gate.exists():
        if os.getppid() != parent or time.monotonic() >= deadline:
            sys.exit(125)
        time.sleep(0.01)
    if os.getppid() != parent:
        sys.exit(125)
    os.execvpe(sys.argv[4], sys.argv[4:], os.environ)
