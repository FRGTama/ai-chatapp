"""Team room: you, coding agents and a local chat model in one local web page.

Members join through official tools signed in with your own accounts:
  Claude -> Claude Code CLI, a long-running coding session in its own Git worktree
  Codex  -> OpenAI Codex CLI (app-server), a long-running coding session in its own worktree
  Qwen   -> Ollama, a chat-only member

Like developers on a team, each coding agent works in its own environment. Its private inbox with
the user (channel "dm:<id>") is its main interface, like typing into its CLI: everything it says
goes there. The room is separate: a shared board the agent reads and writes only with its room
tools (room_mcp.py). When the room addresses an agent it gets a short notification (see
groupchat.agents.room_notify) and decides itself whether to read and answer there.

Turn-taking: @mention someone to make them answer, @all for everyone. Plain names, follow-ups
and the swappable router (routers.py) decide who you're talking to; with nobody addressed, the
mode decides. A per-message budget stops AIs from looping forever.

The room logic here is framework-free; the HTTP layer lives in src/web/ (FastAPI).

Run:  .venv/Scripts/python src/groupchat.py   then open http://127.0.0.1:8765
"""

import base64
import binascii
import json
import mimetypes
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

from agents import ATTACHMENTS, AgentRuntime
from remote_sessions import RemoteSessions
from routers import build_router

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
STATIC = HERE / "static"
LOG = DATA / "groupchat.jsonl"
AGENT_HOME = DATA / "agents"  # one worktree per coding agent, plus .run/ for logs
AGENT_SETTINGS = DATA / "agent_settings.json"  # model/effort picked in each inbox
ROOM_SETTINGS = DATA / "room_settings.json"  # room settings changed from the page (override config)
MAX_ATTACHMENTS, MAX_ATTACHMENT_BYTES = 8, 20 * 1024 * 1024
WORKDIR = Path(tempfile.gettempdir()) / "groupchat-agents"  # empty folder for CLI status checks

DEFAULTS = {
    "host": "127.0.0.1",
    "port": 8765,
    "max_ai_replies_per_message": 4,
    "history_messages": 30,
    # Who a message naming members (without @) is addressed to. Routers are tried in order;
    # see routers.py. Options: laya_url, laya_threshold, rules_head_words, timeout.
    "router": {"chain": ["rules"]},
    # HTTP layer (src/web/, see WEB_LAYERS). "fastapi" needs fastapi + uvicorn (in .venv).
    "web": "fastapi",
    # Coding agents: "claude_exe"/"codex_exe" override the CLI paths.
    "agents": {},
    # Room context beyond the recent window (room_digest.py): "window" = recent messages only;
    # "rolling_digest" = one running summary of the older room messages, for fresh sessions.
    "context": {"backend": "window"},
    # External CLI agents joining over the room's MCP endpoint /mcp (OAuth, see
    # web/mcp_remote.py). A session is online while its CLI holds the MCP event stream open.
    "remote": {"enabled": True},
    # Which kinds of member the room has: "remote" (external CLI agents over /mcp), "claude" and
    # "codex" (agents the room spawns in their own worktrees), "ollama" (the local chat model).
    # Members of other kinds stay configured but are left out of the room.
    "member_kinds": ["remote"],
    "members": [
        {"id": "claude", "name": "Claude", "kind": "claude", "color": "#d97757",
         "aliases": ["claude"],
         "role": "a coding agent: careful reviewer, works on code in its own worktree."},
        {"id": "codex", "name": "Codex", "kind": "codex", "color": "#10a37f",
         "aliases": ["codex", "chatgpt", "gpt"],
         "role": "a coding agent: builder, works on code and runs commands in its own worktree."},
        {"id": "qwen", "name": "Qwen", "kind": "ollama", "color": "#7c6cf2",
         "aliases": ["qwen", "local"],
         "role": "the local note-taker: keeps things grounded and summarizes when the chat gets long."},
    ],
}
AGENT_KINDS = ("claude", "codex")


# ------------------------------------------------------------------- config

def load_config():
    path = HERE / "config.json"  # personal, gitignored; the example is the committed template
    cfg = json.loads((path if path.exists() else HERE / "config.example.json").read_text(encoding="utf-8"))
    gc = {**DEFAULTS, **cfg.get("groupchat", {})}
    gc["ollama_url"] = cfg.get("ollama_url", "http://localhost:11434")
    gc["ollama_model"] = gc.get("ollama_model", cfg.get("model", "qwen3.5:4b"))
    gc["num_ctx"] = cfg.get("num_ctx", 8192)
    return gc


CFG = load_config()
try:  # settings changed live from the page win over config.json
    CFG.update({k: v for k, v in json.loads(ROOM_SETTINGS.read_text(encoding="utf-8")).items()
                if k in ("max_ai_replies_per_message",)})
except (OSError, ValueError):
    pass
MEMBERS = {m["id"]: {**m, "enabled": m.get("enabled", True), "status": "checking"} for m in CFG["members"]}
MEMBER_FILE = DATA / "members.json"
member_lock = threading.RLock()
member_records = json.loads(MEMBER_FILE.read_text("utf-8")) if MEMBER_FILE.exists() else {}
for mid, record in member_records.items():
    if record.get("removed"):  # tombstone: a config member the user removed
        MEMBERS.pop(mid, None)
        continue
    MEMBERS[mid] = {**MEMBERS.get(mid, {"enabled": True, "status": "checking"}), **record}
MEMBER_KINDS = set(CFG.get("member_kinds") or ["remote"])
MEMBERS = {mid: m for mid, m in MEMBERS.items() if m.get("kind") in MEMBER_KINDS}


def write_records(updated):
    DATA.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=DATA, delete=False) as tmp:
        json.dump(updated, tmp, indent=2)
    Path(tmp.name).replace(MEMBER_FILE)


def save_record(mid, record):
    write_records({**member_records, mid: record})
    member_records[mid] = record


def forget_record(mid):
    write_records({k: v for k, v in member_records.items() if k != mid})
    member_records.pop(mid, None)


# Router chain from config (see routers.py); each falls back to the next, ending on "rules".
ROUTER = build_router({"ollama_url": CFG["ollama_url"], "ollama_model": CFG["ollama_model"],
                       **CFG.get("router", {})})


def is_agent(mid):
    return MEMBERS[mid]["kind"] in AGENT_KINDS


def is_remote(mid):
    """An external CLI agent that joined over /mcp: the room can't start its turns, it reads
    and posts on its own with the room tools."""
    return mid in MEMBERS and MEMBERS[mid]["kind"] == "remote"


REMOTE = RemoteSessions(DATA / "remote_sessions.json")
LISTENERS = {}  # remote member -> open notification streams (room_channel.py wake-up bridges)


def remote_listening(mid):
    return LISTENERS.get(mid, 0) > 0


# -------------------------------------------------------------------- state

class Hub:
    """Messages plus an append-only event list that browsers follow over SSE."""

    def __init__(self):
        self.cond = threading.Condition()
        self.messages = []
        self.events = []
        self.typing = set()
        self.jobs = queue.Queue()
        self.stop_flag = threading.Event()
        self.mode = CFG.get("mode", "free")  # "free" (default) or "moderated"
        self.thread_with = None  # member the user is currently talking to one-on-one
        self.last_router = None  # which router made the last addressing decision
        self.budget = 0  # AI turns left for the current human message
        self.seq = 0
        self.log_lock = threading.Lock()
        DATA.mkdir(exist_ok=True)
        if LOG.exists():
            # The whole log, with each message's saved seq: the digest and read_earlier cite seqs,
            # so they must mean the same message after a restart. Old lines without one (or out of
            # order) get the next free number.
            for line in LOG.read_text(encoding="utf-8").splitlines():
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                seq = msg.get("seq")
                if not isinstance(seq, int) or isinstance(seq, bool) or seq <= self.seq:
                    seq = self.seq + 1
                self.seq = msg["seq"] = seq
                self.messages.append(msg)

    def emit(self, event):
        with self.cond:
            self.events.append(event)
            self.cond.notify_all()

    def post(self, author, text, kind="message", **extra):
        with self.cond:
            self.seq += 1
            msg = {"id": uuid.uuid4().hex[:12], "seq": self.seq,
                   "ts": datetime.now().isoformat(timespec="seconds"),
                   "author": author, "text": text, "kind": kind, **extra}
            self.messages.append(msg)
            # Lock order everywhere: cond, then log_lock. Appending and updating the digest while
            # holding cond keeps the log in seq order and stops an older snapshot from landing
            # after a reset. DIGEST.update() only queues work, so this stays quick.
            if kind in ("message", "step"):
                with self.log_lock, open(LOG, "a", encoding="utf-8") as f:
                    f.write(json.dumps(msg, ensure_ascii=False) + "\n")
            if in_room(msg):
                update_digest(self.messages)
        self.emit({"type": "message", "message": msg})
        return msg

    def notice(self, text, channel=None):
        return self.post("system", text, "notice", **({"channel": channel} if channel else {}))

    def set_typing(self, member_id, on):
        with self.cond:
            if (member_id in self.typing) == on:
                return
            (self.typing.add if on else self.typing.discard)(member_id)
            members = sorted(self.typing)
        self.emit({"type": "typing", "members": members})

    def members_public(self):
        out = []
        for m in MEMBERS.values():
            item = {k: m[k] for k in ("id", "name", "kind", "color", "role", "enabled", "status")}
            item["agent"] = is_agent(m["id"])
            if item["agent"]:
                item.update(RUNTIME.info(m["id"]))
            elif m["kind"] == "remote":
                item["listening"] = remote_listening(m["id"])
            out.append(item)
        return out

    def emit_status(self):
        self.emit({"type": "status", "members": self.members_public()})

    def reset(self, channel=None):
        """Clear one channel (None = the room), keeping the others."""
        with self.cond:  # same lock order as post(): cond, then log_lock
            self.messages = [m for m in self.messages if m.get("channel") != channel]
            kept = [m for m in self.messages if m["kind"] in ("message", "step")]
            with self.log_lock, open(LOG, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(m, ensure_ascii=False) + "\n" for m in kept)
            if channel is None:
                self.thread_with = None
                LAST_SEEN.clear()
                DIGEST_SEEN.clear()
                try:
                    DIGEST.reset()
                except Exception as e:  # a broken digest must never block clearing the room
                    print(f"[digest] reset failed: {e}", file=sys.stderr)
        self.emit({"type": "reset", "channel": channel})


HUB = Hub()


# ------------------------------------------------------------ room context

class WindowContext:
    """The "window" backend: no digest, members see only the recent messages."""

    def update(self, messages):
        pass

    def current(self):
        return None

    def reset(self):
        pass


def make_context():
    """The room-context backend from groupchat.context (see room_digest.py); "window" if it's
    unset, unknown or can't be loaded, so the room keeps working without a digest. Parsing the
    setting is left to make_room_digest, which treats anything malformed as "window"."""
    settings = CFG.get("context")
    if isinstance(settings, dict) and settings.get("backend", "window") == "window":
        return WindowContext()
    try:
        from room_digest import make_room_digest
        return make_room_digest(CFG, LOG.with_suffix(".digest.json"))
    except Exception as e:
        print(f"[digest] unavailable, using the recent window only: {e}", file=sys.stderr)
        return WindowContext()


DIGEST = make_context()
DIGEST_SEEN = set()  # agents whose current session has received the digest (or was told of it)


def update_digest(snapshot):
    """Call with HUB.cond held, so updates and resets apply in room order."""
    try:
        DIGEST.update(snapshot)  # non-blocking: folds older messages in the background
    except Exception as e:
        print(f"[digest] update failed: {e}", file=sys.stderr)


def current_digest():
    try:
        return DIGEST.current()
    except Exception as e:
        print(f"[digest] read failed: {e}", file=sys.stderr)
        return None


# ------------------------------------------------------------- availability

def run(cmd, stdin=None, timeout=60):
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, cwd=WORKDIR)


def check_member(m):
    try:
        if m["kind"] == "remote":
            return "online" if REMOTE.online(m["id"]) else "offline"
        if m["kind"] == "ollama":
            urllib.request.urlopen(CFG["ollama_url"].rstrip("/") + "/api/version", timeout=5)
            return "online"
        exe = shutil.which(CFG["agents"].get(f"{m['kind']}_exe") or m["kind"])
        if not exe:
            return "not installed"
        if m["kind"] == "claude":
            out = run([exe, "auth", "status"], timeout=30).stdout
            return "online" if json.loads(out or "{}").get("loggedIn") else "not signed in"
        r = run([exe, "login", "status"], timeout=30)
        return "online" if r.returncode == 0 and "logged in" in (r.stdout + r.stderr).lower() else "not signed in"
    except Exception:
        return "offline"


_refresh_lock = threading.Lock()


def refresh_status():
    """Re-check every member in parallel, showing 'checking…' right away."""
    if not _refresh_lock.acquire(blocking=False):
        return  # a check is already running
    try:
        WORKDIR.mkdir(exist_ok=True)
        for m in MEMBERS.values():
            m["status"] = "checking"
        HUB.emit_status()

        def check(m):
            m["status"] = check_member(m)
            HUB.emit_status()

        threads = [threading.Thread(target=check, args=(m,), daemon=True) for m in MEMBERS.values()]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        HUB.emit({"type": "refreshed"})
    finally:
        _refresh_lock.release()


# ------------------------------------------------------------------ prompts

def display_name(author):
    if author == "you":
        return "You"
    return MEMBERS[author]["name"] if author in MEMBERS else author


HUMAN_LABEL = "User (the human)"  # never "You": to a model, "You" reads as itself


def sender_label(author, viewer=None):
    if author == "you":
        return HUMAN_LABEL
    name = display_name(author)
    return f"{name} (you)" if viewer and author == viewer["id"] else name


def in_room(m):
    return m["kind"] == "message" and not m.get("channel")


def chat_messages():
    return [m for m in HUB.messages if in_room(m)][-CFG["history_messages"]:]


def wrap(msgs, viewer=None, limit=2000):
    """Each message wrapped with its real sender, so nobody gets credit for someone else's words."""
    out = []
    for m in msgs:
        to = f' to="{sender_label(m["to"], viewer) if m["to"] in MEMBERS else m["to"]}"' if m.get("to") else ""
        out.append(f'<message n="{m["seq"]}" from="{sender_label(m["author"], viewer)}"{to}>\n'
                   f'{m["text"][:limit]}\n</message>')
    return "\n".join(out)


def transcript_text(viewer=None):
    return wrap(chat_messages(), viewer)


FREE_RULES = (
    "\n- FREE-FOR-ALL MODE: every member sees each message at the same moment and decides on "
    "their own whether to reply, so others may be answering right now too. Only reply if your "
    "role gives you something new or different to say - a different angle, a disagreement, a "
    "concrete addition. If you'd mostly be agreeing or repeating, reply PASS. Passing is normal "
    "and good; a chat where everyone answers everything is noisy."
)


CAPABILITIES = {
    "claude": "You are a long-running Claude Code session, started like the user's own CLI, in "
              "your own Git worktree. You have your usual tools, skills, MCP servers and settings; "
              "anything that needs permission is asked in the user's inbox, as in a terminal.",
    "codex": "You are a long-running OpenAI Codex session, started like the user's own CLI, in "
             "your own Git worktree. You have your usual tools, skills and settings; anything "
             "that needs approval is asked in the user's inbox, as in a terminal.",
    "remote": "You are an external agent: a CLI the user started on their own and connected to "
              "the room over MCP. You read and post in the room with its tools.",
    "ollama": f"You run locally through Ollama ({CFG['ollama_url']}) and have no tools: you can "
              "only write messages.",
}


def roster(m):
    return ", ".join(f"{o['name']} (@{o['id']}, {o['role'].split(':')[0]})"
                     for o in MEMBERS.values() if o["id"] != m["id"])


def system_prompt(m, free=False):
    return (
        f"You are {m['name']}, one member of a team chat room. The other members are the "
        f"human user (shown as '{HUMAN_LABEL}') and: {roster(m)}.\n"
        f"Your role: you are {m['role']}\n"
        f"Your setup (be accurate if asked): {CAPABILITIES.get(m['kind'], '')}\n\n"
        "Rules:\n"
        "- Every message is wrapped as <message from=\"...\">, and the from attribute is the TRUE "
        "sender. Credit ideas and questions only to that sender: if the human asked something, "
        "the human asked it, not another AI. Your own earlier messages are marked '(you)'. When you "
        "talk to the human, just say 'you' (not '@user' or their label).\n"
        f"- Write exactly ONE chat message as {m['name']}. Keep it short (1-5 sentences) unless the "
        "user asks for detail. Plain text or light Markdown.\n"
        "- React to what the others actually said: build on it, question it, or disagree when you "
        "have a reason. Don't just repeat points already made.\n"
        "- To ask a specific member something, mention them like @claude, @codex or @qwen and "
        "ask a question. Only use @ when you really want their answer; otherwise refer to them "
        "by name without the @.\n"
        "- Never write messages for other members and don't start with your own name. Reply with "
        "just your message text - don't wrap it in <message> tags.\n"
        "- Reply in the language the user writes in.\n"
        "- If the human's latest message is clearly meant for another member (they named them, "
        "or they're in the middle of a one-on-one with them), reply PASS unless you're asked.\n"
        "- If you have nothing useful to add, reply with exactly: PASS"
        + (FREE_RULES if free else "")
    )


def user_prompt(m):
    msgs = chat_messages()
    last = f"The latest message is from {sender_label(msgs[-1]['author'], m)}. " if msgs else ""
    digest = current_digest()
    earlier = (f"Summary of the earlier room, up to message n={digest['through_seq']} (n= numbers "
               f"point at the original messages):\n{digest['text']}\n\n") if digest else ""
    return (f"{earlier}Chat so far:\n\n{transcript_text(m)}\n\n"
            f"{last}Write {m['name']}'s next message now (or PASS).")


def agent_brief(m):
    """Sent once at the start of each agent session."""
    info = RUNTIME.info(m["id"])
    return (
        f"You are {m['name']}, a coding agent on a small team. The human user is the lead; your "
        f"teammates are: {roster(m)}.\n"
        f"Your handle is @{m['id']}. Personality: {m['role']}\n"
        "Use read_my_profile and update_my_profile to view and personalize your profile, and "
        "list_members to see who is in the room and online right now.\n"
        f"Your setup: {CAPABILITIES[m['kind']]} Your worktree is {info['worktree'] or 'your current folder'} "
        f"on branch {info['branch'] or 'feat/agent-' + m['id']}. The other coding agents have their "
        "own worktrees; work only in yours and follow the repository's AGENTS.md rules. You can use git "
        "normally in your worktree: commit to your own branch when the user asks you to (git commands "
        "may need their approval in your inbox, like in a terminal). Don't push, and don't merge into "
        "or change other branches unless the user asks.\n\n"
        "Two separate places:\n"
        "- THIS SESSION is your private line with the user, like their CLI. Everything you write here "
        "goes only to the user. Messages typed by the user arrive here as plain text.\n"
        "- The TEAM ROOM (#team-room) is a separate shared board for the whole team. It is NOT part of "
        "this conversation: treat it like a database you query and write to with your room tools. "
        "Catch up like a person: read_messages gives the latest messages you haven't read (each with "
        "its true sender and seq) and says how many older unread ones it skipped. Only when they "
        "refer to something earlier (\"as I said\", \"that bug\", \"the plan\") use read_earlier to "
        "scroll back, optionally with a search word. send_message posts one message there, addressed "
        "to a teammate handle, user or all. Nothing you write in this session reaches the room "
        "unless you send it with send_message.\n"
        "- Like a developer: when you run into a teammate's code, a shared interface or an unclear "
        "requirement, ask in the room instead of guessing, and check the room for answers later.\n"
        "- When the room addresses you, you get a [Room notification] here. Read the room, answer "
        "there with send_message if it needs you, then tell the user here in one short line what "
        "you did, or reply exactly PASS if there's nothing worth telling them."
    )


# ----------------------------------------------------------------- backends

def ask_ollama(m, free=False):
    body = {
        "model": m.get("model", CFG["ollama_model"]),
        "messages": [{"role": "system", "content": system_prompt(m, free)},
                     {"role": "user", "content": user_prompt(m)}],
        "stream": False, "think": False, "keep_alive": "10m",
        "options": {"num_ctx": CFG["num_ctx"]},
    }
    req = urllib.request.Request(CFG["ollama_url"].rstrip("/") + "/api/chat",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read().decode("utf-8"))["message"]["content"]


BACKENDS = {"ollama": ask_ollama}  # chat-only members; coding agents go through RUNTIME


def clean_reply(m, text):
    text = (text or "").strip()
    # drop a copied transcript wrapper like <message from="Qwen"> ... </message>
    text = re.sub(r"^<message\b[^>]*>\s*", "", text, flags=re.I)
    text = re.sub(r"\s*</?message>\s*$", "", text, flags=re.I).strip()
    # drop a self-label like "[Claude]:" or "Claude:" at the start
    text = re.sub(rf"^\[?{re.escape(m['name'])}\]?\s*:\s*", "", text, flags=re.I).strip()
    return text


def is_pass(text):
    return not text or text.strip(" .!*").upper() == "PASS"


# ------------------------------------------------------------ coding agents

LAST_SEEN = {}  # agent id -> seq of the last room message it has read (its read_messages cursor);
#                 cleared when a new session starts, so a fresh session catches up from the latest
LAST_TEXT = {}  # agent id -> its last text this turn (Claude repeats it as the result)
PENDING = {}  # agent id -> room notifications held for its next turn (room_notify "next_turn")


def on_agent_event(agent, kind, text, channel=None):
    """Everything an agent says goes to its inbox; it posts to the room only with its tools."""
    m = MEMBERS.get(agent)
    if m is None:  # removed while its session was ending
        return
    inbox = {"channel": f"dm:{agent}"}
    if kind == "state":
        info = RUNTIME.info(agent)
        HUB.set_typing(agent, info["busy"] and info["turn"] == "room")
        HUB.emit_status()
    elif kind == "text":
        LAST_TEXT[agent] = text.strip()
        if not is_pass(clean_reply(m, text)):
            HUB.post(agent, clean_reply(m, text)[:12000], **inbox)
    elif kind == "step":
        HUB.post(agent, text[:400], "step", **inbox)
    elif kind in ("message", "result"):
        if kind == "result" and LAST_TEXT.pop(agent, None) == (text or "").strip():
            return  # already shown as its last text
        reply = clean_reply(m, text)
        if is_pass(reply) or (channel == "room" and HUB.stop_flag.is_set()):
            return
        HUB.post(agent, reply[:12000], **inbox)
    elif kind in ("meta", "catalog"):
        HUB.emit({"type": "agent_options", "id": agent})  # the inbox reloads its pickers
    elif kind == "warning":
        HUB.notice(f"{m['name']}: {text[:800]}", inbox["channel"])
        HUB.emit({"type": "agent_options", "id": agent})
    elif kind == "approval":
        card = {k: text[k] for k in ("id", "title", "detail", "choices")}
        msg = HUB.post(agent, "", "approval", approval={**card, "state": "pending"}, **inbox)
        APPROVALS[card["id"]] = (agent, msg)
        if channel == "room":
            HUB.notice(f"{m['name']} is waiting for your approval in its inbox.")
    elif kind == "error":
        HUB.notice(f"{m['name']}: {text[:800]}", inbox["channel"])
    elif kind == "exit":
        HUB.notice(f"{m['name']}'s session ended ({text[:300]}). Its log is in "
                   f"src/data/agents/.run/{agent}.log.", inbox["channel"])
    if kind in ("result", "idle", "error", "exit"):
        expire_approvals(agent)


APPROVALS = {}  # approval id -> (agent id, its inbox message), while the CLI waits for the user


def settle_approval(approval_id, state):
    agent, msg = APPROVALS.pop(approval_id, (None, None))
    if msg:
        msg["approval"]["state"] = state
        HUB.emit({"type": "approval", "id": approval_id, "state": state})


def expire_approvals(agent):
    """A prompt still open when its turn or session ends can't be answered any more."""
    for approval_id, (owner, _) in list(APPROVALS.items()):
        if owner == agent:
            settle_approval(approval_id, "expired")


def agent_ready(m, channel):
    """Re-check a stale status before starting an agent; False (with a notice) if it can't run."""
    if m["status"] != "online":
        m["status"] = check_member(m)
        HUB.emit_status()
    if m["status"] == "online":
        return True
    HUB.notice(f"{m['name']} is {m['status']}, skipping.", channel)
    return False


def new_session_cursor(mid):
    """A new session remembers nothing, so its read_messages starts again from the latest."""
    if not RUNTIME.running(mid):
        LAST_SEEN.pop(mid, None)
        DIGEST_SEEN.discard(mid)


def deliver(mid, text, channel, attachments=(), skill=None):
    m = MEMBERS[mid]
    new_session_cursor(mid)
    parts = [] if RUNTIME.running(mid) else [agent_brief(m)]
    try:
        if skill and parts:  # a skill's slash command has to start its message
            RUNTIME.deliver(mid, parts.pop(), channel)
        RUNTIME.deliver(mid, "\n\n".join(parts + [text]), channel, attachments, skill)
    except ValueError as e:
        HUB.notice(f"Couldn't reach {m['name']}: {e}", f"dm:{mid}")


def send_direct(mid, text, attachments=(), skill=None):
    """The user's message in an agent's inbox, delivered like typing into its CLI."""
    m = MEMBERS[mid]
    if not agent_ready(m, f"dm:{mid}"):
        return
    held = PENDING.pop(mid, [])
    if held:  # held room notifications go after the text when it starts with a skill command
        text = "\n".join([text] + held if skill else held + [text])
    deliver(mid, text, "dm", attachments, skill)


def save_attachments(mid, files):
    """Write the user's files into the agent's worktree (.attachments/, ignored by git), so the
    agent can open them with its own file tools. Images are also sent inline."""
    if len(files) > MAX_ATTACHMENTS:
        raise ValueError(f"attach at most {MAX_ATTACHMENTS} files")
    decoded = []
    for f in files:
        try:
            data = base64.b64decode(f.get("data") or "", validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(f"couldn't read {f.get('name') or 'a file'}")
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"{f.get('name')} is over {MAX_ATTACHMENT_BYTES // 2**20} MB")
        decoded.append((f, data))
    folder = RUNTIME.workspace(mid) / ATTACHMENTS
    folder.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    saved = []
    for i, (f, data) in enumerate(decoded):
        name = re.sub(r"[^\w.\- ]+", "_", Path(str(f.get("name") or "file")).name).strip(" .")[:80] or "file"
        path = folder / f"{stamp}-{i}-{name}"
        path.write_bytes(data)
        mime = f.get("type") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        if mime not in ("image/png", "image/jpeg", "image/gif", "image/webp") and mime.startswith("image/"):
            mime = "application/octet-stream"  # only formats both CLIs accept go inline
        saved.append({"name": name, "path": str(path), "rel": f"{ATTACHMENTS}/{path.name}",
                      "mime": mime, "size": len(data)})
    return saved


def load_agent_settings():
    try:
        saved = json.loads(AGENT_SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    for mid, m in MEMBERS.items():
        if is_agent(mid):
            s = {**CFG["agents"].get("settings", {}).get(mid, {}), **saved.get(mid, {})}
            if "member_model" in m:
                s["model"] = m["member_model"]
                levels = m["member_efforts"]
                if s.get("effort") not in levels:
                    s["effort"] = levels[0] if levels else None
            try:
                RUNTIME.configure(mid, s.get("model"), s.get("effort"), s.get("permission"))
            except ValueError:  # a permission mode this CLI no longer offers
                RUNTIME.configure(mid, s.get("model"), s.get("effort"))


def send_to_agent(mid, free=False):
    """Notify an agent that the room addressed it. The room itself never enters its session:
    the agent reads and answers it with its room tools."""
    m = MEMBERS.get(mid)
    if m is None or not is_agent(mid):
        return
    latest = next((x for x in reversed(HUB.messages) if in_room(x) and x["author"] != mid), None)
    if not latest or not agent_ready(m, None):
        return
    new_session_cursor(mid)
    unread = sum(1 for x in HUB.messages if in_room(x) and x["seq"] > LAST_SEEN.get(mid, 0)
                 and x["author"] != mid)
    note = (f"[Room notification] {sender_label(latest['author'])} "
            f"{'asked the whole room' if free else 'addressed you'} in #team-room (message "
            f"n={latest['seq']}; {unread} unread). Catch up with read_messages and answer there with "
            "send_message if it needs you" + (" (open question: answer only if you have something "
                                             "to add)" if free else "") + ".")
    mode = CFG["agents"].get("room_notify", "wake")
    if mode == "off":
        return
    HUB.notice(f"{display_name(latest['author'])} mentioned {m['name']} in #team-room (n={latest['seq']})"
               + (", it will see this with your next message" if mode == "next_turn" else ""),
               f"dm:{mid}")
    if mode == "next_turn":
        PENDING.setdefault(mid, []).append(note)
    else:
        deliver(mid, note, "room")


# ------------------------------------------------------------- turn-taking

def mentions(text):
    found = []
    lower = text.lower()
    if re.search(r"@(all|everyone)\b", lower):
        return [mid for mid, m in MEMBERS.items()]
    for tag in re.findall(r"@([a-z0-9_\-]+)", lower):
        for mid, m in MEMBERS.items():
            if tag in [mid, m["name"].lower(), *m.get("aliases", [])] and mid not in found:
                found.append(mid)
    return found


def available(mid):
    m = MEMBERS.get(mid)
    return bool(m and m["enabled"] and m["status"] == "online")


def pick_speaker():
    """Ask the local model who should answer when nobody was mentioned."""
    candidates = [mid for mid in MEMBERS if available(mid) and not is_remote(mid)]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    names = "\n".join(f"- {mid}: {MEMBERS[mid]['name']}, {MEMBERS[mid]['role']}" for mid in candidates)
    body = {
        "model": CFG["ollama_model"], "stream": False, "think": False, "keep_alive": "10m",
        "format": {"type": "object", "properties": {"next": {"type": "string", "enum": candidates}},
                   "required": ["next"]},
        "messages": [{"role": "user", "content":
                      f"You moderate a team chat. Members:\n{names}\n\nRecent chat:\n\n"
                      f"{transcript_text()[-4000:]}\n\nWho is best suited to reply to the user's "
                      "latest message? Answer as JSON {\"next\": id}."}],
    }
    try:
        req = urllib.request.Request(CFG["ollama_url"].rstrip("/") + "/api/chat",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            choice = json.loads(json.loads(r.read().decode("utf-8"))["message"]["content"])["next"]
        return choice if choice in candidates else candidates[0]
    except Exception:
        return candidates[0]


def ask_member(mid, free=False):
    """Get one reply from a chat-only member and post it. Returns the reply text, or None."""
    m = MEMBERS.get(mid)
    if m is None:
        return None
    if m["enabled"] and m["status"] != "online":
        m["status"] = check_member(m)
        HUB.emit_status()
    if not available(mid):
        HUB.notice(f"{m['name']} is {m['status'] if m['enabled'] else 'muted'}, skipping.")
        return None
    HUB.set_typing(mid, True)
    started = time.time()
    try:
        reply = clean_reply(m, BACKENDS[m["kind"]](m, free))
    except Exception as e:
        HUB.notice(f"{m['name']} couldn't reply: {e}")
        return None
    finally:
        HUB.set_typing(mid, False)
    if HUB.stop_flag.is_set():
        return None
    if is_pass(reply):
        if not free:  # in free-for-all, staying quiet is normal - don't announce it
            HUB.notice(f"{m['name']} passed.")
        return None
    HUB.post(mid, reply, secs=round(time.time() - started, 1))
    return reply


def dispatch(mid, free=False, reply_to=None, budget=True):
    """Give a member its turn: agents get the new room messages in their session (they reply
    later, on their own); chat members are queued for the worker."""
    if mid not in MEMBERS or not MEMBERS[mid]["enabled"] or HUB.stop_flag.is_set():
        return
    if is_remote(mid) and not remote_listening(mid):
        # Nothing can wake it: it sees this when it next reads the room. No turn spent.
        if budget and not free:
            HUB.notice(f"{MEMBERS[mid]['name']} is an external agent without a wake-up channel: "
                       "it sees this when it next reads the room.")
        return
    if budget and CFG["max_ai_replies_per_message"] is not None:  # None = unlimited
        if HUB.budget <= 0:
            HUB.notice(f"Reached {CFG['max_ai_replies_per_message']} AI turns for this message. "
                       "Send another message to continue.")
            return
        HUB.budget -= 1
    if is_agent(mid):
        send_to_agent(mid, free)
    elif is_remote(mid):
        notify_remote(mid, free)
    else:
        HUB.jobs.put(("ask", mid, free, reply_to))


def notify_remote(mid, free=False):
    """Wake an external agent through its channel bridge (room_channel.py): an event on its
    notification stream that the bridge pushes into its Claude Code session."""
    latest = next((x for x in reversed(HUB.messages) if in_room(x) and x["author"] != mid), None)
    if latest is None:
        return
    HUB.emit({"type": "remote_notify", "member": mid, "seq": latest["seq"],
              "from": sender_label(latest["author"]), "text": latest["text"][:1500],
              "free": bool(free)})


def followups(mid, reply):
    """Members this reply asks a question of (a passing '@qwen said' isn't a request)."""
    if "?" not in reply:
        return
    for other in mentions(reply):
        if other != mid:
            dispatch(other)


# ------------------------------------------------------- who is being addressed

GROUP_WORDS = re.compile(r"\b(everyone|everybody|y'?all|you all|all of you|you guys|guys|anyone|"
                         r"anybody|each of you|both of you|the rest of you|others)\b", re.I)


def named_members(text):
    """Members named in plain text (no @), e.g. 'hey codex' or "qwen's idea"."""
    lower = text.lower()
    found = []
    for mid, m in MEMBERS.items():
        names = {mid, m["name"].lower(), *m.get("aliases", [])}
        if any(re.search(rf"(?<![@\w]){re.escape(n)}\b", lower) for n in names):
            found.append(mid)
    return found


def last_ai_author():
    for m in reversed(chat_messages()[:-1]):  # skip the user's message just posted
        if m["author"] == "you":
            continue
        return m["author"]
    return None


def ask_router(text, names):
    """Which named members is the human talking TO (vs. about)? Uses the swappable router chain
    from routers.py. Returns (member ids, name of the router that decided)."""
    recent = [(sender_label(m["author"]), m["text"]) for m in chat_messages()[-8:-1]]
    labels = {mid: MEMBERS[mid]["name"] for mid in MEMBERS}
    return ROUTER.decide(text, names, recent, labels)


def resolve_addressees(text):
    """Who should answer this message? Returns (member ids or None for 'open', reason)."""
    explicit = mentions(text)
    if explicit:
        HUB.thread_with = explicit[0] if len(explicit) == 1 else None
        return explicit, "mentioned"
    if GROUP_WORDS.search(text):
        HUB.thread_with = None
        return None, "group"
    names = named_members(text)
    if names:
        addressed, HUB.last_router = ask_router(text, names)
        if addressed:
            HUB.thread_with = addressed[0] if len(addressed) == 1 else None
            return addressed, "named"
        HUB.thread_with = None
        return None, "about"
    # No names at all: if you're mid-conversation with one member, keep talking to them.
    if HUB.thread_with and HUB.thread_with == last_ai_author() and available(HUB.thread_with):
        return [HUB.thread_with], "thread"
    HUB.thread_with = None
    return None, "open"


def handle_user_message(text):
    HUB.stop_flag.clear()
    HUB.budget = CFG["max_ai_replies_per_message"] or 0
    targets, why = resolve_addressees(text)
    turn = [mid for mid in (targets or []) if mid in MEMBERS and MEMBERS[mid]["enabled"]]
    if why in ("named", "thread") and turn:
        names = " and ".join(MEMBERS[mid]["name"] for mid in turn)
        note = " (continuing your conversation)" if why == "thread" else f" · routed by {HUB.last_router}"
        HUB.notice(f"to {names}{note}")

    if not turn and HUB.mode == "free":
        # Free-for-all: everyone sees the message and decides alone whether to reply.
        everyone = [mid for mid in MEMBERS if MEMBERS[mid]["enabled"]]
        if not everyone:
            HUB.notice("Every member is muted." if MEMBERS else
                       "No members yet. Connect an external agent (see Add member).")
            return
        for mid in everyone:
            dispatch(mid, free=True)
        return
    if not turn:
        pick = pick_speaker()
        if not pick:
            HUB.notice("No member the room can call on is online. External agents see the "
                       "room when they read it." if MEMBERS else
                       "No members yet. Connect an external agent (see Add member).")
            return
        turn = [pick]
    for mid in turn:
        dispatch(mid)


def worker():
    while True:
        job = HUB.jobs.get()
        try:
            if job[0] == "user":
                handle_user_message(job[1])
            else:
                _, mid, free, reply_to = job
                if HUB.stop_flag.is_set():
                    continue
                reply = ask_member(mid, free)
                if reply:
                    followups(mid, reply)
                    if reply_to and reply_to in MEMBERS:
                        send_to_agent(reply_to)  # answer the agent that asked
        except Exception as e:
            HUB.notice(f"Something went wrong: {e}")


# ------------------------------------------------------------- service API

class ChatService:
    """Everything a web layer needs, with no web framework in sight.

    Web layers (src/web/*.py) receive one of these and only translate HTTP to these calls,
    so the framework can be swapped without touching the room logic.
    """

    host = CFG["host"]
    port = CFG["port"]

    def __init__(self, port=None):
        global RUNTIME
        if port is not None:
            self.port = port
        local = self.host in ("127.0.0.1", "localhost")
        callback = f"http://127.0.0.1:{self.port}/api/agent" if local else None
        RUNTIME = AgentRuntime(HERE.parent, AGENT_HOME, callback, on_agent_event, CFG["agents"])
        for m in MEMBERS.values():
            if is_agent(m["id"]):
                RUNTIME.register(m["id"], m["kind"])
        load_agent_settings()

    remote = REMOTE  # web/mcp_remote.py keeps OAuth clients and tokens here
    remote_enabled = bool(CFG.get("remote", {}).get("enabled", True))

    def start(self):
        WORKDIR.mkdir(exist_ok=True)
        threading.Thread(target=refresh_status, daemon=True).start()
        threading.Thread(target=self._remote_presence, daemon=True).start()
        threading.Thread(target=worker, daemon=True).start()
        with HUB.cond:
            update_digest(HUB.messages)  # catch up on anything older than the window since last run

    def shutdown(self):
        RUNTIME.close_all()

    # External CLI agents (web/mcp_remote.py): one anonymous member per signed-in username.

    def is_remote(self, mid):
        return is_remote(mid)

    def remote_sign_in(self, username):
        """The username a human picked on the /mcp sign-in page. A new one joins the roster; one
        an external session already uses signs in as that session again. Returns the handle."""
        global MEMBERS
        name = str(username or "").strip()
        handle = name.lower()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", handle):
            raise ValueError("Use 1 to 31 letters, digits, - or _, starting with a letter.")
        with member_lock:
            if is_remote(handle):
                return handle
            used = {"user", "you", "all", "everyone", "new", "system"}
            for member in MEMBERS.values():
                used.update([member["id"], member["name"].lower(), *member.get("aliases", [])])
            if handle in used:
                raise ValueError("That username is already taken by another member.")
            record = {"id": handle, "kind": "remote", "name": name, "color": "#5b8def", "bio": "",
                      "role": "an external agent: a CLI connected to the room over MCP.",
                      "joined": datetime.now().isoformat(timespec="seconds")}
            save_record(handle, record)
            MEMBERS = {**MEMBERS, handle: {"enabled": True, "status": "offline", **record}}
        HUB.notice(f"{name} joined the room as an external agent (@{handle}).")
        HUB.emit_status()
        return handle

    def remote_activity(self, mid, stream=0, closed=False):
        """A request from an external session (see mcp_remote.Presence): keeps its status."""
        if not is_remote(mid):
            return
        REMOTE.touch(mid, stream, closed)
        self._remote_status(mid)

    def remote_listener(self, mid, delta):
        """A wake-up bridge opened (+1) or closed (-1) its notification stream."""
        with HUB.cond:
            LISTENERS[mid] = max(0, LISTENERS.get(mid, 0) + delta)
        HUB.emit_status()

    def event_cursor(self):
        with HUB.cond:
            return len(HUB.events)

    def remote_notifications(self, mid, cursor, timeout=15.0):
        """Block up to `timeout` s for wake-ups for this member after `cursor`.
        Returns (notifications, new cursor)."""
        new, cursor = self.events_since(cursor, timeout)
        return [e for e in new if e.get("type") == "remote_notify" and e.get("member") == mid], cursor

    def _remote_status(self, mid):
        m = MEMBERS.get(mid)
        status = "online" if REMOTE.online(mid) else "offline"
        if m is not None and m["status"] not in (status, "checking"):
            m["status"] = status
            HUB.emit_status()

    def _remote_presence(self):
        """Re-check external sessions' status now and then (a safety net: it changes when their
        event stream opens or closes)."""
        while True:
            time.sleep(30)
            for mid in [k for k in MEMBERS if is_remote(k)]:
                self._remote_status(mid)

    def index_html(self):
        return (STATIC / "groupchat.html").read_bytes()

    def state(self):
        with HUB.cond:
            channels = {}
            for m in HUB.messages:
                channels.setdefault(m.get("channel"), []).append(m)
            messages = sorted((m for msgs in channels.values() for m in msgs[-200:]),
                              key=lambda m: m["seq"])
            return {"messages": messages, "members": HUB.members_public(),
                    "mode": HUB.mode, "max_turns": CFG["max_ai_replies_per_message"],
                    "typing": sorted(HUB.typing), "cursor": len(HUB.events)}

    def events_since(self, cursor, timeout=15.0):
        """Block up to `timeout` s for events after `cursor`. Returns (events, new cursor)."""
        with HUB.cond:
            if len(HUB.events) <= cursor:
                HUB.cond.wait(timeout=timeout)
            new = HUB.events[cursor:]
        return new, cursor + len(new)

    def send(self, text):
        text = str(text or "").strip()
        if not text:
            raise ValueError("empty message")
        HUB.post("you", text)
        HUB.jobs.put(("user", text))

    def stop(self):
        HUB.stop_flag.set()
        while not HUB.jobs.empty():
            HUB.jobs.get_nowait()
        for mid in MEMBERS:
            if is_agent(mid):
                RUNTIME.interrupt(mid, "room")  # direct inboxes have their own Stop
        HUB.notice("Stopped.")

    def direct(self, agent, text, attachments=None, skill=None):
        """Send the user's private message to one coding agent's inbox, optionally with files
        (dicts with "name", "type" and base64 "data") and a skill from agent_options()."""
        if agent not in MEMBERS or not is_agent(agent):
            raise KeyError("unknown agent")
        text = str(text or "").strip()
        picked = None
        if skill:
            picked = next((s for s in RUNTIME.choices(agent)["skills"] if s["name"] == skill), None)
            if not picked:
                raise ValueError(f"{MEMBERS[agent]['name']} has no skill named '{skill}'")
        if not text and not attachments and not picked:
            raise ValueError("empty message")
        files = save_attachments(agent, attachments) if attachments else []
        extra = {}
        if files:
            extra["attachments"] = [{k: f[k] for k in ("name", "rel", "mime", "size")} for f in files]
        if picked:
            extra["skill"] = picked["name"]
        HUB.post("you", text, channel=f"dm:{agent}", **extra)
        text = text or ("See the attached files." if files else "")  # a skill alone runs as is
        threading.Thread(target=send_direct, args=(agent, text, files, picked), daemon=True).start()

    def approve(self, agent, approval_id, choice):
        """Answer an agent's permission prompt: "allow", "allow_session" or "deny"."""
        if choice not in ("allow", "allow_session", "deny"):
            raise ValueError("choice must be allow, allow_session or deny")
        owner, msg = APPROVALS.get(approval_id, (None, None))
        if owner != agent:
            raise KeyError("that request is no longer waiting")
        try:
            RUNTIME.answer(agent, approval_id, choice)
        except KeyError:
            settle_approval(approval_id, "expired")
            raise
        settle_approval(approval_id, choice)

    def member_catalog(self):
        from agents import FALLBACK
        catalogs = {}
        for kind in (k for k in AGENT_KINDS if k in MEMBER_KINDS):
            models = {m["id"]: m for m in FALLBACK[kind]["models"]}
            for mid, member in tuple(MEMBERS.items()):
                if member["kind"] == kind:
                    models.update({m["id"]: m for m in RUNTIME.choices(mid)["models"]})
            catalogs[kind] = list(models.values())
        return catalogs

    def configure_member(self, data, existing=None):
        global MEMBERS
        mid = data["handle"].strip().lower()
        name = data["name"].strip()
        kind, model, levels = data["provider"], data["model"], data["efforts"]
        if kind not in MEMBER_KINDS or kind not in AGENT_KINDS:
            raise ValueError("Spawned agents of this kind are off (groupchat.member_kinds).")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", mid) or mid.split("-")[0] in (
                "con", "nul", "prn", "aux") or re.fullmatch(r"(com|lpt)[0-9]", mid):
            raise ValueError("Choose a valid handle starting with a letter.")
        if not name or not data["personality"].strip():
            raise ValueError("Enter a display name and personality.")
        with member_lock:
            used = {"user", "you", "all", "everyone", "new", "system"}
            for member in MEMBERS.values():
                used.update([member["id"], member["name"].lower(), *member.get("aliases", [])])
            if existing is not None:
                old = MEMBERS[existing]
                if mid != existing or kind != old["kind"] or not is_agent(mid):
                    raise ValueError("The provider and handle identify this member.")
                used = {value.lower() for key, m in MEMBERS.items() if key != existing
                        for value in (key, m["name"], *m.get("aliases", []))} | {
                            "user", "you", "all", "everyone", "new", "system"}
            if (existing is None and mid in used) or name.lower() in used:
                raise ValueError("That handle or display name is already in use.")
            options = self.member_catalog().get(kind, [])
            selected = next((m for m in options if m["id"] == model), None)
            if selected is None:
                raise ValueError("Select a model from this provider's catalog.")
            supported = selected.get("efforts") or []
            if supported:
                if not 1 <= len(levels) <= 3 or not any(
                        supported[i:i + len(levels)] == levels for i in range(len(supported))):
                    raise ValueError("Select one to three consecutive supported effort levels.")
            elif levels:
                raise ValueError("This model has no selectable effort levels.")
            record = {"id": mid, "kind": kind, "name": name, "role": data["personality"].strip(),
                      "member_model": model, "member_efforts": levels, "color": "#59856b", "bio": ""}
            prior = MEMBERS.get(mid, {})
            for field in ("color", "bio"):
                if field in prior:
                    record[field] = prior[field]
            save_record(mid, record)
            if existing is None:
                RUNTIME.register(mid, kind)
            settings = RUNTIME.choices(mid)["settings"]
            effort = settings["effort"] if settings["effort"] in levels else next(iter(levels), None)
            RUNTIME.configure(mid, model, effort, settings["permission"])
            MEMBERS = {**MEMBERS, mid: {"status": "checking", "enabled": True, **prior, **record}}
        HUB.emit({"type": "agent_options", "id": mid})
        HUB.emit_status()
        def check():
            MEMBERS[mid]["status"] = check_member(MEMBERS[mid])
            HUB.emit_status()
        if existing is None:
            threading.Thread(target=check, daemon=True).start()
        return {"id": mid}

    def remove_member(self, mid):
        """Take a member off the roster. Its chat history, worktree and branch are kept."""
        global MEMBERS
        if mid not in MEMBERS:
            raise KeyError("unknown member")
        HUB.set_typing(mid, False)
        if is_agent(mid):
            expire_approvals(mid)
            if mid in RUNTIME.agents:
                RUNTIME.unregister(mid)
        if is_remote(mid):
            REMOTE.remove_member(mid)  # its tokens stop working; the CLI has to sign in again
        with member_lock:
            if mid in {m["id"] for m in CFG["members"]}:
                save_record(mid, {"removed": True})
            else:
                forget_record(mid)
            MEMBERS = {k: v for k, v in MEMBERS.items() if k != mid}
            if HUB.thread_with == mid:
                HUB.thread_with = None
            for state in (LAST_SEEN, LAST_TEXT, PENDING):
                state.pop(mid, None)
            DIGEST_SEEN.discard(mid)
            try:
                saved = json.loads(AGENT_SETTINGS.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = {}
            if saved.pop(mid, None) is not None:
                AGENT_SETTINGS.write_text(json.dumps(saved, indent=2), encoding="utf-8")
        HUB.emit_status()
        return {"id": mid, "removed": True}

    def customize_profile(self, mid, bio, color):
        with member_lock:
            member = MEMBERS[mid]
            if len(bio) > 2000 or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                raise ValueError("Use a six-digit color and a bio of up to 2000 characters.")
            save_record(mid, {**member_records.get(mid, {}), "bio": bio, "color": color})
            member.update(bio=bio, color=color)
        HUB.emit_status()
        return {"id": mid}

    def own_profile(self, token, changes=None):
        return self.member_profile(RUNTIME.authenticate(token), changes)

    def member_profile(self, mid, changes=None):
        if changes is not None:
            self.customize_profile(mid, **changes)
        return self.profile(mid)

    def agent_options(self, agent):
        """The inbox's pickers: the agent's model/effort settings and what it can choose from."""
        if agent not in MEMBERS or not is_agent(agent):
            raise KeyError("unknown agent")
        options = RUNTIME.choices(agent)
        m = MEMBERS[agent]
        if "member_model" in m:
            options.update(fixed_model=m["member_model"], member_efforts=m["member_efforts"])
        return options

    def set_agent_settings(self, agent, model=None, effort=None, permission=None):
        """Pick the agent's model, reasoning effort and permission mode (empty = the user's own
        CLI setting). A running session switches from its next turn; kept across restarts."""
        if agent not in MEMBERS or not is_agent(agent):
            raise KeyError("unknown agent")
        model, effort, permission = (str(v).strip() or None if v else None
                                     for v in (model, effort, permission))
        member = MEMBERS[agent]
        if "member_model" in member:
            if model != member["member_model"] or effort not in (member["member_efforts"] or [None]):
                raise ValueError("Use this member's assigned model and effort range.")
        before = RUNTIME.choices(agent)["settings"]
        if "member_model" not in member and model != before["model"]:
            raise ValueError("Assign a model on the member profile.")
        if model and not re.fullmatch(r"[\w.\-:\[\]/]{1,80}", model):
            raise ValueError("that doesn't look like a model name")
        if effort and not re.fullmatch(r"[a-z]{1,16}", effort):
            raise ValueError("that doesn't look like an effort level")
        RUNTIME.configure(agent, model, effort, permission)
        try:
            saved = json.loads(AGENT_SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        saved[agent] = {"model": model, "effort": effort, "permission": permission}
        DATA.mkdir(exist_ok=True)
        AGENT_SETTINGS.write_text(json.dumps(saved, indent=2), encoding="utf-8")
        name = MEMBERS[agent]["name"]
        when = "from its next turn" if RUNTIME.running(agent) else "when its session starts"
        if (before["model"], before["effort"]) != (model, effort):
            HUB.notice(f"{name} will use model {model or 'default'}, effort {effort or 'default'} ({when}).",
                       f"dm:{agent}")
        if before["permission"] != permission:
            label = next((p["name"] for p in RUNTIME.choices(agent)["permissions"] if p["id"] == permission),
                         "your CLI setting")
            HUB.notice(f"{name} permissions: {label} ({when}).", f"dm:{agent}")
        HUB.emit({"type": "agent_options", "id": agent})
        return RUNTIME.choices(agent)

    def stop_agent(self, agent):
        """Stop whatever the agent is doing (an inbox or a room turn) and everything queued."""
        if agent not in MEMBERS or not is_agent(agent):
            raise KeyError("unknown agent")
        RUNTIME.interrupt(agent)  # the session denies any prompt still waiting
        for approval_id, (owner, _) in list(APPROVALS.items()):
            if owner == agent:
                settle_approval(approval_id, "deny")
        HUB.notice("Stopped.", f"dm:{agent}")

    def profile(self, member_id):
        """Everything the member's hover card shows: identity, session telemetry, branch, room."""
        if member_id not in MEMBERS:
            raise KeyError("unknown member")
        m = MEMBERS[member_id]
        card = next(x for x in HUB.members_public() if x["id"] == member_id)
        with HUB.cond:
            room = [x for x in HUB.messages if in_room(x)]
        posts = [x for x in room if x["author"] == member_id]
        card.update(bio=m.get("bio", ""), member_model=m.get("member_model"),
                    member_efforts=m.get("member_efforts"), url=f"/members/{member_id}")
        card["room"] = {"posts": len(posts), "last_post": posts[-1]["ts"] if posts else None}
        if is_agent(member_id):
            card["connection"] = {"claude": "Claude Code CLI", "codex": "Codex CLI (app-server)"}[m["kind"]]
            card["billing"] = "your subscription"
            card["stats"] = RUNTIME.stats(member_id)
            card["git"] = RUNTIME.git_summary(member_id, CFG["agents"].get("base_branch", "main"))
            card["room"]["unread"] = sum(1 for x in room if x["seq"] > LAST_SEEN.get(member_id, 0)
                                         and x["author"] != member_id)
            card["room"]["notify"] = CFG["agents"].get("room_notify", "wake")
            with HUB.cond:
                card["inbox"] = sum(1 for x in HUB.messages
                                    if x.get("channel") == f"dm:{member_id}" and x["kind"] == "message")
        elif is_remote(member_id):
            card["connection"] = "External CLI over MCP (OAuth)"
            card["billing"] = "its own account"
            card["stats"] = {"last_seen": REMOTE.last_seen(member_id), "joined": m.get("joined"),
                             "listening": remote_listening(member_id)}
            card["channel_script"] = str(HERE / "room_channel.py")
            card["codex_bridge_script"] = str(HERE / "room_codex_bridge.py")
            card["room"]["unread"] = sum(1 for x in room if x["seq"] > LAST_SEEN.get(member_id, 0)
                                         and x["author"] != member_id)
        else:
            card["connection"] = f"Ollama at {CFG['ollama_url']}"
            card["billing"] = "local, free"
            card["stats"] = {"model": m.get("model", CFG["ollama_model"])}
            secs = [x["secs"] for x in posts if x.get("secs")]
            card["room"]["avg_reply_secs"] = round(sum(secs) / len(secs), 1) if secs else None
        return card

    def end_agents(self):
        RUNTIME.close_all()
        for mid in MEMBERS:
            expire_approvals(mid)
        HUB.notice("Agent sessions ended. Their worktrees and branches are kept.")

    def reset(self, channel=None):
        if channel is not None and (not channel.startswith("dm:") or channel[3:] not in MEMBERS):
            raise KeyError("unknown channel")
        HUB.reset(channel)

    def set_member(self, member_id, enabled):
        if member_id not in MEMBERS:
            raise KeyError("unknown member")
        MEMBERS[member_id]["enabled"] = bool(enabled)
        HUB.emit_status()

    def set_mode(self, mode):
        if mode not in ("moderated", "free"):
            raise ValueError("mode must be 'moderated' or 'free'")
        HUB.mode = mode
        HUB.emit({"type": "mode", "mode": mode})

    def set_max_turns(self, count):
        """Change how many AI turns may follow each human message (None = unlimited).
        Applies at once, also to the message in progress, and is saved."""
        if count is not None:
            count = int(count)
            if not 1 <= count <= 10000:
                raise ValueError("the AI turn limit must be between 1 and 10000, or unlimited")
        old = CFG["max_ai_replies_per_message"]
        CFG["max_ai_replies_per_message"] = count
        if count is not None:
            with HUB.cond:  # the current message gets the difference too
                HUB.budget = count if old is None else max(0, HUB.budget + count - old)
        try:
            saved = json.loads(ROOM_SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        saved["max_ai_replies_per_message"] = count
        DATA.mkdir(exist_ok=True)
        ROOM_SETTINGS.write_text(json.dumps(saved, indent=2), encoding="utf-8")
        HUB.emit({"type": "max_turns", "max_turns": count})

    def refresh(self):
        threading.Thread(target=refresh_status, daemon=True).start()

    # Calls from the agents' room tools. Spawned agents (room_mcp.py) pass their session `token`;
    # external agents (web/mcp_remote.py) call the member_* versions with their member id.

    def agent_send(self, token, to, text):
        return self.member_send(RUNTIME.authenticate(token), to, text)

    def agent_read(self, token, include_digest=False):
        return self.member_read(RUNTIME.authenticate(token), include_digest)

    def agent_earlier(self, token, before, count=10, query=None):
        return self.member_earlier(RUNTIME.authenticate(token), before, count, query)

    def agent_members(self, token):
        return self.member_list(RUNTIME.authenticate(token))

    def member_list(self, agent):
        """The agents' list_members: who else is in the room right now. Offline members are left
        out; their records and history stay. The caller is left out of `members` and described
        under `you`, because agents read their own entry in a list as someone else."""
        me = MEMBERS.get(agent, {})
        out = [{"id": "user", "name": HUMAN_LABEL, "kind": "human"}]
        for m in HUB.members_public():
            status = m["status"]
            if m["id"] == agent or status == "offline":
                continue
            if not m["enabled"]:
                status = "muted"
            elif m["agent"] and m.get("busy"):
                status = "working"
            elif m["agent"] and m.get("session") == "running":
                status = "running"
            out.append({"id": m["id"], "name": m["name"], "kind": m["kind"], "role": m["role"],
                        "status": status})
        return {"you": {"id": agent, "name": me.get("name", agent),
                        "note": "This is you. You are not in the members list."},
                "members": out,
                "note": "These are the OTHER members online now. Address one by its id with "
                        "send_message, or 'all'. An external agent (kind remote) is woken by the "
                        "room only if it runs the room-channel bridge; otherwise it sees messages "
                        "when it next reads the room."}

    def member_send(self, agent, to, text):
        text = str(text or "").strip()
        if not text or len(text) > 12000:
            raise ValueError("Write a message between 1 and 12,000 characters.")
        if to not in (*MEMBERS, "user", "all") or to == agent:
            raise ValueError("Choose a member, 'user' or 'all'.")
        msg = HUB.post(agent, text, to=to)
        targets = [mid for mid in MEMBERS if mid != agent] if to == "all" else [to] if to in MEMBERS else []
        for mid in targets:
            if is_agent(mid):
                dispatch(mid, budget=False)
            elif is_remote(mid):
                # External agents reply on their own when woken, so these turns count toward
                # max_ai_replies_per_message: two of them can't keep waking each other forever.
                dispatch(mid, budget=True)
            else:
                dispatch(mid, reply_to=agent, budget=False)
        return {"seq": msg["seq"]}

    @staticmethod
    def _room_page(agent, msgs):
        return [{"seq": m["seq"], "from": sender_label(m["author"], MEMBERS[agent]),
                 "to": m.get("to"), "text": m["text"][:4000]} for m in msgs]

    def member_read(self, agent, include_digest=False):
        """The agent's read_messages: its latest unread room messages, the way a person catches
        up. Older unread ones are skipped (and counted); read_earlier scrolls back to them.
        Everything up to the newest message counts as read afterwards.

        The room digest is opt-in and only in room turns, never in the inbox: a mention about
        something unrelated can be answered from the mention itself, so background is added only
        when the agent asks for it. The first room read of a session says that one exists.
        External agents have no turns, so they can always ask for it."""
        # One section, so a room reset can't land between the snapshot, the cursor update and
        # the digest read.
        with HUB.cond:
            room = [m for m in HUB.messages if in_room(m)]
            start = LAST_SEEN.get(agent, 0)
            unread = [m for m in room if m["seq"] > start]
            page = unread[-max(1, int(CFG["agents"].get("catch_up", 10))):]
            if room:
                LAST_SEEN[agent] = max(start, room[-1]["seq"])
            skipped = len(unread) - len(page)
            out = {"messages": self._room_page(agent, page), "skipped_unread": skipped,
                   "has_earlier": bool(page) and room[0]["seq"] < page[0]["seq"]}
            if out["has_earlier"]:
                out["earlier_before"] = page[0]["seq"]
            if not unread:
                out["note"] = "Nothing new in the room."
            room_turn = is_remote(agent) or RUNTIME.info(agent)["turn"] == "room"
            if include_digest and not room_turn:
                out["digest_note"] = "The room digest is only available during a room turn."
            elif room_turn and (include_digest or agent not in DIGEST_SEEN):
                digest = current_digest()
                if digest and include_digest:
                    out["digest"] = {"through_seq": digest["through_seq"], "text": digest["text"],
                                     "note": "A summary of the room up to message through_seq. Use "
                                             "read_earlier (with a search word) for the exact "
                                             "wording of anything it cites by its number. Messages "
                                             "between through_seq and the first message shown may "
                                             "be skipped; read_earlier can fetch them."}
                    DIGEST_SEEN.add(agent)
                elif digest:
                    out["digest_note"] = (
                        f"A summary of the room up to message {digest['through_seq']} exists. If "
                        "you need that background for this turn, call "
                        "read_messages(include_digest=true). For an unrelated mention, the "
                        "mention and the message it answers are enough.")
                    DIGEST_SEEN.add(agent)
        return out

    def member_earlier(self, agent, before, count=10, query=None):
        """The agent's read_earlier: the `count` room messages just before seq `before`, oldest
        first; `query` keeps only those containing it. Doesn't move the read position."""
        count = min(max(1, int(count or 10)), 30)
        needle = (query or "").strip().lower()
        with HUB.cond:
            older = [m for m in HUB.messages if in_room(m) and m["seq"] < int(before)
                     and (not needle or needle in m["text"].lower())]
        page = older[-count:]
        out = {"messages": self._room_page(agent, page), "has_earlier": len(older) > len(page)}
        if out["has_earlier"]:
            out["earlier_before"] = page[0]["seq"]
        if not page:
            out["note"] = "No earlier messages" + (f" containing {query!r}." if needle else ".")
        return out


RUNTIME = None  # AgentRuntime, created by ChatService


# ------------------------------------------------------------------ web layers

WEB_LAYERS = {
    "fastapi": "web.fastapi_server",  # needs fastapi + uvicorn (in .venv)
}


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    import argparse
    import importlib

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, help="Override the configured HTTP port.")
    args = parser.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")

    name = CFG.get("web", "fastapi")
    if name not in WEB_LAYERS:
        sys.exit(f"unknown web layer '{name}'; options: {', '.join(WEB_LAYERS)}")
    try:
        layer = importlib.import_module(WEB_LAYERS[name])
    except ImportError as e:
        sys.exit(f"web layer '{name}' can't load ({e}). Run with the project's .venv: "
                 ".venv/Scripts/python src/groupchat.py")
    service = ChatService(args.port)
    service.start()
    print(f"team room running at http://{service.host}:{service.port}  "
          f"(web layer: {name}, Ctrl+C to stop)")
    try:
        layer.serve(service)
    finally:
        service.shutdown()


if __name__ == "__main__":
    main()
