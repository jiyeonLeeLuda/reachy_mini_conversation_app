from pathlib import Path

import pytest

import reachy_mini_conversation_app.config as config_mod
import reachy_mini_conversation_app.tools.core_tools as core_tools_mod
from reachy_mini_conversation_app.mcp_client import RemoteToolSpec, McpTransportError, RemoteMcpToolClient
from reachy_mini_conversation_app.local_mcp_servers import (
    LocalMcpServer,
    validate_local_mcp_url,
    parse_local_mcp_servers,
    discover_local_mcp_tools,
    build_local_remote_client,
)


GBRAIN_URL = "http://127.0.0.1:8791/mcp/"


def test_parse_local_mcp_servers_handles_empty_one_and_two_entries() -> None:
    """Whitespace yields no servers; one or more alias=url pairs parse in order with trimmed parts."""
    assert parse_local_mcp_servers("") == []
    assert parse_local_mcp_servers("   ") == []
    assert parse_local_mcp_servers(f"gbrain={GBRAIN_URL}") == [LocalMcpServer("gbrain", GBRAIN_URL)]
    assert parse_local_mcp_servers(f" gbrain={GBRAIN_URL} , notes=http://localhost:9000/mcp ,") == [
        LocalMcpServer("gbrain", GBRAIN_URL),
        LocalMcpServer("notes", "http://localhost:9000/mcp"),
    ]


@pytest.mark.parametrize(
    "raw",
    [
        "gbrain",
        f"={GBRAIN_URL}",
        "gbrain=",
        f"gbrain={GBRAIN_URL},gbrain=http://localhost:1/",
        "gbrain=http://10.0.0.5:8791/mcp/",
    ],
)
def test_parse_local_mcp_servers_rejects_malformed_entries(raw: str) -> None:
    """Entries without alias=url, duplicate aliases, and non-loopback URLs are rejected."""
    with pytest.raises(ValueError):
        parse_local_mcp_servers(raw)


@pytest.mark.parametrize(
    "url",
    [
        GBRAIN_URL,
        "http://localhost:9000/some/deep/path",
        "http://[::1]:8791/mcp/",
        "https://127.0.0.1/mcp",
    ],
)
def test_validate_local_mcp_url_accepts_loopback_endpoints(url: str) -> None:
    """Loopback hosts are accepted with any port and path, unchanged."""
    assert validate_local_mcp_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5:8791/mcp/",
        "http://example.com/mcp/",
        "https://x.hf.space/gradio_api/mcp/",
        "http://user:pw@127.0.0.1:8791/mcp/",
        "http://127.0.0.1:8791/mcp/?token=1",
        "http://127.0.0.1:8791/mcp/#frag",
        "ws://127.0.0.1:8791/mcp/",
        "http://127.0.0.1:notaport/",
    ],
)
def test_validate_local_mcp_url_rejects_non_loopback_or_decorated_urls(url: str) -> None:
    """Anything off-loopback, or carrying credentials, query, or fragment, is rejected."""
    with pytest.raises(ValueError):
        validate_local_mcp_url(url)


def test_discover_local_mcp_tools_returns_empty_and_warns_when_server_is_down(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unreachable server contributes no tools and is logged as a warning, not an error."""

    async def _fail(self: RemoteMcpToolClient) -> list[RemoteToolSpec]:
        raise McpTransportError("connection refused")

    monkeypatch.setattr(RemoteMcpToolClient, "list_tool_specs", _fail)
    client = build_local_remote_client(LocalMcpServer("gbrain", GBRAIN_URL))

    with caplog.at_level("WARNING"):
        assert discover_local_mcp_tools(client) == []

    assert "Skipping local MCP server 'gbrain'" in caplog.text
    assert "connection refused" in caplog.text


def test_build_local_remote_client_sends_bearer_header_only_when_alias_token_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``LOCAL_MCP_SERVER_TOKEN_<ALIAS>`` (alias upper-cased) becomes an Authorization header; no variable, no header."""
    monkeypatch.delenv("LOCAL_MCP_SERVER_TOKEN_GBRAIN", raising=False)
    assert build_local_remote_client(LocalMcpServer("gbrain", GBRAIN_URL)).server.headers == {}

    monkeypatch.setenv("LOCAL_MCP_SERVER_TOKEN_GBRAIN", "gbrain_secret")
    monkeypatch.setenv("LOCAL_MCP_SERVER_TOKEN_NOTES", "notes_secret")
    client = build_local_remote_client(LocalMcpServer("gbrain", GBRAIN_URL))
    assert client.server.headers == {"Authorization": "Bearer gbrain_secret"}


def test_local_server_token_never_reaches_repr_or_warning_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The token is only ever placed in the request header, not in the server repr or the unreachable-server warning."""
    monkeypatch.setenv("LOCAL_MCP_SERVER_TOKEN_GBRAIN", "gbrain_secret")

    async def _fail(self: RemoteMcpToolClient) -> list[RemoteToolSpec]:
        raise McpTransportError("connection refused")

    monkeypatch.setattr(RemoteMcpToolClient, "list_tool_specs", _fail)
    server = LocalMcpServer("gbrain", GBRAIN_URL)
    client = build_local_remote_client(server)

    with caplog.at_level("WARNING"):
        assert discover_local_mcp_tools(client) == []

    assert "gbrain_secret" not in repr(server)
    assert "gbrain_secret" not in caplog.text
    assert "Skipping local MCP server 'gbrain'" in caplog.text


def test_initialize_tools_registers_local_server_tools_without_profile_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured local server's tools join the registry under alias__tool without being listed in the profile."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod.config, "REACHY_MINI_CUSTOM_PROFILE", None)
    monkeypatch.setattr(config_mod.config, "TOOLS_DIRECTORY", None)
    monkeypatch.setattr(config_mod.config, "AUTOLOAD_EXTERNAL_TOOLS", False)
    monkeypatch.setattr(config_mod.config, "LOCAL_MCP_SERVERS", f"gbrain={GBRAIN_URL}")

    async def _list_tool_specs(self: RemoteMcpToolClient) -> list[RemoteToolSpec]:
        return [
            RemoteToolSpec(
                server_alias="gbrain",
                remote_name="recall",
                namespaced_name="gbrain__recall",
                description="Recall notes",
                parameters_schema={"type": "object", "properties": {"query": {"type": "string"}}},
            )
        ]

    monkeypatch.setattr(RemoteMcpToolClient, "list_tool_specs", _list_tool_specs)

    core_tools_mod.initialize_tools(force=True)

    recall_tool = core_tools_mod.ALL_TOOLS["gbrain__recall"]
    assert recall_tool.description == "Recall notes"
    assert any(spec["name"] == "gbrain__recall" for spec in core_tools_mod.get_tool_specs())
