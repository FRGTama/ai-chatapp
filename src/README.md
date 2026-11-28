# Local proactive agent (MVP)

A terminal chat agent that runs on Ollama, learns facts about you, and messages you on its own when it decides it has something worth saying.

## Run
1. Make sure the Ollama app is running and `qwen3.5:4b` is pulled.
2. From the project folder:
   ```
   python src/agent.py
   ```
   Use `python src/agent.py --demo` to try it out with check-ins every minute (and no quiet hours).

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
