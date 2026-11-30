"""Team room wake-ups for Codex: the room starts a turn in your own Codex session.

Codex has no push channel like Claude Code's, but its app-server can serve your terminal UI and
other clients at once. Run Codex that way, and this bridge, connected to the same app-server,
starts a turn on your thread whenever the room addresses your member, so Codex reads the room
and answers without being asked. The bridge is the second client; your TUI stays the first.

Standard library only (no venv needed). Three terminals:
  codex app-server --listen ws://127.0.0.1:4500        # 1. Codex as a server
  codex --remote ws://127.0.0.1:4500                   # 2. your normal Codex TUI, attached to it
  python3 src/room_codex_bridge.py --member <handle>   # 3. this bridge
<handle> is the username Codex signed in with on the room's /mcp page; the room's /mcp server
must be in Codex's config for the tools (codex mcp add room --url http://127.0.0.1:8765/mcp).

Thread: with --thread <id> the bridge uses that thread; otherwise the one thread loaded in the
app-server (start the TUI first; with several loaded, pass --thread).

Approvals: Codex may send a woken turn's approval prompts to the client that started it, this
bridge, which can't ask you. It declines them (the safe answer) and logs it; continue in your
TUI if the agent needed one. Not yet verified against a live Codex: see AGENTS.md.
"""

import argparse
import base64
import json
import os
import queue
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


def log(text):
    print(f"[room-codex] {text}", file=sys.stderr, flush=True)


# ------------------------------------------------------------- WebSocket client (RFC 6455)

class WebSocket:
    """Just enough of a WebSocket client for a loopback JSON-RPC connection."""

    def __init__(self, url, timeout=10):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "ws":
            raise ValueError("use a ws:// address (loopback); wss isn't supported here")
        host, port = parts.hostname or "127.0.0.1", parts.port or 80
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = parts.path or "/"
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("the app-server closed the connection during the handshake")
            head += chunk
        head, self.buffer = head.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("the app-server refused the WebSocket upgrade: "
                                  + head.split(b"\r\n", 1)[0].decode("latin-1"))
        self.sock.settimeout(None)
        self.send_lock = threading.Lock()

    def _recv(self, n):
        while len(self.buffer) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("the app-server closed the connection")
            self.buffer += chunk
        data, self.buffer = self.buffer[:n], self.buffer[n:]
        return data

    def _frame(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack("!Q", n)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.send_lock:
            self.sock.sendall(head + mask + body)

    def send(self, text):
        self._frame(0x1, text.encode("utf-8"))

    def recv(self):
        """The next text message (pings are answered here)."""
        message = b""
        while True:
            b1, b2 = self._recv(2)
            opcode, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._recv(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._recv(8))[0]
            mask = self._recv(4) if b2 & 0x80 else None
            payload = self._recv(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("the app-server closed the connection")
            if opcode == 0x9:
                self._frame(0xA, payload)
                continue
            if opcode in (0x1, 0x0):
                message += payload
                if b1 & 0x80:
                    return message.decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ----------------------------------------------------------------------- Codex client

DECLINE = {  # answers to approval prompts the bridge can't put in front of you
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "execCommandApproval": {"decision": "denied"},
    "applyPatchApproval": {"decision": "denied"},
    "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
    "mcpServer/elicitation/request": {"action": "decline"},
}


class Codex:
    def __init__(self, url, thread=None):
        self.ws = WebSocket(url)
        self.next_id = 0
        self.pending = {}  # request id -> Queue for its response
        self.lock = threading.Lock()
        self.thread = thread
        self.busy = False  # a turn is running on our thread (when its events reach us)
        self.sees_turns = False  # whether our thread's turn events reach this connection at all
        self.idle = threading.Event()
        self.idle.set()
        threading.Thread(target=self._reader, daemon=True).start()
        self.call("initialize", {"clientInfo": {"name": "team_room_bridge", "title": "Team room bridge",
                                                "version": "0.1.0"}})
        self.ws.send(json.dumps({"method": "initialized"}))

    def call(self, method, params, timeout=30):
        with self.lock:
            self.next_id += 1
            rid = self.next_id
            box = self.pending[rid] = queue.Queue(maxsize=1)
        self.ws.send(json.dumps({"id": rid, "method": method, "params": params}))
        try:
            reply = box.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"{method} got no answer") from None
        finally:
            self.pending.pop(rid, None)
        if "error" in reply:
            raise RuntimeError(reply["error"].get("message", str(reply["error"])))
        return reply.get("result") or {}

    def _reader(self):
        while True:
            try:
                packet = json.loads(self.ws.recv())
            except (ConnectionError, OSError, ValueError) as e:
                log(f"lost the app-server: {e}")
                for box in list(self.pending.values()):
                    box.put({"error": {"message": "connection lost"}})
                os._exit(1)  # the supervisor loop in main() can't recover a dead socket cleanly
            method, rid = packet.get("method"), packet.get("id")
            if method and rid is not None:  # Codex asking this client something
                answer = DECLINE.get(method)
                if answer is not None:
                    log(f"declined {method} for a woken turn: continue in your Codex TUI if it's needed")
                    self.ws.send(json.dumps({"id": rid, "result": answer}))
                else:
                    self.ws.send(json.dumps({"id": rid, "error": {
                        "code": -32601, "message": "The team room bridge doesn't handle this request."}}))
            elif rid is not None:
                box = self.pending.get(rid)
                if box:
                    box.put(packet)
            elif method in ("turn/started", "turn/completed"):
                params = packet.get("params") or {}
                if params.get("threadId") in (None, self.thread):
                    self.sees_turns = True
                    self.busy = method == "turn/started"
                    (self.idle.clear if self.busy else self.idle.set)()

    def find_thread(self):
        """The thread to wake: --thread, else the one loaded thread (the TUI's)."""
        if self.thread:
            return self.thread
        loaded = self.call("thread/loaded/list", {}).get("data") or []
        if len(loaded) == 1:
            self.thread = loaded[0]
            return self.thread
        if loaded:
            raise LookupError(f"{len(loaded)} threads are loaded ({', '.join(loaded)}); pass --thread")
        return None

    def wake(self, text):
        """Start a turn on the thread with this text; join it first if Codex wants that."""
        params = {"threadId": self.thread, "input": [{"type": "text", "text": text}]}
        try:
            self.call("turn/start", params)
        except RuntimeError as e:
            if "not found" not in str(e).lower() and "not loaded" not in str(e).lower():
                raise
            self.call("thread/resume", {"threadId": self.thread, "excludeTurns": True})
            self.call("turn/start", params)
        if self.sees_turns:  # otherwise we'd never learn the turn ended; turn/start errors instead
            self.busy = True
            self.idle.clear()


# -------------------------------------------------------------------------- the bridge

def wake_text(event, member):
    sender = str(event.get("from") or "someone")
    how = "asked the whole room" if event.get("free") else "addressed you"
    text = str(event.get("text") or "").strip()
    return (f"[Room notification] {sender} {how} in #team-room (message n={event.get('seq')}). "
            f"You are @{member}." + (f" They wrote:\n{text}\n" if text else " ")
            + "Catch up with the room's read_messages tool and answer there with send_message "
              "if it needs you" + (" (open question: answer only if you have something to add)."
                                  if event.get("free") else ".")
            + " Nothing you write here reaches the room unless you send it with send_message.")


def room_events(url, member):
    """Yield wake-ups for this member from the room, reconnecting when the stream drops."""
    endpoint = f"{url.rstrip('/')}/api/remote/{urllib.parse.quote(member)}/notifications"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    delay = 1
    while True:
        try:
            with opener.open(endpoint, timeout=60) as response:
                log(f"listening to the room for @{member}")
                delay = 1
                for raw in response:
                    line = raw.decode("utf-8", "replace").strip()
                    if line.startswith("data:"):
                        try:
                            yield json.loads(line[5:].strip())
                        except ValueError:
                            pass
        except urllib.error.HTTPError as e:
            log(f"@{member} isn't an external member (sign in on /mcp first)" if e.code == 404
                else f"room refused the stream: HTTP {e.code}")
        except OSError as e:
            log(f"room not reachable ({e}); retrying")
        time.sleep(delay)
        delay = min(delay * 2, 30)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--member", required=True, help="the agent's room handle (its /mcp username)")
    parser.add_argument("--url", default="http://127.0.0.1:8765", help="the team room's address")
    parser.add_argument("--codex", default="ws://127.0.0.1:4500", help="the Codex app-server's address")
    parser.add_argument("--thread", help="the Codex thread to wake (default: the one loaded thread)")
    args = parser.parse_args()
    member = args.member.strip().lower()

    codex = Codex(args.codex, args.thread)
    while not codex.find_thread():
        log("no Codex thread loaded yet: start `codex --remote " + args.codex + "`; retrying")
        time.sleep(5)
    log(f"waking Codex thread {codex.thread}")

    wakeups = queue.Queue()

    def deliver():
        """One turn at a time: wake-ups that arrive while Codex works are merged into the next."""
        while True:
            notes = [wakeups.get()]
            codex.idle.wait(timeout=600)  # turn events may not reach us; turn/start errors then
            while not wakeups.empty():
                notes.append(wakeups.get_nowait())
            text = "\n\n".join(wake_text(e, member) for e in notes)
            for attempt in range(6):
                try:
                    codex.wake(text)
                    log(f"woke Codex for {len(notes)} room message(s)")
                    break
                except (RuntimeError, TimeoutError) as e:
                    log(f"couldn't start a turn ({e}); retrying")
                    time.sleep(5 * (attempt + 1))
            else:
                log("gave up on this wake-up; Codex will see it when it next reads the room")

    threading.Thread(target=deliver, daemon=True).start()
    for event in room_events(args.url, member):
        wakeups.put(event)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
