"""Coding agents for the room: each is a long-running official CLI in its own Git worktree.

The room (groupchat.py) only talks to agents through AgentRuntime:
  deliver(agent, text, channel)  start the agent if needed, then queue a message; each turn
                             handles one message, so every reply belongs to one channel
                             ("room" or "dm" for the user's direct inbox)
  interrupt(agent, channel)  stop its current turn (only if it's for that channel)
  close(agent) / close_all() end the CLI process (the worktree and branch stay)
  info(agent)                session state, branch and worktree for the UI
  authenticate(token)        which agent a room-tool callback comes from

Agents reach the room through the MCP tools in room_mcp.py, which call back over loopback HTTP
with a per-session token. To add an agent kind, write a session class in agent_sessions.py and a
launcher in LAUNCHERS.
"""

import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading

from agent_sessions import ClaudeSession, CodexSession

BRIDGE = Path(__file__).with_name("room_mcp.py").resolve()
KEYS = ["ROOM_CALLBACK", "ROOM_TOKEN"]
TOOLS = ("send_message", "read_messages")


def claude_launcher(exe, run_dir, agent):
    conf = run_dir / f"{agent}-mcp.json"
    conf.write_text(json.dumps({"mcpServers": {"room": {
        "command": sys.executable, "args": [str(BRIDGE)],
        "env": {key: "${" + key + "}" for key in KEYS},
    }}}), encoding="utf-8")
    return ClaudeSession, [
        exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--restricted", "--permission-mode", "acceptEdits", "--permission-prompts", "none",
        "--tools", "Read,Glob,Grep,Edit,Write", "--strict-mcp-config", "--mcp-config", str(conf),
        "--allowedTools", ",".join(f"mcp__room__{tool}" for tool in TOOLS),
        "--no-session-persistence",
    ]


def codex_launcher(exe, run_dir, agent):
    command = [exe, "app-server"]
    settings = {"command": sys.executable, "args": [str(BRIDGE)], "env_vars": KEYS, "required": True}
    for name, value in settings.items():
        command += ["-c", f"mcp_servers.room.{name}={json.dumps(value)}"]
    # The adapter can't answer approval prompts, so pre-approve only the room's own tools.
    for tool in TOOLS:
        command += ["-c", f'mcp_servers.room.tools.{tool}.approval_mode="approve"']
    return CodexSession, command


LAUNCHERS = {"claude": claude_launcher, "codex": codex_launcher}


class AgentRuntime:
    def __init__(self, repo, home, callback, on_event, options=None):
        """on_event(agent, kind, text, channel) gets the session events (see agent_sessions.py)
        plus "state" (status changed) and "exit" (the CLI stopped on its own). `channel` is the
        channel of the turn the event belongs to."""
        self.repo = Path(repo)
        self.home = Path(home)
        self.callback = callback
        self.on_event = on_event
        self.options = options or {}
        self.lock = threading.RLock()
        self.agents = {}

    def register(self, agent, kind):
        if kind not in LAUNCHERS:
            raise ValueError(f"unknown agent kind '{kind}'")
        self.agents[agent] = {"kind": kind, "session": None, "status": "idle", "busy": False,
                              "token": None, "path": self.home / agent,
                              "queue": [], "turn": None,
                              "branch": f"feat/agent-{agent}"}

    def info(self, agent):
        a = self.agents[agent]
        exists = (a["path"] / ".git").exists()
        return {"session": a["status"], "busy": a["busy"], "turn": a["turn"] if a["busy"] else None,
                "queued": len(a["queue"]),
                "branch": a["branch"] if exists else "", "worktree": str(a["path"]) if exists else ""}

    def running(self, agent):
        return self.agents[agent]["session"] is not None

    # ---------------------------------------------------------------- sessions

    def deliver(self, agent, text, channel="room"):
        with self.lock:
            a = self.agents[agent]
            if not a["session"]:
                self._launch(agent)
            a["queue"].append((channel, text))
        self._pump(agent)

    def _pump(self, agent):
        """Start the next queued message once the agent is free: one message per turn."""
        with self.lock:
            a = self.agents[agent]
            if a["busy"] or not a["queue"] or not a["session"]:
                return
            channel, text = a["queue"].pop(0)
            a.update(busy=True, turn=channel)
            session = a["session"]
        self.on_event(agent, "state", "", channel)
        try:
            session.deliver(text)
        except OSError as e:
            self.close(agent)
            self.on_event(agent, "error", f"the session stopped ({e})", channel)

    def interrupt(self, agent, channel=None):
        """Stop the agent's work for `channel` (None = everything): queued messages are dropped
        and the current turn is interrupted if it belongs to that channel."""
        with self.lock:
            a = self.agents[agent]
            a["queue"] = [q for q in a["queue"] if channel and q[0] != channel]
            session = a["session"] if a["busy"] and channel in (None, a["turn"]) else None
        if session:
            try:
                session.interrupt()
            except OSError:
                pass
        self.on_event(agent, "state", "", channel)

    def close(self, agent):
        with self.lock:
            a = self.agents[agent]
            session = a["session"]
            a.update(session=None, token=None, busy=False, status="idle", queue=[], turn=None)
        if session:
            session.close()
        self.on_event(agent, "state", "", None)

    def close_all(self):
        threads = [threading.Thread(target=self.close, args=(agent,)) for agent in self.agents]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def authenticate(self, token):
        with self.lock:
            for agent, a in self.agents.items():
                if a["token"] and token.isascii() and secrets.compare_digest(token, a["token"]):
                    return agent
        raise PermissionError("This agent session isn't connected.")

    def _launch(self, agent):
        if not self.callback:
            raise ValueError("coding agents need the room to run on 127.0.0.1")
        if not importlib.util.find_spec("mcp"):
            raise ValueError("install the mcp package (pip install -r requirements.txt)")
        a = self.agents[agent]
        exe = self._executable(a["kind"])
        self._worktree(a)
        run_dir = self.home / ".run"
        run_dir.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(32)
        env = os.environ.copy()
        env.update(ROOM_CALLBACK=self.callback, ROOM_TOKEN=token)
        cls, command = LAUNCHERS[a["kind"]](exe, run_dir, agent)
        holder = {}
        session = cls(command, a["path"], env, run_dir / f"{agent}.log",
                      lambda kind, text: self._event(agent, holder.get("s"), kind, text),
                      lambda detail: self._exit(agent, holder.get("s"), detail))
        holder["s"] = session
        a.update(session=session, token=token, status="starting")
        session.start()

    def _event(self, agent, session, kind, text):
        with self.lock:
            a = self.agents[agent]
            if a["session"] is not session:
                return
            channel = a["turn"]
            if kind == "ready":
                a["status"] = "running"
            elif kind in ("result", "idle", "error"):
                a.update(busy=False, turn=None)
        self.on_event(agent, kind, text, channel)
        if kind in ("ready", "result", "idle", "error"):
            self.on_event(agent, "state", "", channel)
            self._pump(agent)

    def _exit(self, agent, session, detail):
        with self.lock:
            a = self.agents[agent]
            if a["session"] is not session:
                return
            channel = a["turn"]
            a.update(session=None, token=None, busy=False, status="idle", queue=[], turn=None)
        self.on_event(agent, "exit", detail, channel)
        self.on_event(agent, "state", "", None)

    # ------------------------------------------------------------- environment

    def _executable(self, kind):
        name = (self.options.get(f"{kind}_exe") or os.environ.get(f"ROOM_{kind.upper()}_EXE")
                or kind)
        path = shutil.which(name)
        if not path:
            raise ValueError(f"the {kind} CLI isn't on PATH (or set ROOM_{kind.upper()}_EXE)")
        return path

    def _git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *map(str, args)],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=45)
        if result.returncode:
            raise ValueError((result.stderr or result.stdout).strip()[-800:])
        return result.stdout.strip()

    def _worktree(self, a):
        """Each agent keeps one worktree and branch across sessions, like a developer's checkout."""
        if (a["path"] / ".git").exists():
            return
        self.home.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "prune")
        if self._git("branch", "--list", a["branch"]):
            self._git("worktree", "add", a["path"], a["branch"])
        else:
            self._git("worktree", "add", "-b", a["branch"], a["path"], "HEAD")
