"""A scripted OpenAI-compatible /chat/completions server for the loop adapter's tests. No model involved.

Each POST takes the next entry of the script (or ``default`` once the script is used up). An entry is
- a message dict (an assistant message): answered with a 200 chat completion, usage from ``usage=``;
- a ``Reply(status, payload, headers, delay_s)``: answered verbatim;
- a callable ``(request_body) -> entry``.
Every request body and its headers are kept in ``requests`` / ``headers`` for assertions.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_USAGE = {"prompt_tokens": 100, "completion_tokens": 10}


@dataclass
class Reply:
    status: int = 200
    payload: object = None
    headers: dict = field(default_factory=dict)
    delay_s: float = 0.0
    usage: dict | None = None


def tool(name: str, _id: str | None = None, _raw: str | None = None, **args) -> dict:
    """An assistant message with one tool call (``_raw`` sends the arguments string verbatim)."""
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": _id or f"call_{name}_{abs(hash((name, json.dumps(args, sort_keys=True)))) % 10**8}",
         "type": "function",
         "function": {"name": name, "arguments": _raw if _raw is not None else json.dumps(args)}}]}


def text(content: str) -> dict:
    return {"role": "assistant", "content": content}


def completion(message: dict, usage: dict | None = None, model: str = "fake-model") -> dict:
    return {"id": "chatcmpl-test", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": message,
                         "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
            "usage": DEFAULT_USAGE if usage is None else usage}


def api_error(status: int, message: str, headers: dict | None = None, code: str | None = None) -> Reply:
    error = {"message": message, "type": "invalid_request_error"}
    if code:
        error["code"] = code
    return Reply(status, {"error": error}, headers or {})


class FakeLLM:
    def __init__(self, script, default=None, usage: dict | None = None):
        self.script = list(script)
        self.default = default
        self.usage = usage
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):   # keep test output clean
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                with owner.lock:
                    owner.requests.append(body)
                    owner.headers.append(dict(self.headers))
                    entry = owner.script.pop(0) if owner.script else owner.default
                if callable(entry):
                    entry = entry(body)
                if entry is None:
                    entry = Reply(500, {"error": {"message": "fake server: script exhausted"}})
                if isinstance(entry, dict):
                    entry = Reply(200, completion(entry, owner.usage))
                if entry.delay_s:
                    time.sleep(entry.delay_s)
                data = json.dumps(entry.payload).encode() if not isinstance(entry.payload, bytes) else entry.payload
                try:
                    self.send_response(entry.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    for key, value in entry.headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def tool_results(self, request_index: int) -> list[str]:
        """Contents of the tool messages a request carried (the observations the model saw)."""
        return [m["content"] for m in self.requests[request_index]["messages"] if m.get("role") == "tool"]
