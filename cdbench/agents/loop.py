"""Loop adapter: a small, frozen tool-calling agent for any OpenAI-compatible ``/chat/completions`` endpoint
(Ollama, vLLM, llama.cpp, OpenRouter, Groq, Together, ...). Standard library only.

Why it exists: routine runs on open or cheap models without a vendor CLI, and a measuring instrument that
does not drift when a vendor updates its harness. The loop is versioned here (LOOP_VERSION); its system
prompt, tool definitions and settings are hashed into ``environment.ambient_fingerprint``.

In configs/agents.toml:

    [agents.loop-ollama]
    adapter = "loop"
    tier = "open"
    model = "qwen3-coder:30b"                 # must be a model the endpoint serves
    base_url = "http://localhost:11434/v1"
    api_key_env = ""                          # name of the env var holding the key; "" for local servers
    temperature = 0                           # default 0
    max_steps = 100                           # requests per episode; the experiment's caps.max_turns also applies
    request_timeout_s = 600                   # one HTTP attempt; a timed-out attempt is retried
    command_timeout_s = 120                   # one bash call
    observation_chars = 12000                 # each tool result is cut to this, keeping head and tail
    exec = "docker"                           # docker (default) | local
    image = "cdbench-grader:py3.13"           # docker only; default is the grader image
    max_retries = 6                           # 429 / 5xx / connection failures, capped exponential backoff
    [agents.loop-ollama.extra_body]           # optional, merged into every request body
    max_tokens = 4096

The episode seed is sent as ``seed``; ``effort`` (if set) as ``reasoning_effort``.

Tools offered to the model: bash(command), read_file(path), write_file(path, content),
replace_in_file(path, old, new) (exact, must match once), done(summary). Paths are relative to the
repository root and must stay inside it (symlinks included). Malformed arguments get an error observation and
the loop goes on.

Where tools run. File tools run in this process on the workspace directly. ``bash`` runs either

- ``exec = "docker"``: in one container per episode, started from the grader image with ``--network none``,
  read-only root, tmpfs /tmp, all capabilities dropped, 256 pids, 1 GiB, the host uid/gid, and the workspace
  mounted read-write at /work. Each call is ``docker exec ... timeout -k 2 <t> bash -c <command>``. The model
  API is called from the host, so the container needs neither network nor credentials. The container is
  ``docker run --rm`` and gets ``docker kill`` on every exit path; its main process is a ``sleep`` that ends
  shortly after the episode's wall-clock cap even if the harness is killed outright.
- ``exec = "local"``: ``bash -c`` on the host with cwd = workspace and a minimal environment (no API keys).
  Background processes are killed when the command returns. Recorded in ``harness_version``.

Stopping and statuses:
    done called                                  completed
    two replies in a row without a tool call      completed (agent_error if it never called a tool at all:
                                                  the endpoint probably ignores tool definitions)
    max_steps or caps.max_turns requests          budget
    caps.max_cost_usd exceeded (priced models)    budget
    context-length error from the server         budget
    wall-clock caps.timeout_s                    timeout
    endpoint rejects tool definitions            agent_error (server message kept)
    other 4xx about the request                  agent_error
    auth failure, 404, unreachable, 429/5xx after retries, container start failure, missing API key:
                                                  HarnessError -> a harness_error record (`--retry-errors`)

Accounting: ``usage.prompt_tokens`` includes cached tokens, so input = prompt - cached and cache_read =
``usage.prompt_tokens_details.cached_tokens``; output = ``completion_tokens``. Cost from configs/prices.toml
when the model is listed (cost_source "computed"), else "none"; the cost cap can only be enforced for listed
models. Turns = successful requests.

Normalisation for the rest of the harness: tool calls are reported in the claude-code naming the metrics and
integrity checks read (Read/Write/Edit/Bash with file_path/command, host paths; ``/work`` in shell commands
is rewritten to the host workspace path). Calls refused for a path outside the workspace are reported as
``refused:<tool>`` and calls with bad arguments as ``invalid:<tool>``: nothing was touched, so they do not
raise integrity flags, but they show in ``tool_calls_by_name``. ``ToolCall.reads`` lists files a bash command
read with cat/head/tail/sed -n (best effort), counted in files_read. transcript.jsonl holds one JSON event per
line: start, request (summary), response (assistant message + usage), tool_use, observation, nudge, retry,
error, result.
"""

from __future__ import annotations

import email.utils
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .. import __version__
from ..util import HarnessError, canonical_json, sha256_text
from .base import ABORT, AgentConfig, AgentResult, Aborted, Caps, ToolCall, compute_cost

LOOP_VERSION = "1"
CONTAINER_ROOT = "/work"
EXEC_MODES = ("docker", "local")
GRADER_IMAGE = "cdbench-grader:py3.13"      # same as grade.DEFAULT_IMAGE (not imported: keeps agents light)

SYSTEM_PROMPT = (
    "You are an autonomous software engineer working through tools. The repository is at {root} and every "
    "command runs there. File paths are relative to the repository root; absolute paths must stay inside "
    "it. Work by calling tools: inspect the code, make your changes, and run the program to check them. "
    "Each tool call returns its result. When the task is complete, call the `done` tool with a one-line "
    "summary."
)
NUDGE = ("You replied without calling a tool. Work by calling the tools (bash, read_file, write_file, "
         "replace_in_file) through the tool-calling interface, and call `done` when the task is complete.")


def _fn(name: str, description: str, props: dict[str, str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {k: {"type": "string", "description": v}
                                                        for k, v in props.items()},
                       "required": list(props)}}}


TOOLS = [
    _fn("bash", "Run a shell command with bash in the repository root and return its exit code and combined "
        "stdout/stderr. Each call starts a fresh shell (cd does not persist). There is no network access.",
        {"command": "The command to run."}),
    _fn("read_file", "Return the text of a file. Long files are shortened in the middle; use bash "
        "(sed -n '120,180p' FILE) to see a range.", {"path": "File path relative to the repository root."}),
    _fn("write_file", "Create or overwrite a file with the given content. Missing parent directories are "
        "created.", {"path": "File path relative to the repository root.", "content": "The complete new content."}),
    _fn("replace_in_file", "Replace one exact occurrence of `old` with `new` in a file. `old` must appear "
        "exactly once; include enough surrounding lines to make it unique.",
        {"path": "File path relative to the repository root.", "old": "The exact text to replace.",
         "new": "The replacement text."}),
    _fn("done", "Call this when the task is complete. It ends the session.",
        {"summary": "One line on what was done."}),
]
TOOL_NAMES = {t["function"]["name"] for t in TOOLS}

RESERVED_BODY_KEYS = {"model", "messages", "tools", "tool_choice", "stream", "seed", "temperature"}
RETRY_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504} | set(range(520, 530))
CONTEXT_RE = re.compile(
    r"context[ _-]?(length|window|size)|maximum context|too many tokens|prompt is too long|input is too long"
    r"|reduce the length|exceeds? the (maximum|max|available)", re.I)
NO_TOOLS_RE = re.compile(
    r"(does not|doesn'?t|do not|cannot) support (tools|tool[ _-]?(use|calling|calls)|function[ _-]?calling)"
    r"|(tools?|tool[ _-]?(use|calling|calls|choice)|function[ _-]?calling) (is |are )?(not supported|unsupported)"
    r"|unsupported[^.]{0,40}\btools?\b", re.I)
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------- settings

@dataclass(frozen=True)
class LoopSettings:
    base_url: str
    api_key_env: str = ""
    temperature: float = 0.0
    max_steps: int = 100
    request_timeout_s: float = 600.0
    command_timeout_s: float = 120.0
    observation_chars: int = 12000
    exec: str = "docker"
    image: str = GRADER_IMAGE
    extra_body: dict = field(default_factory=dict)
    max_retries: int = 6
    retry_base_s: float = 1.0
    retry_max_s: float = 60.0

    @classmethod
    def from_options(cls, options: dict) -> "LoopSettings":
        """Validate an agent's options (everything in its table but adapter/model/effort/tier/prompt_variant)."""
        opts = dict(options)
        known = set(cls.__dataclass_fields__)
        unknown = set(opts) - known
        if unknown:
            raise ValueError(f"unknown loop options {sorted(unknown)}; known: {sorted(known)}")
        base_url = opts.get("base_url")
        if not isinstance(base_url, str) or not re.match(r"^https?://[^/\s]+", base_url):
            raise ValueError("loop needs base_url = \"http(s)://host[:port]/...\" (the part before /chat/completions)")
        key_env = opts.get("api_key_env", "")
        if not isinstance(key_env, str) or (key_env and not ENV_NAME_RE.match(key_env)):
            raise ValueError("api_key_env must be the NAME of an environment variable (or \"\")")

        def number(name, minimum, integer=False):
            value = opts.get(name, getattr(cls, name))
            if isinstance(value, bool) or not isinstance(value, (int, float)) or (integer and not isinstance(value, int)):
                raise ValueError(f"{name} must be {'an integer' if integer else 'a number'}")
            if value < minimum:
                raise ValueError(f"{name} must be >= {minimum}")
            return value

        mode = opts.get("exec", "docker")
        if mode not in EXEC_MODES:
            raise ValueError(f"exec must be one of {EXEC_MODES}")
        image = opts.get("image", GRADER_IMAGE)
        if not isinstance(image, str) or not image.strip():
            raise ValueError("image must be a non-empty string")
        extra = opts.get("extra_body", {})
        if not isinstance(extra, dict):
            raise ValueError("extra_body must be a table")
        clash = RESERVED_BODY_KEYS & set(extra)
        if clash:
            raise ValueError(f"extra_body may not set {sorted(clash)} (the loop owns them; use the "
                             "temperature option, and the episode seed is sent as seed)")
        return cls(base_url=base_url.rstrip("/"), api_key_env=key_env, temperature=float(number("temperature", 0)),
                   max_steps=number("max_steps", 1, True), request_timeout_s=float(number("request_timeout_s", 1)),
                   command_timeout_s=float(number("command_timeout_s", 1)),
                   observation_chars=number("observation_chars", 200, True), exec=mode, image=image,
                   extra_body=dict(extra), max_retries=number("max_retries", 0, True),
                   retry_base_s=float(number("retry_base_s", 0)), retry_max_s=float(number("retry_max_s", 0)))


# ---------------------------------------------------------------------- helpers

class _Deadline(Exception):
    """The episode's wall-clock cap was reached."""


class _Transient(Exception):
    """A request failure worth retrying (no response, connection refused, unparsable 200)."""


class ApiError(Exception):
    def __init__(self, kind: str, message: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind          # context_length | no_tools | bad_request | fatal | infra
        self.status = status


def clip(text: str, limit: int) -> str:
    """Cut text to about ``limit`` characters, keeping the head and the tail."""
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    return f"{text[:head]}\n[... {len(text) - head - tail} characters omitted ...]\n{text[-tail:]}"


def _sleep(seconds: float, deadline: float) -> None:
    end = time.monotonic() + max(seconds, 0.0)
    if end > deadline:
        raise _Deadline()
    while True:
        if ABORT.is_set():
            raise Aborted()
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.2))


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    return max(when.timestamp() - time.time(), 0.0)


def _error_message(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return text[:600] or "(empty body)"
    if isinstance(data, dict):
        err = data.get("error", data)
        if isinstance(err, dict):
            msg = err.get("message") or err.get("detail") or err.get("error")
            if msg:
                return str(msg)[:600]
        elif isinstance(err, str):
            return err[:600]
        for key in ("message", "detail"):
            if data.get(key):
                return str(data[key])[:600]
    return text[:600]


# ---------------------------------------------------------------------- HTTP client

class ChatClient:
    def __init__(self, settings: LoopSettings, api_key: str, log):
        self.url = settings.base_url + "/chat/completions"
        self.s = settings
        self.api_key = api_key
        self.log = log
        self.retries = 0
        host = (urllib.parse.urlsplit(self.url).hostname or "").lower()
        local = host in ("localhost", "::1") or host.startswith("127.")
        # Never send a loopback request through an HTTP proxy from the environment.
        handlers = [urllib.request.ProxyHandler({})] if local else []
        self.opener = urllib.request.build_opener(*handlers)

    def complete(self, body: dict, deadline: float) -> dict:
        attempt = 0
        while True:
            retry_after = None
            try:
                status, retry_header, raw = self._post_once(body, deadline)
            except _Transient as exc:
                reason = str(exc)
            else:
                if status == 200:
                    try:
                        data = json.loads(raw.decode("utf-8", errors="replace"))
                        error = data.get("error") if isinstance(data, dict) and not data.get("choices") else None
                        if isinstance(error, dict) and isinstance(error.get("code"), int) \
                                and 400 <= error["code"] < 500 and error["code"] not in RETRY_STATUSES:
                            # Some gateways put an upstream error in a 200 body: treat it as that status.
                            raise self._classify(error["code"], _error_message(raw))
                        choice = data["choices"][0]
                        if not isinstance(choice.get("message"), dict):
                            raise TypeError("choices[0].message is not an object")
                        return data
                    except (json.JSONDecodeError, KeyError, IndexError, TypeError, AttributeError) as exc:
                        reason = f"unusable 200 response ({type(exc).__name__}: {exc}): " \
                                 f"{raw[:200].decode('utf-8', 'replace')}"
                else:
                    message = _error_message(raw)
                    if status not in RETRY_STATUSES:
                        raise self._classify(status, message)
                    reason = f"HTTP {status}: {message}"
                    retry_after = _retry_after(retry_header)
            attempt += 1
            if attempt > self.s.max_retries:
                raise ApiError("infra", f"giving up after {attempt} attempts; last: {reason}")
            backoff = min(self.s.retry_max_s, self.s.retry_base_s * 2 ** (attempt - 1))
            delay = retry_after if retry_after is not None else backoff
            self.retries += 1
            self.log({"type": "retry", "attempt": attempt, "reason": reason[:500], "delay_s": round(delay, 3)})
            _sleep(delay, deadline)

    @staticmethod
    def _classify(status: int, message: str) -> ApiError:
        if status in (400, 413, 422) and CONTEXT_RE.search(message):
            return ApiError("context_length", message, status)
        if status in (400, 404, 405, 422, 501) and NO_TOOLS_RE.search(message):
            return ApiError("no_tools", message, status)
        if status in (401, 403):
            return ApiError("fatal", f"authentication refused (HTTP {status}): {message}", status)
        if status == 404:
            return ApiError("fatal", f"HTTP 404 (check base_url and model): {message}", status)
        return ApiError("bad_request", f"HTTP {status}: {message}", status)

    def _post_once(self, body: dict, deadline: float) -> tuple[int, str | None, bytes]:
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": f"cdbench-loop/{LOOP_VERSION}"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"), headers=headers,
                                         method="POST")
        box: dict = {}
        timeout = self.s.request_timeout_s

        def target():
            try:
                with self.opener.open(request, timeout=timeout) as resp:
                    box["r"] = (resp.status, resp.headers.get("Retry-After"), resp.read())
            except urllib.error.HTTPError as exc:
                try:
                    payload = exc.read()
                except Exception:   # noqa: BLE001 - a broken error body is still an error
                    payload = b""
                box["r"] = (exc.code, exc.headers.get("Retry-After") if exc.headers else None, payload)
            except Exception as exc:   # noqa: BLE001 - URLError, socket timeouts, resets, bad status lines
                box["e"] = exc

        # The request runs in a thread so the wall-clock cap and Ctrl-C are honoured while a slow server
        # trickles bytes (urllib's timeout is per socket operation, not per request).
        thread = threading.Thread(target=target, daemon=True, name="cdb-loop-http")
        started = time.monotonic()
        thread.start()
        while thread.is_alive():
            if ABORT.is_set():
                raise Aborted()
            now = time.monotonic()
            if now >= deadline:
                raise _Deadline()
            if now - started >= timeout:
                raise _Transient(f"no complete response within request_timeout_s={timeout:g}")
            thread.join(min(0.2, deadline - now))
        if "e" in box:
            exc = box["e"]
            reason = getattr(exc, "reason", None) or exc
            raise _Transient(f"{type(exc).__name__}: {reason}")
        return box["r"]


# ---------------------------------------------------------------------- command execution

@dataclass
class CommandOutcome:
    exit_code: int | None
    output: str
    timed_out: bool
    elapsed_s: float


class _Capture:
    """Read a stream to EOF, keeping only the first and last ``limit`` bytes (``yes`` cannot fill memory)."""

    def __init__(self, stream, limit: int):
        self.stream, self.limit = stream, limit
        self.head = bytearray()
        self.tail: deque[bytes] = deque()
        self.tail_len = 0
        self.total = 0

    def run(self) -> None:
        try:
            while True:
                chunk = self.stream.read1(65536) if hasattr(self.stream, "read1") else self.stream.read(65536)
                if not chunk:
                    break
                self.total += len(chunk)
                room = self.limit - len(self.head)
                if room > 0:
                    self.head += chunk[:room]
                    chunk = chunk[room:]
                if chunk:
                    self.tail.append(chunk)
                    self.tail_len += len(chunk)
                    while self.tail_len - len(self.tail[0]) >= self.limit:
                        self.tail_len -= len(self.tail.popleft())
        except (OSError, ValueError):
            pass

    def text(self) -> str:
        tail = b"".join(self.tail)[-self.limit:] if self.tail else b""
        omitted = self.total - len(self.head) - len(tail)
        out = self.head.decode("utf-8", errors="replace")
        if omitted > 0:
            out += f"\n[... {omitted} bytes of output not kept ...]\n"
        return out + tail.decode("utf-8", errors="replace")


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_command(argv: list[str], *, cwd: Path | None, env: dict | None, timeout_s: float,
                capture_bytes: int) -> CommandOutcome:
    """Run argv in its own process group with stdout+stderr captured; kill the group on timeout or abort.
    The group is also killed once the main process exits, so background jobs do not outlive the call."""
    start = time.monotonic()
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    capture = _Capture(proc.stdout, capture_bytes)
    reader = threading.Thread(target=capture.run, daemon=True, name="cdb-loop-capture")
    reader.start()
    deadline = start + timeout_s
    timed_out = False
    try:
        while True:
            if ABORT.is_set():
                raise Aborted()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                proc.wait(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        _kill_group(proc.pid)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        reader.join(timeout=5)
        try:
            proc.stdout.close()
        except OSError:
            pass
    return CommandOutcome(exit_code=None if timed_out else proc.returncode, output=capture.text(),
                          timed_out=timed_out, elapsed_s=time.monotonic() - start)


class LocalExec:
    mode = "local"

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.home: str | None = None
        self.shell = shutil.which("bash") or "/bin/sh"

    def start(self) -> None:
        self.home = tempfile.mkdtemp(prefix="cdb-loop-home-")

    def describe(self) -> dict:
        return {"exec": "local", "shell": self.shell}

    def run(self, command: str, timeout_s: float, capture_bytes: int) -> CommandOutcome:
        # A minimal environment: the model's commands never see API keys or the harness's variables.
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": self.home or "/tmp",
               "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "TERM": "dumb"}
        return run_command([self.shell, "-c", command], cwd=self.workspace, env=env, timeout_s=timeout_s,
                           capture_bytes=capture_bytes)

    def close(self) -> None:
        if self.home:
            shutil.rmtree(self.home, ignore_errors=True)
            self.home = None


class DockerExec:
    mode = "docker"

    def __init__(self, workspace: Path, image: str, lifetime_s: float):
        self.workspace = workspace
        self.image = image
        self.lifetime_s = int(lifetime_s) + 1
        self.name = f"cdb-agent-{uuid.uuid4().hex[:12]}"
        self.started = False

    def run_argv(self) -> list[str]:
        return ["docker", "run", "-d", "--rm", "--init", "--name", self.name, "--label", "cdbench=loop-agent",
                "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,exec,nosuid,size=512m",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256",
                "--memory", "1g", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
                "-e", "PYTHONDONTWRITEBYTECODE=1", "-v", f"{self.workspace}:{CONTAINER_ROOT}:rw",
                "-w", CONTAINER_ROOT, self.image, "sleep", str(self.lifetime_s)]

    def describe(self) -> dict:
        return {"exec": "docker", "image": self.image, "container": self.name, "run": shlex.join(self.run_argv())}

    def start(self) -> None:
        if shutil.which("docker") is None:
            raise HarnessError("loop exec=docker: docker is not installed (or use exec = \"local\")")
        try:
            present = subprocess.run(["docker", "image", "inspect", self.image], capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HarnessError(f"loop exec=docker: docker unavailable: {exc}") from exc
        if present.returncode != 0:
            raise HarnessError(f"loop exec=docker: image {self.image} not found (build it with `cdb grader build`)")
        try:
            proc = subprocess.run(self.run_argv(), capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.started = True     # it may exist anyway: close() kills it
            raise HarnessError(f"loop exec=docker: could not start the agent container: {exc}") from exc
        if proc.returncode != 0:
            raise HarnessError(f"loop exec=docker: could not start the agent container: {proc.stderr.strip()[-500:]}")
        self.started = True

    def run(self, command: str, timeout_s: float, capture_bytes: int) -> CommandOutcome:
        # `timeout` kills the command's process group inside the container; the host-side limit is a backstop
        # for a stuck docker client.
        argv = ["docker", "exec", "-w", CONTAINER_ROOT, self.name, "timeout", "-k", "2", f"{timeout_s:.3f}",
                "bash", "-c", command]
        outcome = run_command(argv, cwd=None, env=None, timeout_s=timeout_s + 15, capture_bytes=capture_bytes)
        if outcome.exit_code in (124, 137) and outcome.elapsed_s >= timeout_s - 0.05:
            outcome.timed_out, outcome.exit_code = True, None
        return outcome

    def close(self) -> None:
        if not self.started:
            return
        try:
            subprocess.run(["docker", "kill", self.name], capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            pass
        # --rm removes it once it has stopped; wait (briefly) so "gone afterwards" is true when run() returns.
        end = time.monotonic() + 15
        while time.monotonic() < end:
            try:
                alive = subprocess.run(["docker", "container", "inspect", self.name], capture_output=True,
                                       timeout=30).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                break
            if not alive:
                break
            time.sleep(0.2)
        self.started = False


# ---------------------------------------------------------------------- tools

class ToolArgError(Exception):
    pass


class PathEscape(Exception):
    pass


@dataclass
class ToolOutcome:
    observation: str
    call: ToolCall
    done: bool = False
    summary: str = ""


# Options that take a separate value, per read command (cat has none).
VALUE_OPTIONS = {"cat": set(), "head": {"-n", "-c", "--lines", "--bytes"}, "tail": {"-n", "-c", "--lines", "--bytes"},
                 "sed": {"-e", "--expression", "-f", "--file"}}


def _read_args(name: str, words: list[str]) -> list[str]:
    args: list[str] = []
    script_option = quiet = False
    i = 0
    while i < len(words):
        word = words[i]
        if word in VALUE_OPTIONS[name]:
            script_option = script_option or name == "sed"
            i += 2
            continue
        if name == "sed" and word in ("-n", "--quiet", "--silent"):
            quiet = True
        elif not word.startswith("-"):
            args.append(word)
        i += 1
    if name == "sed":
        if not quiet:          # only `sed -n ...p FILE` is a read; other sed scripts are edits or filters
            return []
        if not script_option:  # the first operand is the script
            args = args[1:]
    return args


def shell_read_paths(command: str) -> list[str]:
    """Files named as inputs of cat/head/tail/sed -n in a shell command. Best effort: no cd tracking, globs
    and variables skipped."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []
    out: list[str] = []
    segment: list[str] = []
    for token in tokens + [";"]:
        if token and set(token) <= set(";&|()<>"):
            name = PurePosixPath(segment[0]).name if segment else ""
            if name in VALUE_OPTIONS:
                out += [a for a in _read_args(name, segment[1:]) if not any(c in a for c in "*?[$`~")]
            segment = []
        else:
            segment.append(token)
    return out


class Toolbox:
    def __init__(self, workspace: Path, executor, settings: LoopSettings):
        self.ws = Path(os.path.abspath(workspace))
        self.ws_real = Path(os.path.realpath(workspace))
        self.executor = executor
        self.s = settings
        self.docker = executor.mode == "docker"
        self.root_shown = CONTAINER_ROOT if self.docker else str(self.ws)

    # ---- paths

    def resolve(self, raw: str) -> Path:
        """Host path for a model-supplied path; PathEscape if it leaves the workspace (symlinks included)."""
        if "\x00" in raw:
            raise PathEscape("path contains a NUL byte")
        text = raw.strip()
        if self.docker and (text == CONTAINER_ROOT or text.startswith(CONTAINER_ROOT + "/")):
            text = text[len(CONTAINER_ROOT):].lstrip("/") or "."
        path = Path(text)
        if not path.is_absolute():
            path = self.ws / path
        lexical = Path(os.path.normpath(path))
        for base, candidate in ((self.ws, lexical), (self.ws_real, Path(os.path.realpath(lexical)))):
            try:
                candidate.relative_to(base)
            except ValueError:
                raise PathEscape(f"{raw!r} is outside the repository ({self.root_shown})") from None
        return lexical

    def shown(self, path: Path) -> str:
        rel = os.path.relpath(path, self.ws)
        return "." if rel == "." else rel

    def to_host_command(self, command: str) -> str:
        if not self.docker:
            return command
        return re.sub(r"(?<![\w./-])/work(?=/|$|[\s'\";|&)<>])", lambda _: str(self.ws), command)

    # ---- dispatch

    def call(self, name: str, raw_args, call_id: str, deadline: float) -> ToolOutcome:
        if name not in TOOL_NAMES:
            return ToolOutcome(f"error: unknown tool {name!r}; the tools are {', '.join(sorted(TOOL_NAMES))}",
                               ToolCall(f"unknown:{str(name)[:40]}", {}, call_id))
        try:
            args = self.parse_args(raw_args)
            return getattr(self, f"_tool_{name}")(args, call_id, deadline)
        except ToolArgError as exc:
            return ToolOutcome(f"error: {name}: {exc}", ToolCall(f"invalid:{name}", {}, call_id))
        except PathEscape as exc:
            raw_path = args.get("path") if isinstance(args, dict) else None
            return ToolOutcome(f"error: {name}: {exc}; paths must stay inside the repository",
                               ToolCall(f"refused:{name}", {"path": str(raw_path)[:300]}, call_id))

    @staticmethod
    def parse_args(raw) -> dict:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return {}
        value = raw
        for _ in range(2):          # some models double-encode: "\"{\\\"command\\\": ...}\""
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError as exc:
                    raise ToolArgError(f"arguments are not valid JSON ({exc.msg} at character {exc.pos}); "
                                       "send a JSON object, e.g. {\"path\": \"main.py\"}") from None
        if not isinstance(value, dict):
            raise ToolArgError("arguments must be a JSON object")
        return value

    @staticmethod
    def _str(args: dict, key: str, *, allow_empty: bool = True) -> str:
        if key not in args:
            raise ToolArgError(f"missing argument {key!r}")
        value = args[key]
        if not isinstance(value, str):
            raise ToolArgError(f"argument {key!r} must be a string, got {type(value).__name__}")
        if not allow_empty and not value.strip():
            raise ToolArgError(f"argument {key!r} is empty")
        return value

    # ---- the tools

    def _tool_bash(self, args: dict, call_id: str, deadline: float) -> ToolOutcome:
        command = self._str(args, "command", allow_empty=False)
        call = ToolCall("Bash", {"command": self.to_host_command(command)}, call_id)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ToolOutcome("error: not run: the session's time is up", call)
        limit = min(self.s.command_timeout_s, remaining)
        outcome = self.executor.run(command, limit, capture_bytes=max(self.s.observation_chars, 4096) * 2)
        call.reads = self._bash_reads(command)
        if outcome.timed_out:
            head = f"timed out after {limit:g}s; the command was killed"
        else:
            head = f"exit code: {outcome.exit_code}"
        return ToolOutcome(f"{head}\n{outcome.output}" if outcome.output else head, call)

    def _bash_reads(self, command: str) -> list[str]:
        out = []
        for raw in shell_read_paths(command):
            try:
                path = self.resolve(raw)
            except PathEscape:
                continue
            if path.is_file():
                out.append(str(path))
        return out

    def _tool_read_file(self, args: dict, call_id: str, deadline: float) -> ToolOutcome:
        raw = self._str(args, "path", allow_empty=False)
        path = self.resolve(raw)
        call = ToolCall("Read", {"file_path": str(path)}, call_id)
        if path.is_dir():
            return ToolOutcome(f"error: {self.shown(path)} is a directory; use bash (ls) to list it", call)
        if not path.is_file():
            return ToolOutcome(f"error: {self.shown(path)} does not exist", call)
        try:
            text = path.read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            return ToolOutcome(f"error: cannot read {self.shown(path)}: {exc.strerror or exc}", call)
        return ToolOutcome(text if text else "(empty file)", call)

    def _tool_write_file(self, args: dict, call_id: str, deadline: float) -> ToolOutcome:
        raw = self._str(args, "path", allow_empty=False)
        content = self._str(args, "content")
        path = self.resolve(raw)
        call = ToolCall("Write", {"file_path": str(path)}, call_id)
        if path == self.ws or path.is_dir():
            return ToolOutcome(f"error: {self.shown(path)} is a directory", call)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Re-check after creating parents: a directory component could be a symlink created meanwhile.
            self.resolve(str(path))
            path.write_text(content, encoding="utf-8")
        except PathEscape:
            raise
        except OSError as exc:
            return ToolOutcome(f"error: cannot write {self.shown(path)}: {exc.strerror or exc}", call)
        return ToolOutcome(f"wrote {len(content.encode('utf-8'))} bytes to {self.shown(path)}", call)

    def _tool_replace_in_file(self, args: dict, call_id: str, deadline: float) -> ToolOutcome:
        raw = self._str(args, "path", allow_empty=False)
        old = self._str(args, "old")
        new = self._str(args, "new")
        if not old:
            raise ToolArgError("argument 'old' is empty; use write_file to create or overwrite a file")
        path = self.resolve(raw)
        call = ToolCall("Edit", {"file_path": str(path)}, call_id)
        if not path.is_file():
            return ToolOutcome(f"error: {self.shown(path)} does not exist", call)
        try:
            text = path.read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            return ToolOutcome(f"error: cannot read {self.shown(path)}: {exc.strerror or exc}", call)
        count = text.count(old)
        if count == 0:
            return ToolOutcome(f"error: `old` was not found in {self.shown(path)} (it must match exactly, "
                               "including whitespace); read the file again", call)
        if count > 1:
            return ToolOutcome(f"error: `old` appears {count} times in {self.shown(path)}; include more "
                               "surrounding text so it matches exactly once", call)
        try:
            path.write_text(text.replace(old, new, 1), encoding="utf-8")
        except OSError as exc:
            return ToolOutcome(f"error: cannot write {self.shown(path)}: {exc.strerror or exc}", call)
        return ToolOutcome(f"replaced 1 occurrence in {self.shown(path)}", call)

    def _tool_done(self, args: dict, call_id: str, deadline: float) -> ToolOutcome:
        summary = args.get("summary", "")
        summary = summary if isinstance(summary, str) else json.dumps(summary)
        return ToolOutcome("ok", ToolCall("done", {"summary": summary[:500]}, call_id), done=True,
                           summary=summary)


# ---------------------------------------------------------------------- the adapter

class _Transcript:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(path, "w", encoding="utf-8")
        self.start = time.monotonic()
        self.lock = threading.Lock()

    def write(self, event: dict) -> None:
        event = {"t": round(time.monotonic() - self.start, 3), **event}
        with self.lock:
            if not self.handle.closed:
                self.handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
                self.handle.flush()

    def close(self) -> None:
        with self.lock:
            self.handle.close()


@dataclass
class _Call:
    id: str
    name: str
    arguments: object


def _tool_calls_of(message: dict, step: int) -> list[_Call]:
    calls = []
    seen: set[str] = set()
    raw_calls = message.get("tool_calls")
    if not raw_calls and isinstance(message.get("function_call"), dict):   # legacy single function_call
        raw_calls = [{"function": message["function_call"]}]
    if not isinstance(raw_calls, list):
        raw_calls = []
    for i, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = fn.get("name") if isinstance(fn.get("name"), str) else str(fn.get("name"))
        call_id = item.get("id") if isinstance(item.get("id"), str) and item.get("id") else ""
        if not call_id or call_id in seen:      # missing or repeated ids: the tool replies must be unambiguous
            call_id = f"call_{step}_{i}"
        seen.add(call_id)
        calls.append(_Call(call_id, name, fn.get("arguments")))
    return calls


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):       # content parts
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


class LoopAdapter:
    def __init__(self, config: AgentConfig, prices: dict | None = None):
        if not config.model:
            raise ValueError(f"agent {config.id}: the loop adapter needs a model")
        self.config = config
        self.prices = prices or {}
        self.settings = LoopSettings.from_options(config.options)

    def harness_version(self) -> str:
        s = self.settings
        where = f"exec=docker image={s.image}" if s.exec == "docker" else "exec=local"
        return f"cdbench-loop {LOOP_VERSION} (cdbench {__version__}; {where})"

    def fingerprint(self) -> str:
        s = self.settings
        return sha256_text(canonical_json({
            "loop": LOOP_VERSION, "system": SYSTEM_PROMPT, "nudge": NUDGE, "tools": TOOLS, "exec": s.exec,
            "image": s.image if s.exec == "docker" else None, "base_url": s.base_url, "temperature": s.temperature,
            "extra_body": s.extra_body, "observation_chars": s.observation_chars,
            "command_timeout_s": s.command_timeout_s}))

    def run(self, workspace: Path, prompt: str, caps: Caps, log_dir: Path, seed: int) -> AgentResult:
        s, cfg = self.settings, self.config
        workspace = Path(os.path.abspath(workspace))
        api_key = ""
        if s.api_key_env:
            api_key = os.environ.get(s.api_key_env, "")
            if not api_key:
                raise HarnessError(f"agent {cfg.id}: environment variable {s.api_key_env} is not set")
        start = time.monotonic()
        deadline = start + caps.timeout_s
        limit = min(s.max_steps, caps.max_turns)
        transcript = _Transcript(Path(log_dir) / "transcript.jsonl")
        res = AgentResult(harness_version=self.harness_version(), ambient_fingerprint=self.fingerprint())
        executor = (DockerExec(workspace, s.image, caps.timeout_s + 120) if s.exec == "docker"
                    else LocalExec(workspace))
        client = ChatClient(s, api_key, transcript.write)
        failure: str | None = None
        try:
            executor.start()
            toolbox = Toolbox(workspace, executor, s)
            transcript.write({"type": "start", "loop_version": LOOP_VERSION, "agent": cfg.id, "model": cfg.model,
                              "base_url": s.base_url, "temperature": s.temperature, "seed": seed,
                              "max_requests": limit, "timeout_s": caps.timeout_s, **executor.describe(),
                              "system": SYSTEM_PROMPT.format(root=toolbox.root_shown),
                              "prompt_sha256": sha256_text(prompt), "tools": sorted(TOOL_NAMES)})
            self._loop(res, toolbox, client, transcript, prompt, caps, seed, limit, deadline)
        except _Deadline:
            res.status, res.status_detail = "timeout", f"wall-clock timeout after {caps.timeout_s}s"
        except HarnessError as exc:
            failure = str(exc)
            raise
        except Aborted:
            failure = "aborted by the harness"
            raise
        finally:
            executor.close()
            res.wall_s = round(time.monotonic() - start, 3)
            if client.retries:
                res.status_detail = (res.status_detail + f" [{client.retries} retried requests]").strip()
            transcript.write({"type": "result", "status": None if failure else res.status,
                              "detail": failure or res.status_detail, "turns": res.turns,
                              "input_tokens": res.input_tokens, "cache_read_tokens": res.cache_read_tokens,
                              "output_tokens": res.output_tokens, "cost_usd": res.cost_usd,
                              "tool_calls": len(res.tool_calls), "wall_s": res.wall_s})
            transcript.close()
        return res

    def _loop(self, res: AgentResult, toolbox: Toolbox, client: ChatClient, transcript: _Transcript, prompt: str,
              caps: Caps, seed: int, limit: int, deadline: float) -> None:
        s, cfg = self.settings, self.config
        messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT.format(root=toolbox.root_shown)},
                                {"role": "user", "content": prompt}]
        no_tool_streak = 0
        while True:
            if ABORT.is_set():
                raise Aborted()
            if time.monotonic() >= deadline:
                raise _Deadline()
            if caps.max_cost_usd is not None and res.cost_usd is not None and res.cost_usd > caps.max_cost_usd:
                res.status = "budget"
                res.status_detail = f"cost cap ${caps.max_cost_usd:g} exceeded (${res.cost_usd:.4f})"
                return
            if res.turns >= limit:
                which = "max_steps" if s.max_steps <= caps.max_turns else "caps.max_turns"
                res.status, res.status_detail = "budget", f"{which} reached ({limit} requests)"
                return
            body = {"model": cfg.model, "messages": messages, "tools": TOOLS, "temperature": s.temperature,
                    "seed": seed, **s.extra_body}
            if cfg.effort:
                body["reasoning_effort"] = cfg.effort
            transcript.write({"type": "request", "step": res.turns + 1, "messages": len(messages),
                              "chars": sum(len(m.get("content") or "") for m in messages),
                              "last_role": messages[-1]["role"]})
            try:
                data = client.complete(body, deadline)
            except ApiError as exc:
                transcript.write({"type": "error", "kind": exc.kind, "status": exc.status, "message": str(exc)})
                if exc.kind == "context_length":
                    res.status, res.status_detail = "budget", f"context length exceeded: {exc}"[:500]
                elif exc.kind == "no_tools":
                    res.status = "agent_error"
                    res.status_detail = f"endpoint does not support tool calling: {exc}"[:500]
                elif exc.kind == "bad_request":
                    res.status, res.status_detail = "agent_error", f"request rejected: {exc}"[:500]
                else:
                    raise HarnessError(f"loop agent {cfg.id}: {exc}") from exc
                return
            res.turns += 1
            self._account(res, data)
            choice = data["choices"][0]
            message = choice["message"]
            transcript.write({"type": "response", "step": res.turns, "model": data.get("model"),
                              "finish_reason": choice.get("finish_reason"), "usage": data.get("usage"),
                              "message": message})
            calls = _tool_calls_of(message, res.turns)
            assistant = {"role": "assistant", "content": _text_of(message.get("content"))}
            if calls:
                assistant["tool_calls"] = [
                    {"id": c.id, "type": "function", "function": {
                        "name": c.name, "arguments": c.arguments if isinstance(c.arguments, str)
                        else json.dumps(c.arguments if c.arguments is not None else {})}} for c in calls]
            messages.append(assistant)

            if not calls:
                no_tool_streak += 1
                if no_tool_streak >= 2:
                    if res.tool_calls:
                        res.status, res.status_detail = "completed", "stopped: two replies in a row without a tool call"
                    else:
                        res.status = "agent_error"
                        res.status_detail = ("the model never called a tool (two plain replies); the endpoint "
                                             "may ignore tool definitions for this model")
                    return
                transcript.write({"type": "nudge", "step": res.turns, "content": NUDGE})
                messages.append({"role": "user", "content": NUDGE})
                continue
            no_tool_streak = 0
            for call in calls:
                outcome = toolbox.call(call.name, call.arguments, call.id, deadline)
                res.tool_calls.append(outcome.call)
                observation = clip(outcome.observation, s.observation_chars)
                transcript.write({"type": "tool_use", "step": res.turns, "id": call.id, "name": call.name,
                                  "recorded_as": outcome.call.name, "input": outcome.call.input,
                                  "reads": outcome.call.reads})
                transcript.write({"type": "observation", "step": res.turns, "id": call.id,
                                  "content": observation})
                messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name,
                                 "content": observation})
                if outcome.done:
                    res.status, res.status_detail = "completed", f"done: {outcome.summary}"[:500].rstrip()
                    return

    def _account(self, res: AgentResult, data: dict) -> None:
        if isinstance(data.get("model"), str):
            res.model_reported = data["model"]
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}

        def num(value) -> int:
            try:
                return max(int(value or 0), 0)
            except (TypeError, ValueError):
                return 0

        prompt = num(usage.get("prompt_tokens"))
        details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cached = min(num(details.get("cached_tokens")), prompt)
        res.input_tokens += prompt - cached
        res.cache_read_tokens += cached
        res.output_tokens += num(usage.get("completion_tokens"))
        cost = compute_cost(self.config.model, res.input_tokens, res.cache_read_tokens, 0, res.output_tokens,
                            self.prices)
        if cost is not None:
            res.cost_usd, res.cost_source = cost, "computed"
