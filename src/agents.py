"""Coding agents for the room: each is a long-running official CLI in its own Git worktree.

The room (groupchat.py) only talks to agents through AgentRuntime:
  deliver(agent, text, channel, attachments, skill)
                             start the agent if needed, then queue a message; each turn
                             handles one message, so every reply belongs to one channel
                             ("room" or "dm" for the user's direct inbox)
  configure(agent, model, effort, permission)
                             pick the model, reasoning effort and permission mode (None = the
                             user's CLI setting); a running session switches from its next turn
  answer(agent, id, choice)  answer a permission prompt the session raised ("approval" event)
  choices(agent)             current settings plus the models, efforts and skills to pick from
  workspace(agent)           the agent's worktree (created if needed), for attachments
  interrupt(agent, channel)  stop its current turn (only if it's for that channel)
  close(agent) / close_all() end the CLI process (the worktree and branch stay)
  info(agent)                session state, branch and worktree for the UI
  stats(agent)               telemetry for the profile card: model, turns, tokens, limits...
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
import time

from agent_sessions import (CLAUDE_EFFORTS, CLAUDE_MODELS, CLAUDE_PERMISSIONS, CODEX_EFFORTS,
                            CODEX_MODELS, CODEX_PERMISSIONS, ClaudeSession, CodexSession)

BRIDGE = Path(__file__).with_name("room_mcp.py").resolve()
KEYS = ["ROOM_CALLBACK", "ROOM_TOKEN"]
TOOLS = ("send_message", "read_messages", "read_earlier", "read_my_profile", "update_my_profile")
ATTACHMENTS = ".attachments"  # inside each worktree, excluded from git
# What the inbox offers before a session has reported its own lists.
FALLBACK = {"claude": {"models": CLAUDE_MODELS, "efforts": CLAUDE_EFFORTS, "skills": []},
            "codex": {"models": CODEX_MODELS, "efforts": CODEX_EFFORTS, "skills": []}}
PERMISSIONS = {"claude": CLAUDE_PERMISSIONS, "codex": CODEX_PERMISSIONS}


# Launchers start each CLI the way the user would in a terminal: their own settings, tools, MCP
# servers, permission rules and saved sessions. They add only what the room needs to drive it:
# the streaming protocol, the room's MCP server, permission prompts routed to the inbox, and the
# model/effort picked there, plus the repo's .git as a writable folder (a worktree's git data
# lives there; without it a sandboxed agent can't commit). New agent kinds follow the same rule. A permission mode is
# applied only when the user picks one in the inbox (the session's set_permission, right after
# it starts); until then the user's own CLI setting decides.

def claude_launcher(exe, run_dir, agent, settings):
    conf = run_dir / f"{agent}-mcp.json"
    conf.write_text(json.dumps({"mcpServers": {"room": {
        "command": sys.executable, "args": [str(BRIDGE)],
        "env": {key: "${" + key + "}" for key in KEYS},
    }}}), encoding="utf-8")
    command = [
        exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        # permission prompts come to us as can_use_tool control requests (as the Agent SDK does);
        # the session forwards them to the inbox
        "--permission-prompts", "host", "--permission-prompt-tool", "stdio",
        "--mcp-config", str(conf),  # added to the user's own MCP servers
    ]
    if settings.get("model"):
        command += ["--model", settings["model"]]
    if settings.get("effort"):
        command += ["--effort", settings["effort"]]
    # Only makes Bypass permissions selectable later (the inbox picker switches live); it
    # doesn't change the starting mode, which still comes from the user's settings.
    command += ["--allow-dangerously-skip-permissions"]
    return ClaudeSession, command


def codex_launcher(exe, run_dir, agent, settings):
    command = [exe, "app-server"]
    if settings.get("model"):
        command += ["-c", f"model={json.dumps(settings['model'])}"]
    if settings.get("effort"):
        command += ["-c", f"model_reasoning_effort={json.dumps(settings['effort'])}"]
    if settings.get("git_dir"):  # its worktree's git metadata, so it can commit (see start())
        command += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps([settings['git_dir']])}"]
    settings = {"command": sys.executable, "args": [str(BRIDGE)], "env_vars": KEYS, "required": True}
    for name, value in settings.items():
        command += ["-c", f"mcp_servers.room.{name}={json.dumps(value)}"]
    # The room's own tools never ask; every other prompt goes to the inbox.
    for tool in TOOLS:
        command += ["-c", f'mcp_servers.room.tools.{tool}.approval_mode="approve"']
    return CodexSession, command


LAUNCHERS = {"claude": claude_launcher, "codex": codex_launcher}


def new_stats(started=None):
    """Per-session telemetry, filled from the session events (see agent_sessions.py)."""
    return {"started": started, "model": None, "version": None, "effort": None,
            "turns": 0, "steps": 0, "errors": 0, "work_secs": 0.0, "last_turn_secs": None,
            "busy_since": None, "last_active": None,
            "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "context": None, "window": None,
            "limits": None, "permission": None}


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
                              "queue": [], "turn": None, "stats": new_stats(), "sessions": 0,
                              "branch": f"feat/agent-{agent}",
                              "settings": {"model": None, "effort": None, "permission": None},
                              "catalog": dict(FALLBACK[kind])}
        try:  # the lists the last session reported, so the inbox has them before one starts
            saved = json.loads(self._catalog_file(agent).read_text(encoding="utf-8"))
            self.agents[agent]["catalog"].update({k: saved[k] for k in ("models", "skills") if k in saved})
        except (OSError, ValueError):
            pass

    def _catalog_file(self, agent):
        return self.home / ".run" / f"{agent}-catalog.json"

    def configure(self, agent, model=None, effort=None, permission=None):
        with self.lock:
            a = self.agents[agent]
            old = a["settings"]
            new = {"model": model or None, "effort": effort or None, "permission": permission or None}
            if new["permission"] and new["permission"] not in {p["id"] for p in PERMISSIONS[a["kind"]]}:
                raise ValueError("unknown permission mode")
            a["settings"] = new
            session = a["session"]
        if session:
            try:
                if (old["model"], old["effort"]) != (new["model"], new["effort"]):
                    session.configure(new["model"], new["effort"])
                if old["permission"] != new["permission"]:
                    session.set_permission(new["permission"])
            except OSError:
                pass  # it's closing; the next session starts with these settings

    def answer(self, agent, approval_id, choice):
        """The user's answer to a permission prompt ("allow", "allow_session" or "deny")."""
        session = self.agents[agent]["session"]
        if not session:
            raise KeyError("that session has ended")
        try:
            session.answer(approval_id, choice)
        except OSError:
            raise KeyError("that session has ended")

    def choices(self, agent):
        with self.lock:
            a = self.agents[agent]
            st = a["stats"]
            return {"settings": dict(a["settings"]), "running": a["session"] is not None,
                    "current": {"model": st["model"], "effort": st["effort"], "permission": st["permission"]},
                    "kind": a["kind"], "permissions": PERMISSIONS[a["kind"]], **a["catalog"]}

    def workspace(self, agent):
        """The agent's worktree, plus its attachments folder (kept out of git for every worktree)."""
        a = self.agents[agent]
        self._worktree(a)
        exclude = Path(self._git_common_dir()) / "info" / "exclude"
        lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
        if f"/{ATTACHMENTS}/" not in lines:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_text("\n".join(lines + [f"/{ATTACHMENTS}/"]) + "\n", encoding="utf-8")
        return a["path"]

    def info(self, agent):
        a = self.agents[agent]
        exists = (a["path"] / ".git").exists()
        return {"session": a["status"], "busy": a["busy"], "turn": a["turn"] if a["busy"] else None,
                "queued": len(a["queue"]),
                "branch": a["branch"] if exists else "", "worktree": str(a["path"]) if exists else ""}

    def stats(self, agent):
        with self.lock:
            a = self.agents[agent]
            out = dict(a["stats"], sessions=a["sessions"], queued=len(a["queue"]))
        now = time.time()
        out["uptime_secs"] = round(now - out["started"]) if out["started"] and a["session"] else None
        out["busy_secs"] = round(now - out["busy_since"]) if out["busy_since"] else None
        return out

    def running(self, agent):
        return self.agents[agent]["session"] is not None

    # ---------------------------------------------------------------- sessions

    def deliver(self, agent, text, channel="room", attachments=(), skill=None):
        with self.lock:
            a = self.agents[agent]
            if not a["session"]:
                self._launch(agent)
            a["queue"].append((channel, text, {"attachments": list(attachments), "skill": skill}))
        self._pump(agent)

    def _pump(self, agent):
        """Start the next queued message once the agent is free: one message per turn."""
        with self.lock:
            a = self.agents[agent]
            if a["busy"] or not a["queue"] or not a["session"]:
                return
            channel, text, extras = a["queue"].pop(0)
            a.update(busy=True, turn=channel)
            a["stats"]["busy_since"] = time.time()
            session = a["session"]
        self.on_event(agent, "state", "", channel)
        try:
            session.deliver(text, **extras)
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

    def unregister(self, agent):
        """End the agent's session and forget it (its worktree and branch stay on disk)."""
        if agent in self.agents:
            self.close(agent)
        with self.lock:
            self.agents.pop(agent, None)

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
        # A worktree keeps its git metadata in the main repo's .git, outside the worktree, so
        # sandboxed agents need it writable to commit (passed to the launcher and the session).
        git_dir = self._git_common_dir()
        cls, command = LAUNCHERS[a["kind"]](exe, run_dir, agent, {**a["settings"], "git_dir": git_dir})
        holder = {}
        session = cls(command, a["path"], env, run_dir / f"{agent}.log",
                      lambda kind, text: self._event(agent, holder.get("s"), kind, text),
                      lambda detail: self._exit(agent, holder.get("s"), detail))
        holder["s"] = session
        session.writable_roots = [git_dir]
        a.update(session=session, token=token, status="starting", stats=new_stats(time.time()))
        a["sessions"] += 1
        session.start()
        if a["settings"].get("permission"):
            session.set_permission(a["settings"]["permission"])

    def _event(self, agent, session, kind, text):
        with self.lock:
            a = self.agents[agent]
            if a["session"] is not session:
                return
            channel = a["turn"]
            self._count(a["stats"], kind, text)
            if kind == "catalog":
                a["catalog"].update(text)  # kept after the session ends, for the next pick
                try:
                    self._catalog_file(agent).write_text(json.dumps(a["catalog"]), encoding="utf-8")
                except OSError:
                    pass
            if kind == "meta" and not text.get("effort") and a["settings"]["effort"]:
                a["stats"]["effort"] = a["settings"]["effort"]  # Claude doesn't report it
            if kind == "ready":
                a["status"] = "running"
            elif kind in ("result", "idle", "error"):
                a.update(busy=False, turn=None)
        self.on_event(agent, kind, text, channel)
        if kind in ("ready", "result", "idle", "error"):
            self.on_event(agent, "state", "", channel)
            self._pump(agent)

    @staticmethod
    def _count(st, kind, data):
        now = time.time()
        st["last_active"] = now
        if kind == "meta":
            st.update({k: v for k, v in data.items() if v})
        elif kind == "usage":
            if data.get("add"):
                st["tokens_in"] += data.get("input") or 0
                st["tokens_out"] += data.get("output") or 0
                st["cost_usd"] += data.get("cost_usd") or 0
            else:
                st.update(tokens_in=data.get("input") or 0, tokens_out=data.get("output") or 0,
                          context=data.get("context"), window=data.get("window"))
        elif kind == "limits":
            st["limits"] = data or st["limits"]
        elif kind == "step":
            st["steps"] += 1
        elif kind in ("result", "idle", "error"):
            st["turns"] += 1
            st["errors"] += kind == "error"
            if st["busy_since"]:
                st["last_turn_secs"] = round(now - st["busy_since"], 1)
                st["work_secs"] += now - st["busy_since"]
                st["busy_since"] = None

    def _exit(self, agent, session, detail):
        with self.lock:
            a = self.agents[agent]
            if a["session"] is not session:
                return
            channel = a["turn"]
            a.update(session=None, token=None, busy=False, status="idle", queue=[], turn=None)
        self.on_event(agent, "exit", detail, channel)
        self.on_event(agent, "state", "", None)

    def git_summary(self, agent, base="main"):
        """The agent's branch compared with `base`, for its profile card. Empty if no worktree."""
        path = self.agents[agent]["path"]
        if not (path / ".git").exists():
            return {}

        def git(*args):
            r = subprocess.run(["git", "-C", str(path), *args], capture_output=True,
                               encoding="utf-8", errors="replace", timeout=5)
            return r.stdout.strip() if r.returncode == 0 else ""

        counts = git("rev-list", "--left-right", "--count", f"{base}...HEAD").split()
        last = git("log", "-1", "--format=%s%x1f%cr").split("\x1f")
        return {"base": base,
                "behind": int(counts[0]) if len(counts) == 2 else None,
                "ahead": int(counts[1]) if len(counts) == 2 else None,
                "changed": len([l for l in git("status", "--porcelain").splitlines() if l.strip()]),
                "last_commit": last[0] if last[0] else None,
                "last_commit_age": last[1] if len(last) > 1 else None}

    # ------------------------------------------------------------- environment

    def _executable(self, kind):
        name = (self.options.get(f"{kind}_exe") or os.environ.get(f"ROOM_{kind.upper()}_EXE")
                or kind)
        path = shutil.which(name)
        if not path:
            raise ValueError(f"the {kind} CLI isn't on PATH (or set ROOM_{kind.upper()}_EXE)")
        return path

    def _git_common_dir(self):
        common = Path(self._git("rev-parse", "--git-common-dir"))
        return str((common if common.is_absolute() else self.repo / common).resolve())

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
