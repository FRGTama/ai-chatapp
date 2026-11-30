"""Team room wake-ups for Claude Code: a channel server (research preview).

An external Claude Code session reaches the room's tools over /mcp, but the room can't start its
turns. This small stdio MCP server closes that gap: Claude Code starts it, it listens to the room
for one member, and when the room addresses that member it pushes a `notifications/claude/channel`
event into the running session, so Claude reads the room and answers without being asked.

Standard library only (no venv needed). Set up once per member, then start Claude Code with it:
  claude mcp add room-channel -- python3 /path/to/ai-chatapp/src/room_channel.py --member <handle>
  claude --dangerously-load-development-channels server:room-channel
<handle> is the username the agent signed in with on the room's /mcp page. --url points at the
room (default http://127.0.0.1:8765). The room's /mcp server must also be connected for the tools.
"""

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL = "2025-06-18"  # used only if the client doesn't say which version it speaks
INSTRUCTIONS = (
    "Events from the team room arrive here as <channel source=\"room-channel\"> messages: "
    "someone in the room addressed you (your handle is in the event). When one arrives, call "
    "read_messages from the room MCP server to catch up, then answer in the room with "
    "send_message if the message needs you. Nothing you write in this session reaches the room "
    "unless you send it with send_message. If it doesn't need an answer, do nothing."
)

out_lock = threading.Lock()


def write(message):
    with out_lock:
        sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def log(text):
    print(f"[room-channel] {text}", file=sys.stderr, flush=True)


def push(event, member):
    """One room notification -> one channel event in the Claude Code session."""
    sender = str(event.get("from") or "someone")
    how = "asked the whole room" if event.get("free") else "addressed you"
    text = str(event.get("text") or "").strip()
    content = (f"{sender} {how} in #team-room (message n={event.get('seq')}). You are "
               f"@{member}." + (f" They wrote:\n{text}\n" if text else " ")
               + "Catch up with read_messages and answer there with send_message if it needs you"
               + (" (open question: answer only if you have something to add)." if event.get("free") else "."))
    meta = {"member": member, "sender": sender, "seq": str(event.get("seq", ""))}
    write({"jsonrpc": "2.0", "method": "notifications/claude/channel",
           "params": {"content": content, "meta": meta}})


def listen(url, member):
    """Follow the room's notification stream for this member, reconnecting when it drops."""
    endpoint = f"{url.rstrip('/')}/api/remote/{urllib.parse.quote(member)}/notifications"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback, no proxy
    delay = 1
    while True:
        try:
            with opener.open(endpoint, timeout=60) as response:
                log(f"listening for @{member} at {url}")
                delay = 1
                for raw in response:
                    line = raw.decode("utf-8", "replace").strip()
                    if line.startswith("data:"):
                        try:
                            push(json.loads(line[5:].strip()), member)
                        except ValueError:
                            pass
        except urllib.error.HTTPError as e:
            if e.code == 404:
                log(f"@{member} isn't an external member of the room (sign in on /mcp first)")
            else:
                log(f"room refused the stream: HTTP {e.code}")
        except (OSError, urllib.error.URLError) as e:
            log(f"room not reachable ({e}); retrying")
        time.sleep(delay)
        delay = min(delay * 2, 30)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--member", required=True, help="the agent's room handle (its /mcp username)")
    parser.add_argument("--url", default="http://127.0.0.1:8765", help="the team room's address")
    args = parser.parse_args()
    member = args.member.strip().lower()
    started = False
    for raw in sys.stdin:  # newline-delimited JSON-RPC from Claude Code
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        method, mid = message.get("method"), message.get("id")
        if method == "initialize":
            version = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
            write({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": version,
                "capabilities": {"experimental": {"claude/channel": {}}},
                "serverInfo": {"name": "room-channel", "version": "0.1.0"},
                "instructions": INSTRUCTIONS}})
        elif method == "notifications/initialized":
            if not started:
                started = True
                threading.Thread(target=listen, args=(args.url, member), daemon=True).start()
        elif method == "ping":
            write({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method in ("tools/list", "resources/list", "prompts/list"):  # nothing to offer
            write({"jsonrpc": "2.0", "id": mid, "result": {method.split("/")[0]: []}})
        elif mid is not None:  # any other request: this server has no tools or resources
            write({"jsonrpc": "2.0", "id": mid,
                   "error": {"code": -32601, "message": f"{method} isn't supported"}})


if __name__ == "__main__":
    main()
