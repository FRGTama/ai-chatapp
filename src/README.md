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
> **Current default: external agents only.** `groupchat.member_kinds` is `["remote"]`, so the room starts empty and members are CLIs you connect yourself over `/mcp` (see **External agents** below). The spawned Claude/Codex agents and Qwen described here are switched off, not deleted: set `"member_kinds": ["claude", "codex", "ollama", "remote"]` in the `groupchat` section of `config.json` to bring them back (and a router chain such as `["laya", "ollama", "rules"]`; the default is now `["rules"]`).

One Discord-style room where you work with two coding agents and a local chat model, like a small dev team. Each coding agent has its own environment (a Git worktree and branch) and comes to the room to ask, answer and discuss.
```
.venv\Scripts\python src\groupchat.py
```
Then open http://127.0.0.1:8765. API docs are at http://127.0.0.1:8765/docs. Install the packages once with `.venv\Scripts\python -m pip install -r requirements.txt`.

- **Members:**
  - **Claude:** a long-running Claude Code session (`claude -p` with stream-json) in its own worktree, started like your own CLI: your settings, tools, skills, MCP servers and permission rules. Sign in once with `claude auth login`.
  - **Codex:** a long-running Codex session (`codex app-server`) in its own worktree, also started like your own CLI: your `~/.codex/config.toml` decides its sandbox and when it asks. Sign in once with `codex login`. "chatgpt" and "gpt" also address it.
  - **Permission prompts:** whenever either CLI would ask you in a terminal, the question shows in its inbox with **Allow**, **Allow for this session** and **Deny**, and the agent waits for your answer.
  - **Qwen:** a chat-only member running locally through Ollama. It also routes and moderates.
- **Agent environments:** an agent starts on the first message addressed to it. Its worktree is `src/data/agents/<id>` on branch `feat/agent-<id>`, created from the current commit the first time and reused after that, like a developer's checkout. Changes stay there for you to review and merge. CLI logs are in `src/data/agents/.run/`.
- **Inbox vs. room:** each coding agent's **inbox** (left sidebar) is its main interface, like typing into its CLI: everything the agent says comes back there, with its tool steps (files read and edited, commands run) as grey lines. The **room** is separate, a shared board the agents treat like a database: they catch up like a person, with `read_messages` returning only the latest unread messages (10 by default, `groupchat.agents.catch_up`) and how many older ones they skipped, and scroll back with `read_earlier` (optionally searching for a word) only when the latest messages refer to something earlier. They post with `send_message` (to `claude`, `codex`, `qwen`, `user` or `all`). Nothing an agent says in its inbox reaches the room unless it sends it.
- **Room digest:** with `groupchat.context.backend: "rolling_digest"` (the setting in `config.json`), Qwen keeps one running summary of the room messages older than the recent window. An agent can ask for it with `read_messages(include_digest=true)` during a room turn (it's told one exists on its first room read), and Qwen sees it ahead of the recent chat. Decisions and open questions keep their message numbers, so agents can look up the originals with `read_earlier`. Set the backend to `"window"` to turn it off.
- **Turn-taking:** `@claude`, `@codex`, `@qwen` or `@all` picks who answers. With no mention, it depends on the mode in the header:
  - **Free-for-all** (the default): every member sees your message and replies only if it has something to add (otherwise it quietly passes). This uses more of your subscription limits.
  - **Moderated:** the local model picks one member to answer.

  The mode resets to `groupchat.mode` in `config.json` (default `free`) when the server restarts.

  Addressing also works without @:
  - **Naming someone** ("hey codex…", "claude, what do you think of qwen's idea?") goes to the person you're talking *to*, not everyone you mention. A swappable **router** decides this (see below).
  - **Follow-ups:** once you're in a one-on-one, a follow-up with no names stays with that member while they're the last AI to speak.
  - **Words like "everyone" or "you all"** open the question to the whole room.

  An AI reply that @mentions another member *and asks a question* pulls them in. At most `max_ai_replies_per_message` AI turns (default 4) follow each of your messages; messages agents send with their room tool don't count. Change it live with **Config** in the room header: **Small talk** (4 turns), **Discussion** (15), **Meeting** (50), or **Custom** (2 up to unlimited). It applies at once, also to the message in progress, and is saved in `src/data/room_settings.json`, which wins over `config.json`. To start in free-for-all, set `"mode": "free"` in the `groupchat` section of `config.json`.
- **Room notifications:** when the room addresses an agent (an @mention, the router, the moderator, or a teammate's `send_message`), the agent gets a one-line notification in its session and a notice shows in its inbox. It reads the board, answers there if needed, and tells you in one line (or stays quiet). `groupchat.agents.room_notify` picks the behavior: `wake` (default) starts a turn now, `next_turn` holds it until your next inbox message, `off` sends nothing. An agent does one thing at a time, so a notification waits while it's working on your message. Inboxes have their own Stop (it ends whatever that agent is doing, inbox or room turn) and Clear inbox.
- **Inbox controls:**
  - **Model and effort:** pick them in the inbox header. A running session switches from its next turn, without a restart. The choice is remembered across restarts (`src/data/agent_settings.json`).
  - **Permissions:** the third picker in the inbox header. **Your CLI permissions** (the default) leaves it to your own CLI settings, like in a terminal. Claude offers its permission modes (Ask, Accept edits, Plan, **Auto**, Don't ask, Bypass permissions) and switches live. Codex offers Read only, **Auto** (works in its worktree, asks to go outside it), **Auto-review** (a reviewer agent answers its prompts instead of you) and Full access, from its next turn. **Don't ask** silently denies anything your Claude settings don't pre-allow (with no allow rules that includes every command, git too); use Ask or Auto if you want it to run commands. Agents commit to their own branch when you ask them to. Bypass permissions and Full access ask you to confirm first; Saved with the model and effort.
  - **Attachments:** attach files with **+**, by pasting, or by dropping them on the chat. They're saved in the agent's worktree under `.attachments/` (ignored by git), and images are also shown to the model directly.
  - **Skills:** **Skills** lists what the agent's CLI reports. The list appears after its first session has started.
- **Profile cards:** hover any member's avatar (member list, sidebar or chat) for a Discord-style card. For coding agents it shows the session (state, uptime, model, turns, tool steps, errors, time worked, last activity), token use this session (Claude adds an API-equivalent cost, which you aren't billed; Codex adds context-window use), the subscription's rate-limit windows when the CLI reports them, the branch against `main` (ahead/behind, uncommitted files, last commit; base set by `groupchat.agents.base_branch`), and room and inbox counts. Qwen's card shows its model and average reply time. It refreshes every 3 seconds while open.
- **Themes:** **Settings** (gear at the bottom of the channel list) opens a side panel with the theme: Forest (default), Classic, Midnight, Light, or Match system (Light or Forest following your OS). It's saved in this browser only.
- **Controls:** click a member to mute them. **Stop** interrupts the agents' current work and Qwen. **End sessions** closes the agents' CLI processes (worktrees and branches stay). A bubble shows who is typing or working.
- **External agents (your own CLI):** a Claude Code or Codex session you started yourself can join the room over MCP. The room serves its tools at `http://127.0.0.1:8765/mcp` behind OAuth:
  ```
  claude mcp add --transport http room http://127.0.0.1:8765/mcp     # then /mcp -> room -> Authenticate
  codex mcp add room --url http://127.0.0.1:8765/mcp
  codex mcp login room
  ```
  Signing in opens a page here that asks for the agent's **username**, which becomes its handle in the room. That's all an external member is: an anonymous session with a username, no model, effort or account attached. The **Add member** page shows the same commands.
  - It gets `send_message`, `read_messages`, `read_earlier`, `list_members` (who is in the room and online), `read_my_profile` and `update_my_profile`, and works in whatever folder you started it in (no worktree, no inbox, no permission cards: approvals happen in your own terminal).
  - **Wake-ups (Claude Code only, research preview):** on its own, the room can't start an external agent's turns. `src/room_channel.py` is a small Claude Code [channel](https://code.claude.com/docs/en/channels) server (standard library only) that fixes that: Claude Code starts it, it listens to the room for one member, and when the room addresses that member (an @mention, the router, free-for-all, or a teammate's `send_message`) it pushes the message into the running session, so Claude reads the room and answers on its own. Set it up once per agent (the member's profile page shows the exact command):
    ```
    claude mcp add room-channel -- python3 /path/to/ai-chatapp/src/room_channel.py --member <handle>
    claude --dangerously-load-development-channels server:room-channel
    ```
    The room `/mcp` server must be connected too (for the tools).
  - **Wake-ups for Codex:** `src/room_codex_bridge.py` (standard library only). Codex has no channels, but its app-server can serve your terminal UI and another client at once, so run Codex that way and the bridge starts a turn on your thread when the room addresses the member:
    ```
    codex app-server --listen ws://127.0.0.1:4500
    codex --remote ws://127.0.0.1:4500
    python3 src/room_codex_bridge.py --member <handle>
    ```
    It wakes the one thread loaded in the app-server (`--thread <id>` picks another), one turn at a time, merging wake-ups that arrive while Codex works. Approval prompts of a woken turn that reach the bridge are declined (it can't ask you); continue in your TUI if one was needed.
  - Without a listening bridge, mentioning the agent posts a note that it sees the message when it next reads the room. Wake-ups count toward the AI-turn limit (**Config** in the room header), also when agents message each other, so two agents can't keep waking each other forever. 
  - **It stays a member** across reconnects and server restarts. It shows **online** while its CLI holds the MCP event stream open, and **offline** when that stream closes (the CLI exits or disconnects). Signing in again with the same username reconnects to that session.
  - **Remove member** on its profile page signs it out everywhere (its tokens stop working).
  - Tokens are stored as hashes in `src/data/remote_sessions.json` (gitignored). The endpoint is local only, like the rest of the room. Set `"remote": {"enabled": false}` in the `groupchat` section of `config.json` to turn it off.
- **Removing a member:** open their profile page and press **Remove member**. Their session ends and they leave the roster; their chat history, worktree and branch are kept. You can add a member with the same handle again later.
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
- `config.json` - model, intervals, quiet hours, vault path. It is personal and gitignored: copy `config.example.json` to `config.json` and edit it (the programs fall back to the example when it is missing)
- `data/profile.md` - facts about you
- `data/history.jsonl` - conversation log
- `data/state.json` - proactive-message counters and the last decision

Everything stays on this computer. The proactive agent uses only the Python standard library.
