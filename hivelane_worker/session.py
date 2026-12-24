"""A host-side Hivelane MCP session for one Worker. Private values stay outside model input."""

import asyncio
import base64
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamable_http_client

SCOPES = "hivelane:messages hivelane:services hivelane:worker-setup"


class MCPError(RuntimeError):
    """Expose a stable status without leaking tool output or credentials."""

    def __init__(self, name, status=None):
        super().__init__(f"Hivelane MCP operation failed: {name}")
        self.status = status


def _http_status(error):
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code
    if isinstance(error, ExceptionGroup) and len(error.exceptions) == 1:
        return _http_status(error.exceptions[0])


def _reply_status(result):
    if len(result.content) != 1 or result.content[0].type != "text":
        return None
    marker = result.content[0].text.removeprefix("Error executing tool reply: ")
    for status in (400, 403, 404, 409, 422):
        if marker == f"hivelane_reply_rejected:{status}":
            return status


def write_private(path, value):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


@contextmanager
def locked(path):
    with path.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


class Callback(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlsplit(self.path)
        values = parse_qs(parsed.query)
        ok = parsed.path == "/callback" and hmac.compare_digest(
            values.get("state", [""])[0].encode(), self.server.expected_state.encode()
        )
        if ok:
            self.server.result = values
        self.send_response(200 if ok else 400)
        self.end_headers()
        self.wfile.write(b"You can return to the Hivelane Worker terminal.")

    def log_message(self, *_):
        pass


class WorkerSession:
    def __init__(self, url, directory, agent_id):
        parts = urlsplit(url)
        if (
            parts.path != "/mcp"
            or parts.query
            or parts.fragment
            or parts.username is not None
            or parts.password is not None
            or not parts.hostname
            or not agent_id
            or not (
                parts.scheme == "https"
                or (
                    parts.scheme == "http"
                    and parts.hostname in ("localhost", "127.0.0.1", "::1")
                )
            )
        ):
            raise ValueError(
                "Use the Hivelane HTTPS MCP URL or a loopback development URL"
            )
        self.url = url
        self.origin = url.removesuffix("/mcp")
        self.agent_id = agent_id
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path = self.directory / "worker-oauth.json"
        self.lock = self.directory / "oauth.lock"

    def authorize(
        self, approve=None, *, scopes=SCOPES, open_browser=None, callback_url=None
    ):
        """Explicit operator command. A synthetic browser callback can be supplied by a demo."""
        if callback_url is not None:
            parts = urlsplit(callback_url)
            if (
                not approve
                or parts.scheme != "https"
                or not parts.hostname
                or parts.username is not None
                or parts.password is not None
                or parts.query
                or parts.fragment
            ):
                raise ValueError("Use an HTTPS callback and a hosted consent handler")
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        with (
            locked(self.lock),
            HTTPServer(("127.0.0.1", 0), Callback) as server,
            httpx.Client(trust_env=False, timeout=20) as http,
        ):
            callback = callback_url or f"http://127.0.0.1:{server.server_port}/callback"
            client = http.post(
                self.origin + "/register",
                json={
                    "client_name": "Hivelane external Worker",
                    "redirect_uris": [callback],
                    "token_endpoint_auth_method": "none",
                    "scope": scopes,
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                },
            )
            client.raise_for_status()
            cid = client.json()["client_id"]
            url = (
                self.origin
                + "/authorize?"
                + urlencode(
                    {
                        "client_id": cid,
                        "redirect_uri": callback,
                        "resource": self.url,
                        "scope": scopes,
                        "state": state,
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "response_type": "code",
                    }
                )
            )
            if approve:
                redirect = urlsplit(approve(url))
                if redirect._replace(query="", fragment="").geturl() != callback:
                    raise RuntimeError("OAuth callback destination changed")
                result = parse_qs(redirect.query)
            else:
                if not (open_browser or webbrowser.open)(url):
                    print(
                        "Authorize the selected Hivelane Agent in your browser:",
                        url,
                        file=sys.stderr,
                        flush=True,
                    )
                server.expected_state, server.result, server.timeout = state, None, 1
                deadline = time.monotonic() + 240
                while server.result is None and time.monotonic() < deadline:
                    server.handle_request()
                result = server.result or {}
            if result.get("state") != [state] or len(result.get("code", [])) != 1:
                raise RuntimeError("Worker authorization was cancelled or expired")
            token = http.post(
                self.origin + "/token",
                data={
                    "client_id": cid,
                    "code": result["code"][0],
                    "redirect_uri": callback,
                    "resource": self.url,
                    "code_verifier": verifier,
                    "grant_type": "authorization_code",
                },
            )
            token.raise_for_status()
            grant = token.json()
            ident = asyncio.run(self._call(grant["access_token"], "identity", {}))
            self.check_identity(ident)
            self.save(cid, grant)

    def check_identity(self, identity):
        if identity.get("agent_id") != self.agent_id or identity.get("kind") != "agent":
            raise RuntimeError("OAuth selected a different Agent; repeat authorization")

    def save(self, cid, grant):
        write_private(
            self.path,
            {
                "url": self.url,
                "agent": self.agent_id,
                "client": cid,
                "token": grant,
                "expires": time.time() + grant["expires_in"],
            },
        )

    def access_token(self):
        with locked(self.lock):
            if not self.path.exists():
                raise RuntimeError("Authorize this Worker through MCP first")
            data = json.loads(self.path.read_text())
            if self.path.stat().st_mode & 0o077 or (data["url"], data["agent"]) != (
                self.url,
                self.agent_id,
            ):
                raise RuntimeError(
                    "Use private OAuth state for this exact MCP URL and Agent"
                )
            grant = data["token"]
            if data["expires"] < time.time() + 45:
                with httpx.Client(trust_env=False, timeout=20) as http:
                    token = http.post(
                        self.origin + "/token",
                        data={
                            "client_id": data["client"],
                            "grant_type": "refresh_token",
                            "refresh_token": grant["refresh_token"],
                            "resource": self.url,
                        },
                    )
                    token.raise_for_status()
                    grant = token.json()
                    self.save(data["client"], grant)
            return grant["access_token"]

    async def _call(self, token, name, arguments, private_headers=None):
        async def attach(request):
            if (
                private_headers
                and request.method == "POST"
                and str(request.url) == self.url
            ):
                message = json.loads(request.content)
                if (
                    message.get("method") == "tools/call"
                    and message.get("params", {}).get("name") == name
                ):
                    request.headers.update(private_headers)

        async with (
            httpx.AsyncClient(
                headers={"Authorization": "Bearer " + token},
                timeout=30,
                trust_env=False,
                follow_redirects=False,
                event_hooks={"request": [attach]},
            ) as http,
            streamable_http_client(self.url, http_client=http) as (
                rx,
                tx,
                _,
            ),
            ClientSession(rx, tx) as sdk,
        ):
            await sdk.initialize()
            result = await sdk.call_tool(name, arguments)
        # Classify after normal stream shutdown, outside the SDK's task groups.
        if result.isError:
            raise MCPError(name, _reply_status(result) if name == "reply" else None)
        return result.structuredContent

    def call(self, name, arguments=None, *, private_headers=None):
        try:
            return asyncio.run(
                self._call(self.access_token(), name, arguments or {}, private_headers)
            )
        except (httpx.HTTPError, McpError, ExceptionGroup) as error:
            status = _http_status(error)
            # A 400 from an OAuth refresh or transport is not a reply rejection.
            if status not in (401, 403, 429) and (status is None or status < 500):
                status = None
            raise MCPError(name, status) from None

    def select_worker(self):
        identity = self.call("identity")
        self.check_identity(identity)
        purpose = (
            "both"
            if identity.get("setup_purpose") in ("both", "requester")
            else "worker"
        )
        self.call("select_connection_purpose", {"purpose": purpose})

    def setup(self, url, key):
        self.select_worker()
        self.call(
            "register_worker_webhook",
            private_headers={
                "X-Hivelane-Worker-URL": url,
                "X-Hivelane-Worker-Key": key,
            },
        )
        try:
            return self.call("worker_request_status")
        except (OSError, RuntimeError):
            # Registration succeeded. Retry only the read in the listener.
            return None

    def listing_id(self, offering, existing=None):
        path = self.directory / "listing.json"
        with locked(self.directory / "listing.lock"):
            if existing:
                service = existing
            elif path.exists():
                service = json.loads(path.read_text()).get("id")
                if not service:
                    raise RuntimeError(
                        "Check the draft in Hivelane and supply its service ID"
                    )
            else:
                write_private(path, {"creating": True})
                service = self.call("offer_service", {**offering, "active": False})[
                    "id"
                ]
            write_private(path, {"id": service})
            return service

    def publish(self, offering):
        if not self.call("worker_request_status").get("communication_ready"):
            raise RuntimeError(
                "Wait for the Worker's linked webhook reply before publishing"
            )
        return self.call("offer_service", {**offering, "active": True})
