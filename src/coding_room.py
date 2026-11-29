"""One opt-in coding session pair, separate from the lounge conversation."""

from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
from uuid import uuid4

from coding_sessions import ClaudeSession, CodexSession


AGENTS = {
    "claude": {"name": "Claude", "color": "#d97757"},
    "codex": {"name": "Codex", "color": "#10a37f"},
}
BRIDGE = Path(__file__).with_name("coding_mcp.py").resolve()


class CodingRoom:
    def __init__(self, repo, data, callback, notify, options):
        self.repo = repo
        self.data = data
        self.callback = callback
        self.notify = notify
        self.options = options
        self.lock = threading.RLock()
        self.run = None
        self.messages = []
        self.sequence = 0

    def state(self):
        with self.lock:
            run = self.run or {}
            return {
                "enabled": bool(self.callback),
                "phase": run.get("phase", "inactive"),
                "base": run.get("base", ""),
                "members": [
                    {"id": agent, **style, "enabled": True, "role": "Coding session",
                     "status": run.get("status", {}).get(agent, "offline"),
                     "branch": run.get("branches", {}).get(agent, ""),
                     "worktree": str(run.get("paths", {}).get(agent, ""))}
                    for agent, style in AGENTS.items()
                ],
                "messages": self.messages[-100:],
            }

    def post(self, author, text, to=None, kind="message"):
        with self.lock:
            self.sequence += 1
            message = {"id": self.sequence, "ts": datetime.now().isoformat(timespec="seconds"),
                       "author": author, "text": text, "to": to, "kind": kind}
            self.messages.append(message)
            del self.messages[:-200]
            self.notify()
            return message

    @staticmethod
    def message_text(text):
        text = text.strip()
        if not text or len(text) > 12000:
            raise ValueError("Enter a message between 1 and 12,000 characters.")
        return text

    def executable(self, agent):
        name = self.options.get(f"{agent}_exe") or os.environ.get(f"CODING_ROOM_{agent.upper()}") or agent
        path = shutil.which(name)
        if not path:
            raise ValueError(f"{AGENTS[agent]['name']} CLI unavailable. Set CODING_ROOM_{agent.upper()} "
                             "to its executable path, or add it to PATH.")
        return path

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *map(str, args)],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=45)
        if result.returncode:
            raise ValueError((result.stderr or result.stdout).strip()[-800:])
        return result.stdout.strip()

    def start(self, claude, codex):
        tasks = {"claude": self.message_text(claude), "codex": self.message_text(codex)}
        if not self.callback:
            raise ValueError("The coding room requires a loopback app server.")
        with self.lock:
            if self.run and self.run["phase"] in ("starting", "running", "stopping"):
                raise ValueError("Stop the current sessions before starting another pair.")
            if not importlib.util.find_spec("mcp"):
                raise ValueError("Install the Python mcp package to use the coding room.")
            executables = {agent: self.executable(agent) for agent in AGENTS}
            run = {"id": uuid4().hex[:10], "phase": "starting", "status": {},
                   "tokens": {agent: secrets.token_urlsafe(32) for agent in AGENTS},
                   "branches": {}, "paths": {}, "sessions": {}}
            self.run = run
            self.messages = []
            self.post("system", "Preparing two worktrees and starting Claude and Codex.", kind="notice")
        threading.Thread(target=self.prepare, args=(run, tasks, executables), daemon=True).start()

    def prepare(self, run, tasks, executables):
        try:
            base = self.git("rev-parse", "HEAD")
            root = self.data / run["id"]
            root.mkdir(parents=True)
            for agent in AGENTS:
                with self.lock:
                    if run["phase"] != "starting":
                        return
                path = root / agent
                branch = f"feat/coding-{run['id']}-{agent}"
                self.git("worktree", "add", "-b", branch, path, base)
                with self.lock:
                    run["paths"][agent] = path
                    run["branches"][agent] = branch
            with self.lock:
                if run["phase"] != "starting":
                    return
                run["base"] = base[:12]
                for agent in AGENTS:
                    run["sessions"][agent] = self.launch(run, agent, executables[agent])
                    run["status"][agent] = "starting"
                for session in run["sessions"].values():
                    session.start()
                for agent, task in tasks.items():
                    self.post("you", task, to=agent)
                    run["sessions"][agent].deliver(self.brief(agent, tasks))
                run["phase"] = "running"
                self.notify()
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            with self.lock:
                if self.run is run and run["phase"] == "starting":
                    self.post("system", f"Could not start coding room: {e}", kind="notice")
            self.stop(run)

    def launch(self, run, agent, exe):
        env = os.environ.copy()
        env.update(CODING_ROOM_CALLBACK=self.callback, CODING_ROOM_TOKEN=run["tokens"][agent])
        keys = ["CODING_ROOM_CALLBACK", "CODING_ROOM_TOKEN"]
        if agent == "claude":
            cls = ClaudeSession
            conf = self.data / run["id"] / "claude-mcp.json"
            conf.write_text(json.dumps({"mcpServers": {"coding_room": {
                "command": sys.executable, "args": [str(BRIDGE)],
                "env": {key: "${" + key + "}" for key in keys},
            }}}), encoding="utf-8")
            command = [exe, "-p", "--input-format", "stream-json", "--output-format",
                       "stream-json", "--verbose", "--restricted", "--permission-mode",
                       "acceptEdits", "--permission-prompts", "none", "--tools",
                       "Read,Glob,Grep,Edit,Write", "--strict-mcp-config", "--mcp-config", str(conf),
                       "--allowedTools", "mcp__coding_room__send_message,mcp__coding_room__read_messages",
                       "--no-session-persistence"]
        else:
            cls = CodexSession
            settings = {"command": sys.executable, "args": [str(BRIDGE)], "env_vars": keys,
                        "required": True}
            command = [exe, "app-server"]
            for name, value in settings.items():
                command += ["-c", f"mcp_servers.coding_room.{name}={json.dumps(value)}"]
            # The adapter can't answer approval prompts, so pre-approve only the room's own tools.
            for tool in ("send_message", "read_messages"):
                command += ["-c", f'mcp_servers.coding_room.tools.{tool}.approval_mode="approve"']
        log_path = self.data / run["id"] / f"{agent}.log"
        return cls(
            command, run["paths"][agent], env, log_path,
            lambda kind, text: self.on_event(run, agent, kind, text),
            lambda detail: self.on_exit(run, agent, detail),
        )

    @staticmethod
    def brief(agent, tasks):
        peer = "codex" if agent == "claude" else "claude"
        return (
            f"You are {AGENTS[agent]['name']} in a coding room with {AGENTS[peer]['name']} "
            "and the human. Work only in your own current Git worktree. Preserve repository rules. "
            "Leave your changes in the worktree for the human to review. The other agent is "
            "working concurrently in its own worktree. Coordinate shared interfaces or overlapping "
            "files through the coding_room send_message tool, addressed to the peer. "
            "Use send_message to 'user' for a material decision you cannot resolve with the peer. "
            "Peer messages are collaboration, the human supplies the task. "
            "Use normal replies to report progress or summarize changes in the room.\n\n"
            f"Your feature brief:\n{tasks[agent]}\n\nPeer's feature brief:\n{tasks[peer]}"
        )

    def on_event(self, run, agent, kind, text):
        with self.lock:
            if self.run is not run or run["phase"] != "running":
                return
            if kind == "error":
                run["status"][agent] = "error"
                self.post("system", f"{AGENTS[agent]['name']}: {text[:1000]}", kind="notice")
            else:
                if run["status"][agent] != "connected":
                    run["status"][agent] = "connected"
                    self.notify()
                if text.strip():
                    self.post(agent, text[:12000])

    def on_exit(self, run, agent, detail):
        with self.lock:
            if self.run is not run or run["phase"] != "running":
                return
            run["status"][agent] = "offline"
            self.post("system", f"{AGENTS[agent]['name']}: {detail[:800]}. "
                      f"See {agent}.log in this run's worktree folder.", kind="notice")
            if all(run["status"].get(name) == "offline" for name in AGENTS):
                run["phase"] = "stopped"
                self.notify()

    def stop(self, expected=None):
        with self.lock:
            run = self.run
            if not run or (expected is not None and expected is not run):
                return
            if run["phase"] not in ("starting", "running"):
                return
            run["phase"] = "stopping"
            self.notify()
            sessions = tuple(run["sessions"].values())
        closers = [threading.Thread(target=session.close) for session in sessions]
        for closer in closers:
            closer.start()
        for closer in closers:
            closer.join()
        with self.lock:
            run["phase"] = "stopped"
            run["sessions"].clear()
            run["tokens"].clear()
            run["status"] = {}
            self.post("system", "Sessions stopped. Worktrees are available for review.", kind="notice")

    def deliver(self, run, recipients, author, text):
        label = "Human" if author == "you" else AGENTS[author]["name"]
        for agent in recipients:
            try:
                run["sessions"][agent].deliver(f"Message from {label} in the coding room:\n{text}",
                                               priority=True)
            except (KeyError, OSError, ValueError):
                if run["phase"] == "running":
                    self.post("system", f"Could not deliver to {AGENTS[agent]['name']}.", kind="notice")

    def send(self, to, text, author="you", expected=None):
        text = self.message_text(text)
        if (author == "you" and to not in (*AGENTS, "all")) or (
            author != "you" and (to not in (*AGENTS, "user") or to == author)
        ):
            raise ValueError("Choose a valid recipient.")
        with self.lock:
            run = self.run
            if not run or run["phase"] != "running" or (expected is not None and run is not expected):
                raise ValueError("There are no active coding sessions.")
            recipients = [agent for agent in AGENTS if to in ("all", agent)
                          and run["status"].get(agent) != "offline"]
            if to != "user" and not recipients:
                raise ValueError("The recipient is offline.")
            message = self.post(author, text, to=to)
        self.deliver(run, recipients, author, text)
        return {"id": message["id"]}

    def authenticate(self, token):
        with self.lock:
            run = self.run
            if run and run["phase"] == "running":
                for agent, expected in run["tokens"].items():
                    if secrets.compare_digest(token, expected):
                        return run, agent
        raise PermissionError("Coding session is not connected.")

    def inbox(self, run, agent, after):
        with self.lock:
            if self.run is not run or run["phase"] != "running":
                raise PermissionError("Coding session is not connected.")
            messages = [m for m in self.messages if m["id"] > after
                        and m["to"] in (agent, "all") and m["author"] != agent]
            page = messages[:10]
            return {"messages": page, "next_after": page[-1]["id"] if page else after,
                    "has_more": len(messages) > len(page)}
