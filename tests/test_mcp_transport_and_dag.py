import csv
import json
from unittest.mock import Mock

from fastmcp import Client
import pytest
from starlette.testclient import TestClient

from app import mcp_server
from app.cluster.session_manager import SessionManager
from app.config import Settings, settings
from app.mcp_server import mcp, run_mcp_server


def _initialize_handshake_protocol_version() -> str:
    """Return the newest protocol revision reachable via initialize.

    mcp 2.x split LATEST_PROTOCOL_VERSION (any era, including the
    sessionless 2026-07-28 envelope) from LATEST_HANDSHAKE_VERSION
    (currently 2025-11-25). This test uses FastMCP's initialize +
    session-id Streamable HTTP path, which only negotiates handshake-era
    versions. Older SDKs treated LATEST_PROTOCOL_VERSION as that
    handshake revision.
    """
    try:
        from mcp.types.version import LATEST_HANDSHAKE_VERSION
    except ImportError:
        try:
            from mcp_types.version import LATEST_HANDSHAKE_VERSION
        except ImportError:
            from mcp.types import LATEST_PROTOCOL_VERSION as LATEST_HANDSHAKE_VERSION
    return LATEST_HANDSHAKE_VERSION


async def call_tool(client, tool_name, **arguments):
    result = await client.call_tool(tool_name, arguments)
    return json.loads(result.content[0].text)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_dag_tools_materialize_nested_json_in_one_session(tmp_path):
    source = tmp_path / "rankings.csv"
    payload = {"items": [{"rank": 1, "product": "Lamp"}, {"rank": 2, "product": "Rug"}]}
    with source.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["region", "payload"])
        writer.writerow(["MX", json.dumps(payload)])

    sessions = []
    try:
        async with Client(mcp) as client:
            for _ in range(2):
                loaded = await call_tool(
                    client,
                    "connect_and_load_db",
                    conn_str=str(source),
                    query_or_table="",
                    dataset_name="raw_rankings",
                )
                assert loaded["status"] == "success", loaded
                sessions.append(loaded["session_id"])
            session_id, other_session = sessions
            assert session_id != other_session

            registered = await call_tool(
                client,
                "register_dag_model",
                session_id=session_id,
                name="ranked_items",
                sql="""
                    SELECT raw.region,
                           CAST(item.value->>'rank' AS INTEGER) AS rank,
                           item.value->>'product' AS product
                    FROM raw_rankings AS raw,
                         json_each(raw.payload, '$.items') AS item
                """,
            )
            assert registered["status"] == "success", registered
            assert registered["model"]["name"] == "ranked_items"
            assert registered["model"]["materialization"] == "table"
            assert "raw_rankings" in registered["model"]["depends_on"]

            execution = await call_tool(client, "run_dag_pipeline", session_id=session_id)
            assert execution["status"] == "success"
            assert execution["pipeline_execution"]["execution_order"] == ["ranked_items"]
            assert execution["pipeline_execution"]["results"][0]["row_count"] == 2

            query = await call_tool(
                client,
                "duckdb_sql_sandbox",
                session_id=session_id,
                sql_query="SELECT region, rank, product FROM ranked_items ORDER BY rank",
                endorsed_only=False,
            )
            assert query["status"] == "success"
            assert query["result"]["data"] == [
                {"region": "MX", "rank": 1, "product": "Lamp"},
                {"region": "MX", "rank": 2, "product": "Rug"},
            ]

            isolated_run = await call_tool(client, "run_dag_pipeline", session_id=other_session)
            assert isolated_run["status"] == "success"
            assert isolated_run["pipeline_execution"]["execution_order"] == []
            isolated_query = await call_tool(
                client,
                "duckdb_sql_sandbox",
                session_id=other_session,
                sql_query="SHOW TABLES",
                endorsed_only=False,
            )
            assert isolated_query["status"] == "success"
            assert isolated_query["result"]["data"] == [{"name": "raw_rankings"}]
    finally:
        for session_id in sessions:
            SessionManager().drop_session(session_id)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "sql", "message"),
    [
        ("invalid-model", "SELECT 1", "Invalid SQL identifier"),
        ("valid_model", "  \n", "Invalid model SQL: must be a non-empty string"),
    ],
)
async def test_register_dag_model_reports_invalid_input(name, sql, message):
    manager = SessionManager()
    session_id = manager.get_or_create_session().session_id
    try:
        async with Client(mcp) as client:
            result = await call_tool(
                client, "register_dag_model", session_id=session_id, name=name, sql=sql
            )
            assert result["status"] == "error"
            assert message in result["message"]
            execution = await call_tool(client, "run_dag_pipeline", session_id=session_id)
            assert execution["pipeline_execution"]["execution_order"] == []
    finally:
        manager.drop_session(session_id)


@pytest.mark.parametrize(
    ("transport", "overrides", "expected"),
    [
        (None, {}, {}),
        ("stdio", {"host": "localhost", "port": 9100, "path": "/custom"}, {}),
        (
            "streamable-http",
            {},
            {"transport": "streamable-http", "host": "127.0.0.1", "port": 8001, "path": "/mcp"},
        ),
        (
            " HTTP ",
            {"host": "localhost", "port": 9100, "path": "/custom"},
            {"transport": "streamable-http", "host": "localhost", "port": 9100, "path": "/custom"},
        ),
        (
            "sse",
            {"path": "/ignored"},
            {"transport": "sse", "host": "127.0.0.1", "port": 8001},
        ),
    ],
)
def test_run_mcp_server_dispatch(monkeypatch, transport, overrides, expected):
    monkeypatch.setattr(settings, "MCP_TRANSPORT", "stdio")
    monkeypatch.setattr(settings, "MCP_HOST", "127.0.0.1")
    monkeypatch.setattr(settings, "MCP_SSE_PORT", 8001)
    monkeypatch.setattr(settings, "MCP_PATH", "/mcp")
    run = Mock()
    monkeypatch.setattr(mcp, "run", run)

    run_mcp_server(transport=transport, **overrides)

    run.assert_called_once_with(**expected)


def test_run_mcp_server_uses_environment_settings(monkeypatch):
    monkeypatch.setenv("DATA_AGENT_MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("DATA_AGENT_MCP_HOST", "localhost")
    monkeypatch.setenv("DATA_AGENT_MCP_SSE_PORT", "9100")
    monkeypatch.setenv("DATA_AGENT_MCP_PATH", "/agent/mcp")
    monkeypatch.setattr(mcp_server, "settings", Settings())
    run = Mock()
    monkeypatch.setattr(mcp, "run", run)

    run_mcp_server()

    run.assert_called_once_with(
        transport="streamable-http", host="localhost", port=9100, path="/agent/mcp"
    )


def test_run_mcp_server_rejects_unknown_transport(monkeypatch):
    run = Mock()
    monkeypatch.setattr(mcp, "run", run)

    with pytest.raises(ValueError, match="Unsupported MCP transport 'websocket'"):
        run_mcp_server(transport="websocket")

    run.assert_not_called()


def test_streamable_http_mcp_handshake_and_tool_list():
    with TestClient(mcp.http_app(path="/mcp"), base_url="http://127.0.0.1") as client:
        headers = {"Accept": "application/json, text/event-stream"}
        init = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": _initialize_handshake_protocol_version(),
                    "capabilities": {},
                    "clientInfo": {"name": "data-agent-test", "version": "1.0"},
                },
            },
        )
        assert init.status_code == 200, init.text
        initialized = next(
            json.loads(line.removeprefix("data: "))
            for line in init.text.splitlines()
            if line.startswith("data: ")
        )
        assert initialized["id"] == 1
        assert initialized["result"]["protocolVersion"] == _initialize_handshake_protocol_version()
        headers["Mcp-Session-Id"] = init.headers["Mcp-Session-Id"]
        headers["MCP-Protocol-Version"] = initialized["result"]["protocolVersion"]

        notification = client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        assert notification.status_code == 202, notification.text
        listed = client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        assert listed.status_code == 200, listed.text
        tool_response = next(
            json.loads(line.removeprefix("data: "))
            for line in listed.text.splitlines()
            if line.startswith("data: ")
        )
        assert tool_response["id"] == 2
        names = {tool["name"] for tool in tool_response["result"]["tools"]}
        assert {"connect_and_load_db", "register_dag_model", "run_dag_pipeline"} <= names
