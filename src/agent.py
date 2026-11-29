"""Local proactive agent (MVP).

Chats with you in the terminal through Ollama, remembers facts about you in
data/profile.md, and checks in on its own every so often when it decides it has
something worth saying.

Standard library only. Run:  python agent.py      (add --demo for fast check-ins)
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
PROFILE = DATA / "profile.md"
HISTORY = DATA / "history.jsonl"
STATE = DATA / "state.json"

PROMPT = "\nyou > "

print_lock = threading.Lock()   # keeps background messages from garbling output
llm_lock = threading.Lock()     # one model request at a time
last_user_activity = time.time()


# --------------------------------------------------------------------- storage

def load_config():
    path = HERE / "config.json"  # personal, gitignored; the example is the committed template
    with open(path if path.exists() else HERE / "config.example.json", encoding="utf-8") as f:
        return json.load(f)


def read_profile():
    if PROFILE.exists():
        return PROFILE.read_text(encoding="utf-8").strip()
    return ""


def remember(fact):
    fact = " ".join(str(fact).split())
    if not fact:
        return "Nothing to remember."
    existing = read_profile()
    if fact.lower() in existing.lower():
        return "Already known."
    with open(PROFILE, "a", encoding="utf-8") as f:
        f.write(f"- {fact} ({datetime.now():%Y-%m-%d})\n")
    return f"Saved: {fact}"


def forget(text):
    text = str(text).strip().lower()
    if not text or not PROFILE.exists():
        return "Nothing to forget."
    lines = PROFILE.read_text(encoding="utf-8").splitlines()
    kept = [l for l in lines if text not in l.lower()]
    PROFILE.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    return f"Removed {len(lines) - len(kept)} fact(s)."


def load_history():
    if not HISTORY.exists():
        return []
    out = []
    with open(HISTORY, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def append_history(role, content, proactive=False):
    entry = {"ts": datetime.now().isoformat(timespec="seconds"), "role": role, "content": content}
    if proactive:
        entry["proactive"] = True
    with open(HISTORY, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_state():
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def save_state(state):
    STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- notes source

def recent_notes(cfg):
    """Recently edited Obsidian notes, trimmed. Read-only."""
    n = cfg.get("notes", {})
    vault = n.get("obsidian_vault")
    if not vault or not os.path.isdir(vault):
        return []
    cutoff = time.time() - n.get("recent_days", 7) * 86400
    files = []
    for p in Path(vault).rglob("*.md"):
        if ".obsidian" in p.parts or ".trash" in p.parts:
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if mtime >= cutoff:
            files.append((mtime, p))
    files.sort(reverse=True)
    out = []
    for mtime, p in files[: n.get("max_notes", 5)]:
        try:
            text = p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        out.append({
            "title": p.stem,
            "edited": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
            "text": text[: n.get("max_chars_per_note", 600)],
        })
    return out


# ------------------------------------------------------------------ ollama api

def ollama_chat(cfg, messages, tools=None, fmt=None, stream=False, on_token=None):
    """Call /api/chat. Returns (content, tool_calls)."""
    body = {
        "model": cfg["model"],
        "messages": messages,
        "stream": stream,
        "think": cfg.get("think", False),
        "keep_alive": cfg.get("keep_alive", "10m"),
        "options": {"num_ctx": cfg.get("num_ctx", 8192)},
    }
    if tools:
        body["tools"] = tools
    if fmt:
        body["format"] = fmt
    req = urllib.request.Request(
        cfg["ollama_url"].rstrip("/") + "/api/chat",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    content, tool_calls = [], []
    with llm_lock, urllib.request.urlopen(req, timeout=600) as resp:
        if not stream:
            msg = json.loads(resp.read().decode("utf-8")).get("message", {})
            return msg.get("content", ""), msg.get("tool_calls") or []
        for raw in resp:
            raw = raw.strip()
            if not raw:
                continue
            chunk = json.loads(raw.decode("utf-8"))
            if "error" in chunk:
                raise RuntimeError(chunk["error"])
            msg = chunk.get("message", {})
            piece = msg.get("content", "")
            if piece:
                content.append(piece)
                if on_token:
                    on_token(piece)
            tool_calls.extend(msg.get("tool_calls") or [])
            if chunk.get("done"):
                break
    return "".join(content), tool_calls


TOOLS = [
    {"type": "function", "function": {
        "name": "remember",
        "description": "Save a lasting fact about the user (name, studies, projects, interests, "
                       "preferences, deadlines, people they mention). Use it whenever the user "
                       "reveals something worth knowing later. One short fact per call. "
                       "Always turn relative dates ('Friday', 'tomorrow', 'next week') into "
                       "real dates (YYYY-MM-DD) using the calendar in your context.",
        "parameters": {"type": "object", "properties": {
            "fact": {"type": "string", "description": "The fact, written in third person, with absolute dates."}},
            "required": ["fact"]}}},
    {"type": "function", "function": {
        "name": "forget",
        "description": "Delete saved facts that contain this text, when the user says a fact is wrong or asks you to forget it.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Text that identifies the fact(s) to delete."}},
            "required": ["text"]}}},
]
TOOL_FUNCS = {"remember": lambda a: remember(a.get("fact", "")),
              "forget": lambda a: forget(a.get("text", ""))}


# ---------------------------------------------------------------------- prompts

def context_block(cfg):
    now = datetime.now()
    profile = read_profile() or "(nothing yet - learn about the user as you talk)"
    week = ", ".join(f"{d:%A} = {d:%Y-%m-%d}" for d in (now + timedelta(days=i) for i in range(1, 8)))
    parts = [f"Right now it is {now:%A %Y-%m-%d %H:%M} (today is {now:%A}).\nComing days: {week}.",
             f"What you know about the user:\n{profile}"]
    notes = recent_notes(cfg)
    if notes:
        parts.append("The user's recently edited notes (read-only):\n" + "\n\n".join(
            f"### {n['title']} (edited {n['edited']})\n{n['text']}" for n in notes))
    return "\n\n".join(parts)


def system_prompt(cfg):
    return (
        "You are a personal assistant that runs locally on the user's own computer. "
        "You are warm, concise and practical, like a helpful friend. Reply in the language "
        "the user writes in. Keep replies short unless asked for detail.\n"
        "Learn about the user: when they share a lasting fact about themselves, call the "
        "`remember` tool. Don't announce that you saved it unless they ask.\n"
        "You can only read information; you cannot send messages, edit files or act on "
        "the user's behalf.\n\n" + context_block(cfg)
    )


def recent_messages(cfg, limit=None):
    hist = load_history()[-(limit or cfg.get("history_turns", 20)):]
    return [{"role": h["role"], "content": h["content"]} for h in hist if h["role"] in ("user", "assistant")]


# ------------------------------------------------------------------------- chat

def say(text):
    with print_lock:
        sys.stdout.write(text)
        sys.stdout.flush()


def chat_turn(cfg, user_text):
    append_history("user", user_text)
    messages = [{"role": "system", "content": system_prompt(cfg)}] + recent_messages(cfg)
    started = [False]

    def on_token(piece):  # print the "agent >" label only once text actually arrives
        if not started[0]:
            if not piece.strip():
                return
            started[0] = True
            piece = "\nagent > " + piece.lstrip()
        say(piece)

    for _ in range(4):  # allow a few tool rounds
        content, calls = ollama_chat(cfg, messages, tools=TOOLS, stream=True, on_token=on_token)
        if not calls:
            break
        messages.append({"role": "assistant", "content": content, "tool_calls": calls})
        for call in calls:
            fn = call.get("function", {})
            name, args = fn.get("name"), fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            result = TOOL_FUNCS[name](args) if name in TOOL_FUNCS else f"Unknown tool {name}"
            with print_lock:
                print(f"\n  [memory] {result}")
            messages.append({"role": "tool", "tool_name": name, "content": result})
        started[0] = False
    say("\n")
    if content.strip():
        append_history("assistant", content.strip())


# -------------------------------------------------------------------- proactive

DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "speak": {"type": "boolean"},
        "message": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["speak", "message", "reason"],
}


def proactive_check(cfg, force=False):
    """Decide whether to message the user unprompted. Returns the message or None."""
    p = cfg.get("proactive", {})
    state = load_state()
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    if state.get("day") != today:
        state = {"day": today, "sent_today": 0, "last_sent": state.get("last_sent")}

    if not force:
        q0, q1 = p.get("quiet_hours", [23, 7])
        if (now.hour >= q0 or now.hour < q1) if q0 > q1 else (q0 <= now.hour < q1):
            return None
        if state["sent_today"] >= p.get("max_messages_per_day", 6):
            return None
        last = state.get("last_sent")
        if last and now - datetime.fromisoformat(last) < timedelta(minutes=p.get("min_gap_between_messages_min", 60)):
            return None
        if time.time() - last_user_activity < 90:   # they're typing / mid-conversation
            return None

    hist = load_history()
    last_msg = hist[-1]["ts"] if hist else "never"
    past_proactive = [h["content"] for h in hist if h.get("proactive")][-5:]
    convo = "\n".join(f"{h['role']}: {h['content'][:300]}" for h in hist[-10:]) or "(no conversation yet)"

    prompt = (
        "You are a proactive personal assistant deciding whether to message the user "
        "WITHOUT being asked. Only speak if you have something genuinely useful, timely or "
        "kind to say: a reminder of something they mentioned, a follow-up on a plan or "
        "problem, a relevant idea about their projects or notes, a check-in if it has been "
        "a long time, or - if you know very little about them yet - a friendly question to "
        "get to know them. Do NOT repeat earlier unprompted messages. If nothing is worth "
        "saying, set speak=false.\n"
        "Be exact about dates: compare any deadline with today's date and say how many "
        "days are left. If there is no conversation yet, introduce yourself briefly "
        "instead of acting like you've talked before.\n"
        "Write the message the way a thoughtful friend would text: 1-3 short sentences, in "
        "the language the user usually writes in.\n\n"
        f"{context_block(cfg)}\n\n"
        f"Last message in the conversation: {last_msg}\n"
        f"Recent conversation:\n{convo}\n\n"
        "Your earlier unprompted messages (don't repeat):\n"
        + ("\n".join(f"- {m}" for m in past_proactive) or "(none)")
        + "\n\nReply as JSON: {\"speak\": bool, \"message\": str, \"reason\": str}."
    )
    content, _ = ollama_chat(cfg, [{"role": "user", "content": prompt}], fmt=DECISION_SCHEMA)
    try:
        decision = json.loads(content)
    except json.JSONDecodeError:
        return None
    state["last_check"] = now.isoformat(timespec="seconds")
    state["last_reason"] = decision.get("reason", "")
    msg = (decision.get("message") or "").strip()
    if not decision.get("speak") or not msg:
        save_state(state)
        return None
    state["sent_today"] = state.get("sent_today", 0) + 1
    state["last_sent"] = now.isoformat(timespec="seconds")
    save_state(state)
    append_history("assistant", msg, proactive=True)
    return msg


def notify(msg):
    with print_lock:
        sys.stdout.write("\a")  # terminal bell
        print(f"\n\n  >> agent (unprompted, {datetime.now():%H:%M}): {msg}")
        sys.stdout.write(PROMPT)
        sys.stdout.flush()


def proactive_loop(cfg, stop):
    p = cfg.get("proactive", {})
    if stop.wait(p.get("first_check_after_sec", 20)):
        return
    while not stop.is_set():
        try:
            msg = proactive_check(cfg)
            if msg:
                notify(msg)
        except Exception as e:  # keep the loop alive no matter what
            with print_lock:
                print(f"\n  [proactive check failed: {e}]")
        if stop.wait(p.get("check_every_min", 30) * 60):
            return


# ------------------------------------------------------------------------- main

HELP = """commands:
  /profile   show what I remember about you
  /check     run a proactive check right now
  /why       show why the last check did or didn't message you
  /clear     forget the conversation (keeps your profile)
  /help      this help
  /quit      exit"""


def main():
    global last_user_activity
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass

    cfg = load_config()
    DATA.mkdir(exist_ok=True)
    PROFILE.touch(exist_ok=True)

    if "--demo" in sys.argv:  # fast check-ins for trying it out
        p = cfg.setdefault("proactive", {})
        p.update(first_check_after_sec=10, check_every_min=1, min_gap_between_messages_min=2, quiet_hours=[0, 0])

    try:
        urllib.request.urlopen(cfg["ollama_url"].rstrip("/") + "/api/version", timeout=5)
    except (urllib.error.URLError, OSError):
        print(f"Can't reach Ollama at {cfg['ollama_url']}. Start the Ollama app and try again.")
        return

    p = cfg.get("proactive", {})
    print(f"local agent - model {cfg['model']} - type /help for commands")
    if p.get("enabled", True):
        print(f"I'll check in on my own every {p.get('check_every_min')} min when I have something to say.")

    stop = threading.Event()
    if p.get("enabled", True):
        threading.Thread(target=proactive_loop, args=(cfg, stop), daemon=True).start()

    try:
        while True:
            try:
                text = input(PROMPT).strip()
            except EOFError:
                break
            last_user_activity = time.time()
            if not text:
                continue
            cmd = text.lower()
            if cmd in ("/quit", "/exit"):
                break
            if cmd == "/help":
                print(HELP)
            elif cmd == "/profile":
                print(read_profile() or "(nothing yet)")
            elif cmd == "/why":
                s = load_state()
                print(f"last check: {s.get('last_check', 'never')}\nreason: {s.get('last_reason', '-')}")
            elif cmd == "/clear":
                HISTORY.unlink(missing_ok=True)
                print("Conversation cleared. Profile kept.")
            elif cmd == "/check":
                msg = proactive_check(cfg, force=True)
                if msg:
                    notify(msg)
                else:
                    print(f"(nothing to say right now: {load_state().get('last_reason', '')})")
            else:
                try:
                    chat_turn(cfg, text)
                except Exception as e:
                    print(f"\n[error talking to the model: {e}]")
            last_user_activity = time.time()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        print("\nbye")


if __name__ == "__main__":
    main()
