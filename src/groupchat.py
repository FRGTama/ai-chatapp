"""Group chat between you, Claude, ChatGPT and a local model, in a local web page.

Members join through official tools signed in with your own accounts:
  Claude  -> Claude Code CLI   (`claude -p`, no tools: talk only)
  ChatGPT -> OpenAI Codex CLI  (`codex exec`, read-only sandbox)
  Qwen    -> Ollama on this machine

Turn-taking: @mention someone to make them answer, @all for everyone. With no
mention, the local model picks who should speak. AIs can @mention each other,
and a per-message reply cap stops them from looping forever.

Standard library only. Run:  python src/groupchat.py   then open http://127.0.0.1:8765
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from routers import build_router

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
STATIC = HERE / "static"
LOG = DATA / "groupchat.jsonl"
WORKDIR = Path(tempfile.gettempdir()) / "groupchat-agents"  # empty folder the CLIs run in

DEFAULTS = {
    "host": "127.0.0.1",
    "port": 8765,
    "max_ai_replies_per_message": 4,
    "history_messages": 30,
    # Who a message naming members (without @) is addressed to. Routers are tried in order;
    # see routers.py. Options: laya_url, laya_threshold, rules_head_words, timeout.
    "router": {"chain": ["ollama", "rules"]},
    "members": [
        {"id": "claude", "name": "Claude", "kind": "claude", "color": "#d97757",
         "aliases": ["claude"],
         "role": "the careful reviewer: check reasoning, point out risks and gaps, and improve plans."},
        {"id": "chatgpt", "name": "ChatGPT", "kind": "codex", "color": "#10a37f",
         "aliases": ["chatgpt", "gpt", "codex"],
         "role": "the idea generator: propose concrete ideas, options and plans."},
        {"id": "qwen", "name": "Qwen", "kind": "ollama", "color": "#7c6cf2",
         "aliases": ["qwen", "local"],
         "role": "the local note-taker: keep things grounded and summarize when the chat gets long."},
    ],
}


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
        self.log_lock = threading.Lock()
        DATA.mkdir(exist_ok=True)
        if LOG.exists():
            for line in LOG.read_text(encoding="utf-8").splitlines()[-200:]:
                try:
                    self.messages.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

    def emit(self, event):
        with self.cond:
            self.events.append(event)
            self.cond.notify_all()

    def post(self, author, text, kind="message", **extra):
        msg = {"id": uuid.uuid4().hex[:12], "ts": datetime.now().isoformat(timespec="seconds"),
               "author": author, "text": text, "kind": kind, **extra}
        with self.cond:
            self.messages.append(msg)
        if kind == "message":
            with self.log_lock, open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.emit({"type": "message", "message": msg})
        return msg

    def set_typing(self, member_id, on):
        with self.cond:
            (self.typing.add if on else self.typing.discard)(member_id)
            members = sorted(self.typing)
        self.emit({"type": "typing", "members": members})

    def members_public(self):
        return [{k: m[k] for k in ("id", "name", "kind", "color", "role", "enabled", "status")}
                for m in MEMBERS.values()]

    def emit_status(self):
        self.emit({"type": "status", "members": self.members_public()})

    def reset(self):
        with self.cond:
            self.messages = []
        self.thread_with = None
        LOG.unlink(missing_ok=True)
        self.emit({"type": "reset"})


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
        exe = shutil.which("claude" if m["kind"] == "claude" else "codex")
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


def chat_messages():
    return [m for m in HUB.messages if m["kind"] == "message"][-CFG["history_messages"]:]


def transcript_text(viewer=None):
    """Each message wrapped with its real sender, so nobody gets credit for someone else's words."""
    return "\n".join(
        f'<message n="{i}" from="{sender_label(m["author"], viewer)}">\n{m["text"][:2000]}\n</message>'
        for i, m in enumerate(chat_messages(), 1))


FREE_RULES = (
    "\n- FREE-FOR-ALL MODE: every member sees each message at the same moment and decides on "
    "their own whether to reply, so others may be answering right now too. Only reply if your "
    "role gives you something new or different to say - a different angle, a disagreement, a "
    "concrete addition. If you'd mostly be agreeing or repeating, reply PASS. Passing is normal "
    "and good; a chat where everyone answers everything is noisy."
)


CAPABILITIES = {
    "claude": "You reach this chat through the Claude Code CLI with ALL tools disabled: you run on "
              "Anthropic's servers and in this chat you cannot run code, read or write files, or "
              "browse. You can only write messages (including code in a message).",
    "codex": "You reach this chat through the OpenAI Codex CLI in a read-only sandbox, started in an "
             "empty temporary folder on the user's Windows laptop: your model runs on OpenAI's "
             "servers, and in this chat you cannot change files or install anything.",
    "ollama": "You run locally on the user's laptop through Ollama (localhost:11434) and have no "
              "tools: you can only write messages.",
}


def system_prompt(m, free=False):
    others = ", ".join(f"{o['name']} (@{o['id']}, {o['role'].split(':')[0]})"
                       for o in MEMBERS.values() if o["id"] != m["id"])
    return (
        f"You are {m['name']}, one member of a friendly group chat. The other members are the "
        f"human user (shown as '{HUMAN_LABEL}') and these AIs: {others}.\n"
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
        "- To ask a specific member something, mention them like @claude, @chatgpt or @qwen and "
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
    return (f"Group chat so far:\n\n{transcript_text(m)}\n\n"
            f"{last}Write {m['name']}'s next message now (or PASS).")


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


def ask_claude(m, free=False):
    sp = WORKDIR / f"claude-system-{uuid.uuid4().hex[:8]}.txt"
    sp.write_text(system_prompt(m, free), encoding="utf-8")
    try:
        cmd = [shutil.which("claude"), "-p", "--tools", "", "--no-session-persistence",
               "--output-format", "text", "--system-prompt-file", str(sp)]
        if m.get("model"):
            cmd += ["--model", m["model"]]
        r = run(cmd, stdin=user_prompt(m), timeout=300)
    finally:
        sp.unlink(missing_ok=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300] or f"exit code {r.returncode}")
    return r.stdout


def ask_codex(m, free=False):
    out = WORKDIR / f"codex-last-{uuid.uuid4().hex[:8]}.txt"
    cmd = [shutil.which("codex"), "exec", "-s", "read-only", "--skip-git-repo-check",
           "--ephemeral", "--color", "never", "-o", str(out)]
    if m.get("model"):
        cmd += ["-m", m["model"]]
    for kv in m.get("codex_config", ["model_reasoning_effort=low"]):
        cmd += ["-c", kv]
    cmd.append("-")  # prompt from stdin
    try:
        r = run(cmd, stdin=system_prompt(m, free) + "\n\n" + user_prompt(m), timeout=300)
        text = out.read_text(encoding="utf-8") if out.exists() else ""
    finally:
        out.unlink(missing_ok=True)
    if r.returncode != 0 and not text.strip():
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or f"exit code {r.returncode}")
    return text


BACKENDS = {"ollama": ask_ollama, "claude": ask_claude, "codex": ask_codex}


def clean_reply(m, text):
    text = (text or "").strip()
    # drop a copied transcript wrapper like <message from="Qwen"> ... </message>
    text = re.sub(r"^<message\b[^>]*>\s*", "", text, flags=re.I)
    text = re.sub(r"\s*</?message>\s*$", "", text, flags=re.I).strip()
    # drop a self-label like "[Claude]:" or "Claude:" at the start
    text = re.sub(rf"^\[?{re.escape(m['name'])}\]?\s*:\s*", "", text, flags=re.I).strip()
    return text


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
    roster = "\n".join(f"- {mid}: {MEMBERS[mid]['name']}, {MEMBERS[mid]['role']}" for mid in candidates)
    body = {
        "model": CFG["ollama_model"], "stream": False, "think": False, "keep_alive": "10m",
        "format": {"type": "object", "properties": {"next": {"type": "string", "enum": candidates}},
                   "required": ["next"]},
        "messages": [{"role": "user", "content":
                      f"You moderate a group chat. Members:\n{roster}\n\nRecent chat:\n\n"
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
    """Get one reply from a member and post it. Returns the reply text, or None."""
    m = MEMBERS[mid]
    if m["enabled"] and m["status"] != "online":  # status may be stale (e.g. just signed in)
        m["status"] = check_member(m)
        HUB.emit_status()
    if not available(mid):
        HUB.post("system", f"{m['name']} is {m['status'] if m['enabled'] else 'muted'}, skipping.", "notice")
        return None
    HUB.set_typing(mid, True)
    started = time.time()
    try:
        reply = clean_reply(m, BACKENDS[m["kind"]](m, free))
    except Exception as e:
        HUB.post("system", f"{m['name']} couldn't reply: {e}", "notice")
        return None
    finally:
        HUB.set_typing(mid, False)
    if HUB.stop_flag.is_set():
        return None
    if not reply or reply.strip(" .!*").upper() == "PASS":
        if not free:  # in free-for-all, staying quiet is normal - don't announce it
            HUB.post("system", f"{m['name']} passed.", "notice")
        return None
    HUB.post(mid, reply, secs=round(time.time() - started, 1))
    return reply


def followups(mid, reply, turn):
    """Members this reply asks a question of (a passing '@qwen said' isn't a request)."""
    if "?" not in reply:
        return
    for other in mentions(reply):
        if other != mid and other not in turn and MEMBERS[other]["enabled"]:
            turn.append(other)


# ------------------------------------------------------- who is being addressed

GROUP_WORDS = re.compile(r"\b(everyone|everybody|y'?all|you all|all of you|you guys|guys|anyone|"
                         r"anybody|each of you|both of you|the rest of you|others)\b", re.I)


def named_members(text):
    """Members named in plain text (no @), e.g. 'hey chatgpt' or "qwen's idea"."""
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
    replies, limit = 0, CFG["max_ai_replies_per_message"]
    targets, why = resolve_addressees(text)
    turn = [mid for mid in (targets or []) if MEMBERS[mid]["enabled"]]
    if why in ("named", "thread") and turn:
        names = " and ".join(MEMBERS[mid]["name"] for mid in turn)
        note = " (continuing your conversation)" if why == "thread" else f" · routed by {HUB.last_router}"
        HUB.post("system", f"to {names}{note}", "notice")

    if not turn and HUB.mode == "free":
        # Free-for-all: everyone sees the message at once and decides alone whether to reply.
        everyone = [mid for mid in MEMBERS if MEMBERS[mid]["enabled"]]
        if not everyone:
            HUB.post("system", "Every member is muted.", "notice")
            return
        results = {}

        def one(mid):
            results[mid] = ask_member(mid, free=True)

        threads = [threading.Thread(target=one, args=(mid,), daemon=True) for mid in everyone]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        said = {mid: r for mid, r in results.items() if r}
        replies = len(said)
        if not said and not HUB.stop_flag.is_set():
            HUB.post("system", "Nobody had anything to add.", "notice")
        for mid, reply in said.items():
            followups(mid, reply, turn)
    elif not turn:
        pick = pick_speaker()
        if not pick:
            HUB.post("system", "No AI member is online. Check the member list on the right.", "notice")
            return
        turn = [pick]

    while turn and not HUB.stop_flag.is_set():
        if replies >= limit:
            HUB.post("system", f"Reached {limit} AI replies for this message. Send another message to continue.", "notice")
            return
        mid = turn.pop(0)
        reply = ask_member(mid)
        if reply:
            replies += 1
            followups(mid, reply, turn)


def worker():
    while True:
        text = HUB.jobs.get()
        try:
            handle_user_message(text)
        except Exception as e:
            HUB.post("system", f"Something went wrong: {e}", "notice")


# --------------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            data = (STATIC / "groupchat.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif url.path == "/api/state":
            with HUB.cond:
                self.send_json({"messages": HUB.messages[-200:], "members": HUB.members_public(),
                                "mode": HUB.mode,
                                "typing": sorted(HUB.typing), "cursor": len(HUB.events)})
        elif url.path == "/api/events":
            self.stream_events(url)
        else:
            self.send_json({"error": "not found"}, 404)

    def stream_events(self, url):
        q = parse_qs(url.query)
        cursor = int(self.headers.get("Last-Event-ID") or q.get("since", ["0"])[0] or 0)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            while True:
                with HUB.cond:
                    if len(HUB.events) <= cursor:
                        HUB.cond.wait(timeout=15)
                    new = HUB.events[cursor:]
                if not new:
                    self.wfile.write(b": ping\n\n")
                for ev in new:
                    cursor += 1
                    self.wfile.write(f"id: {cursor}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_POST(self):
        path = urlparse(self.path).path
        body = self.read_json()
        if path == "/api/send":
            text = str(body.get("text", "")).strip()
            if not text:
                return self.send_json({"error": "empty"}, 400)
            HUB.post("you", text)
            HUB.jobs.put(text)
            self.send_json({"ok": True})
        elif path == "/api/stop":
            HUB.stop_flag.set()
            while not HUB.jobs.empty():
                HUB.jobs.get_nowait()
            HUB.post("system", "Stopped.", "notice")
            self.send_json({"ok": True})
        elif path == "/api/reset":
            HUB.reset()
            self.send_json({"ok": True})
        elif path == "/api/member":
            m = MEMBERS.get(body.get("id"))
            if not m:
                return self.send_json({"error": "unknown member"}, 404)
            m["enabled"] = bool(body.get("enabled"))
            HUB.emit_status()
            self.send_json({"ok": True})
        elif path == "/api/mode":
            mode = body.get("mode")
            if mode not in ("moderated", "free"):
                return self.send_json({"error": "mode must be 'moderated' or 'free'"}, 400)
            HUB.mode = mode
            HUB.emit({"type": "mode", "mode": mode})
            self.send_json({"ok": True})
        elif path == "/api/refresh":
            threading.Thread(target=refresh_status, daemon=True).start()
            self.send_json({"ok": True})
        else:
            self.send_json({"error": "not found"}, 404)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    WORKDIR.mkdir(exist_ok=True)
    threading.Thread(target=refresh_status, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
    server = ThreadingHTTPServer((CFG["host"], CFG["port"]), Handler)
    server.daemon_threads = True
    print(f"group chat running at http://{CFG['host']}:{CFG['port']}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
