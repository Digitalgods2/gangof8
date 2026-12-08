"""Network-surface guardrails for the local dashboard.

Gang of 8 is a single-user desktop service. Its API intentionally includes
local-machine capabilities, so exposing it on a LAN by accident is unsafe.
Remote serving is an explicit operator decision, never a side effect of
passing a different bind host.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping
from urllib.parse import urlsplit

from . import config


def remote_access_allowed() -> bool:
    """Whether an operator explicitly opted in to serving non-local clients."""
    return os.environ.get(config.ALLOW_REMOTE_ENV, "").strip().lower() in {"1", "true", "yes"}


def is_loopback_host(host: str | None) -> bool:
    """Return True only for loopback IPs and their conventional hostnames."""
    value = (host or "").strip().strip("[]").lower()
    if value in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def validate_bind_host(host: str) -> None:
    """Reject an unsafe bind unless remote access was deliberately enabled."""
    if remote_access_allowed() or is_loopback_host(host):
        return
    raise ValueError(
        f"refusing to bind Gang of 8 to non-local host {host!r}; "
        f"it needs both --allow-remote and {config.ALLOW_REMOTE_ENV}=1, "
        "and only behind authenticated access"
    )


def local_request_allowed(client_host: str | None) -> bool:
    """Allow only loopback requests by default.

    Starlette's TestClient identifies itself as ``testclient`` rather than an
    IP address; treating that synthetic host as local keeps the guard testable
    without weakening any real network path.
    """
    if remote_access_allowed():
        return True
    return client_host in {None, "testclient"} or is_loopback_host(client_host)


def sensitive_local_action_allowed(client_host: str | None) -> bool:
    """Key reveal and OS file opening remain local even in remote-enabled mode."""
    return client_host in {None, "testclient"} or is_loopback_host(client_host)


def addressed_locally(client_host: str | None, host_header: str | None) -> bool:
    """Whether the request was sent to a loopback NAME, not just over loopback.

    Every page open in the user's browser shares this machine's address, so the
    client IP cannot tell the dashboard from a hostile site whose own domain was
    pointed at 127.0.0.1 (DNS rebinding). The browser still sends that domain as
    the Host. ``testserver`` is TestClient's default and is honoured only for it.
    """
    try:
        name = urlsplit(f"//{host_header or ''}").hostname or ""
    except ValueError:
        return False
    return is_loopback_host(name) or (client_host == "testclient" and name == "testserver")


def sent_by_another_site(method: str, headers: Mapping[str, str]) -> bool:
    """Whether a browser made this request on behalf of some other page.

    Such a page cannot read the reply, but a POST would already have acted.
    Browsers label every request with Sec-Fetch-Site; where that is missing (an
    older browser, or plain http over a LAN) Origin is compared with Host.
    Command-line clients send neither and are unaffected.
    """
    site = headers.get("sec-fetch-site")
    if site:
        if site in {"same-origin", "none"}:
            return False
        # Following a link to the dashboard is fine. Framing it is not.
        return not (
            method == "GET"
            and headers.get("sec-fetch-mode") == "navigate"
            and headers.get("sec-fetch-dest") == "document"
        )
    origin = headers.get("origin")
    if not origin:
        return False
    return origin.partition("://")[2].lower() != headers.get("host", "").lower()
