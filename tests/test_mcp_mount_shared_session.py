import json
import logging
import time
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from app.catalog.context_studio import ContextStudio, get_context_studio
from app.catalog.meta_registry import MetaRegistry
from app.catalog.metadata_db import MetadataDB
from app.cluster.session_manager import SessionManager
from app.config import settings
from app.copilot.analysis_trail import AnalysisTrailLedger, get_trail_ledger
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


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "127.0.0.2", " LOCALHOST ", "::1", " [::1] ", "0:0:0:0:0:0:0:1"],
)
def test_loopback_hosts(host):
    assert is_loopback_host(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "100.92.48.55", "example.com", ""])
def test_non_loopback_hosts(host):
    assert not is_loopback_host(host)


@pytest.mark.parametrize("host", ["127.0.0.2", "0:0:0:0:0:0:0:1", "[::1]", "localhost"])
def test_standalone_loopback_without_keys_allowed(monkeypatch, host):
    from app.mcp_server import mcp, run_mcp_server

    monkeypatch.setattr(settings, "API_KEYS", "")
    run = Mock()
    monkeypatch.setattr(mcp, "run", run)
    run_mcp_server(transport="streamable-http", host=host)
    run.assert_called_once()


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "100.92.48.55"])
def test_standalone_non_loopback_without_keys_refused(monkeypatch, host):
    from app.mcp_server import mcp, run_mcp_server

    monkeypatch.setattr(settings, "API_KEYS", "")
    monkeypatch.setattr(mcp, "run", Mock())
    with pytest.raises(AuthConfigError):
        run_mcp_server(transport="streamable-http", host=host)


@pytest.mark.parametrize("path", ["/mcp%0A", "/mcp/%0A", "/mcp%0D", "/mcp%00", "/mcp/"])
def test_mcp_encoded_path_variants_never_bypass_auth(make_app, path):
    app = make_app()["app"]
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as client:
        for headers in ({}, {"X-API-Key": "wrong-key"}):
            for method in ("post", "get"):
                resp = getattr(client, method)(path, headers=MCP_HEADERS | headers)
                assert resp.status_code in {401, 403, 404, 405, 307}, (path, resp.status_code)
                assert "Mcp-Session-Id" not in resp.headers
        resp = client.post("/mcp%0A", headers=MCP_HEADERS, json=INITIALIZE)
        assert resp.status_code in {401, 403}, resp.status_code


def test_interior_space_is_not_mcp_and_trailing_newline_stays_unauthorized(make_app):
    """`/m%20cp` is not the mount. `/mcp%0A` still cannot skip the key check."""
    app = make_app()["app"]
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as client:
        spaced = client.post("/m%20cp", headers=MCP_HEADERS, json=INITIALIZE)
        assert spaced.status_code == 404, spaced.text
        newline = client.post("/mcp%0A", headers=MCP_HEADERS, json=INITIALIZE)
        assert newline.status_code == 401, newline.text
        assert newline.json() == {"detail": "Missing X-API-Key header"}
        plain = client.post("/mcp", headers=MCP_HEADERS, json=INITIALIZE)
        assert plain.status_code == 401, plain.text


def test_is_protected_ignores_interior_whitespace_only():
    from app.security import APIKeyPrefixMiddleware

    guard = APIKeyPrefixMiddleware(lambda *_args: None, path_prefix="/mcp")
    assert guard._is_protected("/mcp")
    assert guard._is_protected("/mcp/")
    assert guard._is_protected("/mcp/child")
    assert guard._is_protected("/mcp\n")
    assert guard._is_protected("/mcp\r\n")
    assert guard._is_protected("/mcp\x00")
    assert guard._is_protected("/mcp/\n")
    assert not guard._is_protected("/m cp")
    assert not guard._is_protected("/m\tcp")
    assert not guard._is_protected("/mcp-other")
    inner = APIKeyPrefixMiddleware(lambda *_args: None, path_prefix="/", require_keys=True)
    assert inner.prefix == "" and inner.require_keys
    assert inner._is_protected("/m cp")
    assert inner._is_protected("/mcp\n")


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/mcp\n", "/mcp\r", "/mcp/", "/mcp/\n", "/mcp"])
async def test_direct_asgi_paths_require_key(make_app, path):
    app = make_app()["app"]
    for headers in ([], [(b"x-api-key", b"wrong")]):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http", "method": "POST", "path": path, "raw_path": path.encode(),
            "root_path": "", "query_string": b"", "scheme": "http", "http_version": "1.1",
            "server": ("localhost", 80), "client": ("127.0.0.1", 1),
            "headers": [(b"host", b"localhost"), (b"accept", b"application/json, text/event-stream"),
                        (b"content-type", b"application/json")] + headers,
        }
        await app(scope, receive, send)
        status = sent[0]["status"]
        assert status in {401, 403, 404, 405, 307}, (path, status)


def test_mounted_endpoint_itself_is_guarded(make_app):
    """Bypass the outer middleware: the route endpoint must still authenticate."""
    app = make_app()["app"]
    route = next(r for r in app.router.routes if getattr(r, "name", "") == "mcp")
    from app.security import APIKeyPrefixMiddleware

    assert isinstance(route.endpoint, APIKeyPrefixMiddleware)
    assert route.endpoint.require_keys and route.endpoint.prefix == ""


def test_mount_without_keys_refuses_even_when_auth_not_required(make_app, monkeypatch):
    app = make_app()["app"]
    monkeypatch.setattr(settings, "API_KEYS", "")
    monkeypatch.setattr(settings, "REQUIRE_AUTH", False)
    with pytest.raises(AuthConfigError, match="No API keys configured"):
        with TestClient(app, base_url=BASE_URL):
            pass
    # Even without lifespan the mounted app never forwards unauthenticated.
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    for path in ("/mcp", "/mcp%0A"):
        resp = client.post(path, headers=MCP_HEADERS, json=INITIALIZE)
        assert resp.status_code in {401, 403, 404, 503}
        assert "Mcp-Session-Id" not in resp.headers


def test_drop_session_cleans_all_aux_stores_with_padded_id(monkeypatch, tmp_path):
    from app.catalog.lineage_tracker import _lineage_session_instances
    from app.catalog.semantic_store import SemanticMetricStore
    from app.ontology.ontology_engine import OntologyEngine, get_ontology_engine
    from app.transform.pipeline_dag import PipelineDAG
    from app.cluster.session_manager import _evict_session_aux_stores

    padded = "  shared-sess  "
    stores = [
        MetaRegistry._session_instances, AnalysisTrailLedger._session_instances,
        ContextStudio._session_instances, _lineage_session_instances,
        SemanticMetricStore._session_instances, PipelineDAG._session_instances,
        OntologyEngine._session_instances,
    ]
    engine = get_ontology_engine(padded)
    assert engine.session_id == "shared-sess"
    for store in stores[:-1]:
        store[padded] = object()
    assert "shared-sess" in OntologyEngine._session_instances
    _evict_session_aux_stores(padded)
    for store in stores:
        assert padded not in store and padded.strip() not in store


def _fill_exact_aux(sid: str, token: str) -> dict:
    from app.catalog.lineage_tracker import get_lineage_tracker
    from app.catalog.meta_registry import TableAsset, get_meta_registry
    from app.catalog.semantic_store import get_semantic_store
    from app.transform.pipeline_dag import DAGModel, get_pipeline_engine

    catalog = get_meta_registry(sid)
    catalog.register_table(TableAsset(dataset_name=token, description=token))
    trail = get_trail_ledger(sid)
    trail.record_step(operator=token, summary=token)
    dag = get_pipeline_engine(sid)
    dag.register_model(DAGModel(name=token, sql=f"SELECT 1 AS {token}"))
    lineage = get_lineage_tracker(sid)
    lineage.record_dependency(f"src_{token}", token)
    context = get_context_studio(sid)
    semantic = get_semantic_store(sid)
    return {
        "catalog": catalog,
        "trail": trail,
        "dag": dag,
        "lineage": lineage,
        "context": context,
        "semantic": semantic,
    }


def _assert_exact_intact(sid: str, token: str, filled: dict) -> None:
    from app.catalog.lineage_tracker import _lineage_session_instances
    from app.catalog.semantic_store import SemanticMetricStore
    from app.transform.pipeline_dag import PipelineDAG

    assert MetaRegistry._session_instances[sid] is filled["catalog"]
    table = filled["catalog"].get_table(token)
    assert table is not None and table.description == token
    assert AnalysisTrailLedger._session_instances[sid] is filled["trail"]
    assert [step.operator for step in filled["trail"].list_steps()] == [token]
    assert PipelineDAG._session_instances[sid] is filled["dag"]
    assert any(model.name == token and model.sql == f"SELECT 1 AS {token}" for model in filled["dag"].list_models())
    assert _lineage_session_instances[sid] is filled["lineage"]
    assert {"source": f"src_{token}", "target": token} in filled["lineage"].get_lineage_graph()["edges"]
    assert ContextStudio._session_instances[sid] is filled["context"]
    assert SemanticMetricStore._session_instances[sid] is filled["semantic"]


def _assert_exact_gone(sid: str) -> None:
    from app.catalog.lineage_tracker import _lineage_session_instances
    from app.catalog.semantic_store import SemanticMetricStore
    from app.transform.pipeline_dag import PipelineDAG

    for mapping in (
        MetaRegistry._session_instances,
        AnalysisTrailLedger._session_instances,
        ContextStudio._session_instances,
        _lineage_session_instances,
        SemanticMetricStore._session_instances,
        PipelineDAG._session_instances,
    ):
        assert sid not in mapping


def _register_kept_ontology(sid: str, name: str):
    from app.ontology.object_type import ObjectType
    from app.ontology.ontology_engine import get_ontology_engine

    engine = get_ontology_engine(sid)
    engine.register_object_type(
        ObjectType(name=name, primary_key="id", backed_by_table="orders", description=name)
    )
    return engine


@pytest.mark.parametrize("victim,survivor", [(" sales ", "sales"), ("sales", " sales ")])
def test_sibling_session_aux_state_survives_close_of_the_other(victim, survivor):
    from app.ontology.ontology_engine import OntologyEngine, get_ontology_engine

    manager = SessionManager()
    global_engine = OntologyEngine._session_instances.get("_global")
    try:
        manager.get_or_create_session(victim)
        manager.get_or_create_session(survivor)
        _fill_exact_aux(victim, "keep_victim")
        survivor_state = _fill_exact_aux(survivor, "keep_survivor")
        engine = _register_kept_ontology(survivor, "KeepSharedSale")
        assert get_ontology_engine(victim) is engine
        assert engine.session_id == "sales"

        assert manager.drop_session(victim) is True
        _assert_exact_gone(victim)
        _assert_exact_intact(survivor, "keep_survivor", survivor_state)
        assert OntologyEngine._session_instances.get("sales") is engine
        kept = engine.get_object_type("KeepSharedSale")
        assert kept is not None and kept.description == "KeepSharedSale"
        assert OntologyEngine._session_instances.get("_global") is global_engine

        assert manager.drop_session(survivor) is True
        _assert_exact_gone(victim)
        _assert_exact_gone(survivor)
        assert "sales" not in OntologyEngine._session_instances
        assert victim not in OntologyEngine._session_instances
        assert OntologyEngine._session_instances.get("_global") is global_engine
    finally:
        manager.drop_session(victim)
        manager.drop_session(survivor)


def test_ttl_recovers_padded_session_without_touching_live_sibling():
    from app.ontology.ontology_engine import OntologyEngine, get_ontology_engine

    manager = SessionManager()
    exact = "sales"
    padded = " sales "
    global_engine = OntologyEngine._session_instances.get("_global")
    try:
        exact_ctx = manager.get_or_create_session(exact)
        padded_ctx = manager.get_or_create_session(padded)
        exact_state = _fill_exact_aux(exact, "ttl_exact")
        _fill_exact_aux(padded, "ttl_padded")
        engine = _register_kept_ontology(exact, "KeepTtlSale")
        assert get_ontology_engine(padded) is engine

        padded_ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
        manager._cleanup_expired_sessions()

        assert manager.get_session(padded) is None
        _assert_exact_gone(padded)
        _assert_exact_intact(exact, "ttl_exact", exact_state)
        assert OntologyEngine._session_instances.get("sales") is engine
        assert engine.get_object_type("KeepTtlSale") is not None
        assert manager.get_session(exact) is exact_ctx

        exact_ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
        manager._cleanup_expired_sessions()
        assert manager.get_session(exact) is None
        _assert_exact_gone(exact)
        _assert_exact_gone(padded)
        assert "sales" not in OntologyEngine._session_instances
        assert OntologyEngine._session_instances.get("_global") is global_engine
    finally:
        manager.drop_session(exact)
        manager.drop_session(padded)


def test_ttl_clears_ontology_when_both_stripped_siblings_expire():
    from app.ontology.ontology_engine import OntologyEngine

    manager = SessionManager()
    exact = "batch-sales"
    padded = " batch-sales "
    try:
        exact_ctx = manager.get_or_create_session(exact)
        padded_ctx = manager.get_or_create_session(padded)
        _fill_exact_aux(exact, "batch_exact")
        _fill_exact_aux(padded, "batch_padded")
        engine = _register_kept_ontology(exact, "KeepBatchSale")
        assert OntologyEngine._session_instances["batch-sales"] is engine
        expired_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
        exact_ctx.last_accessed_at = expired_at
        padded_ctx.last_accessed_at = expired_at
        manager._cleanup_expired_sessions()
        assert manager.get_session(exact) is None
        assert manager.get_session(padded) is None
        _assert_exact_gone(exact)
        _assert_exact_gone(padded)
        assert "batch-sales" not in OntologyEngine._session_instances
    finally:
        manager.drop_session(exact)
        manager.drop_session(padded)


def test_padded_only_session_drop_clears_its_ontology_engine():
    from app.ontology.ontology_engine import OntologyEngine

    manager = SessionManager()
    sid = "  padded-only  "
    global_engine = OntologyEngine._session_instances.get("_global")
    try:
        assert manager.get_or_create_session(sid).session_id == sid
        _fill_exact_aux(sid, "padded_only")
        engine = _register_kept_ontology(sid, "PaddedOnlySale")
        assert engine.session_id == "padded-only"
        assert OntologyEngine._session_instances["padded-only"] is engine
        assert manager.drop_session(sid) is True
        _assert_exact_gone(sid)
        assert sid not in OntologyEngine._session_instances
        assert "padded-only" not in OntologyEngine._session_instances
        assert OntologyEngine._session_instances.get("_global") is global_engine
    finally:
        manager.drop_session(sid)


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


def _pause_close(ctx, entered, release):
    original = ctx.close

    def paused_close():
        entered.set()
        assert release.wait(timeout=10)
        original()

    ctx.close = paused_close


@pytest.mark.parametrize("path", ["drop", "ttl"])
@pytest.mark.parametrize("victim,successor", [(" sales ", "sales"), ("sales", "sales")])
def test_aux_state_created_during_paused_close_is_not_evicted(path, victim, successor):
    import threading

    from app.ontology.ontology_engine import OntologyEngine

    manager = SessionManager()
    global_engine = OntologyEngine._session_instances.get("_global")
    entered, release = threading.Event(), threading.Event()
    errors = []
    try:
        victim_ctx = manager.get_or_create_session(victim)
        _fill_exact_aux(victim, "old_victim")
        _register_kept_ontology(victim, "OldSale")
        _pause_close(victim_ctx, entered, release)

        def reclaim():
            try:
                if path == "drop":
                    assert manager.drop_session(victim) is True
                else:
                    victim_ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
                    manager._cleanup_expired_sessions()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        worker = threading.Thread(target=reclaim)
        worker.start()
        assert entered.wait(timeout=10), "close() was never reached"
        try:
            # Reclaimer is parked inside close(); the manager lock must be free.
            new_ctx = manager.get_or_create_session(successor)
            assert new_ctx is not victim_ctx
            state = _fill_exact_aux(successor, "new_live")
            engine = _register_kept_ontology(successor, "NewLiveSale")
        finally:
            release.set()
            worker.join(timeout=10)
        assert not worker.is_alive() and not errors

        assert manager.get_session(successor) is new_ctx
        if victim == successor:
            # Same id re-created: aux stores are keyed by id, so the live session
            # keeps the shared entries intact (nothing of the successor is lost).
            assert MetaRegistry._session_instances[successor] is state["catalog"]
            assert state["catalog"].get_table("new_live") is not None
            assert "new_live" in [s.operator for s in state["trail"].list_steps()]
            assert AnalysisTrailLedger._session_instances[successor] is state["trail"]
        else:
            _assert_exact_intact(successor, "new_live", state)
        assert OntologyEngine._session_instances.get("sales") is engine
        live = engine.get_object_type("NewLiveSale")
        assert live is not None and live.description == "NewLiveSale"
        assert OntologyEngine._session_instances.get("_global") is global_engine
        if victim != successor:
            _assert_exact_gone(victim)
    finally:
        release.set()
        manager.drop_session(victim)
        manager.drop_session(successor)


@pytest.mark.parametrize("path", ["drop", "ttl"])
@pytest.mark.parametrize("victim,successor", [(" sales ", "sales"), ("sales", "sales")])
def test_reclaim_waiting_on_ontology_lock_does_not_block_other_sessions(path, victim, successor):
    import threading

    from app.catalog.lineage_tracker import _lineage_session_instances
    from app.catalog.semantic_store import SemanticMetricStore
    from app.ontology.ontology_engine import OntologyEngine
    from app.transform.pipeline_dag import PipelineDAG

    manager = SessionManager()
    other_c, other_d = "unrelated-c", "unrelated-d"
    global_engine = OntologyEngine._session_instances.get("_global")
    holding, release_lock = threading.Event(), threading.Event()
    errors = []
    holder = worker = recreator = None
    try:
        victim_ctx = manager.get_or_create_session(victim)
        ctx_c = manager.get_or_create_session(other_c)
        _fill_exact_aux(victim, "old_victim")
        engine = _register_kept_ontology(victim, "OldSale")

        def hold_ontology_lock():  # simulates another session's slow ontology query
            with OntologyEngine._lock:
                holding.set()
                release_lock.wait(timeout=10)

        holder = threading.Thread(target=hold_ontology_lock)
        holder.start()
        assert holding.wait(timeout=10)

        def reclaim():
            try:
                if path == "drop":
                    assert manager.drop_session(victim) is True
                else:
                    victim_ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
                    manager._cleanup_expired_sessions()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        worker = threading.Thread(target=reclaim)
        worker.start()

        def exact_stores():
            return (
                MetaRegistry._session_instances, AnalysisTrailLedger._session_instances,
                ContextStudio._session_instances, _lineage_session_instances,
                SemanticMetricStore._session_instances, PipelineDAG._session_instances,
            )

        # Reclaimer finished exact-key cleanup and is now parked on OntologyEngine._lock.
        deadline = time.time() + 10
        while time.time() < deadline and any(victim in m for m in exact_stores()):
            time.sleep(0.01)
        assert not any(victim in m for m in exact_stores())
        time.sleep(0.1)
        assert worker.is_alive(), "reclaimer should be waiting on OntologyEngine._lock"

        results = {}

        def probe():
            try:
                t0 = time.perf_counter()
                results["c"] = manager.get_session(other_c)
                results["d"] = manager.get_or_create_session(other_d)
                results["elapsed"] = time.perf_counter() - t0
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def recreate():
            try:
                results["successor"] = manager.get_or_create_session(successor)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        prober = threading.Thread(target=probe)
        prober.start()
        prober.join(timeout=1)
        assert not prober.is_alive(), "SessionManager blocked behind aux-store lock"
        assert not errors
        assert results["c"] is ctx_c
        assert results["d"].session_id == other_d
        assert results["elapsed"] < 1
        assert worker.is_alive()

        # Same-stripped recreate must purge the stale ontology BEFORE it is published,
        # so it waits for OntologyEngine._lock; unrelated sessions above never did.
        recreator = threading.Thread(target=recreate)
        recreator.start()
        recreator.join(timeout=0.3)
        assert recreator.is_alive() and "successor" not in results
        assert manager.get_session(other_c) is ctx_c

        release_lock.set()
        holder.join(timeout=10)
        worker.join(timeout=10)
        recreator.join(timeout=10)
        assert not worker.is_alive() and not recreator.is_alive() and not errors

        new_ctx = results["successor"]
        assert new_ctx is not victim_ctx
        state = _fill_exact_aux(successor, "new_live")
        assert manager.get_session(successor) is new_ctx
        _assert_exact_intact(successor, "new_live", state)
        new_engine = _register_kept_ontology(successor, "NewLive")
        assert new_engine is not engine
        assert new_engine.get_object_type("OldSale") is None
        assert OntologyEngine._session_instances.get("sales") is new_engine
        assert OntologyEngine._session_instances.get("_global") is global_engine
        if victim != successor:
            _assert_exact_gone(victim)
    finally:
        release_lock.set()
        for t in (holder, worker, recreator):
            if t is not None:
                t.join(timeout=10)
        for sid in (victim, successor, other_c, other_d):
            manager.drop_session(sid)


class _PopSpyDict(dict):
    """dict that records whether SessionManager._lock is held at pop() time."""

    def __init__(self, data, manager, log):
        super().__init__(data)
        self._manager, self._log = manager, log

    def pop(self, key, *args):
        self._log.append((key, self._manager._lock.locked()))
        return super().pop(key, *args)


@pytest.mark.parametrize("path", ["drop", "ttl"])
@pytest.mark.parametrize("sid", ["sales", " sales "])
def test_aux_pop_runs_inside_manager_lock_critical_section(monkeypatch, path, sid):
    from app.catalog.semantic_store import SemanticMetricStore
    from app.ontology.ontology_engine import OntologyEngine
    from app.transform.pipeline_dag import PipelineDAG
    import app.catalog.lineage_tracker as lineage_mod

    manager = SessionManager()
    log = []
    targets = [
        (MetaRegistry, "_session_instances"), (AnalysisTrailLedger, "_session_instances"),
        (ContextStudio, "_session_instances"), (lineage_mod, "_lineage_session_instances"),
        (SemanticMetricStore, "_session_instances"), (PipelineDAG, "_session_instances"),
        (OntologyEngine, "_session_instances"),
    ]
    exact_targets, stripped_target = targets[:-1], targets[-1]
    live_sales = None
    live_state = None
    try:
        if sid != "sales":
            # Independent live sibling whose ORIGINAL Catalog must survive teardown.
            live_sales = manager.get_or_create_session("sales")
            live_state = _fill_exact_aux("sales", "live_sales")
        ctx = manager.get_or_create_session(sid)
        for owner, attr in targets:
            monkeypatch.setattr(owner, attr, _PopSpyDict(getattr(owner, attr), manager, log))
        # Written AFTER the swap: lands in the spy copies, never in the real singletons.
        if sid != "sales":
            spy_state = _fill_exact_aux(sid, "spy")
            assert spy_state["catalog"] is not live_state["catalog"]
        else:
            _fill_exact_aux(sid, "spy")
        _register_kept_ontology(sid, "Spied")
        if path == "drop":
            assert manager.drop_session(sid) is True
        else:
            ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
            manager._cleanup_expired_sessions()
        # 6 exact stores popped once; OntologyEngine too unless a live sibling shares it.
        assert len(log) == (7 if live_sales is None else 6), log
        assert all(locked for _, locked in log), log
    finally:
        monkeypatch.undo()
        manager.drop_session(sid)
        if live_sales is not None:
            # Real singletons were never polluted: sid is absent, live 'sales' intact.
            for owner, attr in exact_targets:
                assert sid not in getattr(owner, attr), (owner, attr)
            assert MetaRegistry._session_instances["sales"] is live_state["catalog"]
            assert live_state["catalog"].get_table("live_sales") is not None
            _assert_exact_intact("sales", "live_sales", live_state)
            manager.drop_session("sales")
        for owner, attr in targets:
            assert sid not in getattr(owner, attr), (owner, attr)
        manager.drop_session("sales")


def _rebuild_race(manager, path, sid, victim_ctx, release):
    """Run reclaim of ``sid`` in a thread parked inside close()."""
    import threading

    entered, errors = threading.Event(), []
    original = victim_ctx.close

    def paused_close():
        entered.set()
        assert release.wait(timeout=10)
        original()

    victim_ctx.close = paused_close

    def reclaim():
        try:
            if path == "drop":
                assert manager.drop_session(sid) is True
            else:
                victim_ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
                manager._cleanup_expired_sessions()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    worker = threading.Thread(target=reclaim)
    worker.start()
    assert entered.wait(timeout=10), "close() was never reached"
    return worker, errors


@pytest.mark.parametrize("path", ["drop", "ttl"])
@pytest.mark.parametrize("old_sid,new_sid", [("sales", "sales"), (" sales ", "sales"), ("sales", " sales ")])
def test_recreate_during_paused_close_does_not_inherit_old_aux_state(path, old_sid, new_sid):
    import threading

    from app.catalog.meta_registry import get_meta_registry
    from app.ontology.ontology_engine import OntologyEngine, get_ontology_engine

    manager = SessionManager()
    release = threading.Event()
    worker = None
    try:
        old_ctx = manager.get_or_create_session(old_sid)
        _fill_exact_aux(old_sid, "old_data")
        old_engine = _register_kept_ontology(old_sid, "OldOnto")
        worker, errors = _rebuild_race(manager, path, old_sid, old_ctx, release)

        new_ctx = manager.get_or_create_session(new_sid)
        assert new_ctx is not old_ctx
        # Fresh session sees none of the old incarnation's state.
        catalog = get_meta_registry(new_sid)
        assert catalog.get_table("old_data") is None
        assert get_trail_ledger(new_sid).list_steps() == []
        engine = get_ontology_engine(new_sid)
        assert engine is not old_engine
        assert engine.get_object_type("OldOnto") is None
        state = _fill_exact_aux(new_sid, "new_data")
        new_engine = _register_kept_ontology(new_sid, "NewOnto")

        release.set()
        worker.join(timeout=10)
        assert not worker.is_alive() and not errors

        # Late reclaim of the old incarnation must not touch the new one.
        assert manager.get_session(new_sid) is new_ctx
        _assert_exact_intact(new_sid, "new_data", state)
        assert OntologyEngine._session_instances.get("sales") is new_engine
        kept = new_engine.get_object_type("NewOnto")
        assert kept is not None and kept.description == "NewOnto"
        assert state["catalog"].get_table("new_data") is not None
        assert old_sid != new_sid or state["catalog"].get_table("old_data") is None
    finally:
        release.set()
        if worker is not None:
            worker.join(timeout=10)
        manager.drop_session(old_sid)
        manager.drop_session(new_sid)


@pytest.mark.parametrize("path", ["drop", "ttl"])
def test_aux_objects_are_finalized_outside_both_locks(path):
    import gc
    import weakref

    from app.catalog.lineage_tracker import _lineage_session_instances
    from app.catalog.semantic_store import SemanticMetricStore
    from app.ontology.ontology_engine import OntologyEngine
    from app.transform.pipeline_dag import PipelineDAG

    sid = " fin-sales "
    manager = SessionManager()
    stores = [
        (MetaRegistry._lock, MetaRegistry._session_instances, sid),
        (AnalysisTrailLedger._lock, AnalysisTrailLedger._session_instances, sid),
        (ContextStudio._lock, ContextStudio._session_instances, sid),
        (SemanticMetricStore._lock, SemanticMetricStore._session_instances, sid),
        (PipelineDAG._lock, PipelineDAG._session_instances, sid),
        (OntologyEngine._lock, OntologyEngine._session_instances, sid.strip()),
    ]
    from app.catalog.lineage_tracker import LineageTracker
    stores.append((LineageTracker._lock, _lineage_session_instances, sid))

    class _Probe:
        pass

    observed = []

    def held(lk):
        # RLock has no locked(); _is_owned() answers "held by this thread".
        return lk._is_owned() if hasattr(lk, "_is_owned") else lk.locked()

    try:
        ctx = manager.get_or_create_session(sid)
        for aux_lock, mapping, key in stores:
            obj = _Probe()
            mapping[key] = obj
            weakref.finalize(
                obj, lambda lk=aux_lock: observed.append((held(manager._lock), held(lk)))
            )
            del obj
        if path == "drop":
            assert manager.drop_session(sid) is True
        else:
            ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
            manager._cleanup_expired_sessions()
        gc.collect()
        assert len(observed) == len(stores), observed
        assert all(mgr_locked is False and aux_locked is False for mgr_locked, aux_locked in observed), observed
    finally:
        manager.drop_session(sid)
        for _, mapping, key in stores:
            mapping.pop(key, None)


def test_stripped_counts_track_padded_siblings_exactly():
    manager = SessionManager()
    counts = manager._stripped_counts
    assert "sales" not in counts
    try:
        manager.get_or_create_session("sales")
        manager.get_or_create_session("sales")  # re-get must not double count
        assert counts["sales"] == 1
        manager.get_or_create_session(" sales ")
        assert counts["sales"] == 2
        assert manager.drop_session("sales") is True
        assert counts["sales"] == 1
        assert manager.drop_session("sales") is False
        assert counts["sales"] == 1
        assert manager.drop_session(" sales ") is True
        assert "sales" not in counts
        # TTL path
        a = manager.get_or_create_session("sales")
        b = manager.get_or_create_session(" sales ")
        assert counts["sales"] == 2
        for ctx in (a, b):
            ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 30)
        manager._cleanup_expired_sessions()
        assert "sales" not in counts
    finally:
        manager.drop_session("sales")
        manager.drop_session(" sales ")
    assert "sales" not in counts


@pytest.fixture
def slow_session_init(monkeypatch):
    """Make SessionContext.__init__ pause for ids starting with 'slow'."""
    import threading

    from app.cluster import session_manager as sm

    original = sm.SessionContext.__init__
    state = {"entered": 0, "cv": threading.Condition(), "release": threading.Event(), "closed": []}

    def slow_init(self, session_id):
        if session_id.startswith("slow"):
            with state["cv"]:
                state["entered"] += 1
                state["cv"].notify_all()
            assert state["release"].wait(timeout=10)
        original(self, session_id)

    original_close = sm.SessionContext.close

    def spy_close(self):
        state["closed"].append(self)
        original_close(self)

    monkeypatch.setattr(sm.SessionContext, "__init__", slow_init)
    monkeypatch.setattr(sm.SessionContext, "close", spy_close)
    yield state
    state["release"].set()


def test_slow_session_init_does_not_block_unrelated_sessions(slow_session_init):
    import threading

    state = slow_session_init
    manager = SessionManager()
    other = manager.get_or_create_session("unrelated-fast")
    results, errors = {}, []

    def create():
        try:
            results["slow"] = manager.get_or_create_session("slow-one")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    worker = threading.Thread(target=create)
    try:
        worker.start()
        with state["cv"]:
            assert state["cv"].wait_for(lambda: state["entered"] >= 1, timeout=10)
        probe = {}

        def probe_fn():
            probe["get"] = manager.get_session("unrelated-fast")
            probe["create"] = manager.get_or_create_session("unrelated-fast")
            probe["list"] = manager.list_sessions()

        prober = threading.Thread(target=probe_fn)
        prober.start()
        prober.join(timeout=2)
        assert not prober.is_alive(), "SessionManager._lock held during SessionContext init"
        assert probe["get"] is other and probe["create"] is other
        assert not manager._lock.locked()
        assert worker.is_alive()
    finally:
        state["release"].set()
        worker.join(timeout=10)
    assert not errors and results["slow"].session_id == "slow-one"
    assert manager.get_session("slow-one") is results["slow"]
    manager.drop_session("slow-one")
    manager.drop_session("unrelated-fast")


def test_concurrent_create_same_sid_keeps_single_instance_and_closes_loser(slow_session_init):
    import threading

    state = slow_session_init
    manager = SessionManager()
    results, errors = [], []

    def create():
        try:
            results.append(manager.get_or_create_session("slow-dup"))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=create) for _ in range(2)]
    try:
        for t in threads:
            t.start()
        with state["cv"]:
            assert state["cv"].wait_for(lambda: state["entered"] >= 2, timeout=10)
        state["release"].set()
        for t in threads:
            t.join(timeout=10)
        assert not errors and len(results) == 2
        assert results[0] is results[1]
        winner = manager.get_session("slow-dup")
        assert winner is results[0]
        assert len(state["closed"]) == 1 and state["closed"][0] is not winner
    finally:
        state["release"].set()
        manager.drop_session("slow-dup")
