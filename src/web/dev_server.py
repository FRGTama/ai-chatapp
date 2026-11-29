"""Watch Python sources and restart only the development web process."""

import json
import os
from pathlib import Path
from queue import Empty, Queue
import secrets
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request

from fastapi import FastAPI, Request
import uvicorn

from coding_room import CodingRoom
from .coding_routes import check_worker_token, coding_routes
from .fastapi_server import create_app

ROOT = Path(__file__).resolve().parents[1]


class WorkerRoom:
    """Forward web requests to the stable coding worker over loopback."""

    agent_callbacks = False

    def __init__(self, port, token):
        self.url = f"http://127.0.0.1:{port}/api/coding"
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, path, payload=None):
        headers = {"X-Coding-Worker": self.token}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.url + "/" + path, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=15) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            detail = json.load(e).get("detail", "Coding worker request failed.")
            if e.code == 400:
                raise ValueError(detail) from e
            if e.code == 403:
                raise PermissionError(detail) from e
            raise ConnectionError("The coding worker couldn't answer the request.") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise ConnectionError("The coding worker is unavailable.") from e

    def state(self):
        return self.call("state")

    def start(self, claude, codex):
        return self.call("start", {"claude": claude, "codex": codex})

    def stop(self):
        return self.call("stop", {})

    def send(self, to, text):
        return self.call("send", {"to": to, "text": text})

    def watch(self, notify, stop):
        revision = -1
        while not stop.is_set():
            try:
                latest = self.call(f"revision?after={revision}")["revision"]
            except (ConnectionError, PermissionError):
                stop.wait(1)
                continue
            if latest != revision:
                revision = latest
                notify()


def run_worker():
    settings = json.loads(sys.stdin.readline())
    token = settings["token"]
    condition = threading.Condition()
    revision = 0

    def notify():
        nonlocal revision
        with condition:
            revision += 1
            condition.notify_all()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        callback = f"http://127.0.0.1:{port}/api/coding/agent" if settings["enabled"] else None
        room = CodingRoom(Path(settings["repo"]), Path(settings["data"]), callback,
                          notify, settings["options"])
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        app.include_router(coding_routes(room, port, control_token=token))

        @app.get("/api/coding/revision")
        def changes(request: Request, after: int = -1):
            check_worker_token(request, token)
            with condition:
                condition.wait_for(lambda: revision != after, timeout=1)
                return {"revision": revision}

        server = uvicorn.Server(uvicorn.Config(
            app, access_log=False, log_level="warning", proxy_headers=False,
            timeout_graceful_shutdown=2,
        ))

        stop_on_parent_exit(server)
        print(port, flush=True)
        try:
            server.run(sockets=[listener])
        finally:
            room.stop()


def stop_on_parent_exit(server):
    def watch_stdin():
        os.read(sys.stdin.fileno(), 1)
        server.should_exit = True

    threading.Thread(target=watch_stdin, daemon=True).start()


def run_web():
    from contextlib import asynccontextmanager
    from groupchat import ChatService

    settings = json.loads(sys.stdin.readline())
    room = WorkerRoom(settings["port"], settings["token"])
    service = ChatService(settings["web_port"], coding_room=room)
    stopped = threading.Event()

    @asynccontextmanager
    async def lifespan(_app):
        service.start()
        watcher = threading.Thread(target=room.watch, args=(service.coding_updated, stopped),
                                   daemon=True)
        watcher.start()
        try:
            yield
        finally:
            stopped.set()

    server = uvicorn.Server(uvicorn.Config(
        create_app(service, lifespan=lifespan), host=settings["host"], port=service.port,
        proxy_headers=False, timeout_graceful_shutdown=2,
    ))
    stop_on_parent_exit(server)
    server.run()


def start_child(role, settings, *, stdout=None):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    child = subprocess.Popen(
        [sys.executable, "-m", "web.dev_server", role], cwd=ROOT,
        stdin=subprocess.PIPE, stdout=stdout, encoding="utf-8",
        creationflags=flags, start_new_session=(os.name != "nt"),
    )
    try:
        child.stdin.write(json.dumps(settings) + "\n")
        child.stdin.flush()
    except OSError:
        stop_child(child)
        raise
    return child


def stop_child(child):
    if child is None:
        return
    try:
        child.stdin.close()
    except OSError:
        pass
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    if child.stdout is not None:
        child.stdout.close()


def serve_with_reload(service):
    try:
        from watchfiles import watch
    except ImportError as e:
        raise SystemExit("Install watchfiles from requirements-coding.txt to use --reload.") from e

    room = service.coding_room
    token = secrets.token_urlsafe(32)
    worker = start_child("worker", {
        "token": token, "repo": str(room.repo), "data": str(room.data),
        "enabled": bool(room.callback), "options": room.options,
    }, stdout=subprocess.PIPE)
    web = None
    ready = Queue(maxsize=1)

    def source_changed(_change, filename):
        path = Path(filename)
        return path.suffix == ".py" and not path.is_relative_to(room.data.parent)

    try:
        threading.Thread(target=lambda: ready.put(worker.stdout.readline()), daemon=True).start()
        try:
            port = int(ready.get(timeout=12))
        except (Empty, ValueError) as e:
            raise SystemExit("The development coding worker did not start.") from e

        settings = {"port": port, "web_port": service.port, "host": service.host, "token": token}
        print(f"Coding worker listening on loopback port {port}.", flush=True)
        print(f"Watching {ROOT} for Python changes.", flush=True)
        web = start_child("web", settings)
        for changes in watch(ROOT, watch_filter=source_changed, raise_interrupt=True):
            files = ", ".join(sorted({Path(filename).name for _, filename in changes}))
            print(f"Reloading web process after changes to {files}.", flush=True)
            stop_child(web)
            web = start_child("web", settings)
    except KeyboardInterrupt:
        pass
    finally:
        stop_child(web)
        stop_child(worker)


if __name__ == "__main__":
    if sys.argv[1] == "worker":
        run_worker()
    else:
        run_web()
