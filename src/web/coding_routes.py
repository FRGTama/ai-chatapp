"""Loopback HTTP routes for the coding room and its stdio MCP adapters."""

from secrets import compare_digest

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


def check_worker_token(request, expected):
    token = request.headers.get("x-coding-worker", "")
    if not token.isascii() or not compare_digest(token, expected):
        raise HTTPException(403, "This endpoint belongs to the local coding worker.")


def coding_routes(room, port, *, control_token=None):
    api = APIRouter(prefix="/api/coding")

    def local(request):
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = request.headers.get("host")
        if (not request.client or request.client.host not in ("127.0.0.1", "::1")
                or host not in hosts):
            raise HTTPException(403, "The coding room is local to the host.")
        return host

    def control(request, write=False):
        host = local(request)
        if control_token is not None:
            check_worker_token(request, control_token)
            return
        if not write:
            return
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
        except ConnectionError as e:
            raise HTTPException(503, str(e)) from e

    @api.get("/state")
    def state(request: Request):
        control(request)
        return call(room.state)

    @api.post("/start")
    def start(request: Request, body: Brief):
        control(request, write=True)
        return call(room.start, body.claude, body.codex)

    @api.post("/stop")
    def stop(request: Request):
        control(request, write=True)
        return call(room.stop)

    @api.post("/send")
    def send(request: Request, body: Message):
        control(request, write=True)
        return call(room.send, body.to, body.text)

    def agent_send(request: Request, body: Message):
        run, author = agent(request)
        return call(room.send, body.to, body.text, author, run)

    def agent_inbox(request: Request, body: Inbox):
        run, author = agent(request)
        return call(room.inbox, run, author, body.after)

    if getattr(room, "agent_callbacks", True):
        api.add_api_route("/agent/send", agent_send, methods=["POST"], include_in_schema=False)
        api.add_api_route("/agent/inbox", agent_inbox, methods=["POST"], include_in_schema=False)

    return api
