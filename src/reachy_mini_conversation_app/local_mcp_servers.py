"""Expose MCP servers running on this machine (``LOCAL_MCP_SERVERS``) as remote tools."""

import os
import asyncio
import logging
from dataclasses import dataclass
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor

from reachy_mini_conversation_app.mcp_client import (
    McpClientError,
    RemoteToolSpec,
    RemoteMcpToolClient,
    RemoteMcpServerConfig,
)


logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_REQUEST_TIMEOUT_S = 10.0
_TOOL_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class LocalMcpServer:
    """One ``alias=url`` entry from ``LOCAL_MCP_SERVERS``."""

    alias: str
    url: str


def validate_local_mcp_url(url: str) -> str:
    """Accept only a loopback HTTP(S) endpoint without credentials, query, or fragment; the path is kept as-is."""
    candidate = url.strip()
    try:
        parsed = urlsplit(candidate)
        parsed.port  # raises ValueError for a non-numeric port
    except ValueError as exc:
        raise ValueError(f"Invalid local MCP URL '{url}'.") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            f"Invalid local MCP URL '{url}'. Expected http(s)://127.0.0.1|localhost|[::1][:port]/path "
            "without credentials, query, or fragment."
        )
    return candidate


def parse_local_mcp_servers(raw: str) -> list[LocalMcpServer]:
    """Parse comma-separated ``alias=url`` pairs; an empty value means no local servers."""
    servers: list[LocalMcpServer] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        alias, separator, url = entry.partition("=")
        alias = alias.strip()
        if not separator or not alias or not url.strip():
            raise ValueError(
                f"Invalid LOCAL_MCP_SERVERS entry '{entry}'. Expected 'alias=http://127.0.0.1:PORT/path'."
            )
        if any(server.alias == alias for server in servers):
            raise ValueError(f"Duplicate alias '{alias}' in LOCAL_MCP_SERVERS.")
        servers.append(LocalMcpServer(alias=alias, url=validate_local_mcp_url(url)))
    return servers


def build_local_remote_client(server: LocalMcpServer) -> RemoteMcpToolClient:
    """Build an MCP client for a local server, sending a bearer token when ``LOCAL_MCP_SERVER_TOKEN_<ALIAS>`` is set."""
    # The alias set is dynamic, so the token lives in the environment rather than in config.py.
    token = os.environ.get(f"LOCAL_MCP_SERVER_TOKEN_{server.alias.upper()}", "").strip()
    return RemoteMcpToolClient(
        RemoteMcpServerConfig(
            alias=server.alias,
            url=server.url,
            headers={"Authorization": f"Bearer {token}"} if token else {},
            request_timeout_s=_REQUEST_TIMEOUT_S,
            tool_timeout_s=_TOOL_TIMEOUT_S,
        )
    )


def discover_local_mcp_tools(client: RemoteMcpToolClient) -> list[RemoteToolSpec]:
    """List a local server's tools, returning [] when it is unreachable so startup never depends on it."""
    # Tool loading also runs inside the backends' event loops, so discovery gets its own loop on a worker thread.
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            return executor.submit(asyncio.run, client.list_tool_specs()).result()
        except McpClientError as exc:
            logger.warning("Skipping local MCP server '%s' at %s: %s", client.server.alias, client.server.url, exc)
            return []
