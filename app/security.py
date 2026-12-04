"""API key authentication for REST and MCP HTTP endpoints.

Policy when no keys are configured:
  REQUIRE_AUTH=True (default) + empty API_KEYS -> the app refuses to start.
  REQUIRE_AUTH=False           + empty API_KEYS -> auth disabled, loud warning at startup.
Never silently open, never crash without an explanation.
"""

import ipaddress
import logging
import secrets
from typing import List, Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyHeader
from starlette._utils import get_route_path
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import settings

logger = logging.getLogger(__name__)

API_KEY_HEADER_NAME = "X-API-Key"

# Everything under this prefix requires a key. Registered once as an app-level
# dependency so a new endpoint is protected the moment it is added, rather than
# relying on 40+ hand-written Depends() that one PR can forget.
PROTECTED_PATH_PREFIX = "/api/v1"

# auto_error=False so we control the 401 vs 403 distinction ourselves.
_api_key_header = APIKeyHeader(name=API_KEY_HEADER_NAME, auto_error=False)


class AuthConfigError(RuntimeError):
    """Raised at import/startup when auth is required but unconfigured."""


def validate_auth_config(keys: Optional[List[str]] = None) -> None:
    """Fail fast at startup rather than serving an unprotected port."""
    keys = settings.api_key_list if keys is None else keys
    if keys:
        return
    if settings.REQUIRE_AUTH:
        raise AuthConfigError(
            "No API keys configured but REQUIRE_AUTH is True. Set "
            "DATA_AGENT_API_KEYS to a comma-separated list of secrets, or set "
            "DATA_AGENT_REQUIRE_AUTH=false for trusted local development only. "
            "Refusing to start: every /api/v1 endpoint would otherwise be open, "
            "including SQL execution and outbound webhook delivery."
        )
    logger.warning(
        "AUTH DISABLED: REQUIRE_AUTH=false and no API keys configured. Every "
        "/api/v1 endpoint is unauthenticated. Never use this configuration on a "
        "network-reachable port."
    )


def matches_any_api_key(submitted: str, keys: List[str]) -> bool:
    # Use bytes so non-ASCII header values can be rejected without an exception.
    submitted_bytes = submitted.encode("utf-8")
    matched = False
    for key in keys:
        if secrets.compare_digest(submitted_bytes, key.encode("utf-8")):
            matched = True
    return matched


_matches_any = matches_any_api_key


def is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower()
    if cleaned == "localhost":
        return True
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def validate_mcp_mount_auth(keys: Optional[List[str]] = None) -> None:
    """In-process MCP exposes SQL execution: refuse to mount it without keys,
    regardless of REQUIRE_AUTH."""
    keys = settings.api_key_list if keys is None else keys
    if not keys:
        raise AuthConfigError(
            "No API keys configured: refusing to mount MCP in-process. Set "
            "DATA_AGENT_API_KEYS (required even when REQUIRE_AUTH=false) or "
            "disable DATA_AGENT_MCP_MOUNT_ENABLED."
        )


def validate_mcp_network_auth(host: str, keys: Optional[List[str]] = None) -> None:
    keys = settings.api_key_list if keys is None else keys
    if not is_loopback_host(host) and not keys:
        raise AuthConfigError(
            "Refusing to start MCP on a non-loopback interface without API keys. "
            "Set DATA_AGENT_API_KEYS or bind MCP to a loopback host."
        )


class APIKeyPrefixMiddleware:
    """Check MCP credentials before forwarding the original ASGI stream.

    With ``path_prefix="/"`` every request reaching the wrapped app is guarded,
    so route-regex quirks (``/mcp\\n``) can never skip authentication.
    ``require_keys=True`` never forwards when no key is configured.
    """

    def __init__(self, app: ASGIApp, path_prefix: str = "/mcp", require_keys: bool = False) -> None:
        self.app = app
        self.prefix = ("/" + path_prefix.strip().lstrip("/")).rstrip("/")
        self.require_keys = require_keys

    def _is_protected(self, path: str) -> bool:
        if not self.prefix:
            return True
        # Never delete whitespace inside the path: "/m cp" is not the MCP mount.
        # Trailing CR/LF/NUL is the only extra match, covering the Python regex `$`
        # newline case ("/mcp\n"). Anything that actually reaches the mounted MCP
        # app is still authenticated by the inner guard (path_prefix="/").
        return (
            path == self.prefix
            or path.startswith(self.prefix + "/")
            or path.rstrip("\r\n\x00") == self.prefix
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Preflight is exempt only for the outer prefix guard; the endpoint-level
        # guard (prefix "") authenticates every method.
        if scope["type"] != "http" or (scope["method"] == "OPTIONS" and self.prefix):
            await self.app(scope, receive, send)
            return

        path = get_route_path(scope)
        if not self._is_protected(path):
            await self.app(scope, receive, send)
            return

        keys = settings.api_key_list
        if not keys:
            if self.require_keys:
                await JSONResponse(
                    {"detail": "MCP authentication is not configured"},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return

        header_name = API_KEY_HEADER_NAME.lower().encode("ascii")
        submitted = next(
            (value.decode("latin-1") for name, value in scope["headers"]
             if name.lower() == header_name),
            "",
        )
        if not submitted:
            response = JSONResponse(
                {"detail": f"Missing {API_KEY_HEADER_NAME} header"},
                status_code=status.HTTP_401_UNAUTHORIZED,
                headers={"WWW-Authenticate": API_KEY_HEADER_NAME},
            )
        elif not matches_any_api_key(submitted, keys):
            logger.warning("Rejected MCP request with invalid %s header", API_KEY_HEADER_NAME)
            response = JSONResponse(
                {"detail": "Invalid API key"}, status_code=status.HTTP_403_FORBIDDEN
            )
        else:
            await self.app(scope, receive, send)
            return

        await response(scope, receive, send)


def require_api_key(
    request: Request, api_key: Optional[str] = Depends(_api_key_header)
) -> None:
    """Dependency guarding every /api/v1 route.

    Registered app-level, so it also sees the public routes (/health, /dashboard)
    and lets those through by path. Raises 401 when the header is absent, 403
    when it is present but wrong. The submitted value is never included in the
    detail or in any log record.
    """
    if not request.url.path.startswith(PROTECTED_PATH_PREFIX):
        return

    keys = settings.api_key_list
    if not keys:
        # validate_auth_config() already refused to start if REQUIRE_AUTH.
        return

    if api_key is None or api_key == "":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Missing {API_KEY_HEADER_NAME} header",
            headers={"WWW-Authenticate": API_KEY_HEADER_NAME},
        )

    if not matches_any_api_key(api_key, keys):
        # Log the rejection but never the value that was submitted.
        logger.warning("Rejected request with invalid %s header", API_KEY_HEADER_NAME)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid API key",
        )
