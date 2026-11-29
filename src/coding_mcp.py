"""Expose the coding room as MCP tools over stdio for either signed-in CLI."""

import json
import os
import urllib.error
import urllib.request
from typing import Literal

from mcp.server.fastmcp import FastMCP

app = FastMCP("coding_room")


def call(action, payload):
    base = os.environ["CODING_ROOM_CALLBACK"]
    token = os.environ["CODING_ROOM_TOKEN"]
    request = urllib.request.Request(
        base + "/" + action, data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        data = json.load(e)
        raise ValueError(data.get("detail", "Could not reach the coding room")) from e


@app.tool()
def send_message(to: Literal["claude", "codex", "user"], message: str) -> dict:
    """Send a coordination message to the other coding agent or ask the human for a decision."""
    return call("send", {"to": to, "text": message})


@app.tool()
def read_messages(after: int = 0) -> dict:
    """Read recent messages addressed to you. Return message IDs for the next after cursor."""
    return call("inbox", {"after": after})


if __name__ == "__main__":
    app.run(transport="stdio")
