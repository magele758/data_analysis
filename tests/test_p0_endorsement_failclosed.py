"""Fail-closed endorsement gates: draft metrics, a dead registry, MCP defaults, and DAG scans."""
import json

import pytest
from fastapi.testclient import TestClient

from app.catalog.semantic_store import MetricDefinition, SemanticMetricStore
from app.cluster.session_manager import SessionManager
from app.config import settings
from app.main import app
from app.mcp_server import compare_metric_tool, duckdb_sql_sandbox
from app.operators.analytical_tools import compare_metric
from app.schemas.requests import MetricCompareRequest, SQLSandboxRequest
from app.transform.pipeline_dag import DAGModel, PipelineDAG


@pytest.fixture
def draft_table():
    session = SessionManager().get_or_create_session()
    conn = session.get_duckdb_conn()
    conn.execute("CREATE TABLE t(dt VARCHAR, n DOUBLE)")
    conn.execute("INSERT INTO t VALUES ('2024-01-15', 10), ('2024-02-15', 20)")
    # CREATE TABLE alone is invisible to the endorsement scan. Cataloging leaves it draft.
    session.sync_materialized_table("t")
    try:
        yield session
    finally:
        SessionManager().drop_session(session.session_id)


def _compare_request(session, **extra):
    payload = {
        "session_id": session.session_id,
        "dataset_name": "t",
        "metric": {"kind": "sum", "column": "n"},
        "time": {
            "column": "dt",
            "base_start": "2024-01-01",
            "base_end": "2024-02-01",
            "current_start": "2024-02-01",
            "current_end": "2024-03-01",
            "complete_until": "2024-03-01",
        },
    }
    payload.update(extra)
    return MetricCompareRequest(**payload)


def test_draft_metric_is_unanswerable_until_endorsed():
    store = SemanticMetricStore(persistent=False)
    store.register_metric(MetricDefinition(name="revenue", table_name="orders", formula="SUM(sales)"))

    draft = store.check_answerable("revenue")
    assert draft["status"] == "UNANSWERABLE"
    assert draft["metric_id"] == "revenue"
    assert draft["sql"] == ""
    assert draft["reason"]

    store.endorse_metric("revenue", status="endorsed")
    answerable = store.check_answerable("revenue")
    assert answerable["status"] == "ANSWERABLE"
    assert answerable["metric_id"] == "revenue"
    assert answerable["sql"]
    assert "revenue" in answerable["sql"] or "SUM(sales)" in answerable["sql"]

    missing = store.check_answerable("no_such_metric")
    assert missing["status"] == "UNANSWERABLE"
    assert missing["metric_id"] == "no_such_metric"
    assert missing["sql"] == ""
    assert missing["reason"]


def test_compare_metric_refuses_when_registry_is_down(draft_table, monkeypatch):
    def registry_down(*_args, **_kwargs):
        raise RuntimeError("registry down")

    monkeypatch.setattr("app.catalog.meta_registry.get_meta_registry", registry_down)
    with pytest.raises(ValueError, match="refusing|fail-closed|registry"):
        compare_metric(_compare_request(draft_table))


def test_mcp_sql_defaults_endorsed_only_and_rest_stays_open(draft_table):
    blocked = json.loads(duckdb_sql_sandbox(draft_table.session_id, "SELECT SUM(n) AS s FROM t"))
    assert blocked["status"] == "error"
    assert "endorsed" in blocked["message"].lower()

    opened = json.loads(
        duckdb_sql_sandbox(
            draft_table.session_id,
            "SELECT SUM(n) AS s FROM t",
            endorsed_only=False,
        )
    )
    assert opened["status"] == "success"
    assert opened["result"]["data"][0]["s"] == 30

    old_keys = settings.API_KEYS
    settings.API_KEYS = "test-api-key"
    try:
        client = TestClient(app, headers={"X-API-Key": "test-api-key"})
        payload = SQLSandboxRequest(
            session_id=draft_table.session_id,
            sql_query="SELECT SUM(n) AS s FROM t",
        ).model_dump(exclude={"endorsed_only"})
        assert "endorsed_only" not in payload
        response = client.post("/api/v1/tools/sql", json=payload)
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "success"
        assert body["data_preview"][0]["s"] == 30
    finally:
        settings.API_KEYS = old_keys


def test_mcp_compare_metric_defaults_endorsed_only(draft_table):
    with pytest.raises(ValueError, match="endorsed"):
        compare_metric_tool(_compare_request(draft_table))

    opened = compare_metric_tool(_compare_request(draft_table, endorsed_only=False))
    assert opened["result"]["comparison"]["base_value"] == 10
    assert opened["result"]["comparison"]["current_value"] == 20


def test_dag_registration_rejects_read_parquet():
    dag = PipelineDAG(session_id="p0_ext_fn", persistent=False)
    with pytest.raises(ValueError, match="read_parquet"):
        dag.register_model(DAGModel(
            name="bad_scan",
            sql="SELECT * FROM read_parquet('s3://bucket/a.parquet')",
            materialization="table",
        ))
    registered = dag.register_model(DAGModel(
        name="ok_const",
        sql="SELECT 1 AS id",
        materialization="table",
    ))
    assert registered.name == "ok_const"
    assert registered.sql == "SELECT 1 AS id"
    assert [model.name for model in dag.list_models()] == ["ok_const"]
