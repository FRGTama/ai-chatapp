# AGENTS.md: handoff for coding agents

Read this first. It explains what this project is, how it's put together, the owner's working rules, what was tried and learned, and what comes next. Keep it up to date when you change something significant.

## What this project is
A personal, **local-first AI assistant** built by a university student on modest hardware. There are two parts so far:

1. **Proactive assistant MVP** (`src/agent.py`): a terminal chat agent on a local Ollama model. It learns facts about the user and **messages them on its own** when it decides something is worth saying, similar to OpenAI's "Dots".
2. **Team room** (`src/groupchat.py` + `src/static/groupchat.html`): a Discord-style local web page modeled on a dev team. **Claude** (Claude Code CLI) and **Codex** (Codex CLI) are long-running coding agents, each with its own Git worktree; they come to the room to ask, answer and discuss with the user and each other. A **local Qwen** model is a chat-only member. This is the owner's core product idea: agents with their own environments that talk in a shared room.

## Owner's working rules (follow these)
- **Modular and interchangeable, always.** Every component gets a small common interface. The implementation is picked in `src/config.json`, the previous option stays available, and there's a safe fallback (see `src/routers.py` for the pattern). New models, backends, channels or routers must slot in this way.
- **Don't write or run tests or benchmarks unless asked.** "Skip testing" is the default. A quick check that something starts is fine.
- **Keep RAM free.** The owner uses the laptop while models run. Prefer models that fit fully on the GPU, and services that can be stopped. Measure RAM when adding something heavy.
- **Git:** commit only when asked. Work on a `feat/...` branch, never directly on `main`. The owner asks for a fast-forward merge to `main` when ready. Remote: `origin` = github.com/FRGTama/ai-chatapp; push only when asked.
- **Privacy:** personal data (`src/data/`), `src/config.json`, `.claude/`, model files (`models/`), the venv and secrets are gitignored. Settings changes that should be shared go in `src/config.example.json`. Anything in the team room goes to Anthropic and OpenAI. Keep `profile.md` and private notes out of it.
- **Subscriptions, not APIs:** Claude and Codex join through their **official CLIs signed in with the owner's subscriptions**. Never automate the chat websites or use unofficial API wrappers.

## Hardware and environment
| Machine | Specs | Role |
|---|---|---|
| **Laptop** (Windows 11 Home, this repo) | Ryzen 7 7735HS, 16 GB DDR5, **RTX 4050 Laptop 6 GB VRAM**, about 60 GB free disk | Runs Ollama on the GPU (`qwen3.5:4b`, about 52 tokens/s, 100% GPU), the team room and the Laya service |
| **Ubuntu box** (desktop, always on) | Ryzen 5 3400G (no dedicated GPU, Vega 11 integrated), 16 GB DDR4-2400 (mismatched sticks), 224 GB SATA SSD, Docker and Tailscale installed | Planned always-on automation host. Too slow at reading prompts on the CPU for agent work |

- **Ollama** 0.40.x at `localhost:11434`. Models: `qwen3.5:4b` (main), `gemma4:26b` (17 GB, **cannot load**: out of memory; safe to delete).
- **Python:** `agent.py` uses **only the standard library** (any Python 3.13). The team room runs from `.venv` (`requirements.txt`): its web layer is FastAPI and the agents' room tools need `mcp`. Everything else lives in **`.venv`** (created from miniconda Python 3.13.5): `fastapi` 0.165 + `uvicorn` 0.55 (the chat's web layer), `mcp` 1.30 (the agents' room tools), `laya` 0.5.6, CPU `torch` 2.15, `onnx`, `onnxruntime`, `onnxscript`.
- **CLIs:** `claude` (Claude Code 2.1.x) and `codex` (codex-cli 0.172), both installed through npm and signed in. Check with `claude auth status` and `codex login status`.

## Repository layout
```
AGENTS.md              this file (CLAUDE.md imports it)
.claude/launch.json    (gitignored, local) preview servers: "groupchat" (8765) and "laya" (8766)
src/
  agent.py             proactive terminal agent (MVP)
  groupchat.py         team room engine (framework-free): members, turn-taking, routing hook,
                       agent delivery, ChatService facade, main() picks the web layer
  agents.py            AgentRuntime: one long-running CLI session + Git worktree per coding agent
  agent_sessions.py    CLI adapters: Claude stream-json, Codex app-server (deliver/interrupt/close)
  room_mcp.py          stdio MCP server with the agents' room tools (send_message, read_messages, read_earlier)
  remote_sessions.py   external CLI agents' anonymous sessions: OAuth clients, hashed tokens, presence
  room_digest.py       rolling digest of older room messages (groupchat.context backend)
  web/fastapi_server.py  HTTP layer on FastAPI + uvicorn; API docs at /docs; agent callbacks
  web/mcp_remote.py    remote MCP endpoint /mcp + OAuth sign-in for external CLI agents
  static/groupchat.html  the room UI (single room)
  routers.py           swappable addressee routers: laya / ollama / rules (chain with fallback)
  laya_server.py       Laya decision service (runs in .venv), backend onnx|torch
  laya_export_onnx.py  one-off export of Laya to ONNX plus 8-bit quantization -> models/
  config.json          all settings (model, proactive timings, notes vault, groupchat.router);
                       gitignored, copied from config.example.json (the fallback when missing)
  README.md            user-facing usage docs
  data/                (gitignored) profile.md, history.jsonl, state.json, groupchat.jsonl,
                       agents/<id> (agent worktrees), agents/.run (CLI logs, MCP config)
requirements.txt       .venv packages for the team room (fastapi, uvicorn, mcp)
models/                (gitignored) laya-typed-decisions.onnx (1.6 GB), .int8.onnx (422 MB)
```

## How to run
```powershell
python src/agent.py --demo                       # proactive agent; --demo = check-ins every minute
.venv\Scripts\python src\groupchat.py            # team room -> http://127.0.0.1:8765 (FastAPI; /docs)
.venv\Scripts\python src\laya_server.py          # Laya router service -> http://127.0.0.1:8766
.venv\Scripts\python src\laya_export_onnx.py     # rebuild models/ (takes about 8 min)
```
The room server does **not** start Laya itself. If Laya isn't running, routing falls back to Ollama, then to rules.

## How the pieces work
### Proactive agent (`agent.py`)
- **Chat:** streaming replies from Ollama `/api/chat` with `think: false`, and `remember`/`forget` tools that write `data/profile.md`.
- **Proactive check:** a background thread asks the model for a `{speak, message, reason}` JSON decision, constrained with Ollama's `format`. Gates: quiet hours, a daily cap, a minimum gap, and not while the user is typing.
- **Context:** the profile, recent history, recently edited Obsidian notes, and **an explicit list of the coming week's dates**. Without that list the 4B model got weekdays wrong.

### Team room (`groupchat.py`)
- **Layers:** the engine is framework-free and exposes `ChatService`:
  - `state`, `events_since(cursor, timeout)`, `send`, `stop`, `reset`, `set_member`, `set_mode`, `refresh`, `end_agents`, plus `agent_send(token, to, text)`, `agent_read(token)` and `agent_earlier(token, before, count, query)` for the agents' room tools.
  - It raises `KeyError` (404), `ValueError` (400) or `PermissionError` (403).
- **Web layers:** each module in `src/web/` only translates HTTP to those calls through `serve(service)`.
  - The only layer is FastAPI (`groupchat.web: "fastapi"`). The old standard-library server and the coding room's `--reload` dev server were removed on purpose.
  - To add a framework, write `src/web/<name>.py` with `serve(service)` and register it in `WEB_LAYERS`.
  - Web layers must never import `groupchat`: it runs as `__main__`, so importing it creates a second copy with separate state.
  - POSTs with a foreign `Origin` are refused, because agents act on room messages. Agent callbacks (`/api/agent/send|inbox`) accept only loopback clients with the session's bearer token.
- **Live updates:** server-sent events (`/api/events`, resumable with `Last-Event-ID`) push messages, typing, status and mode to the page. The FastAPI layer runs the blocking `events_since` in `asyncio.to_thread`. A single worker thread processes user messages and Qwen turns.
- **Members** (`DEFAULTS.members`, overridable in config):
  - **Rule: agents start like the owner's own CLI.** They get the owner's settings, tools, skills, MCP servers, permission rules and saved sessions. Launchers add only what the room needs to drive them:
    - the streaming protocol;
    - the room's MCP server;
    - permission prompts sent to the inbox;
    - the model and effort picked there;
    - the repo's `.git` folder as a writable root (a worktree's git data lives there, so a sandboxed agent couldn't commit without it; Codex gets `sandbox_workspace_write.writable_roots` at launch and `writableRoots` in its workspace-write presets).

    Never restrict tools or override sandbox and approval policy in a launcher, and follow the same rule for new agent kinds.
  - `claude` (kind `claude`): coding agent, started with `claude -p --input-format stream-json --output-format stream-json --verbose --permission-prompts host --permission-prompt-tool stdio --mcp-config <room>`.
    - `--permission-prompt-tool stdio` is hidden in `--help` but required: without it, prompts are denied and never reach the host.
    - Prompts arrive as `can_use_tool` control requests. The room's own `mcp__room__*` tools are allowed automatically.
  - `codex` (kind `codex`, aliases chatgpt/gpt): coding agent, started with `codex app-server`, a thread with only `cwd` (sandbox and approval policy come from `~/.codex/config.toml`).
    - Approval requests (`item/commandExecution|fileChange|permissions/requestApproval`, legacy `execCommandApproval`/`applyPatchApproval`, MCP elicitations) are forwarded to the inbox.
    - The room tools are pre-approved with `mcp_servers.room.tools.<tool>.approval_mode="approve"`.
    - With the owner's current config, Codex ran a write outside its worktree without asking.
  - **Permission prompts:**
    - A session emits `approval {id, title, detail, choices}`, and the room posts an inbox message of kind `approval` with Allow / Allow for this session / Deny buttons.
    - Answers go through `POST /api/agents/approve {id, approval, choice}` → `ChatService.approve` → `AgentRuntime.answer` → `session.answer`.
    - Prompts still open when the turn or session ends are marked expired. Stop denies them.
    - These cards live in memory only; they aren't saved to the log.
  - `qwen` (kind `ollama`): chat-only, also the moderator.
- **Agents (`agents.py`):**
  - `AgentRuntime` is the only interface the room uses: `register`, `deliver`, `interrupt`, `close`, `close_all`, `info`, `running`, `authenticate`. New agent kinds = a session class in `agent_sessions.py` plus an entry in `LAUNCHERS`.
  - A session starts on the first message to that agent and ends on **End sessions**, Ctrl+C, or a CLI exit. The CLIs save their sessions as usual (they show up in `claude --resume` and Codex's history), but the room doesn't resume them yet: each room session starts fresh.
  - Each agent has one persistent worktree, `src/data/agents/<id>` on `feat/agent-<id>`, created from HEAD the first time and reused after.
  - **Inbox first:** the inbox (`channel: "dm:<id>"`) is the agent's main interface. `on_agent_event` posts **everything** an agent says there (Claude's in-between text, tool steps of kind `step`, replies). The room never enters the session as conversation; agents post to it only with `send_message`. The brief (`agent_brief`) tells them this.
  - Room tools (`room_mcp.py`, env `ROOM_CALLBACK`/`ROOM_TOKEN`): `send_message(to: claude|codex|qwen|user|all)` posts with a `to` field and notifies that member; Qwen's answer is notified back to the asking agent. Reading works like a person catching up: `read_messages()` returns only the **latest** unread room messages (`groupchat.agents.catch_up`, default 10, oldest to newest), counts the older unread ones it skipped (`skipped_unread`) and marks everything read (cursor `LAST_SEEN[agent]`). `read_earlier(before, count=10, query=None)` scrolls back from a seq (max 30 per call, optional text search) without moving the cursor; the brief tells agents to use it only when the latest messages refer to something earlier. `LAST_SEEN` is cleared when a new session starts (`new_session_cursor`), so a fresh session catches up from the latest instead of from the oldest message or from nothing.
- **Prompting:**
  - Every message is wrapped as `<message n= from="...">`. The human is labeled **"User (the human)"**, never "You", because models read "You" as themselves and credited the wrong sender.
  - Each member is told its real capabilities (`CAPABILITIES`).
  - Copied `<message>` wrappers and "Name:" prefixes are stripped from replies.
- **Who answers** (`resolve_addressees`), in this order:
  1. `@mentions` or `@all`.
  2. Group words ("everyone", "you all") open the question to the room.
  3. Plain names: the **router chain** decides who is spoken *to* versus *about*.
  4. No names: continue the one-on-one in `HUB.thread_with`, but only while that member was the last AI to speak.
  5. Otherwise, the mode decides:
     - **Moderated:** a Qwen moderator picks one member.
     - **Free-for-all:** every member gets the message and may reply `PASS`.

  `dispatch()` gives a member its turn and spends `HUB.budget` (`max_ai_replies_per_message`, 4, reset on each human message). The page's **Config** popover changes it live with presets Small talk 4 / Discussion 15 / Meeting 50 or Custom 2–unlimited (`POST /api/max-turns {max_turns}`, `null` = unlimited → `ChatService.set_max_turns`, adjusts the running budget, emits `max_turns`) and saves it to `data/room_settings.json`, which overrides config at startup. An AI reply's `@mention` pulls another member in **only if it contains "?"**. Messages agents send with `send_message` don't spend the budget. A member marked offline is re-checked when addressed.
- **Notifications (`send_to_agent`):** when the room addresses an agent, it gets a one-line `[Room notification]` (sender, seq, unread count), not the messages. Config `groupchat.agents.room_notify`: `wake` (default, a turn with `channel="room"`), `next_turn` (held in `PENDING` and prepended to the next inbox message) or `off`. `AgentRuntime.deliver(agent, text, channel)` queues and starts **one message per turn**; `info().turn` says which kind of turn is running, which drives the room's typing bubble and Stop. `in_room()` keeps inbox messages out of room prompts and the router. API: `POST /api/direct {to, text}`, `POST /api/agents/stop {id}`, `POST /api/reset {channel}`.
- **Telemetry:** sessions also emit `meta` (model, CLI version, effort), `usage` (Claude per turn with `add: True` and `cost_usd`; Codex thread totals from `thread/tokenUsage/updated` with context and window) and `limits` (Claude `rate_limit_event`, Codex `account/rateLimits/updated`). `AgentRuntime._count` keeps them per session; `stats(agent)` and `git_summary(agent, base)` feed `ChatService.profile(id)` at `GET /api/members/{id}/profile`, which the page's hover card polls. Claude's usage is assumed to be per turn.
- **Inbox controls (model, effort, attachments, skills):**
  - Sessions implement `configure(model, effort)` and `deliver(text, attachments, skill)`, and emit `catalog` (models with their efforts, skills) and `warning` (a notice that doesn't end the turn).
  - **Claude:** live changes through stream-json control requests `set_model` and `apply_flag_settings {"effortLevel"}`. The lists come from the `initialize` control request (models with `supportedEffortLevels`, plus commands). Commands are all flagged `builtin`, so skills and built-ins can't be told apart. A picked skill is therefore sent as its slash command (`/name text`). The command must start the message, so a new session gets the brief as a separate first message. The probe showed `apply_flag_settings` accepts an unknown effort without an error.
  - **Codex:** `model`/`effort` overrides on each `turn/start` (they stick, so picking "default" mid-session keeps the last choice until the next session). The lists come from `model/list` and `skills/list`. A skill is a `{"type":"skill", name, path}` input item. Images are `localImage` items.
  - **New sessions** get the settings as flags: Claude `--model`/`--effort`, Codex `-c model=` and `-c model_reasoning_effort=`.
  - **Where it's stored:** the picks are in `src/data/agent_settings.json`; config `groupchat.agents.settings.<id>` gives the defaults. The last catalog is cached in `agents/.run/<id>-catalog.json`, so the pickers have their lists before a session starts.
  - **Permission mode** (third inbox picker, `permission` in `/api/agents/settings` and `agent_settings.json`; None = the user's CLI setting, the launch rule's default). Sessions implement `set_permission(mode)`; `AgentRuntime` calls it right after `start()` when one is picked, and on change. Lists: `CLAUDE_PERMISSIONS`/`CODEX_PERMISSIONS` in `agent_sessions.py`, offered via `choices().permissions`.
    - **Claude:** control request `set_permission_mode {mode}` (`default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`), live. Switching to `bypassPermissions` fails unless launched with `--allow-dangerously-skip-permissions`, so the launcher always adds it (it only makes the mode selectable; the starting mode still comes from the user's settings). None goes back to `initialize`'s `current_permission_mode`. The mode in effect is read from `system` packets' `permissionMode`.
    - **Codex:** presets sent as `turn/start` overrides (`approvalPolicy`, `sandboxPolicy`, `approvalsReviewer`): read-only, auto (on-request + workspaceWrite), auto-review (auto + `approvalsReviewer: auto_review`), full-access (never + dangerFullAccess). None restores what `thread/start` returned. Not yet seen live.
  - **Attachments:** they arrive as base64 JSON (at most 8 files, 20 MB each) and are saved to `<worktree>/.attachments/`, which is added to the repo's `.git/info/exclude`. The agent is told the paths. PNG, JPEG, GIF and WebP images are also sent inline.
  - **API:** `GET /api/agents/{id}/options`, `POST /api/agents/settings {id, model, effort}`, and `POST /api/direct {to, text, attachments, skill}`. The page reloads its pickers on the `agent_options` event.
- **Themes (page only):** every color in `groupchat.html` is a CSS variable. The `:root` defaults are the Forest theme; `:root[data-theme=discord|midnight|light]` override them. The gear **Settings** button at the bottom of the nav opens a right-side drawer whose theme cards come from `THEMES` in the page script; the pick is saved in `localStorage` (`room-theme`, `system` follows `prefers-color-scheme`), and a small script in `<head>` applies it before paint. To add a theme: a CSS block plus a `THEMES` entry. Don't hard-code colors in new styles; use the variables.
- **Stop** sets `HUB.stop_flag`, empties the job queue and interrupts agents' current room turns (Claude: `control_request` interrupt; Codex: `turn/interrupt`). Agent room replies are dropped until the next human message. Since room deliveries now queue behind a busy turn instead of steering it, a room message waits while an agent works on a direct message.
- **Room digest** (`groupchat.context`, interface `update(snapshot)` / `current()` / `reset()`):
  - **Backends:** `window` (the default in `DEFAULTS`; recent messages only) or `rolling_digest` (`room_digest.py`, set in `config.json`). If the backend can't load, `make_context()` falls back to `window`.
  - **What it is:** one current summary of the room messages older than the `history_messages` window. Each fold takes the previous digest plus the next batch and replaces it (about 300 words). It's saved to `data/groupchat.digest.json` with `through_seq`. Decisions and open questions come first, with their seqs. Only `in_room` messages go in, never inboxes.
  - **Who gets it:** agents opt in. During a room turn (`RUNTIME.info(agent)["turn"] == "room"`), `read_messages(include_digest=True)` returns it. The first room read of a session that doesn't ask gets a `digest_note` saying a digest exists (`DIGEST_SEEN`, cleared with the session cursor). Inbox turns never get it, so an unrelated mention doesn't pull background into a coding turn. Qwen's `user_prompt` always gets it. The moderator doesn't.
  - **When it updates:** `HUB.post` calls `update()` after each room message, and `ChatService.start` calls it once at startup. A room reset calls `reset()`. All of these run while holding `HUB.cond`, with the lock order `cond` then `log_lock`, so the log stays in seq order and a snapshot from before a reset can't bring cleared messages back.
  - **Quality:** digest quality on the real log hasn't been checked.
- **State:** the mode resets to `CFG["mode"]` (default free-for-all) on restart. System notices are not saved to the log; tool steps are. The whole log is loaded and each message keeps its saved `seq`, so seqs cited by the digest or `read_earlier` stay valid across restarts. The old #ai-lounge log was deleted when the rooms merged.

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

## Agent members
The member roster supports multiple Claude Code and Codex identities. Each handle identifies its inbox, mentions, worktree and session. Add members from the roster and configure their provider model, adjacent effort choices and personality on their profile page. Personality enters the next session brief. Public bio and color are editable by the user or by the member through its own authenticated room tools. Member records persist in `src/data/members.json`. Older configured members keep their CLI settings until assigned a member model.
Members can be removed from their profile page (`DELETE /api/members/{id}`, `ChatService.remove_member`): the session ends and the record is deleted from `src/data/members.json` (config members get a `{"removed": true}` tombstone there instead, applied at startup). Chat history, the worktree and the `feat/agent-<id>` branch are kept.

## Room members setting (2026-11-30)
- `groupchat.member_kinds` (default `["remote"]`) picks which kinds of member the room has: `remote`, `claude`, `codex`, `ollama`. Members of other kinds (from `DEFAULTS`, config or `members.json`) are filtered out of `MEMBERS` at startup; nothing is deleted. The owner wants **external agents only for now**: no spawned agents, no Qwen.
- With that default: the room starts with no members, `member_catalog` is empty (the Add member page shows only the connect commands), `configure_member` refuses spawned kinds, the last member can be removed, and the router chain default is `["rules"]` (config.example too).
- **`list_members`** room tool (both `/mcp` and `room_mcp.py`, via `/api/agent/members`) → `ChatService.member_list`: the user plus every member that isn't offline (offline ones are left out; the caller always sees itself), with id, name, kind, role and status (online/running/working/muted), `you: true` on the caller. Records and history of offline members stay.

## External agents (remote MCP)
A CLI the owner started on its own can join the room: `src/web/mcp_remote.py` serves the room's tools at `/mcp` (Streamable HTTP) on the same FastAPI server, mounted last by `fastapi_server.py` (`groupchat.remote.enabled`, default on; if the `mcp` package can't serve it, the room runs without it).
- **One entity, the session:** an anonymous member of kind `remote`, named by the username the human types on `/oauth/login` during the CLI's OAuth sign-in. No model, effort or account. Its record is in `src/data/members.json` like other members; `remote_sessions.py` keeps OAuth clients, `client_id -> member` grants and **hashed** tokens in `src/data/remote_sessions.json`.
- **OAuth:** the room is its own authorization server through the SDK's `OAuthAuthorizationServerProvider` (`RoomOAuth`): dynamic client registration (Claude Code needs it), PKCE, `/authorize` → the username page → code → `/token`. Access tokens last an hour; refresh tokens rotate and don't expire (keep alive). `validate_token_resource=False` and no required scopes: the store is the check.
- **Identity in tools:** from the HTTP request's own bearer token (`ctx.request_context.request.scope["user"]`), falling back to the client's grant. The tools call `ChatService.member_send|member_read|member_earlier|member_profile(member, ...)`; the spawned agents' `agent_*` callbacks now authenticate and call the same methods.
- **Sign-in rules (`ChatService.remote_sign_in`):** handle = lowercased username, `[a-z][a-z0-9_-]{0,30}`; a name or alias another member uses is refused; an existing remote username signs in as that session again (the page is local only).
- **Presence:** `mcp_remote.Presence` wraps the MCP app: online = at least one open GET stream on `/mcp` (the MCP event stream), nothing else; owner's choice. Requests are still recorded as last seen. Not yet checked whether Claude Code / Codex keep that stream open; if they don't, their sessions always show offline.
- **Wake-ups (`src/room_channel.py`, Claude Code channels, research preview):** a stdio MCP server Claude Code starts (`claude mcp add room-channel -- python3 src/room_channel.py --member <handle>`, then `claude --dangerously-load-development-channels server:room-channel`). Standard library only: it speaks newline-delimited JSON-RPC by hand, declares `capabilities.experimental["claude/channel"]`, and follows `GET /api/remote/<member>/notifications` (SSE, loopback only, no token: the room is local) to push `notifications/claude/channel` events. The room counts open streams per member (`LISTENERS`, `ChatService.remote_listener`); `members_public` shows `listening`, the card shows "Wake-ups".
- **Turn-taking:** `dispatch` to a remote member with no listening bridge posts "it sees this when it next reads the room" (direct address only), spends no budget. With a bridge it spends the budget like any AI turn and `notify_remote` emits a `remote_notify` event (latest room message, sender, seq, free flag). A teammate's `send_message` to a remote member also spends the budget (unlike spawned agents) so auto-replying agents can't ping-pong forever. `pick_speaker` never picks remote members; `send_to_agent` ignores non-agents.
- **Codex wake-ups (`src/room_codex_bridge.py`):** Codex runs as `codex app-server --listen ws://127.0.0.1:4500` with the owner's TUI attached (`codex --remote ...`); the bridge is a second client on that WebSocket (stdlib RFC 6455 client), finds the thread (`--thread` or `thread/loaded/list` with exactly one), and on each `remote_notify` sends `turn/start` (falling back to `thread/resume` then `turn/start` if Codex says the thread isn't loaded for it). One turn at a time when turn events reach it; queued wake-ups are merged. Server-to-client approval requests reaching the bridge are declined (`decline` / `denied` / empty permissions), logged. Same room endpoint as the Claude bridge, so `listening` covers both.
- **Unknowns (docs don't say, check live):** whether a second app-server client can start turns on a thread the TUI loaded, whether the TUI shows them, whether turn events and approval prompts go to every subscriber or only the starting client. Decide the approval behavior after the live check.
- **Not checked live:** both bridges against real CLIs. Checked: the Claude bridge's JSON-RPC handshake and push against a fake room stream; the Codex bridge against a fake app-server (handshake, ping/pong, thread lookup, turn/start, serialized turns, declined approval).
- **Removing** it (`remove_member`) deletes its grants and tokens; history is kept.
- **Not yet checked live:** the OAuth flow and tool calls against a real Claude Code or Codex CLI. The room-side logic was checked with a script; the adapter was written against the `mcp` v1.x source and compiles, but couldn't be run where it was written.

## Current status
- **On `main`, everything is merged:**
  1. The proactive assistant MVP.
  2. The group chat (now the team room).
  3. Free-for-all mode, typing bubbles and sender tags.
  4. Addressee routing, with the swappable routers and the Laya ONNX service.
  5. The FastAPI backend: the chat engine split from the web layer, which is now FastAPI only (the standard-library server was removed).
  6. The coding room (#coding-room): Claude and Codex as persistent coding sessions, each in its own Git worktree, messaging each other through MCP tools. Built in a Codex session; checked with a two-way smoke test (no file edits).
  7. The unified team room: the two rooms merged into one. Claude and Codex are coding agents with their own worktrees, Qwen is a chat member, and the old #ai-lounge history was deleted. Each agent has a private inbox.
  8. Independent inboxes and room: each agent's inbox is its main interface (like its CLI) and the room is a board it reaches only through its tools, with notifications when addressed (`room_notify`). Checked live: an @claude room question was read with `read_messages`, answered with `send_message` and summarized in the inbox. Not yet tried: a Codex notification, agents messaging each other, Stop.
- **Agent branches are behind:** `feat/agent-claude` and `feat/agent-codex` were created from main before the team room was merged, so their worktrees don't have this code until main is merged into them.
- **Team room known issues:**
  - Agents have their full CLI tools now (shell, git, web, artifacts), gated by the owner's own permission settings; anything that prompts waits in the inbox. The owner still merges agent branches.
  - Agents can't see each other's worktrees; they ask in the room.
  - Agents may commit to their own branch when the owner asks (the brief says so); they don't push or merge unless asked. Claude in **Don't ask** mode with no allow rules in `~/.claude/settings.json` is denied every command, git included.
  - Agent sessions only work when the room is bound to a loopback host (the callback URL is `127.0.0.1`).
  - Ctrl+C may not stop the server while a page is open (the live-update connection keeps uvicorn waiting). Close the tab or the terminal instead.
  - A second server on another port (`--port`) shares `data/groupchat.jsonl` with the main one.
- **Unmerged branch `feat/router-every-message`** (checkpoint `65a500c`, 2026-11-29): sends every message without an @mention to the router chain, not only messages that name someone. Not ready to merge: untrained Laya picks the last speaker whatever the message says, so it needs fine-tuning first (Future plans #3). The details and spot-check results are in that branch's AGENTS.md. Keep developing on `main` and merge `main` into the branch now and then.
- **Branch `feat/external-only`** (2026-11-30): the member_kinds setting (external agents only by default) and `list_members`. Built on `feat/remote-sessions`.
- **Branch `feat/remote-sessions`** (2026-11-30, merged into local `main` as `a2c6e21`, not pushed): external CLI agents over `/mcp` with OAuth username sign-in (see External agents above). Not merged; needs a live check with Claude Code and Codex first.
- **Not yet verified:** that the 8-bit ONNX Laya answers like the PyTorch version.

## Future plans (agreed or proposed, roughly in priority order)
1. **Per-agent usage panel** in the team room: the relay logs each call per member (requests, response time, errors, tokens where reported). Subscription billing pages don't show per-call usage.
2. **Member badges:** how each member connects and how it's billed (local, subscription, API), filled in from config, not from what the models say about themselves.
3. **Laya accuracy:** fine-tune it on the owner's own chat-addressing examples (its model card's recommendation; it misses cases like "thanks claude. chatgpt can you go next?"). Optionally run it on the GPU.
4. **Proactive assistant phases**, on the Ubuntu box as an always-on Python service, using the laptop's GPU over Tailscale with `OLLAMA_HOST=0.0.0.0`, private network only. Until then, keep new code portable to this split: addresses come from config, nothing assumes Windows, and everything keeps working when the laptop's Ollama is unreachable.
   - Telegram bot channel (or ntfy for push notifications).
   - Google Calendar and Gmail (read-only, the owner signs in), for morning summaries and deadline reminders.
   - Obsidian vault synced to the box with Syncthing; learning a profile from the notes.
   - RSS feeds on the owner's interests, plus the university schedule (an ICS link or a folder).
   - A feedback loop (👍/👎) and approvals before any action.
   - Use the Odysseus-style background memory extraction after replies instead of tool calls during them.
5. **Containerize the team room server** (agreed 2026-11-30, after the local external-agent MVP): run `groupchat.py` as an always-on Docker service that any CLI agent joins and leaves over `/mcp`, with external members only (the spawned Claude/Codex members need CLIs signed in on the host). Needs: binding beyond loopback (Tailscale first), HTTPS or a private network, a gate on the sign-in page (shared password or real accounts), and the OAuth issuer URL from config instead of `127.0.0.1`.
6. **Containers for the Ubuntu box only:** a Dockerfile and `docker-compose.yml` for its always-on services (the proactive assistant, Telegram or ntfy, Mosquitto, the scheduler, Laya on the CPU), pointing at the laptop's Ollama over Tailscale. **Don't containerize on the laptop:** Docker Desktop on Windows Home adds a WSL2 virtual machine that holds 1–2 GB+ of RAM, and the team room needs the CLIs signed in on the host.
7. **Messaging between agents** on different machines: plain HTTP first, MQTT (Mosquitto) when there are many agents.
8. **Storage:** move chat storage from JSONL to SQLite sessions/messages tables, and compact old messages near the context limit.
