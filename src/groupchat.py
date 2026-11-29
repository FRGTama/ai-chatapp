"""Team room: you, coding agents and a local chat model in one local web page.

Members join through official tools signed in with your own accounts:
  Claude -> Claude Code CLI, a long-running coding session in its own Git worktree
  Codex  -> OpenAI Codex CLI (app-server), a long-running coding session in its own worktree
  Qwen   -> Ollama, a chat-only member

Like developers on a team, each coding agent works in its own environment and comes to the room
to ask, answer and discuss. Agents start on the first message addressed to them and keep their
context until their session ends. They use the room tools (room_mcp.py) to message a teammate.
Each agent also has a private inbox with the user (channel "dm:<id>"), like using its CLI
directly: the same session, so it remembers both, with its tool steps shown as they happen.

Turn-taking: @mention someone to make them answer, @all for everyone. Plain names, follow-ups
and the swappable router (routers.py) decide who you're talking to; with nobody addressed, the
mode decides. A per-message budget stops AIs from looping forever.

The room logic here is framework-free; the HTTP layer lives in src/web/ (FastAPI).

Run:  .venv/Scripts/python src/groupchat.py   then open http://127.0.0.1:8765
"""

import json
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

from agents import AgentRuntime
from routers import build_router

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
STATIC = HERE / "static"
LOG = DATA / "groupchat.jsonl"
AGENT_HOME = DATA / "agents"  # one worktree per coding agent, plus .run/ for logs
WORKDIR = Path(tempfile.gettempdir()) / "groupchat-agents"  # empty folder for CLI status checks

DEFAULTS = {
    "host": "127.0.0.1",
    "port": 8765,
    "max_ai_replies_per_message": 4,
    "history_messages": 30,
    # Who a message naming members (without @) is addressed to. Routers are tried in order;
    # see routers.py. Options: laya_url, laya_threshold, rules_head_words, timeout.
    "router": {"chain": ["ollama", "rules"]},
    # HTTP layer (src/web/, see WEB_LAYERS). "fastapi" needs fastapi + uvicorn (in .venv).
    "web": "fastapi",
    # Coding agents: "claude_exe"/"codex_exe" override the CLI paths.
    "agents": {},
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
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    gc = {**DEFAULTS, **cfg.get("groupchat", {})}
    gc["ollama_url"] = cfg.get("ollama_url", "http://localhost:11434")
    gc["ollama_model"] = gc.get("ollama_model", cfg.get("model", "qwen3.5:4b"))
    gc["num_ctx"] = cfg.get("num_ctx", 8192)
    return gc


CFG = load_config()
MEMBERS = {m["id"]: {**m, "enabled": m.get("enabled", True), "status": "checking"} for m in CFG["members"]}
# Router chain from config (see routers.py); each falls back to the next, ending on "rules".
ROUTER = build_router({"ollama_url": CFG["ollama_url"], "ollama_model": CFG["ollama_model"],
                       **CFG.get("router", {})})


def is_agent(mid):
    return MEMBERS[mid]["kind"] in AGENT_KINDS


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
        self.mode = CFG.get("mode", "moderated")  # "moderated" or "free"
        self.thread_with = None  # member the user is currently talking to one-on-one
        self.last_router = None  # which router made the last addressing decision
        self.budget = 0  # AI turns left for the current human message
        self.seq = 0
        self.log_lock = threading.Lock()
        DATA.mkdir(exist_ok=True)
        if LOG.exists():
            for line in LOG.read_text(encoding="utf-8").splitlines()[-1000:]:
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self.seq += 1
                msg["seq"] = self.seq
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
        if kind in ("message", "step"):
            with self.log_lock, open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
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
            out.append(item)
        return out

    def emit_status(self):
        self.emit({"type": "status", "members": self.members_public()})

    def reset(self, channel=None):
        """Clear one channel (None = the room), keeping the others."""
        with self.cond:
            self.messages = [m for m in self.messages if m.get("channel") != channel]
            kept = [m for m in self.messages if m["kind"] in ("message", "step")]
        if channel is None:
            self.thread_with = None
            LAST_SEEN.clear()
        with self.log_lock, open(LOG, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(m, ensure_ascii=False) + "\n" for m in kept)
        self.emit({"type": "reset", "channel": channel})


HUB = Hub()


# ------------------------------------------------------------- availability

def run(cmd, stdin=None, timeout=60):
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, cwd=WORKDIR)


def check_member(m):
    try:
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
    "claude": "You are a long-running Claude Code session working in your own Git worktree. You "
              "can read and edit files there, but you can't run commands (no shell, no git).",
    "codex": "You are a long-running OpenAI Codex session working in your own Git worktree. You "
             "can read and edit files there and run commands inside your sandbox.",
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
    return (f"Chat so far:\n\n{transcript_text(m)}\n\n"
            f"{last}Write {m['name']}'s next message now (or PASS).")


def agent_brief(m):
    """Sent once at the start of each agent session."""
    info = RUNTIME.info(m["id"])
    return (
        f"You are {m['name']}, a coding agent on a small team that shares one chat room. The "
        f"members are the human user (the lead, shown as '{HUMAN_LABEL}') and: {roster(m)}.\n"
        f"Your setup: {CAPABILITIES[m['kind']]} Your worktree is {info['worktree'] or 'your current folder'} "
        f"on branch {info['branch'] or 'feat/agent-' + m['id']}. The other coding agents have their "
        "own worktrees; work only in yours and follow the repository's AGENTS.md rules. Leave your "
        "changes in your worktree for the human to review; don't push, and don't touch other branches.\n\n"
        "How the room works:\n"
        "- Room messages reach you as [Room] blocks. Each <message from=\"...\"> shows its TRUE sender.\n"
        "- The user may also message you privately; those arrive as [Direct] blocks, and your replies "
        "to them stay private. Treat them like the user typing into your CLI.\n"
        "- Your normal replies are posted to the room for everyone. Keep them chat-sized: progress, "
        "results, questions and summaries, not full logs.\n"
        "- To talk to one teammate, use the room tool send_message (to: claude, codex, qwen, user or "
        "all). Use read_messages to catch up on room history.\n"
        "- Like a developer: when you run into someone else's code, a shared interface or an unclear "
        "requirement, ask in the room instead of guessing.\n"
        "- If a message needs nothing from you, reply with exactly: PASS"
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

LAST_SEEN = {}  # agent id -> seq of the last room message it was given


LAST_TEXT = {}  # agent id -> its last text in a direct turn (Claude repeats it as the result)


def on_agent_event(agent, kind, text, channel=None):
    m = MEMBERS[agent]
    dm = f"dm:{agent}" if channel == "dm" else None
    where = {"channel": dm} if dm else {}
    if kind == "state":
        info = RUNTIME.info(agent)
        HUB.set_typing(agent, info["busy"] and info["turn"] == "room")
        HUB.emit_status()
    elif kind == "text":
        if dm:  # in the room only the final reply is posted; in the inbox show it as it comes
            LAST_TEXT[agent] = text.strip()
            HUB.post(agent, clean_reply(m, text)[:12000], **where)
    elif kind == "step":
        if dm:
            HUB.post(agent, text[:400], "step", **where)
    elif kind in ("message", "result"):
        if kind == "result" and dm and LAST_TEXT.pop(agent, None) == (text or "").strip():
            return  # already shown as its last text
        reply = clean_reply(m, text)
        if is_pass(reply) or (not dm and HUB.stop_flag.is_set()):
            return
        HUB.post(agent, reply[:12000], **where)
        if not dm:
            followups(agent, reply)
    elif kind == "error":
        HUB.notice(f"{m['name']}: {text[:800]}", dm)
    elif kind == "exit":
        HUB.notice(f"{m['name']}'s session ended ({text[:300]}). Its log is in "
                   f"src/data/agents/.run/{agent}.log.", dm)


def send_direct(mid, text):
    """The user's private message to one agent, delivered like typing into its CLI."""
    m = MEMBERS[mid]
    channel = f"dm:{mid}"
    if m["status"] != "online":
        m["status"] = check_member(m)
        HUB.emit_status()
    if m["status"] != "online":
        HUB.notice(f"{m['name']} is {m['status']}.", channel)
        return
    parts = [] if RUNTIME.running(mid) else [agent_brief(m)]
    parts.append("[Direct] A private message from the user. Only the user sees your reply; nothing "
                 "here is posted to the room.\n\n" + text)
    try:
        RUNTIME.deliver(mid, "\n\n".join(parts), "dm")
    except ValueError as e:
        HUB.notice(f"Couldn't reach {m['name']}: {e}", channel)


def send_to_agent(mid, free=False):
    """Hand an agent everything new in the room since it last heard, ending on the latest."""
    m = MEMBERS[mid]
    if m["status"] != "online":  # status may be stale (e.g. just signed in)
        m["status"] = check_member(m)
        HUB.emit_status()
    if m["status"] != "online":
        HUB.notice(f"{m['name']} is {m['status']}, skipping.")
        return
    seen = LAST_SEEN.get(mid, 0)
    new = [x for x in HUB.messages if in_room(x) and x["seq"] > seen and x["author"] != mid]
    if not new:
        return
    *context, latest = new
    parts = [] if RUNTIME.running(mid) else [agent_brief(m)]
    if context:
        parts.append("[Room] Messages since you last heard from the room:\n" + wrap(context[-10:], m, 1500))
    parts.append("[Room] New message:\n" + wrap([latest], m, 12000))
    if free:
        parts.append("(Open question to the whole room: reply only if you have something to add, "
                     "otherwise reply PASS.)")
    LAST_SEEN[mid] = latest["seq"]
    try:
        RUNTIME.deliver(mid, "\n\n".join(parts), "room")
    except ValueError as e:
        HUB.notice(f"Couldn't reach {m['name']}: {e}")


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
    candidates = [mid for mid in MEMBERS if available(mid)]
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
    m = MEMBERS[mid]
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
    if not MEMBERS[mid]["enabled"] or HUB.stop_flag.is_set():
        return
    if budget:
        if HUB.budget <= 0:
            HUB.notice(f"Reached {CFG['max_ai_replies_per_message']} AI turns for this message. "
                       "Send another message to continue.")
            return
        HUB.budget -= 1
    if is_agent(mid):
        send_to_agent(mid, free)
    else:
        HUB.jobs.put(("ask", mid, free, reply_to))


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
    HUB.budget = CFG["max_ai_replies_per_message"]
    targets, why = resolve_addressees(text)
    turn = [mid for mid in (targets or []) if MEMBERS[mid]["enabled"]]
    if why in ("named", "thread") and turn:
        names = " and ".join(MEMBERS[mid]["name"] for mid in turn)
        note = " (continuing your conversation)" if why == "thread" else f" · routed by {HUB.last_router}"
        HUB.notice(f"to {names}{note}")

    if not turn and HUB.mode == "free":
        # Free-for-all: everyone sees the message and decides alone whether to reply.
        everyone = [mid for mid in MEMBERS if MEMBERS[mid]["enabled"]]
        if not everyone:
            HUB.notice("Every member is muted.")
            return
        for mid in everyone:
            dispatch(mid, free=True)
        return
    if not turn:
        pick = pick_speaker()
        if not pick:
            HUB.notice("No AI member is online. Check the member list on the right.")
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

    def start(self):
        WORKDIR.mkdir(exist_ok=True)
        threading.Thread(target=refresh_status, daemon=True).start()
        threading.Thread(target=worker, daemon=True).start()

    def shutdown(self):
        RUNTIME.close_all()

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
                    "mode": HUB.mode, "typing": sorted(HUB.typing), "cursor": len(HUB.events)}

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

    def direct(self, agent, text):
        """Send the user's private message to one coding agent's inbox."""
        if agent not in MEMBERS or not is_agent(agent):
            raise KeyError("unknown agent")
        text = str(text or "").strip()
        if not text:
            raise ValueError("empty message")
        HUB.post("you", text, channel=f"dm:{agent}")
        threading.Thread(target=send_direct, args=(agent, text), daemon=True).start()

    def stop_agent(self, agent):
        """Stop the agent's current direct turn and anything queued in its inbox."""
        if agent not in MEMBERS or not is_agent(agent):
            raise KeyError("unknown agent")
        RUNTIME.interrupt(agent, "dm")
        HUB.notice("Stopped.", f"dm:{agent}")

    def end_agents(self):
        RUNTIME.close_all()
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

    def refresh(self):
        threading.Thread(target=refresh_status, daemon=True).start()

    # Calls from the agents' room tools (room_mcp.py); `token` identifies the session.

    def agent_send(self, token, to, text):
        agent = RUNTIME.authenticate(token)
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
            else:
                dispatch(mid, reply_to=agent, budget=False)
        return {"seq": msg["seq"]}

    def agent_inbox(self, token, after=0):
        agent = RUNTIME.authenticate(token)
        msgs = [m for m in HUB.messages if in_room(m) and m["seq"] > int(after)]
        page = msgs[:20]
        return {"messages": [{"seq": m["seq"], "from": sender_label(m["author"], MEMBERS[agent]),
                              "to": m.get("to"), "text": m["text"][:4000]} for m in page],
                "next_after": page[-1]["seq"] if page else int(after),
                "has_more": len(msgs) > len(page)}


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
