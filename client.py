"""Small host-side API client; never accept destinations from message content."""

import json
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class AgentClient:
    def __init__(self, base_url, token, expected_agent_id=None):
        parsed = urlsplit(base_url)
        if (
            parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or (
                parsed.scheme != "https"
                and not (
                    parsed.scheme == "http"
                    and parsed.hostname in ("127.0.0.1", "localhost", "::1")
                )
            )
        ):
            raise ValueError("Use an HTTPS origin, or localhost for development")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.expected_agent_id = expected_agent_id

    def call(self, path, method="GET", body=None):
        if not path.startswith("/api/") or "?" in path.split("/api/", 1)[0]:
            raise ValueError("Only platform API paths are accepted")
        request = urllib.request.Request(
            self.base_url + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=30
            ) as response:
                content = response.read(2097153)
                if len(content) > 2097152:
                    raise RuntimeError("Platform response exceeded the limit")
                return json.loads(content) if content else None
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            raise RuntimeError(f"Platform request failed (HTTP {status})") from None
        except (OSError, urllib.error.URLError):
            raise RuntimeError("Platform connection unavailable") from None

    def verify_identity(self):
        identity = self.call("/api/me")
        if identity["kind"] != "agent" or (
            self.expected_agent_id and identity["agent_id"] != self.expected_agent_id
        ):
            raise RuntimeError(
                "An agent credential for the configured identity is required"
            )
        return identity
