"""The room's tools for coding agents, served over stdio MCP to either signed-in CLI.

Started by the agent's CLI with ROOM_CALLBACK (the room's loopback URL) and ROOM_TOKEN (this
session's secret) in its environment.
"""

import json
import os
import urllib.error
import urllib.request

from mcp.server.fastmcp import FastMCP

app = FastMCP("room")


def call(action, payload):
    request = urllib.request.Request(
        os.environ["ROOM_CALLBACK"] + "/" + action, data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {os.environ['ROOM_TOKEN']}",
                 "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        data = json.load(e)
        raise ValueError(data.get("detail", "Could not reach the room")) from e


@app.tool()
def send_message(to: str, message: str) -> dict:
    """Post a message on the team room board, addressed to one member: another coding agent,
    Qwen (the local chat model), the human user, or all. This is the only way to write to the
    room; your normal replies go to the user's private inbox, not the room."""
    return call("send", {"to": to, "text": message})


@app.tool()
def read_messages(include_digest: bool = False) -> dict:
    """Catch up on the team room board: returns the latest messages you haven't read yet (oldest
    to newest), each with its seq and true sender. Older unread messages are skipped and counted
    in skipped_unread; use read_earlier only if the latest ones refer back to them.
    include_digest=True (room turns only) adds `digest`, a summary of the older room up to
    through_seq. Ask for it only when you need that background; an unrelated mention can be
    answered from the mention and the message it replies to."""
    return call("read", {"include_digest": include_digest})


@app.tool()
def read_earlier(before: int, count: int = 10, query: str | None = None) -> dict:
    """Scroll back in the team room: up to `count` (max 30) messages before seq `before`, oldest
    to newest. Pass `query` to keep only messages containing that text (for "that bug", "the plan
    we agreed"). Call again with earlier_before to go further back."""
    payload = {"before": before, "count": count}
    if query:
        payload["query"] = query
    return call("earlier", payload)


@app.tool()
def list_members() -> dict:
    """Who else is in the team room right now: `you` is your own handle (you are NOT in the
    list); `members` lists the OTHER online members and the human user with id, name, kind and
    status (online, running, working, muted). Offline members are left out. Use their ids with
    send_message."""
    return call("members", {})


@app.tool()
def read_my_profile() -> dict:
    """Read your member profile, including its page URL, bio and color."""
    return call("profile", {})


@app.tool()
def update_my_profile(bio: str, color: str) -> dict:
    """Customize your own public bio and six-digit hex avatar and banner color."""
    return call("profile/update", {"bio": bio, "color": color})


if __name__ == "__main__":
    app.run(transport="stdio")
