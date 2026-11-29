"""Group chat HTTP layer using FastAPI + uvicorn (installed in the project's .venv).

Serves the page, the JSON API and server-sent events, with request validation and
auto-generated API docs at /docs.
"""

import asyncio
import json

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from .coding_routes import coding_routes


class SendBody(BaseModel):
    text: str


class MemberBody(BaseModel):
    id: str
    enabled: bool


class ModeBody(BaseModel):
    mode: str


def create_app(service, lifespan=None):
    app = FastAPI(title="AI group chat", description="You, Claude, ChatGPT and a local model in one room.",
                  lifespan=lifespan)

    app.include_router(coding_routes(service.coding_room, service.port))

    def call(fn, *args):
        """Run a service call, mapping its errors to HTTP status codes."""
        try:
            fn(*args)
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'"))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index():
        return HTMLResponse(service.index_html())

    @app.get("/api/state")
    def state():
        return service.state()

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
    def reset():
        return call(service.reset)

    @app.post("/api/member")
    def member(body: MemberBody):
        return call(service.set_member, body.id, body.enabled)

    @app.post("/api/mode")
    def mode(body: ModeBody):
        return call(service.set_mode, body.mode)

    @app.post("/api/refresh")
    def refresh():
        return call(service.refresh)

    return app


def serve_with_reload(service):
    from .dev_server import serve_with_reload as run
    run(service)


def serve(service):
    uvicorn.run(create_app(service), host=service.host, port=service.port, log_level="warning", proxy_headers=False)
