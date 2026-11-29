# AGENTS.md: handoff for coding agents

Read this first. It explains what this project is, how it's put together, the owner's working rules, what was tried and learned, and what comes next. Keep it up to date when you change something significant.

## What this project is
A personal, **local-first AI assistant** built by a university student on modest hardware. There are two parts so far:

1. **Proactive assistant MVP** (`src/agent.py`): a terminal chat agent on a local Ollama model. It learns facts about the user and **messages them on its own** when it decides something is worth saying, similar to OpenAI's "Dots".
2. **AI group chat** (`src/groupchat.py` + `src/static/groupchat.html`): a Discord-style local web page where the user, **Claude** (through the Claude Code CLI), **ChatGPT** (through the Codex CLI) and a **local Qwen** model talk in one room.

## Owner's working rules (follow these)
- **Modular and interchangeable, always.** Every component gets a small common interface. The implementation is picked in `src/config.json`, the previous option stays available, and there's a safe fallback (see `src/routers.py` for the pattern). New models, backends, channels or routers must slot in this way.
- **Don't write or run tests or benchmarks unless asked.** "Skip testing" is the default. A quick check that something starts is fine.
- **Keep RAM free.** The owner uses the laptop while models run. Prefer models that fit fully on the GPU, and services that can be stopped. Measure RAM when adding something heavy.
- **Git:** commit only when asked. Work on a `feat/...` branch, never directly on `master`. The owner asks for a fast-forward merge to `master` when ready. Nothing is pushed; there's no remote.
- **Privacy:** personal data (`src/data/`), model files (`models/`), the venv and secrets are gitignored. Anything in the group chat goes to Anthropic and OpenAI. Keep `profile.md` and private notes out of it.
- **Subscriptions, not APIs:** Claude and ChatGPT join through their **official CLIs signed in with the owner's subscriptions**. Never automate the chat websites or use unofficial API wrappers.

## Hardware and environment
| Machine | Specs | Role |
|---|---|---|
| **Laptop** (Windows 11 Home, this repo) | Ryzen 7 7735HS, 16 GB DDR5, **RTX 4050 Laptop 6 GB VRAM**, about 60 GB free disk | Runs Ollama on the GPU (`qwen3.5:4b`, about 52 tokens/s, 100% GPU), the group chat and the Laya service |
| **Ubuntu box** (desktop, always on) | Ryzen 5 3400G (no dedicated GPU, Vega 11 integrated), 16 GB DDR4-2400 (mismatched sticks), 224 GB SATA SSD, Docker and Tailscale installed | Planned always-on automation host. Too slow at reading prompts on the CPU for agent work |

- **Ollama** 0.40.x at `localhost:11434`. Models: `qwen3.5:4b` (main), `gemma4:26b` (17 GB, **cannot load**: out of memory; safe to delete).
- **Python:** `agent.py` and the chat logic in `groupchat.py` use **only the standard library** (any Python 3.13); the group chat still runs from `.venv` because its web layer is FastAPI. Everything else lives in **`.venv`** (created from miniconda Python 3.13.5): `fastapi` 0.165 + `uvicorn` 0.55 (the chat's web layer), `mcp` 1.30 + `watchfiles` 1.3 (coding room and `--reload`), `laya` 0.5.6, CPU `torch` 2.15, `onnx`, `onnxruntime`, `onnxscript`.
- **CLIs:** `claude` (Claude Code 2.1.x) and `codex` (codex-cli 0.172), both installed through npm and signed in. Check with `claude auth status` and `codex login status`.

## Repository layout
```
AGENTS.md              this file (CLAUDE.md imports it)
.claude/launch.json    preview servers: "groupchat" (8765) and "laya" (8766)
src/
  agent.py             proactive terminal agent (MVP)
  groupchat.py         group chat engine (framework-free): members, turn-taking, routing hook,
                       ChatService facade, main() picks the web layer
  web/fastapi_server.py  HTTP layer on FastAPI + uvicorn (default); API docs at /docs
  coding_room.py       coding room service and per-agent Git worktrees
  coding_sessions.py   persistent Claude stream-JSON and Codex app-server adapters
  coding_mcp.py        stdio MCP tools for the coding room
  web/coding_routes.py loopback API for coding-room controls and MCP callbacks
  web/dev_server.py    Uvicorn reload mode and persistent coding worker
  static/groupchat.html  chat UI and channel navigation
  routers.py           swappable addressee routers: laya / ollama / rules (chain with fallback)
  laya_server.py       Laya decision service (runs in .venv), backend onnx|torch
  laya_export_onnx.py  one-off export of Laya to ONNX plus 8-bit quantization -> models/
  config.json          all settings (model, proactive timings, notes vault, groupchat.router)
  README.md            user-facing usage docs
  data/                (gitignored) profile.md, history.jsonl, state.json, groupchat.jsonl
models/                (gitignored) laya-typed-decisions.onnx (1.6 GB), .int8.onnx (422 MB)
```

## How to run
```powershell
python src/agent.py --demo                       # proactive agent; --demo = check-ins every minute
.venv\Scripts\python src\groupchat.py            # group chat -> http://127.0.0.1:8765 (FastAPI; /docs)
.venv\Scripts\python src\laya_server.py          # Laya router service -> http://127.0.0.1:8766
.venv\Scripts\python src\laya_export_onnx.py     # rebuild models/ (takes about 8 min)
```
The chat server does **not** start Laya itself. If Laya isn't running, routing falls back to Ollama, then to rules.

## How the pieces work
### Proactive agent (`agent.py`)
- **Chat:** streaming replies from Ollama `/api/chat` with `think: false`, and `remember`/`forget` tools that write `data/profile.md`.
- **Proactive check:** a background thread asks the model for a `{speak, message, reason}` JSON decision, constrained with Ollama's `format`. Gates: quiet hours, a daily cap, a minimum gap, and not while the user is typing.
- **Context:** the profile, recent history, recently edited Obsidian notes, and **an explicit list of the coming week's dates**. Without that list the 4B model got weekdays wrong.

### Group chat (`groupchat.py`)
- **Layers:** the engine is framework-free and exposes `ChatService`:
  - `state`, `events_since(cursor, timeout)`, `send`, `stop`, `reset`, `set_member`, `set_mode`, `refresh`.
  - It raises `KeyError` (maps to 404) or `ValueError` (maps to 400).
- **Web layers:** each module in `src/web/` only translates HTTP to those calls through `serve(service)`.
  - The only layer is FastAPI (`groupchat.web: "fastapi"`). The old standard-library server was removed on purpose; don't bring it back. If FastAPI can't be imported, `main()` exits with a hint to use the `.venv`.
  - To add a framework, write `src/web/<name>.py` with `serve(service)` and register it in `WEB_LAYERS`.
  - Web layers must never import `groupchat`: it runs as `__main__`, so importing it creates a second copy with separate state.
- **Live updates:** server-sent events (`/api/events`, resumable with `Last-Event-ID`) push messages, typing, status and mode to the page. The FastAPI layer runs the blocking `events_since` in `asyncio.to_thread`. A single worker thread processes user messages.
- **Members** (`DEFAULTS.members`, overridable in config):
  - `claude`: `claude -p --tools "" --no-session-persistence --system-prompt-file ...`, with the prompt on stdin.
  - `chatgpt`: `codex exec -s read-only --skip-git-repo-check --ephemeral -o <file> -c model_reasoning_effort=low -`.
  - `qwen`: Ollama.

  Both CLIs run in an empty temporary folder (`%TEMP%\groupchat-agents`) so they can't see the project. On Windows the npm shims are `.cmd` files, so long text goes through **stdin or files, never command-line arguments**.
- **Prompting:**
  - Every message is wrapped as `<message n= from="...">`. The human is labeled **"User (the human)"**, never "You", because models read "You" as themselves and credited the wrong sender.
  - Each member is told its real capabilities (`CAPABILITIES`), so Claude doesn't claim it can run files.
  - Copied `<message>` wrappers and "Name:" prefixes are stripped from replies.
- **Who answers** (`resolve_addressees`), in this order:
  1. `@mentions` or `@all`.
  2. Group words ("everyone", "you all") open the question to the room.
  3. Plain names: the **router chain** decides who is spoken *to* versus *about*.
  4. No names: continue the one-on-one in `HUB.thread_with`, but only while that member was the last AI to speak.
  5. Otherwise, the mode decides:
     - **Moderated:** a Qwen moderator picks one member.
     - **Free-for-all:** every member is asked in parallel and may reply `PASS`.

  An AI's `@mention` pulls another member in **only if its reply contains "?"**. The cap is `max_ai_replies_per_message` (4). A member marked offline is re-checked when mentioned.
- **State:** the mode resets to `CFG["mode"]` (default moderated) on restart. System notices are not saved to the log.

### Coding room

- #coding-room is opt-in and has only Claude and Codex. Use the top-left channels
  toggle to switch back to #ai-lounge.
- **Start sessions** creates two retained worktrees from the committed app HEAD.
  Agents use the stdio MCP tools to send addressed messages or read their inbox.
  The room feeds those messages into the persistent CLI sessions.
- Install `requirements-coding.txt` for the MCP bridge. The coding routes require
  loopback. `--port` lets this branch run beside the existing app.
- `--reload` keeps the coding worker and its MCP endpoint outside the Uvicorn reload lifecycle.
  The watcher excludes `src/data` so agent worktree edits do not restart the web server.
- **Stop** preserves worktrees for review. CLI logs live in the ignored run folder.
  Room messages and active session state are held in memory.

### Routers (`routers.py`)
- **Interface:** `decide(text, names, recent, labels) -> ids`. `ChainRouter` tries each router in order, always ends on `rules`, and reports which one decided ("routed by laya" in the chat).
- **Config:** `groupchat.router` in `config.json`: `{"chain": ["laya","ollama","rules"], "laya_url", "laya_mode": "choice"|"noul", "laya_threshold"}`.
- **`ollama`:** Qwen with a JSON schema at temperature 0. Got 10/10 cases × 5 runs right, about 4 s.
- **`laya`:** the Laya typed-decision model (ModernBERT-large, 0.4B, Apache-2.0) behind `laya_server.py`.
  - `choice` mode ("who is the human talking to?") got **3/4 right in about 0.4 s**.
  - `noul` (yes/no per member) was close to 50/50 and is not usable.
  - Its confidence numbers are uncalibrated (about 0.03–0.10), so they're ignored.
- **`rules`:** a name in the first 3 words counts as addressing. It's the last resort.

### Laya service (`laya_server.py`)
- **Endpoints:** `GET /health`, and `POST /decide {state, questions}` which returns laya's result as JSON.
- **Backend:**
  - **ONNX 8-bit** (default when `models/*.int8.onnx` exists): **about 713 MB RAM**.
  - **PyTorch:** about 2,074 MB RAM on the CPU.
- **Laya can't be served by Ollama.** The GGUF versions on Hugging Face contain only the ModernBERT body, without the decision layer, and Ollama can't run a classifier layer.
- **Export gotchas** (`laya_export_onnx.py`):
  - Call `torch.backends.mha.set_fastpath_enabled(False)`; otherwise `aten::_transformer_encoder_layer_fwd` fails to export.
  - Use the legacy exporter (`dynamo=False`), opset 18, and an example batch with at least 2 option markers.
  - Quantize with `onnxruntime.quantization.quantize_dynamic` (QInt8).
  - `laya.load(MODEL, backend="onnx", onnx_path=...)` loads the result.
- **Accuracy:** the 8-bit ONNX version has **not** been checked against PyTorch (the owner said to skip testing).

## Decisions and findings so far
- **Engine:** Ollama over ExLlamaV3. ExLlamaV3 has a heavier Python process, doesn't unload when idle, and is harder to set up on Windows; its gains only matter for 7–8B models.
- **Model:** `qwen3.5:4b`, which fits 6 GB with a 16K context. Other candidates researched: Granite 4.2 3B; LFM2.5-8B-A1B (a mixture-of-experts model, good for the Ubuntu box's CPU); Gemma 4 E4B (a large download, VRAM fit unverified).
- **Recommended Ollama settings** (not yet applied): `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_KEEP_ALIVE=10m`. Keep the laptop in hybrid GPU mode, not dGPU.
- **Hardware:** no GPU purchase for now (budget). If one is bought later, a used **RTX 3060 12 GB** for the Ubuntu box. Avoid 8 GB cards.
- **Reference projects:**
  - Hermes Agent (Nous Research, MIT): an agent with chat-app gateways.
  - Odysseus (AGPL-3.0, so borrow ideas, not code): its ideas worth taking are a SQLite sessions/messages schema, compacting old messages, scheduled tasks with run logs, and extracting memories in the background after each reply.

## Current status
- **On `master`, everything is merged:**
  1. The proactive assistant MVP.
  2. The group chat.
  3. Free-for-all mode, typing bubbles and sender tags.
  4. Addressee routing, with the swappable routers and the Laya ONNX service.
  5. The FastAPI backend: the chat engine split from the web layer, which is now FastAPI only (the standard-library server was removed).
  6. The coding room (#coding-room): Claude and Codex as persistent coding sessions, each in its own Git worktree, messaging each other through MCP tools. Built in a Codex session; checked with a two-way smoke test (no file edits).
- **Coding room known issues:**
  - Codex's app-server asks for approval before MCP tool calls and the adapter rejects all approval requests, so the two room tools are pre-approved with `mcp_servers.coding_room.tools.<tool>.approval_mode="approve"`. Keep that list to the room's own tools.
  - Ctrl+C doesn't stop the server while a page is open (the live-update connection keeps uvicorn waiting). Close the tab or the terminal instead.
  - A second server on another port (`--port`) shares `data/groupchat.jsonl` with the main one.
  - The coding room is wired directly into `groupchat.py` and the FastAPI layer instead of being a swappable part. It can only be turned off with `groupchat.coding_room.enabled: false`.
- **Not yet verified:** that the 8-bit ONNX Laya answers like the PyTorch version.

## Future plans (agreed or proposed, roughly in priority order)
1. **Per-agent usage panel** in the group chat: the relay logs each call per member (requests, response time, errors, tokens where reported). Subscription billing pages don't show per-call usage.
2. **Member badges:** how each member connects and how it's billed (local, subscription, API), filled in from config, not from what the models say about themselves.
3. **Laya accuracy:** fine-tune it on the owner's own chat-addressing examples (its model card's recommendation; it misses cases like "thanks claude. chatgpt can you go next?"). Optionally run it on the GPU.
4. **Proactive assistant phases**, on the Ubuntu box as an always-on Python service, using the laptop's GPU over Tailscale with `OLLAMA_HOST=0.0.0.0`, private network only. Until then, keep new code portable to this split: addresses come from config, nothing assumes Windows, and everything keeps working when the laptop's Ollama is unreachable.
   - Telegram bot channel (or ntfy for push notifications).
   - Google Calendar and Gmail (read-only, the owner signs in), for morning summaries and deadline reminders.
   - Obsidian vault synced to the box with Syncthing; learning a profile from the notes.
   - RSS feeds on the owner's interests, plus the university schedule (an ICS link or a folder).
   - A feedback loop (👍/👎) and approvals before any action.
   - Use the Odysseus-style background memory extraction after replies instead of tool calls during them.
5. **Containers for the Ubuntu box only:** a Dockerfile and `docker-compose.yml` for its always-on services (the proactive assistant, Telegram or ntfy, Mosquitto, the scheduler, Laya on the CPU), pointing at the laptop's Ollama over Tailscale. **Don't containerize on the laptop:** Docker Desktop on Windows Home adds a WSL2 virtual machine that holds 1–2 GB+ of RAM, and the group chat needs the CLIs signed in on the host.
6. **Messaging between agents** on different machines: plain HTTP first, MQTT (Mosquitto) when there are many agents.
7. **Storage:** move chat storage from JSONL to SQLite sessions/messages tables, and compact old messages near the context limit.
