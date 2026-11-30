"""Team room HTTP layer using FastAPI + uvicorn (installed in the project's .venv).

Serves the page, the JSON API, server-sent events and the loopback callbacks the coding agents'
room tools use, with request validation and auto-generated API docs at /docs.
"""

import asyncio
import json
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field


class SendBody(BaseModel):
    text: str


class MemberBody(BaseModel):
    id: str
    enabled: bool


class ModeBody(BaseModel):
    mode: str


class MaxTurnsBody(BaseModel):
    max_turns: int | None = Field(ge=1, le=10000)  # null = unlimited


class Attachment(BaseModel):
    name: str = Field(max_length=200)
    type: str | None = Field(default=None, max_length=120)
    data: str = Field(max_length=28_000_000)  # base64, about 20 MB of file


class DirectBody(BaseModel):
    to: str
    text: str = ""
    attachments: list[Attachment] = Field(default_factory=list, max_length=8)
    skill: str | None = Field(default=None, max_length=200)


class AgentBody(BaseModel):
    id: str


class ApprovalBody(BaseModel):
    id: str  # the agent
    approval: str
    choice: str  # allow | allow_session | deny


class AgentSettingsBody(BaseModel):
    id: str
    model: str | None = None
    effort: str | None = None
    permission: str | None = None


class ResetBody(BaseModel):
    channel: str | None = None  # None = the room, "dm:<agent>" = that agent's inbox


class AgentMessage(BaseModel):
    to: str
    text: str = Field(max_length=12000)


class AgentRead(BaseModel):
    include_digest: bool = False


class AgentEarlier(BaseModel):
    before: int = Field(ge=0)
    count: int = Field(default=10, ge=1, le=30)
    query: str | None = Field(default=None, max_length=200)


class NewMember(BaseModel):
    handle: str = Field(max_length=31)
    name: str = Field(max_length=64)
    provider: str
    model: str
    efforts: list[str] = Field(max_length=3)
    personality: str = Field(min_length=1, max_length=3000)


class ProfileChanges(BaseModel):
    bio: str = Field(max_length=2000)
    color: str


def remote_mcp(service):
    """The /mcp endpoint for external CLI agents (web/mcp_remote.py), or None when it's off or
    the installed mcp package can't serve it. The room works the same without it."""
    if not getattr(service, "remote_enabled", False):
        return None
    try:
        from web import mcp_remote
        return mcp_remote.build(service)
    except ImportError as e:
        print(f"[remote] /mcp is off: {e}. Install requirements.txt in .venv.")
        return None


def create_app(service):
    remote = remote_mcp(service)

    @asynccontextmanager
    async def lifespan(app):
        if remote is None:
            yield
            return
        async with remote[1]():  # the MCP session manager runs as long as the server
            yield

    app = FastAPI(title="Team room", lifespan=lifespan,
                  description="You, coding agents (Claude, Codex) and a local model in one room.")
    hosts = {f"127.0.0.1:{service.port}", f"localhost:{service.port}", f"{service.host}:{service.port}"}

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        # Coding agents act on these messages, so refuse requests started by other websites.
        origin = request.headers.get("origin")
        if request.method in ("POST", "DELETE") and origin and origin.removeprefix("http://") not in hosts:
            return JSONResponse({"detail": "Cross-site request refused."}, status_code=403)
        return await call_next(request)

    def call(fn, *args):
        """Run a service call, mapping its errors to HTTP status codes."""
        try:
            return fn(*args) or {"ok": True}
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'"))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except PermissionError as e:
            raise HTTPException(403, str(e))

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index():
        return HTMLResponse(service.index_html())

    @app.get("/members/{member_id}", response_class=HTMLResponse)
    def member_page(member_id: str):
        from pathlib import Path
        return (Path(__file__).resolve().parents[1] / "static" / "member.html").read_text("utf-8")

    @app.get("/api/member-catalog")
    def catalog():
        return service.member_catalog()

    @app.post("/api/members")
    def create_member(body: NewMember):
        return call(service.configure_member, body.model_dump())

    @app.post("/api/members/{member_id}/configuration")
    def configure_member(member_id: str, body: NewMember):
        return call(service.configure_member, body.model_dump(), member_id)

    @app.post("/api/members/{member_id}/profile")
    def customize(member_id: str, body: ProfileChanges):
        return call(service.customize_profile, member_id, body.bio, body.color)

    @app.delete("/api/members/{member_id}")
    def remove_member(member_id: str):
        return call(service.remove_member, member_id)

    @app.post("/api/agent/profile")
    def own_profile(request: Request):
        return call(service.own_profile, agent_token(request))

    @app.post("/api/agent/profile/update")
    def own_profile_update(request: Request, body: ProfileChanges):
        return call(service.own_profile, agent_token(request), body.model_dump())

    @app.get("/api/state")
    def state():
        return service.state()

    @app.get("/api/members/{member_id}/profile")
    def profile(member_id: str):
        return call(service.profile, member_id)

    @app.get("/api/events")
    async def events(request: Request, since: int = 0):
        cursor = int(request.headers.get("last-event-id") or since or 0)

        async def stream():
            nonlocal cursor
            while not await request.is_disconnected():
                # events_since blocks on a thread condition, so run it off the event loop
                new, _ = await asyncio.to_thread(service.events_since, cursor, 15.0)
                if not new:
                    yield ": ping\n\n"
                for ev in new:
                    cursor += 1
                    yield f"id: {cursor}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    @app.post("/api/send")
    def send(body: SendBody):
        return call(service.send, body.text)

    @app.post("/api/stop")
    def stop():
        return call(service.stop)

    @app.post("/api/reset")
    def reset(body: ResetBody | None = None):
        return call(service.reset, body.channel if body else None)

    @app.post("/api/direct")
    def direct(body: DirectBody):
        return call(service.direct, body.to, body.text,
                    [a.model_dump() for a in body.attachments], body.skill)

    @app.post("/api/agents/stop")
    def stop_agent(body: AgentBody):
        return call(service.stop_agent, body.id)

    @app.post("/api/agents/approve")
    def approve(body: ApprovalBody):
        return call(service.approve, body.id, body.approval, body.choice)

    @app.get("/api/agents/{agent_id}/options")
    def agent_options(agent_id: str):
        return call(service.agent_options, agent_id)

    @app.post("/api/agents/settings")
    def agent_settings(body: AgentSettingsBody):
        return call(service.set_agent_settings, body.id, body.model, body.effort,
                    body.permission)

    @app.post("/api/member")
    def member(body: MemberBody):
        return call(service.set_member, body.id, body.enabled)

    @app.post("/api/mode")
    def mode(body: ModeBody):
        return call(service.set_mode, body.mode)

    @app.post("/api/max-turns")
    def max_turns(body: MaxTurnsBody):
        return call(service.set_max_turns, body.max_turns)

    @app.post("/api/refresh")
    def refresh():
        return call(service.refresh)

    @app.post("/api/agents/end")
    def end_agents():
        return call(service.end_agents)

    # Callbacks from the agents' room tools: loopback only, with the session's bearer token.

    def agent_token(request):
        if (not request.client or request.client.host not in ("127.0.0.1", "::1")
                or request.headers.get("host") not in hosts):
            raise HTTPException(403, "Agent callbacks are local to this machine.")
        return request.headers.get("authorization", "").removeprefix("Bearer ")

    @app.post("/api/agent/send", include_in_schema=False)
    def agent_send(request: Request, body: AgentMessage):
        return call(service.agent_send, agent_token(request), body.to, body.text)

    @app.post("/api/agent/read", include_in_schema=False)
    def agent_read(request: Request, body: AgentRead | None = None):
        return call(service.agent_read, agent_token(request), bool(body and body.include_digest))

    @app.get("/api/remote/{member_id}/notifications", include_in_schema=False)
    async def remote_notifications(member_id: str, request: Request):
        """Wake-ups for one external agent, for its channel bridge (room_channel.py): SSE,
        loopback only, starting from now."""
        agent_token(request)  # loopback-only check
        if not service.is_remote(member_id):
            raise HTTPException(404, "not an external member")

        async def stream():
            service.remote_listener(member_id, 1)
            try:
                cursor = service.event_cursor()
                yield ": listening\n\n"
                while not await request.is_disconnected() and service.is_remote(member_id):
                    notes, cursor = await asyncio.to_thread(
                        service.remote_notifications, member_id, cursor, 15.0)
                    if not notes:
                        yield ": ping\n\n"
                    for note in notes:
                        yield f"data: {json.dumps(note, ensure_ascii=False)}\n\n"
            finally:
                service.remote_listener(member_id, -1)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    @app.post("/api/agent/members", include_in_schema=False)
    def agent_members(request: Request):
        return call(service.agent_members, agent_token(request))

    @app.post("/api/agent/earlier", include_in_schema=False)
    def agent_earlier(request: Request, body: AgentEarlier):
        return call(service.agent_earlier, agent_token(request), body.before, body.count, body.query)

    if remote is not None:
        # Last, so every route above wins: /mcp, the OAuth endpoints (/authorize, /token,
        # /register, /revoke, /.well-known/...) and the username page /oauth/login.
        app.mount("/", remote[0])
        print(f"[remote] external agents connect to http://127.0.0.1:{service.port}/mcp")

    return app


def serve(service):
    uvicorn.run(create_app(service), host=service.host, port=service.port, log_level="warning",
                proxy_headers=False, timeout_graceful_shutdown=2)
