"""Remote sessions: external CLI agents that join the room over its MCP endpoint (/mcp).

Framework-free bookkeeping; the MCP + OAuth adapter that uses it is src/web/mcp_remote.py.

One entity, a session: an anonymous room member named by the username the human picked when the
CLI signed in. It has no model, effort or account attached. It survives reconnects and restarts
until it's removed from the roster (removing it revokes its tokens). Saved in
data/remote_sessions.json:
  clients  OAuth clients the CLIs registered themselves (dynamic client registration)
  grants   client_id -> member id: the username last signed in with that client
  tokens   sha256(token) -> {kind, client_id, member, scopes, expires_at, pair}
Tokens are only kept as hashes. Presence (online/offline) is in memory only.
"""

import hashlib
import json
import secrets
import tempfile
import threading
import time
from pathlib import Path

ACCESS_TTL = 3600  # seconds; the CLI refreshes it on its own
REFRESH_TTL = None  # keep alive: refresh tokens don't expire; removing the member revokes them


def hashed(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


class RemoteSessions:
    def __init__(self, path, idle_secs=900):
        self.path = Path(path)
        self.idle_secs = idle_secs
        self.lock = threading.RLock()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.clients = data.get("clients", {})
        self.grants = data.get("grants", {})
        self.tokens = data.get("tokens", {})
        self.activity = {}  # member -> {"last": time of last request, "streams": open GET streams}
        with self.lock:
            self._prune()

    # ---------------------------------------------------------------- storage

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"clients": self.clients, "grants": self.grants, "tokens": self.tokens}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                         delete=False) as tmp:
            json.dump(data, tmp, indent=2)
        Path(tmp.name).replace(self.path)

    def _prune(self):
        now = time.time()
        expired = [h for h, t in self.tokens.items() if t.get("expires_at") and t["expires_at"] < now]
        for h in expired:
            del self.tokens[h]
        if expired:
            self._save()

    # ---------------------------------------------------------------- clients

    def get_client(self, client_id):
        with self.lock:
            return self.clients.get(client_id)

    def add_client(self, client_id, info):
        with self.lock:
            self.clients[client_id] = info
            self._save()

    # ----------------------------------------------------------------- tokens

    def issue(self, client_id, member, scopes):
        """A new access + refresh token pair for this client, signed in as `member`."""
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now, pair = int(time.time()), secrets.token_hex(8)
        with self.lock:
            self._prune()
            self.grants[client_id] = member
            base = {"client_id": client_id, "member": member, "scopes": list(scopes), "pair": pair}
            self.tokens[hashed(access)] = {**base, "kind": "access", "expires_at": now + ACCESS_TTL}
            self.tokens[hashed(refresh)] = {**base, "kind": "refresh",
                                            "expires_at": now + REFRESH_TTL if REFRESH_TTL else None}
            self._save()
        return {"access_token": access, "refresh_token": refresh, "expires_in": ACCESS_TTL,
                "scopes": list(scopes)}

    def lookup(self, token, kind):
        """The token's record if it's valid and of this kind ("access" or "refresh"), else None."""
        with self.lock:
            record = self.tokens.get(hashed(token))
            if not record or record["kind"] != kind:
                return None
            if record.get("expires_at") and record["expires_at"] < time.time():
                return None
            return dict(record)

    def revoke(self, token):
        """Revoke a token and the other half of its pair."""
        with self.lock:
            record = self.tokens.get(hashed(token))
            if not record:
                return
            pair = record.get("pair")
            for h in [h for h, t in self.tokens.items() if h == hashed(token) or (pair and t.get("pair") == pair)]:
                del self.tokens[h]
            self._save()

    def member_for_client(self, client_id):
        with self.lock:
            return self.grants.get(client_id)

    def member_for_token(self, token):
        record = self.lookup(token, "access") if token else None
        return record["member"] if record else None

    def remove_member(self, member):
        """Sign a member out everywhere: its grants and tokens go; registered clients stay."""
        with self.lock:
            self.grants = {c: m for c, m in self.grants.items() if m != member}
            self.tokens = {h: t for h, t in self.tokens.items() if t["member"] != member}
            self.activity.pop(member, None)
            self._save()

    # --------------------------------------------------------------- presence

    def touch(self, member, stream=0, closed=False):
        """Record a request from `member`. stream=+1/-1 opens/closes a long-lived GET stream;
        closed=True is the client ending its MCP session (HTTP DELETE)."""
        with self.lock:
            a = self.activity.setdefault(member, {"last": 0.0, "seen": 0.0, "streams": 0})
            a["streams"] = max(0, a["streams"] + stream)
            a["seen"] = time.time()
            a["last"] = 0.0 if closed and not a["streams"] else a["seen"]

    def online(self, member):
        with self.lock:
            a = self.activity.get(member)
            return bool(a and (a["streams"] or time.time() - a["last"] < self.idle_secs))

    def last_seen(self, member):
        with self.lock:
            a = self.activity.get(member)
            return a["seen"] if a else None
