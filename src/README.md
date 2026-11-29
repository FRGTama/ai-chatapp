# Local proactive agent (MVP)

A terminal chat agent that runs on Ollama, learns facts about you, and messages you on its own when it decides it has something worth saying.

## Run
1. Make sure the Ollama app is running and `qwen3.5:4b` is pulled.
2. From the project folder:
   ```
   python src/agent.py
   ```
   Use `python src/agent.py --demo` to try it out with check-ins every minute (and no quiet hours).

## Team room (web page)
One Discord-style room where you work with two coding agents and a local chat model, like a small dev team. Each coding agent has its own environment (a Git worktree and branch) and comes to the room to ask, answer and discuss.
```
.venv\Scripts\python src\groupchat.py
```
Then open http://127.0.0.1:8765. API docs are at http://127.0.0.1:8765/docs. Install the packages once with `.venv\Scripts\python -m pip install -r requirements.txt`.

- **Members:**
  - **Claude:** a long-running Claude Code session (`claude -p` with stream-json) in its own worktree. It can read and edit files there, but can't run commands. Sign in once with `claude auth login`.
  - **Codex:** a long-running Codex session (`codex app-server`) in its own worktree, in a workspace-write sandbox, so it can also run commands there without asking. Sign in once with `codex login`. "chatgpt" and "gpt" also address it.
  - **Qwen:** a chat-only member running locally through Ollama. It also routes and moderates.
- **Agent environments:** an agent starts on the first message addressed to it. Its worktree is `src/data/agents/<id>` on branch `feat/agent-<id>`, created from the current commit the first time and reused after that, like a developer's checkout. Changes stay there for you to review and merge. CLI logs are in `src/data/agents/.run/`.
- **What agents see:** each time an agent is addressed, it gets the room messages it hasn't seen yet (up to 10) plus the new one. Its plain replies go to the room. It also has two room tools: `send_message` (to `claude`, `codex`, `qwen`, `user` or `all`) to talk to one teammate, and `read_messages` to catch up on history. A teammate it messages gets the message in its session, and Qwen's answer goes back to the agent that asked.
- **Turn-taking:** `@claude`, `@codex`, `@qwen` or `@all` picks who answers. With no mention, it depends on the mode in the header:
  - **Moderated:** the local model picks one member to answer.
  - **Free-for-all:** every member sees your message and replies only if it has something to add (otherwise it quietly passes). This uses more of your subscription limits.

  Addressing also works without @:
  - **Naming someone** ("hey codex…", "claude, what do you think of qwen's idea?") goes to the person you're talking *to*, not everyone you mention. A swappable **router** decides this (see below).
  - **Follow-ups:** once you're in a one-on-one, a follow-up with no names stays with that member while they're the last AI to speak.
  - **Words like "everyone" or "you all"** open the question to the whole room.

  An AI reply that @mentions another member *and asks a question* pulls them in. At most `max_ai_replies_per_message` AI turns (default 4) follow each of your messages; messages agents send with their room tool don't count. To start in free-for-all, set `"mode": "free"` in the `groupchat` section of `config.json`.
- **Direct inboxes:** the left sidebar has a private inbox per coding agent (Claude, Codex). Type to it like you would in its CLI: it's the **same session** as in the room, so it remembers both, but nothing there is posted to the room. Its tool steps (files read and edited, commands run) show as grey lines while it works. An agent handles one message at a time, so a room message waits while it's busy with your inbox, and the other way round. The inbox has its own Stop and Clear inbox.
- **Controls:** click a member to mute them. **Stop** interrupts the agents' current work and Qwen. **End sessions** closes the agents' CLI processes (worktrees and branches stay). A bubble shows who is typing or working.
- **Settings:** an optional `"groupchat"` section in `config.json` overrides members, roles, port and limits (see `DEFAULTS` in `groupchat.py`). `"agents": {"claude_exe": ..., "codex_exe": ...}` (or `ROOM_CLAUDE_EXE` / `ROOM_CODEX_EXE`) points at CLIs outside `PATH`.
- **Web layer:** the room logic in `groupchat.py` has no web framework. The HTTP layer is FastAPI + uvicorn (`src/web/fastapi_server.py`). Another layer can be added in `src/web/` and picked with `"web"` in the `groupchat` section of `config.json`. Agents only work when the room runs on 127.0.0.1, because their tools call back over loopback.
- **Privacy:** everything in this room is sent to Anthropic and OpenAI. The log is saved in `data/groupchat.jsonl`.

### Routers (swappable)
`routers.py` holds interchangeable routers with one interface, tried in the order given by `groupchat.router.chain` in `config.json`. If one fails or is offline, the next is used, and the chain always ends on `rules`.

| Router | What it is | Needs |
|---|---|---|
| `laya` | Laya typed-decision classifier (ModernBERT, 0.4B). `laya_mode: "choice"` asks "who is the human talking to?" once (picks one member or nobody); `"noul"` asks yes/no per member | `laya_server.py` running (below); about 0.7 GB RAM with ONNX 8-bit (2 GB with PyTorch) |
| `ollama` | The local chat model with a fixed JSON answer, temperature 0 | Ollama |
| `rules` | A name in the first few words counts as addressing | Nothing |

Laya runs as its own small service in the project's `.venv` (it needs PyTorch), so the room server stays light:
```
.venv\Scripts\python src\laya_server.py
```
It listens on http://127.0.0.1:8766. By default it runs the 8-bit ONNX model from `models/`. Build that once with `.venv\Scripts\python src\laya_export_onnx.py`; until then it falls back to PyTorch. `LAYA_BACKEND=torch` (with `LAYA_DEVICE=cpu|cuda`) forces PyTorch, and `LAYA_ONNX=path` picks another .onnx file. When it isn't running, routing falls back to `ollama`. The note under your message shows which router decided ("routed by laya").

## Commands
| Command | What it does |
|---|---|
| `/profile` | Show what it remembers about you |
| `/check` | Run a proactive check right now |
| `/why` | Why the last check did or didn't message you |
| `/clear` | Forget the conversation (keeps the profile) |
| `/quit` | Exit |

## How it works
- **Chat:** streams replies from Ollama. The model calls a `remember` tool to save lasting facts to `data/profile.md`, and `forget` to delete wrong ones. You can also edit that file by hand.
- **Proactive check-ins:** a background thread wakes up every `check_every_min` minutes. It gives the model your profile, recent conversation, recent Obsidian notes, and today's date, and asks it to decide `speak: true/false`. It respects quiet hours, a daily message limit, a minimum gap between messages, and waits while you're typing.
- **Sources (read-only):** recently edited notes in your Obsidian vault (`notes` in `config.json`).

## Files
- `config.json` - model, intervals, quiet hours, vault path
- `data/profile.md` - facts about you
- `data/history.jsonl` - conversation log
- `data/state.json` - proactive-message counters and the last decision

Everything stays on this computer. The proactive agent uses only the Python standard library.
