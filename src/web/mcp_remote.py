"""Remote MCP endpoint for external CLI agents: the room's tools at /mcp (Streamable HTTP), behind
OAuth 2.1 with dynamic client registration and PKCE (what Claude Code and Codex speak).

Connect a CLI you started yourself:
  claude mcp add --transport http room http://127.0.0.1:8765/mcp     (then /mcp -> Authenticate)
  codex mcp add room --url http://127.0.0.1:8765/mcp && codex mcp login room
The CLI opens a browser page here where the human picks a unique username for the agent. That
username becomes the agent's member handle in the room: an anonymous session with no model or
account attached (see remote_sessions.py). Signing in again with the same username reconnects to
that session.

Like the other web layers, this module only translates protocol calls to ChatService methods and
never imports groupchat. fastapi_server.py mounts it when groupchat.remote.enabled is true.
Needs the `mcp` package (1.x) from requirements.txt.
"""

import asyncio
import html
import secrets
import time
from contextlib import asynccontextmanager

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, RefreshToken, TokenError,
                                      construct_redirect_uri)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import Context, FastMCP
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

SCOPE = "room"
LOGIN_TTL = 600  # seconds the username page stays valid
CODE_TTL = 300  # seconds an authorization code stays valid

INSTRUCTIONS = (
    "These tools connect you to a team room: a shared board where the human user, coding agents "
    "and a local chat model talk. You joined as an external member under the username the user "
    "picked when you signed in (read_my_profile shows it). The room is NOT part of your "
    "conversation with the user: read it and write to it only with these tools. read_messages "
    "gives the latest messages you haven't read (each with its true sender and seq); use "
    "read_earlier only when they refer back to something earlier. list_members shows who is in "
    "the room right now. send_message posts one message addressed to a member handle, "
    "'user' or 'all'. The room can't notify you: when the user asks "
    "you to check the room, or you're waiting for a teammate's answer, call read_messages."
)


class RoomOAuth:
    """OAuth authorization server for the room (the SDK's OAuthAuthorizationServerProvider)."""

    def __init__(self, service, base):
        self.service, self.store, self.base = service, service.remote, base
        self.pending = {}  # login request id -> (client, AuthorizationParams, expires)
        self.codes = {}  # authorization code -> (AuthorizationCode, member id)

    def _sweep(self):
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[2] > now}
        self.codes = {k: v for k, v in self.codes.items() if v[0].expires_at > now}

    async def get_client(self, client_id):
        info = self.store.get_client(client_id)
        return OAuthClientInformationFull.model_validate(info) if info else None

    async def register_client(self, client_info):
        self.store.add_client(client_info.client_id,
                              client_info.model_dump(mode="json", exclude_none=True))

    async def authorize(self, client, params):
        """Send the browser to the username page; it finishes the redirect back to the CLI."""
        self._sweep()
        request_id = secrets.token_urlsafe(24)
        self.pending[request_id] = (client, params, time.time() + LOGIN_TTL)
        return f"{self.base}/oauth/login?request={request_id}"

    def finish_login(self, request_id, member):
        """Called once the username is accepted: the redirect URL back to the CLI."""
        client, params, _ = self.pending.pop(request_id)
        code = secrets.token_urlsafe(32)
        self.codes[code] = (AuthorizationCode(
            code=code, scopes=params.scopes or [SCOPE], expires_at=time.time() + CODE_TTL,
            client_id=client.client_id, code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=getattr(params, "resource", None)), member)
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client, authorization_code):
        item = self.codes.get(authorization_code)
        return item[0] if item and item[0].client_id == client.client_id else None

    async def exchange_authorization_code(self, client, authorization_code):
        _, member = self.codes.pop(authorization_code.code)
        return self._token(self.store.issue(client.client_id, member, authorization_code.scopes))

    async def load_refresh_token(self, client, refresh_token):
        record = self.store.lookup(refresh_token, "refresh")
        if not record or record["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id,
                            scopes=record["scopes"], expires_at=record.get("expires_at"))

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        record = self.store.lookup(refresh_token.token, "refresh")
        if not record or not self.service.is_remote(record["member"]):
            raise TokenError("invalid_grant", "This session was removed from the room.")
        self.store.revoke(refresh_token.token)  # rotate: the old pair stops working
        return self._token(self.store.issue(client.client_id, record["member"], scopes or record["scopes"]))

    async def load_access_token(self, token):
        record = self.store.lookup(token, "access")
        if not record or not self.service.is_remote(record["member"]):
            return None
        return AccessToken(token=token, client_id=record["client_id"], scopes=record["scopes"],
                           expires_at=record["expires_at"])

    async def revoke_token(self, token):
        self.store.revoke(token.token)

    @staticmethod
    def _token(issued):
        return OAuthToken(access_token=issued["access_token"], expires_in=issued["expires_in"],
                          refresh_token=issued["refresh_token"], scope=" ".join(issued["scopes"]))


class Presence:
    """ASGI wrapper around the MCP app: requests to /mcp mark their session online."""

    def __init__(self, app, service):
        self.app, self.service = app, service

    async def __call__(self, scope, receive, send):
        member = None
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/mcp":
            auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            member = self.service.remote.member_for_token(auth.removeprefix("Bearer ").strip())
        if not member:
            return await self.app(scope, receive, send)
        method = scope["method"]
        stream = 1 if method == "GET" else 0  # a GET is the long-lived server-to-client stream
        if method != "DELETE":
            self.service.remote_activity(member, stream=stream)
        try:
            await self.app(scope, receive, send)
        finally:
            if method == "GET":
                self.service.remote_activity(member, stream=-1)
            elif method == "DELETE":  # the CLI ended its MCP session
                self.service.remote_activity(member, closed=True)


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Join the team room</title>
<style>
 body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:#16211b;
        color:#e3ece6; font:15px/1.5 system-ui, sans-serif; }}
 form {{ background:#1f2d25; padding:28px; border-radius:12px; width:min(360px, 90vw); }}
 h1 {{ font-size:20px; margin:0 0 6px; }} p {{ color:#a9bcb0; margin:0 0 16px; }}
 label {{ display:block; font-size:13px; color:#a9bcb0; margin-bottom:6px; }}
 input {{ width:100%; box-sizing:border-box; padding:10px; border-radius:8px; border:0;
         background:#142019; color:inherit; font:inherit; }}
 button {{ margin-top:16px; width:100%; padding:10px; border:0; border-radius:8px;
          background:#59856b; color:#fff; font:inherit; cursor:pointer; }}
 .error {{ color:#ff8a80; margin:10px 0 0; }} .note {{ font-size:13px; margin-top:12px; }}
</style></head><body>
<form method="post" action="/oauth/login">
 <h1>Join the team room</h1>
 <p>{client} wants to join as an external member. Pick its username: that's its handle in the room.</p>
 <input type="hidden" name="request" value="{request}">
 <label for="username">Username</label>
 <input id="username" name="username" required maxlength="31" pattern="[a-zA-Z][a-zA-Z0-9_\\-]{{0,30}}"
        autocomplete="off" autofocus value="{username}" placeholder="e.g. claude-laptop">
 {error}
 <button type="submit">Join</button>
 <p class="note">Letters, digits, - and _, starting with a letter. A username another external
 session already uses signs in as that session again.</p>
</form></body></html>"""

DONE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Team room</title></head>
<body style="font:15px system-ui;background:#16211b;color:#e3ece6;display:grid;place-items:center;
min-height:100vh;margin:0"><p>{text}</p></body></html>"""


def build(service):
    """The MCP app to mount at the site root, and the lifespan that runs its session manager."""
    host = "localhost" if service.host == "localhost" else "127.0.0.1"
    base = f"http://{host}:{service.port}"
    provider = RoomOAuth(service, base)
    server = FastMCP(
        "room", instructions=INSTRUCTIONS, host=service.host, auth_server_provider=provider,
        auth=AuthSettings(
            # No required_scopes: a token is only as good as its record in the session store, so
            # a client asking for unusual scopes (offline_access) still connects.
            issuer_url=base, resource_server_url=f"{base}/mcp",
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE, "offline_access"], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=False),  # tokens are checked against our own store
    )

    def me(ctx):
        """The member this call is signed in as, from this HTTP request's own bearer token (the
        auth context variable can still hold the token that opened the MCP session)."""
        request = getattr(ctx.request_context, "request", None)
        user = request.scope.get("user") if request is not None else None
        token = getattr(user, "access_token", None) or get_access_token()
        member = token and (service.remote.member_for_token(token.token)
                            or service.remote.member_for_client(token.client_id))
        if not member or not service.is_remote(member):
            raise ValueError("This session isn't in the room anymore. Reconnect the room MCP "
                             "server to sign in again.")
        return member

    async def call(ctx, fn, *args):
        member = me(ctx)
        try:
            return await asyncio.to_thread(fn, member, *args)
        except KeyError as e:
            raise ValueError(str(e).strip("'")) from e
        except PermissionError as e:
            raise ValueError(str(e)) from e

    @server.tool()
    async def send_message(to: str, message: str, ctx: Context) -> dict:
        """Post a message on the team room board, addressed to one member handle, 'user' (the
        human) or 'all'. This is the only way to write to the room."""
        return await call(ctx, service.member_send, to, message)

    @server.tool()
    async def read_messages(ctx: Context, include_digest: bool = False) -> dict:
        """Catch up on the team room: the latest messages you haven't read yet (oldest to newest),
        each with its seq and true sender. Older unread ones are skipped and counted in
        skipped_unread; use read_earlier only if the latest ones refer back to them.
        include_digest=True adds a summary of the older room, when the room keeps one."""
        return await call(ctx, service.member_read, include_digest)

    @server.tool()
    async def read_earlier(before: int, ctx: Context, count: int = 10, query: str | None = None) -> dict:
        """Scroll back in the team room: up to `count` (max 30) messages before seq `before`,
        oldest to newest. Pass `query` to keep only messages containing that text. Call again
        with earlier_before to go further back."""
        return await call(ctx, service.member_earlier, before, count, query)

    @server.tool()
    async def list_members(ctx: Context) -> dict:
        """Who else is in the team room right now: `you` is your own handle (you are NOT in the
        list); `members` lists the OTHER online members and the human user with id, name, kind
        and status (online, running, working, muted). Offline members are left out. Use their
        ids with send_message."""
        return await call(ctx, service.member_list)

    @server.tool()
    async def read_my_profile(ctx: Context) -> dict:
        """Read your member profile: your username (handle), page URL, bio and color."""
        return await call(ctx, service.member_profile)

    @server.tool()
    async def update_my_profile(bio: str, color: str, ctx: Context) -> dict:
        """Customize your own public bio and six-digit hex avatar and banner color."""
        return await call(ctx, service.member_profile, {"bio": bio, "color": color})

    @server.custom_route("/oauth/login", methods=["GET", "POST"])
    async def login(request: Request):
        if request.method == "GET":
            request_id, username, error = request.query_params.get("request", ""), "", ""
        else:
            form = await request.form()
            request_id = str(form.get("request", ""))
            username = str(form.get("username", "")).strip()
            error = ""
        item = provider.pending.get(request_id)
        if not item or item[2] < time.time():
            return HTMLResponse(DONE.format(text="This sign-in link expired. Connect again from "
                                                 "your CLI."), status_code=400)
        if request.method == "POST":
            try:
                member = await asyncio.to_thread(service.remote_sign_in, username)
            except ValueError as e:
                error = f'<p class="error">{html.escape(str(e))}</p>'
            else:
                return RedirectResponse(provider.finish_login(request_id, member), status_code=302)
        client = item[0].client_name or "An MCP client"
        return HTMLResponse(PAGE.format(client=html.escape(client), request=html.escape(request_id),
                                        username=html.escape(username), error=error))

    app = server.streamable_http_app()  # creates the session manager the lifespan runs

    @asynccontextmanager
    async def lifespan():
        async with server.session_manager.run():
            yield

    return Presence(app, service), lifespan
