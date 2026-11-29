"""The room's tools for coding agents, served over stdio MCP to either signed-in CLI.

Started by the agent's CLI with ROOM_CALLBACK (the room's loopback URL) and ROOM_TOKEN (this
session's secret) in its environment.
"""

import json
import os
import urllib.error
import urllib.request
from typing import Literal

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
def send_message(to: Literal["claude", "codex", "qwen", "user", "all"], message: str) -> dict:
    """Post a message on the team room board, addressed to one member: another coding agent,
    Qwen (the local chat model), the human user, or all. This is the only way to write to the
    room; your normal replies go to the user's private inbox, not the room."""
    return call("send", {"to": to, "text": message})


@app.tool()
def read_messages(after: int | None = None) -> dict:
    """Read the team room board. With no argument, returns the room messages you haven't read yet
    (up to 20; call again while has_more is true). Pass `after` (a seq) to re-read from there."""
    return call("inbox", {} if after is None else {"after": after})


if __name__ == "__main__":
    app.run(transport="stdio")
