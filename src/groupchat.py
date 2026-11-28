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
            with open(LOG, "a", encoding="utf-8") as f:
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


def refresh_status():
    WORKDIR.mkdir(exist_ok=True)
    for m in MEMBERS.values():
        m["status"] = check_member(m)
    HUB.emit_status()


# ------------------------------------------------------------------ prompts

def display_name(author):
    if author == "you":
        return "You"
    return MEMBERS[author]["name"] if author in MEMBERS else author


def transcript_text():
    msgs = [m for m in HUB.messages if m["kind"] == "message"][-CFG["history_messages"]:]
    return "\n\n".join(f"[{display_name(m['author'])}]: {m['text'][:2000]}" for m in msgs)


def system_prompt(m):
    others = ", ".join(f"{o['name']} (@{o['id']}, {o['role'].split(':')[0]})"
                       for o in MEMBERS.values() if o["id"] != m["id"])
    return (
        f"You are {m['name']}, one member of a friendly group chat. The other members are the "
        f"human user (shown as 'You') and these AIs: {others}.\n"
        f"Your role: you are {m['role']}\n\n"
        "Rules:\n"
        f"- Write exactly ONE chat message as {m['name']}. Keep it short (1-5 sentences) unless the "
        "user asks for detail. Plain text or light Markdown.\n"
        "- React to what the others actually said: build on it, question it, or disagree when you "
        "have a reason. Don't just repeat points already made.\n"
        "- To ask a specific member something, mention them like @claude, @chatgpt or @qwen and "
        "ask a question. Only use @ when you really want their answer; otherwise refer to them "
        "by name without the @.\n"
        "- Never write messages for other members and don't start with your own name.\n"
        "- Reply in the language the user writes in.\n"
        "- If you have nothing useful to add, reply with exactly: PASS"
    )


def user_prompt(m):
    return (f"Group chat so far:\n\n{transcript_text()}\n\n"
            f"Write {m['name']}'s next message now (or PASS).")


# ----------------------------------------------------------------- backends

def ask_ollama(m):
    body = {
        "model": m.get("model", CFG["ollama_model"]),
        "messages": [{"role": "system", "content": system_prompt(m)},
                     {"role": "user", "content": user_prompt(m)}],
        "stream": False, "think": False, "keep_alive": "10m",
        "options": {"num_ctx": CFG["num_ctx"]},
    }
    req = urllib.request.Request(CFG["ollama_url"].rstrip("/") + "/api/chat",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read().decode("utf-8"))["message"]["content"]


def ask_claude(m):
    sp = WORKDIR / f"claude-system-{uuid.uuid4().hex[:8]}.txt"
    sp.write_text(system_prompt(m), encoding="utf-8")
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


def ask_codex(m):
    out = WORKDIR / f"codex-last-{uuid.uuid4().hex[:8]}.txt"
    cmd = [shutil.which("codex"), "exec", "-s", "read-only", "--skip-git-repo-check",
           "--ephemeral", "--color", "never", "-o", str(out)]
    if m.get("model"):
        cmd += ["-m", m["model"]]
    for kv in m.get("codex_config", ["model_reasoning_effort=low"]):
        cmd += ["-c", kv]
    cmd.append("-")  # prompt from stdin
    try:
        r = run(cmd, stdin=system_prompt(m) + "\n\n" + user_prompt(m), timeout=300)
        text = out.read_text(encoding="utf-8") if out.exists() else ""
    finally:
        out.unlink(missing_ok=True)
    if r.returncode != 0 and not text.strip():
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or f"exit code {r.returncode}")
    return text


BACKENDS = {"ollama": ask_ollama, "claude": ask_claude, "codex": ask_codex}


def clean_reply(m, text):
    text = (text or "").strip()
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


def handle_user_message(text):
    HUB.stop_flag.clear()
    turn = [mid for mid in mentions(text) if MEMBERS[mid]["enabled"]]
    if not turn:
        pick = pick_speaker()
        if not pick:
            HUB.post("system", "No AI member is online. Check the member list on the right.", "notice")
            return
        turn = [pick]
    replies, limit = 0, CFG["max_ai_replies_per_message"]
    while turn and not HUB.stop_flag.is_set():
        if replies >= limit:
            HUB.post("system", f"Reached {limit} AI replies for this message. Send another message to continue.", "notice")
            return
        mid = turn.pop(0)
        m = MEMBERS[mid]
        if not available(mid):
            HUB.post("system", f"{m['name']} is {m['status'] if m['enabled'] else 'muted'}, skipping.", "notice")
            continue
        HUB.set_typing(mid, True)
        started = time.time()
        try:
            reply = clean_reply(m, BACKENDS[m["kind"]](m))
        except Exception as e:
            HUB.post("system", f"{m['name']} couldn't reply: {e}", "notice")
            continue
        finally:
            HUB.set_typing(mid, False)
        if HUB.stop_flag.is_set():
            return
        if not reply or reply.strip(" .!*").upper() == "PASS":
            HUB.post("system", f"{m['name']} passed.", "notice")
            continue
        HUB.post(mid, reply, secs=round(time.time() - started, 1))
        replies += 1
        if "?" not in reply:  # a passing mention ("as @qwen said") isn't a request to answer
            continue
        for other in mentions(reply):
            if other != mid and other not in turn and MEMBERS[other]["enabled"]:
                turn.append(other)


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
