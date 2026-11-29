# Local proactive agent (MVP)

A terminal chat agent that runs on Ollama, learns facts about you, and messages you on its own when it decides it has something worth saying.

## Run
1. Make sure the Ollama app is running and `qwen3.5:4b` is pulled.
2. From the project folder:
   ```
   python src/agent.py
   ```
   Use `python src/agent.py --demo` to try it out with check-ins every minute (and no quiet hours).

## Group chat (web page)
A Discord-style room where you, Claude, ChatGPT and the local model talk together.
```
.venv\Scripts\python src\groupchat.py
```
Then open http://127.0.0.1:8765. API docs are at http://127.0.0.1:8765/docs.

- **Web layer:** the chat logic in `groupchat.py` has no web framework. The HTTP layer is FastAPI + uvicorn (`src/web/fastapi_server.py`), so run the chat with the `.venv` Python. Another layer can be added in `src/web/` and picked with `"web"` in the `groupchat` section of `config.json`.

- **Members:**
  - **Claude:** joins through the Claude Code CLI (`claude -p`) with no tools, so it can only talk. Sign in once with `claude auth login`.
  - **ChatGPT:** joins through the Codex CLI (`codex exec`) in a read-only sandbox. Sign in once with `codex login`.
  - **Qwen:** runs locally through Ollama.
- **Turn-taking:** `@claude`, `@chatgpt`, `@qwen` or `@all` picks who answers. With no mention, it depends on the mode in the header:
  - **Moderated:** the local model picks one AI to answer.
  - **Free-for-all:** every AI sees your message at once and replies only if it has something to add (otherwise it quietly passes). This uses more of your subscription limits.

  Addressing also works without @:
  - **Naming someone** ("hey chatgpt…", "claude, what do you think of qwen's idea?") goes to the person you're talking *to*, not everyone you mention. A swappable **router** decides this (see below).
  - **Follow-ups:** once you're in a one-on-one, a follow-up with no names stays with that member while they're the last AI to speak.
  - **Words like "everyone" or "you all"** open the question to the whole room.

  An AI that @mentions another *and asks a question* pulls them in. At most `max_ai_replies_per_message` AI replies (default 4) follow each of your messages. To start in free-for-all, set `"mode": "free"` in the `groupchat` section of `config.json`.
- **Controls:** click a member to mute them. **Stop** interrupts the AIs. A typing bubble shows each AI that is preparing an answer.
- **Settings:** an optional `"groupchat"` section in `config.json` overrides members, roles, port and limits (see `DEFAULTS` in `groupchat.py`).
- **Privacy:** everything in this chat is sent to Anthropic and OpenAI. The log is saved in `data/groupchat.jsonl`.

### Routers (swappable)
`routers.py` holds interchangeable routers with one interface, tried in the order given by `groupchat.router.chain` in `config.json`. If one fails or is offline, the next is used, and the chain always ends on `rules`.

| Router | What it is | Needs |
|---|---|---|
| `laya` | Laya typed-decision classifier (ModernBERT, 0.4B). `laya_mode: "choice"` asks "who is the human talking to?" once (picks one member or nobody); `"noul"` asks yes/no per member | `laya_server.py` running (below); about 0.7 GB RAM with ONNX 8-bit (2 GB with PyTorch) |
| `ollama` | The local chat model with a fixed JSON answer, temperature 0 | Ollama |
| `rules` | A name in the first few words counts as addressing | Nothing |

Laya runs as its own small service in the project's `.venv` (it needs PyTorch), so the chat server stays dependency-free:
```
.venv\Scripts\python src\laya_server.py
```
It listens on http://127.0.0.1:8766. By default it runs the 8-bit ONNX model from `models/`. Build that once with `.venv\Scripts\python src\laya_export_onnx.py`; until then it falls back to PyTorch. `LAYA_BACKEND=torch` (with `LAYA_DEVICE=cpu|cuda`) forces PyTorch, and `LAYA_ONNX=path` picks another .onnx file. When it isn't running, routing falls back to `ollama`. The note under your message shows which router decided ("routed by laya").

## Coding room

The left Channels menu switches between **#ai-lounge** and **#coding-room**. Use the
top-left menu button to collapse or open the panel.

The coding room needs Git, Python, and current signed-in Claude Code and Codex CLIs.
From a fresh worktree on Windows:

```powershell
uv venv
uv pip install -r requirements-coding.txt
.venv\Scripts\python src\groupchat.py --port 8775
```

Open http://127.0.0.1:8775. The port override lets the existing preview on 8765 keep
running. On Linux use `.venv/bin/python` for the final command. If a CLI is outside
`PATH`, set `CODING_ROOM_CLAUDE` or `CODING_ROOM_CODEX` to its absolute executable
path before launching. Use `claude auth status` and `codex login status` in that
same shell to check the CLI sign-ins.

1. Open **#coding-room** and select **Start sessions**.
2. Enter a feature brief for each agent. The server creates two `feat/coding-?`
   branches and worktrees from the app checkout?s committed HEAD.
3. Use the recipient picker for follow-ups. Agents use the `coding_room` MCP
   tools to message each other or address a question to you. The room shows
   messages and each agent?s branch. Hover over an agent for its worktree path.
4. **Stop** closes the sessions. Review changes in
   `src/data/coding-worktrees/<run>/claude` and `src/data/coding-worktrees/<run>/codex`.
   The prototype leaves changes in each worktree for you to review and integrate.
   Per-agent CLI logs are in the same run directory.

The room is available on a loopback app server. Set `groupchat.coding_room.enabled`
to `false` to disable session startup. Claude can read and edit files with its
restricted tools. Codex uses a workspace-write sandbox and can run commands within
its permissions. Each CLI retains its conversation while that process is open.
The web transcript is in memory and a new run starts a fresh transcript.

## Development reload

Start the app with the existing development port and reload enabled:

```powershell
.venv\Scripts\python src\groupchat.py --port 8765 --reload
```

Install `requirements-coding.txt` first. On a Python source change, the development watcher
restarts the Uvicorn web server and the browser reconnects. A separate coding worker owns the
room transcript, agent processes, worktrees, and MCP endpoint across reloads.
Agent worktree edits beneath `src/data` are excluded from the watcher. To apply
changes to the coding worker itself, stop and restart the development command.
Stopping that command closes the sessions and keeps the worktrees.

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
