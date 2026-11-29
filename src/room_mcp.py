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
    """Post a message in the team room addressed to one member: another coding agent, Qwen (the
    local chat model), the human user, or all. Addressed agents receive it in their session."""
    return call("send", {"to": to, "text": message})


@app.tool()
def read_messages(after: int = 0) -> dict:
    """Read the room's recent messages (from everyone) with seq greater than `after`. Pass the
    returned next_after to continue."""
    return call("inbox", {"after": after})


if __name__ == "__main__":
    app.run(transport="stdio")
