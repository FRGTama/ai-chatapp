"""Loopback HTTP routes for the coding room and its stdio MCP adapters."""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field


class Brief(BaseModel):
    claude: str = Field(max_length=12000)
    codex: str = Field(max_length=12000)


class Message(BaseModel):
    to: str
    text: str = Field(max_length=12000)


class Inbox(BaseModel):
    after: int = Field(default=0, ge=0)


def coding_routes(room, port):
    api = APIRouter(prefix="/api/coding")

    def local(request):
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = request.headers.get("host")
        if (not request.client or request.client.host not in ("127.0.0.1", "::1")
                or host not in hosts):
            raise HTTPException(403, "The coding room is local to the host.")
        return host

    def browser(request):
        host = local(request)
        origin = request.headers.get("origin")
        if (request.headers.get("x-coding-room") != "1"
                or (origin and origin != f"http://{host}")):
            raise HTTPException(403, "Open the coding room from the local app.")

    def agent(request):
        local(request)
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        try:
            return room.authenticate(token) if token.isascii() else room.authenticate("")
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e

    def call(fn, *args):
        try:
            return fn(*args) or {"ok": True}
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e

    @api.get("/state")
    def state(request: Request):
        local(request)
        return room.state()

    @api.post("/start")
    def start(request: Request, body: Brief):
        browser(request)
        return call(room.start, body.claude, body.codex)

    @api.post("/stop")
    def stop(request: Request):
        browser(request)
        return call(room.stop)

    @api.post("/send")
    def send(request: Request, body: Message):
        browser(request)
        return call(room.send, body.to, body.text)

    @api.post("/agent/send", include_in_schema=False)
    def agent_send(request: Request, body: Message):
        run, author = agent(request)
        return call(room.send, body.to, body.text, author, run)

    @api.post("/agent/inbox", include_in_schema=False)
    def agent_inbox(request: Request, body: Inbox):
        run, author = agent(request)
        return call(room.inbox, run, author, body.after)

    return api
