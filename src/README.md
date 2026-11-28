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
python src/groupchat.py
```
Then open http://127.0.0.1:8765.

- **Members:**
  - **Claude:** joins through the Claude Code CLI (`claude -p`) with no tools, so it can only talk. Sign in once with `claude auth login`.
  - **ChatGPT:** joins through the Codex CLI (`codex exec`) in a read-only sandbox. Sign in once with `codex login`.
  - **Qwen:** runs locally through Ollama.
- **Turn-taking:** `@claude`, `@chatgpt`, `@qwen` or `@all` picks who answers. With no mention, it depends on the mode in the header:
  - **Moderated:** the local model picks one AI to answer.
  - **Free-for-all:** every AI sees your message at once and replies only if it has something to add (otherwise it quietly passes). This uses more of your subscription limits.

  An AI that @mentions another *and asks a question* pulls them in. At most `max_ai_replies_per_message` AI replies (default 4) follow each of your messages. To start in free-for-all, set `"mode": "free"` in the `groupchat` section of `config.json`.
- **Controls:** click a member to mute them. **Stop** interrupts the AIs. A typing bubble shows each AI that is preparing an answer.
- **Settings:** an optional `"groupchat"` section in `config.json` overrides members, roles, port and limits (see `DEFAULTS` in `groupchat.py`).
- **Privacy:** everything in this chat is sent to Anthropic and OpenAI. The log is saved in `data/groupchat.jsonl`.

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

Everything stays on this computer. Only the Python standard library is used.
