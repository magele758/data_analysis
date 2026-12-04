import json
import logging
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from app.catalog.context_studio import ContextStudio
from app.catalog.meta_registry import MetaRegistry
from app.catalog.metadata_db import MetadataDB
from app.cluster.session_manager import SessionManager
from app.config import settings
from app.copilot.analysis_trail import AnalysisTrailLedger
from app.security import AuthConfigError, is_loopback_host

APP_MAIN = Path(__file__).resolve().parents[1] / "app" / "main.py"
KEY = "mounted-test-key"
AUTH_HEADERS = {"X-API-Key": KEY}
BASE_URL = "http://localhost"
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "mount-test", "version": "1.0"},
    },
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def make_app(monkeypatch):
    monkeypatch.setattr(settings, "API_KEYS", KEY)
    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)

    def build(enabled=True, path="/mcp"):
        monkeypatch.setattr(settings, "MCP_MOUNT_ENABLED", enabled)
        monkeypatch.setattr(settings, "MCP_MOUNT_PATH", path)
        # Exercise the same module-level registration as uvicorn with a fresh router.
        return run_path(str(APP_MAIN))

    return build


@pytest.mark.anyio
async def test_rest_import_is_visible_to_mcp_and_dropped_with_aux_stores(make_app, monkeypatch, tmp_path):
    app = make_app()["app"]
    monkeypatch.setattr(MetadataDB, "_instance", MetadataDB(str(tmp_path / "catalog.db")))
    monkeypatch.chdir(tmp_path)
    manager = SessionManager()
    asgi = httpx.ASGITransport(app=app)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=asgi, base_url=BASE_URL, headers=AUTH_HEADERS) as rest:
            upload = await rest.post(
                "/api/v1/import/file",
                files={"file": ("sales.csv", b"product,amount\nLamp,17\nRug,42\n", "text/csv")},
                data={"dataset_name": "sales"},
            )
            assert upload.status_code == 200, upload.text
            imported = upload.json()
            session_id = imported["session_id"]
            try:
                def httpx_client_factory(**kwargs):
                    return httpx.AsyncClient(transport=asgi, **kwargs)

                transport = StreamableHttpTransport(
                    f"{BASE_URL}/mcp",
                    headers=AUTH_HEADERS,
                    httpx_client_factory=httpx_client_factory,
                )
                async with Client(transport) as mcp:
                    listed = await mcp.call_tool("list_session_datasets", {"session_id": session_id})
                    datasets = json.loads(listed.content[0].text)
                    assert datasets["status"] == "success"
                    dataset, = datasets["datasets"]
                    assert dataset["name"] == imported["dataset_name"] == "sales"
                    assert dataset["columns"] == imported["columns"] == ["product", "amount"]
                    assert dataset["row_count"] == imported["row_count"] == 2

                    queried = await mcp.call_tool(
                        "duckdb_sql_sandbox",
                        {
                            "session_id": session_id,
                            "sql_query": "SELECT * FROM sales ORDER BY product",
                            "endorsed_only": False,
                        },
                    )
                    query = json.loads(queried.content[0].text)
                    assert query["status"] == "success", query
                    assert query["result"]["data"] == [
                        {"product": "Lamp", "amount": 17},
                        {"product": "Rug", "amount": 42},
                    ]

                    params = {"session_id": session_id}
                    catalog = await rest.get("/api/v1/catalog/tables", params=params)
                    assert catalog.status_code == 200, catalog.text
                    assert [table["dataset_name"] for table in catalog.json()["tables"]] == ["sales"]
                    trail = await rest.get("/api/v1/trail/steps", params=params)
                    assert trail.status_code == 200, trail.text
                    assert [step["operator"] for step in trail.json()["steps"]] == ["duckdb_sql_sandbox"]

                    stores = (
                        MetaRegistry._session_instances,
                        AnalysisTrailLedger._session_instances,
                        ContextStudio._session_instances,
                    )
                    assert all(session_id in store for store in stores)
                    assert manager.drop_session(session_id)
                    assert manager.get_session(session_id) is None
                    assert all(session_id not in store for store in stores)

                    listed = await mcp.call_tool("list_session_datasets", {"session_id": session_id})
                    assert json.loads(listed.content[0].text)["status"] == "error"
            finally:
                manager.drop_session(session_id)


@pytest.mark.parametrize(
    ("mount_path", "request_path", "root_path"),
    [("/mcp", "/mcp", ""), (" internal/mcp/ ", "/gateway/internal/mcp", "/gateway")],
)
def test_mcp_auth_and_exact_route(make_app, caplog, mount_path, request_path, root_path):
    app = make_app(path=mount_path)["app"]
    wrong_key = "invalid-mcp-key-must-never-appear-in-logs"
    with TestClient(app, base_url=BASE_URL, root_path=root_path, follow_redirects=False) as client:
        missing = client.post(request_path, headers=MCP_HEADERS, json=INITIALIZE)
        assert missing.status_code == 401
        assert missing.json() == {"detail": "Missing X-API-Key header"}
        assert missing.headers["WWW-Authenticate"] == "X-API-Key"
        empty = client.post(request_path, headers={"X-API-Key": ""}, json=INITIALIZE)
        assert empty.status_code == 401
        with caplog.at_level(logging.WARNING, logger="app.security"):
            wrong = client.post(request_path, headers={"x-API-key": wrong_key}, json=INITIALIZE)
        assert wrong.status_code == 403
        assert wrong.json() == {"detail": "Invalid API key"}
        assert "Rejected MCP request with invalid X-API-Key header" in caplog.messages
        assert wrong_key not in caplog.text

        accepted = client.post(request_path, headers=MCP_HEADERS | AUTH_HEADERS, json=INITIALIZE)
        assert accepted.status_code == 200, accepted.text
        assert accepted.headers["Content-Type"].startswith("text/event-stream")
        assert accepted.headers["Mcp-Session-Id"]
        assert accepted.headers["X-Request-ID"]
        assert client.get(f"{request_path}/child").status_code == 401
        assert client.get(f"{request_path}-other").status_code == 404

        preflight = client.options(
            request_path,
            headers={
                "Origin": "http://localhost:8000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-API-Key",
            },
        )
        assert preflight.status_code == 200, preflight.text

        assert client.get(f"{root_path}/health").status_code == 200
        assert client.get("/api/v1/ontology/schema").status_code == 401
        assert client.get("/api/v1/ontology/schema", headers=AUTH_HEADERS).status_code == 200
        assert client.get(f"{root_path}/not-a-real-route").status_code == 404


def test_mount_disabled_keeps_rest_and_mcp_404(make_app):
    app = make_app(enabled=False)["app"]
    with TestClient(app, base_url=BASE_URL) as client:
        assert client.post("/mcp", headers=MCP_HEADERS | AUTH_HEADERS, json=INITIALIZE).status_code == 404
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/ontology/schema").status_code == 401
        assert client.get("/api/v1/ontology/schema", headers=AUTH_HEADERS).status_code == 200


def test_mount_uses_rest_auth_startup_policy(make_app, monkeypatch):
    app = make_app()["app"]
    monkeypatch.setattr(settings, "API_KEYS", "")
    with pytest.raises(AuthConfigError, match="No API keys configured"):
        with TestClient(app, base_url=BASE_URL):
            pass


@pytest.mark.parametrize(
    "path", ["", "/", "/api", "/api/v1/internal", "/health/", "/dashboard",
             "/static/foo", "/docs", "/mcp/{param}", "/mcp/../health", "/mcp?x=1"],
)
def test_mount_rejects_reserved_or_invalid_paths(path):
    from app.main import normalize_mcp_mount_path

    with pytest.raises(ValueError, match="MCP mount path"):
        normalize_mcp_mount_path(path)


@pytest.mark.parametrize("host", ["127.0.0.1", " LOCALHOST ", "::1", " [::1] "])
def test_loopback_hosts(host):
    assert is_loopback_host(host)


@pytest.mark.parametrize(
    ("transport", "host"),
    [("streamable-http", "0.0.0.0"), ("http", "0.0.0.0"), ("sse", "100.92.48.55")],
)
def test_standalone_mcp_refuses_network_without_keys(monkeypatch, transport, host):
    from app.mcp_server import mcp, run_mcp_server

    monkeypatch.setattr(settings, "API_KEYS", "")
    run = Mock()
    monkeypatch.setattr(mcp, "run", run)
    with pytest.raises(AuthConfigError, match="non-loopback.*without API keys"):
        run_mcp_server(transport=transport, host=host)
    run.assert_not_called()

    run_mcp_server(transport="stdio", host=host)
    run.assert_called_once_with()


@pytest.mark.parametrize(("transport", "paths"), [("streamable-http", ["/mcp"]), ("sse", ["/sse", "/messages/"])])
def test_standalone_mcp_protects_network_requests_with_keys(monkeypatch, transport, paths):
    from app.mcp_server import mcp, run_mcp_server

    monkeypatch.setattr(settings, "API_KEYS", KEY)
    monkeypatch.setattr(settings, "MCP_HOST", "0.0.0.0")
    monkeypatch.setattr(settings, "MCP_PATH", "/mcp")
    run = Mock()
    monkeypatch.setattr(mcp, "run", run)
    run_mcp_server(transport=transport)
    run.assert_called_once()
    options = run.call_args.kwargs
    assert options["host"] == "0.0.0.0"

    mcp_app = mcp.http_app(
        transport=options["transport"], path=options.get("path"), middleware=options["middleware"]
    )
    with TestClient(mcp_app, base_url=BASE_URL) as client:
        for path in paths:
            assert client.get(path).status_code == 401
        if transport == "streamable-http":
            accepted = client.post("/mcp", headers=MCP_HEADERS | AUTH_HEADERS, json=INITIALIZE)
            assert accepted.status_code == 200, accepted.text


def test_mount_preserves_data_agent_log_handler(make_app):
    module = make_app(enabled=False)
    root = logging.getLogger()
    handlers = [handler for handler in root.handlers if getattr(handler, "_data_agent_handler", False)]
    assert len(handlers) == 1
    module["mount_mcp_on_app"](module["app"])
    assert [handler for handler in root.handlers if getattr(handler, "_data_agent_handler", False)] == handlers
