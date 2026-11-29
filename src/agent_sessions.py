"""Long-running CLI sessions for the room's coding agents.

Each class wraps one official CLI process and reports events to `on_event(kind, text)`:
  ready    the CLI is up
  message  an agent message (Codex may send several per turn)
  text     Claude's text between tool calls (its last one repeats as the result)
  step     a one-line summary of a tool call ("ran `npm test` (exit 0)")
  result   Claude's final reply for a turn
  meta     dict: model and CLI details, once the session is up
  usage    dict: tokens used, {"input", "output"} plus "add": True when they are per turn
           (Claude, with "cost_usd") or totals for the session (Codex, with "context"/"window")
  limits   dict: the subscription's rate-limit windows, as the CLI reports them
  idle     Codex finished a turn
  error    the turn failed
`deliver(text)` sends a message in, `interrupt()` stops the current turn, `close()` ends it.
"""

import json
import os
import re
import signal
import subprocess
import threading
import uuid


def short(value, limit=160):
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def claude_step(name, args):
    """One line for a Claude Code tool call, like the CLI's activity list."""
    args = args or {}
    for key in ("file_path", "path", "pattern", "command", "url", "query"):
        if args.get(key):
            return f"{name} {short(args[key])}"
    if name.startswith("mcp__"):
        return "used " + name.removeprefix("mcp__").replace("__", ".")
    return name


def claude_limits(info):
    """Claude Code's rate_limit_event, as a list of windows like Codex's. The per-window usage
    is in unifiedWindows ({"five_hour": {"utilization": 0.56, "resetsAt", "status"}, ...})."""
    names = {"five_hour": "5 h window", "seven_day": "7 d window"}
    windows = info.get("unifiedWindows") or {
        info.get("rateLimitType") or "limit": {k: info.get(k) for k in ("utilization", "resetsAt", "status")}}
    out = []
    for key, w in windows.items():
        used = (w or {}).get("utilization")
        out.append({"name": names.get(key, str(key).replace("_", " ")),
                    "used_percent": round(used * 100) if isinstance(used, (int, float)) else None,
                    "status": w.get("status"), "resets_at": w.get("resetsAt")})
    return out


def codex_limits(snapshot):
    windows = []
    for key in ("primary", "secondary"):
        w = snapshot.get(key) or {}
        if w.get("usedPercent") is None:
            continue
        mins = w.get("windowDurationMins")
        name = (f"{mins // 60} h" if mins and mins < 1440 else f"{mins // 1440} d" if mins else key)
        windows.append({"name": name + " window", "used_percent": round(w["usedPercent"]),
                        "resets_at": w.get("resetsAt")})
    return windows


def codex_step(item):
    """One line for a finished Codex item, or None for items that aren't actions."""
    kind = item.get("type")
    if kind == "commandExecution":
        command = item.get("command")
        command = " ".join(command) if isinstance(command, list) else str(command)
        # show `git status`, not the shell wrapper Codex runs it in
        inner = re.search(r"""(?:powershell|pwsh|bash|sh|cmd)(?:\.exe)?"?\s+(?:-Command|-lc|-c|/c)\s+(['"]?)(.*)\1\s*$""",
                          command, re.I | re.S)
        command = inner.group(2) if inner else command
        code = item.get("exitCode")
        return f"ran `{short(command, 140)}`" + (f" (exit {code})" if code is not None else "")
    if kind == "fileChange":
        paths = [c.get("path", "?") for c in item.get("changes") or []]
        return "edited " + short(", ".join(paths) or "files")
    if kind == "mcpToolCall":
        return f"used {item.get('server')}.{item.get('tool')}"
    if kind == "webSearch":
        return "searched " + short(item.get("query") or "the web")
    return None


class Session:
    def __init__(self, command, cwd, env, log_path, on_event, on_exit):
        self.process_cwd = str(cwd)
        self.on_event, self.on_exit = on_event, on_exit
        self.write_lock = threading.Lock()
        self.closing = threading.Event()
        with log_path.open("ab") as stderr:
            self.process = subprocess.Popen(
                command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=stderr, text=True, encoding="utf-8", errors="replace", bufsize=1,
                start_new_session=(os.name != "nt"),
            )

    def start(self):
        threading.Thread(target=self._read, daemon=True).start()

    def write(self, packet):
        with self.write_lock:
            if self.closing.is_set():
                raise BrokenPipeError("session is closing")
            self.process.stdin.write(json.dumps(packet, ensure_ascii=False) + "\n")
            self.process.stdin.flush()

    def _read(self):
        detail = None
        try:
            for line in self.process.stdout:
                try:
                    packet = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not self.closing.is_set() and isinstance(packet, dict):
                    self.handle(packet)
        except (OSError, ValueError, KeyError) as e:
            detail = str(e)
        finally:
            self.close()
            self.process.stdout.close()
            self.on_exit(detail or f"CLI exited ({self.process.returncode})")

    def close(self):
        with self.write_lock:
            if self.closing.is_set():
                return
            self.closing.set()
            try:
                self.process.stdin.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                try:
                    subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            else:
                try:
                    os.killpg(self.process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    self.process.kill()
                else:
                    try:
                        os.killpg(self.process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                self.process.wait()


class ClaudeSession(Session):
    interrupted = False

    def interrupt(self):
        self.interrupted = True
        self.write({"type": "control_request", "request_id": uuid.uuid4().hex,
                    "request": {"subtype": "interrupt"}})

    def deliver(self, text, priority=False):
        packet = {"type": "user", "message": {"role": "user", "content": text},
                  "parent_tool_use_id": None}
        if priority:
            packet["priority"] = "next"
        self.write(packet)

    def handle(self, packet):
        if packet.get("type") == "system" and packet.get("subtype") == "init":
            self.on_event("meta", {"model": packet.get("model"),
                                   "version": packet.get("claude_code_version")})
            self.on_event("ready", "")
        if packet.get("type") == "rate_limit_event" and packet.get("rate_limit_info"):
            self.on_event("limits", claude_limits(packet["rate_limit_info"]))
        if packet.get("type") == "assistant" and not packet.get("parent_tool_use_id"):
            for block in (packet.get("message") or {}).get("content") or []:
                if block.get("type") == "text" and block.get("text", "").strip():
                    self.on_event("text", block["text"])
                elif block.get("type") == "tool_use":
                    self.on_event("step", claude_step(block.get("name", "tool"), block.get("input")))
        if packet.get("type") != "result":
            return
        usage = packet.get("usage") or {}
        self.on_event("usage", {
            "add": True, "output": usage.get("output_tokens", 0),
            "input": sum(usage.get(k, 0) or 0 for k in (
                "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
            "cost_usd": packet.get("total_cost_usd") or 0,
        })
        if self.interrupted:
            self.interrupted = False
            self.on_event("idle", "")
        elif packet.get("is_error") or packet.get("subtype") != "success":
            errors = packet.get("errors") or []
            detail = packet.get("result") or "; ".join(map(str, errors)) or packet.get("subtype")
            self.on_event("error", str(detail))
        else:
            self.on_event("result", packet.get("result", ""))


class CodexSession(Session):
    def __init__(self, *args):
        super().__init__(*args)
        self.lock = threading.RLock()
        self.requests = {}
        self.next_id = 0
        self.inbox = []
        self.thread_id = None
        self.turn_id = None
        self.starting_turn = False
        self.last_completed = None

    def start(self):
        self.request("initialize", {"clientInfo": {
            "name": "coding_room", "title": "Coding room", "version": "0.1.0",
        }})
        super().start()

    def request(self, method, params, original=None):
        self.next_id += 1
        self.requests[self.next_id] = (method, original)
        self.write({"id": self.next_id, "method": method, "params": params})

    @staticmethod
    def input(text):
        return [{"type": "text", "text": text}]

    def interrupt(self):
        with self.lock:
            self.inbox.clear()
            if self.thread_id and self.turn_id:
                self.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id})

    def deliver(self, text, priority=False):
        with self.lock:
            if priority and self.turn_id:
                self.request("turn/steer", {
                    "threadId": self.thread_id, "expectedTurnId": self.turn_id,
                    "input": self.input(text),
                }, original=text)
            else:
                self.inbox.append(text)
                self.advance()

    def advance(self):
        if not self.thread_id or self.turn_id or self.starting_turn or not self.inbox:
            return
        text = "\n\n".join(self.inbox)
        self.inbox.clear()
        self.starting_turn = True
        self.request("turn/start", {"threadId": self.thread_id, "input": self.input(text)})

    def handle(self, packet):
        event = None
        with self.lock:
            method = packet.get("method")
            if method and "id" in packet:
                self.write({"id": packet["id"], "error": {
                    "code": -32601, "message": "This coding room does not handle approval requests",
                }})
                return
            if "id" in packet:
                event = self.handle_response(packet)
            elif method == "turn/started":
                self.turn_id = packet["params"]["turn"]["id"]
            elif method == "turn/completed":
                turn = packet["params"]["turn"]
                self.last_completed = turn["id"]
                self.turn_id = None
                if turn.get("status") == "interrupted":
                    event = ("idle", "")
                elif turn.get("status") == "failed":
                    error = turn.get("error") or {}
                    event = ("error", error.get("message", "Turn failed"))
                else:
                    event = ("idle", "")
                self.advance()
            elif method == "thread/tokenUsage/updated":
                usage = packet["params"].get("tokenUsage") or {}
                total, last = usage.get("total") or {}, usage.get("last") or {}
                event = ("usage", {"input": total.get("inputTokens", 0),
                                   "output": total.get("outputTokens", 0),
                                   "context": last.get("totalTokens"),
                                   "window": usage.get("modelContextWindow")})
            elif method == "account/rateLimits/updated":
                event = ("limits", codex_limits(packet["params"].get("rateLimits") or {}))
            elif method == "item/completed":
                item = packet["params"]["item"]
                if item.get("type") == "agentMessage":
                    event = ("message", item.get("text", ""))
                elif codex_step(item):
                    event = ("step", codex_step(item))
        if event:
            self.on_event(*event)

    def handle_response(self, packet):
        request = self.requests.pop(packet["id"], None)
        if not request:
            return None
        method, original = request
        error = packet.get("error")
        if error:
            if method == "turn/interrupt":
                return None  # the turn had already ended
            if method == "turn/steer":
                # A turn can end between reading its ID and submitting the message.
                self.inbox.insert(0, original)
                self.advance()
                return None
            if method == "turn/start":
                self.starting_turn = False
                self.turn_id = None
                self.advance()
            else:
                raise ValueError(error.get("message", str(error)))
            return ("error", error.get("message", str(error)))

        result = packet.get("result", {})
        if method == "initialize":
            self.write({"method": "initialized"})
            self.request("thread/start", {
                "cwd": self.process_cwd, "sandbox": "workspace-write",
                "approvalPolicy": "never", "ephemeral": True,
            })
        elif method == "thread/start":
            self.thread_id = result["thread"]["id"]
            self.on_event("meta", {"model": result.get("model"),
                                   "effort": result.get("reasoningEffort")})
            self.advance()
            return ("ready", "")
        elif method == "turn/start":
            self.starting_turn = False
            turn_id = result["turn"]["id"]
            if turn_id != self.last_completed:
                self.turn_id = turn_id
            self.advance()
        return None
