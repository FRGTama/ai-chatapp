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
  catalog  dict: what the inbox can pick, {"models": [{"id", "name", "efforts"}], "skills":
           [{"name", "description", "path"}]}, once the CLI reports it
  warning  something to tell the user that doesn't end the turn (a setting was refused)
  approval dict: the CLI asks permission like it would in a terminal, {"id", "title", "detail",
           "choices"}; the turn waits until answer(id, choice) ("allow", "allow_session" or
           "deny"). Anything left unanswered is denied on interrupt.
`deliver(text, attachments=(), skill=None)` sends a message in (attachments: dicts with "path",
"name", "mime" and "rel", the path relative to the worktree; skill: a catalog skill to use),
`configure(model, effort)` changes the model and reasoning effort (None = the CLI's default),
`set_permission(mode)` picks one of the class's PERMISSIONS (None = the user's own CLI setting),
`interrupt()` stops the current turn, `close()` ends it.

Agents run as the user would run the CLI: their own settings, tools, MCP servers and permission
rules. The room adds only what it needs: the streaming protocol, its room tools (which never ask
permission) and answering permission prompts through the inbox.
"""

import base64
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


# Used until the CLI reports its own lists (Claude's initialize reply, Codex's model/list).
CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"]
# Names as the CLIs reported them (2026-11-29). The ids are Claude Code's aliases, which follow
# the newest version, so only the labels go stale; update them when a new family ships.
CLAUDE_MODELS = [{"id": a, "name": name, "efforts": CLAUDE_EFFORTS}
                 for a, name in (("opus", "Opus 5.5"), ("sonnet", "Sonnet 5.5"),
                                 ("fable", "Fable 5.2"), ("haiku", "Haiku 5.5"))]
CODEX_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"]
CODEX_MODELS = [{"id": m, "name": name, "efforts": CODEX_EFFORTS}
                for m, name in (("gpt-6.2-sol", "GPT-6.2-Sol"), ("gpt-6.2-astra", "GPT-6.2-Astra"),
                                ("gpt-6.1-terra", "GPT-6.1 Terra"))]

# Permission modes the inbox offers; None (not listed) keeps the user's own CLI setting.
# Claude Code's --permission-mode values, switched live with set_permission_mode.
CLAUDE_PERMISSIONS = [
    {"id": "default", "name": "Ask", "description": "Asks before edits and commands"},
    {"id": "acceptEdits", "name": "Accept edits", "description": "Edits files without asking; asks for commands"},
    {"id": "plan", "name": "Plan", "description": "Reads and plans only; changes nothing"},
    {"id": "auto", "name": "Auto", "description": "A safety check approves routine actions; asks for risky ones"},
    {"id": "dontAsk", "name": "Don't ask (deny)",
     "description": "Never asks; silently denies anything your settings don't pre-allow"},
    {"id": "bypassPermissions", "name": "Bypass permissions",
     "description": "Never asks and allows everything"},
]
# Codex presets, sent as turn/start overrides (approval policy, sandbox, approvals reviewer).
CODEX_PRESETS = {
    "read-only": {"approvalPolicy": "on-request", "sandboxPolicy": {"type": "readOnly"}},
    "auto": {"approvalPolicy": "on-request", "sandboxPolicy": {"type": "workspaceWrite"}},
    "auto-review": {"approvalPolicy": "on-request", "sandboxPolicy": {"type": "workspaceWrite"},
                    "approvalsReviewer": "auto_review"},
    "full-access": {"approvalPolicy": "never", "sandboxPolicy": {"type": "dangerFullAccess"}},
}
CODEX_PERMISSIONS = [
    {"id": "read-only", "name": "Read only", "description": "Reads files; asks before any change"},
    {"id": "auto", "name": "Auto", "description": "Works in its worktree; asks to go outside it"},
    {"id": "auto-review", "name": "Auto-review",
     "description": "Like Auto, but a reviewer agent answers the prompts instead of you"},
    {"id": "full-access", "name": "Full access", "description": "No sandbox and never asks"},
]


def is_image(attachment):
    return (attachment.get("mime") or "").startswith("image/")


def attachment_note(attachments):
    """The line that tells an agent where the user's files were saved in its worktree."""
    if not attachments:
        return ""
    files = ", ".join(f"`{a['rel']}`" for a in attachments)
    return f"\n\n[Attached by the user, saved in your worktree: {files}]"


ROOM_TOOL_PREFIX = "mcp__room__"  # the room's own tools are pre-approved
CHOICES = ["allow", "allow_session", "deny"]


def skill_note(skill, how):
    return f"[The user picked the skill `{skill['name']}` for this message: {how}]\n\n" if skill else ""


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
        self.approvals = {}  # approval id -> respond(choice), while the CLI waits for the user
        self.approvals_lock = threading.Lock()
        with log_path.open("ab") as stderr:
            self.process = subprocess.Popen(
                command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=stderr, text=True, encoding="utf-8", errors="replace", bufsize=1,
                start_new_session=(os.name != "nt"),
            )

    def start(self):
        threading.Thread(target=self._read, daemon=True).start()

    # ---- permission prompts, answered by the user in the inbox

    def ask(self, title, detail, respond, choices=CHOICES):
        key = uuid.uuid4().hex[:12]
        with self.approvals_lock:
            self.approvals[key] = respond
        self.on_event("approval", {"id": key, "title": title, "detail": detail, "choices": list(choices)})

    def answer(self, key, choice):
        with self.approvals_lock:
            respond = self.approvals.pop(key, None)
        if not respond:
            raise KeyError("that request is no longer waiting")
        respond(choice if choice in CHOICES else "deny")

    def deny_pending(self):
        with self.approvals_lock:
            pending, self.approvals = list(self.approvals.values()), {}
        for respond in pending:
            try:
                respond("deny")
            except OSError:
                pass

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

    def __init__(self, *args):
        super().__init__(*args)
        self.controls = {}  # request_id -> what it asked for, to read its control_response
        self.base_permission = None  # the mode the user's own settings started it in

    def start(self):
        super().start()
        self.control({"subtype": "initialize"}, "initialize")  # lists models and slash commands

    def set_permission(self, mode):
        """Live, from the next tool call. None goes back to the mode the session started in."""
        mode = mode or self.base_permission or "default"
        self.control({"subtype": "set_permission_mode", "mode": mode}, f"the permission mode to {mode}")

    def control(self, request, what):
        request_id = uuid.uuid4().hex
        self.controls[request_id] = what
        self.write({"type": "control_request", "request_id": request_id, "request": request})

    def interrupt(self):
        self.interrupted = True
        self.deny_pending()
        self.control({"subtype": "interrupt"}, "interrupt")

    def reply(self, request_id, response=None, error=None):
        body = ({"subtype": "error", "request_id": request_id, "error": error} if error else
                {"subtype": "success", "request_id": request_id, "response": response or {}})
        self.write({"type": "control_response", "response": body})

    def handle_request(self, packet):
        """The CLI asking its host (us) something: tool permission prompts, like the terminal's."""
        request_id, request = packet.get("request_id"), packet.get("request") or {}
        if request.get("subtype") != "can_use_tool":
            self.reply(request_id, error="The team room doesn't handle this request.")
            return
        tool, args = request.get("tool_name", "tool"), request.get("input") or {}
        suggestions = request.get("permission_suggestions") or []
        if tool.startswith(ROOM_TOOL_PREFIX):
            self.reply(request_id, {"behavior": "allow", "updatedInput": args})
            return

        def respond(choice):
            if choice == "deny":
                self.reply(request_id, {"behavior": "deny", "message": "The user denied this."})
            else:
                allowed = {"behavior": "allow", "updatedInput": args}
                if choice == "allow_session" and suggestions:
                    allowed["updatedPermissions"] = suggestions
                self.reply(request_id, allowed)

        target = next((args[k] for k in ("command", "file_path", "path", "url", "pattern", "query")
                       if args.get(k)), None)
        name = tool.removeprefix("mcp__").replace("__", ".")
        title = f"use {name}" + (f" `{short(target, 300)}`" if target else "")
        detail = args.get("description") or ("" if target or not args
                                             else short(json.dumps(args, ensure_ascii=False), 600))
        self.ask(title, str(detail), respond, CHOICES if suggestions else ["allow", "deny"])

    def configure(self, model=None, effort=None):
        """Both apply from the next turn, without restarting the session."""
        self.control({"subtype": "set_model", "model": model or "default"}, f"the model to {model or 'default'}")
        self.control({"subtype": "apply_flag_settings", "settings": {"effortLevel": effort}},
                     f"the effort to {effort or 'default'}")
        self.on_event("meta", {"model": model or "default", "effort": effort or "default"})

    def deliver(self, text, priority=False, attachments=(), skill=None):
        # A skill runs as its slash command, which must start the message (the room sends the
        # brief separately for a new session). The CLI lists skills and built-ins alike.
        text = (f"/{skill['name']} " if skill else "") + text + attachment_note(attachments)
        content = text
        images = [a for a in attachments if is_image(a)]
        if images:
            content = [{"type": "text", "text": text}]
            for a in images:
                with open(a["path"], "rb") as f:
                    data = base64.b64encode(f.read()).decode()
                content.append({"type": "image", "source": {"type": "base64", "media_type": a["mime"],
                                                            "data": data}})
        packet = {"type": "user", "message": {"role": "user", "content": content},
                  "parent_tool_use_id": None}
        if priority:
            packet["priority"] = "next"
        self.write(packet)

    def handle_control(self, packet):
        reply = packet.get("response") or {}
        what = self.controls.pop(reply.get("request_id"), None)
        if reply.get("subtype") == "error":
            if what not in (None, "interrupt", "initialize"):
                error = str(reply.get("error"))
                if "dangerously-skip-permissions" in error:  # a session started before the room allowed it
                    error = "this session was started without it. Click End sessions and try again."
                self.on_event("warning", f"Couldn't set {what}: {error}")
            return
        body = reply.get("response") or {}
        if what and what.startswith("the permission mode") and body.get("mode"):
            self.on_event("meta", {"permission": body["mode"]})
        if what != "initialize":
            return
        if self.base_permission is None:
            self.base_permission = body.get("current_permission_mode")
            self.on_event("meta", {"permission": self.base_permission})
        models = [{"id": m.get("value"), "name": m.get("displayName") or m.get("value"),
                   "description": m.get("description") or "",
                   "efforts": m.get("supportedEffortLevels") or []}
                  for m in body.get("models") or [] if m.get("value") not in (None, "default")]
        skills = [{"name": c.get("name"), "description": c.get("description") or ""}
                  for c in body.get("commands") or [] if c.get("name")]
        self.on_event("catalog", {k: v for k, v in (("models", models), ("skills", skills)) if v})

    def handle(self, packet):
        if packet.get("type") == "control_response":
            self.handle_control(packet)
            return
        if packet.get("type") == "control_request":
            self.handle_request(packet)
            return
        if packet.get("type") == "system" and packet.get("subtype") == "init":
            self.on_event("meta", {"model": packet.get("model"),
                                   "version": packet.get("claude_code_version")})
            self.on_event("ready", "")
        if packet.get("type") == "system" and packet.get("permissionMode"):
            self.on_event("meta", {"permission": packet["permissionMode"]})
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
        self.overrides = {}  # model/effort sent with each turn/start
        self.policy = {}  # permission overrides sent with each turn/start
        self.base_policy = None  # the user's own config, from thread/start
        self.writable_roots = []  # set by the runtime: the repo's .git, so it can commit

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
    def input(text, attachments=(), skill=None):
        items = [{"type": "text", "text": skill_note(skill, "follow it") + text + attachment_note(attachments)}]
        items += [{"type": "localImage", "path": a["path"]} for a in attachments if is_image(a)]
        if skill and skill.get("path"):
            items.append({"type": "skill", "name": skill["name"], "path": skill["path"]})
        return items

    def configure(self, model=None, effort=None):
        """Applies from the next turn. Codex overrides stick, so "default" keeps the last choice
        until the session restarts (the launcher then leaves it out)."""
        with self.lock:
            self.overrides.update({k: v for k, v in (("model", model), ("effort", effort)) if v})
        self.on_event("meta", {"model": self.overrides.get("model"), "effort": self.overrides.get("effort")})

    def set_permission(self, mode):
        """Applies from the next turn. None goes back to the policy the thread started with."""
        with self.lock:
            if mode in CODEX_PRESETS:
                self.policy = {"approvalsReviewer": "user", **CODEX_PRESETS[mode]}
                sandbox = self.policy["sandboxPolicy"]
                if sandbox["type"] == "workspaceWrite" and self.writable_roots:
                    self.policy["sandboxPolicy"] = {**sandbox, "writableRoots": list(self.writable_roots)}
            else:
                self.policy = dict(self.base_policy or {})
        self.on_event("meta", {"permission": mode})

    def interrupt(self):
        self.deny_pending()
        with self.lock:
            self.inbox.clear()
            if self.thread_id and self.turn_id:
                self.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id})

    def deliver(self, text, priority=False, attachments=(), skill=None):
        items = self.input(text, attachments, skill)
        with self.lock:
            if priority and self.turn_id:
                self.request("turn/steer", {
                    "threadId": self.thread_id, "expectedTurnId": self.turn_id, "input": items,
                }, original=items)
            else:
                self.inbox.append(items)
                self.advance()

    def advance(self):
        if not self.thread_id or self.turn_id or self.starting_turn or not self.inbox:
            return
        items = [item for message in self.inbox for item in message]
        self.inbox.clear()
        self.starting_turn = True
        self.request("turn/start", {"threadId": self.thread_id, "input": items, **self.overrides, **self.policy})

    def server_request(self, packet):
        """Codex asking the client: approval prompts go to the user, like in its terminal UI."""
        rid, method, params = packet["id"], packet["method"], packet.get("params") or {}
        send = lambda result: self.write({"id": rid, "result": result})
        modern = {"allow": "accept", "allow_session": "acceptForSession", "deny": "decline"}
        legacy = {"allow": "approved", "allow_session": "approved_for_session", "deny": "denied"}
        if method == "item/commandExecution/requestApproval":
            command = params.get("command") or "a command"
            command = " ".join(command) if isinstance(command, list) else str(command)
            detail = " · ".join(x for x in (params.get("reason"), params.get("cwd") and f"in {params['cwd']}") if x)
            self.ask(f"run `{short(command, 300)}`", detail, lambda c: send({"decision": modern[c]}))
        elif method == "item/fileChange/requestApproval":
            detail = " · ".join(x for x in (params.get("reason"),
                                            params.get("grantRoot") and f"write access to {params['grantRoot']}") if x)
            self.ask("edit files", detail, lambda c: send({"decision": modern[c]}))
        elif method == "execCommandApproval":
            command = " ".join(params.get("command") or []) or "a command"
            self.ask(f"run `{short(command, 300)}`", params.get("reason") or "",
                     lambda c: send({"decision": legacy[c]}))
        elif method == "applyPatchApproval":
            files = ", ".join(params.get("fileChanges") or {}) or "files"
            self.ask(f"edit {short(files, 300)}", params.get("reason") or "",
                     lambda c: send({"decision": legacy[c]}))
        elif method == "item/permissions/requestApproval":
            wanted = params.get("permissions") or {}
            self.ask("get extra permissions", short(json.dumps(wanted, ensure_ascii=False), 600),
                     lambda c: send({"permissions": {} if c == "deny" else wanted,
                                     "scope": "session" if c == "allow_session" else "turn"}))
        elif method == "mcpServer/elicitation/request":
            self.ask(f"answer {params.get('serverName', 'a tool server')}", params.get("message") or "",
                     lambda c: send({"action": "decline"} if c == "deny" else {"action": "accept", "content": {}}),
                     ["allow", "deny"])
        else:
            self.write({"id": rid, "error": {
                "code": -32601, "message": "The team room doesn't handle this request."}})

    def handle(self, packet):
        event = None
        if packet.get("method") and "id" in packet:
            self.server_request(packet)
            return
        with self.lock:
            method = packet.get("method")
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
            if method in ("model/list", "skills/list"):
                return None  # the inbox keeps its fallback lists
            if method == "turn/steer":
                # A turn can end between reading its ID and submitting the message.
                self.inbox.insert(0, original)
                self.advance()
                return None
            if method == "turn/start":
                self.starting_turn = False
                self.turn_id = None
                if self.overrides or self.policy:  # most likely a setting it refused; don't repeat it
                    self.overrides, self.policy = {}, {}
                    self.on_event("warning", "Codex refused the turn, so the model, effort and "
                                             "permissions went back to its defaults.")
                self.advance()
            else:
                raise ValueError(error.get("message", str(error)))
            return ("error", error.get("message", str(error)))

        result = packet.get("result", {})
        if method == "initialize":
            self.write({"method": "initialized"})
            # Sandbox and approval policy come from the user's own Codex config, like in a terminal.
            self.request("thread/start", {"cwd": self.process_cwd})
        elif method == "thread/start":
            self.thread_id = result["thread"]["id"]
            self.base_policy = {k: v for k, v in (("approvalPolicy", result.get("approvalPolicy")),
                                                  ("sandboxPolicy", result.get("sandbox")),
                                                  ("approvalsReviewer", result.get("approvalsReviewer")))
                                if v is not None}
            self.on_event("meta", {"model": result.get("model"),
                                   "effort": result.get("reasoningEffort")})
            self.request("model/list", {})
            self.request("skills/list", {"cwds": [self.process_cwd]})
            self.advance()
            return ("ready", "")
        elif method == "model/list":
            models = [{"id": m.get("model") or m.get("id"), "name": m.get("displayName") or m.get("model"),
                       "description": m.get("description") or "",
                       "efforts": [e.get("reasoningEffort") for e in m.get("supportedReasoningEfforts") or []]
                       or CODEX_EFFORTS}
                      for m in result.get("data") or [] if not m.get("hidden")]
            return ("catalog", {"models": models}) if models else None
        elif method == "skills/list":
            skills = [{"name": k["name"], "path": k["path"],
                       "description": k.get("shortDescription") or k.get("description") or ""}
                      for entry in result.get("data") or [] for k in entry.get("skills") or []
                      if k.get("enabled", True)]
            return ("catalog", {"skills": skills})
        elif method == "turn/start":
            self.starting_turn = False
            turn_id = result["turn"]["id"]
            if turn_id != self.last_completed:
                self.turn_id = turn_id
            self.advance()
        return None
