"""HTTP and MCP wiring for the multi-table workspace and cross-table operators."""
import asyncio
import json
import uuid
import zipfile

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from app.catalog.meta_registry import get_meta_registry
from app.config import settings
from app.connectors.local import slugify_sheet_name

settings.API_KEYS = "test-api-key"

from app.main import app
from app.mcp_server import (
    check_join_safety_tool,
    create_wide_table,
    cross_table_join_olap_tool,
    discover_insights,
    discover_table_relations_tool,
    import_excel_or_csv,
    list_session_datasets,
    list_shared_catalog,
    list_source_tables,
    mount_shared_catalog,
    profile_table_grain_tool,
    reconcile_tables_tool,
)
from app.schemas.responses import (
    CrossTableOlapResponse,
    JoinSafetyResponse,
    MultiSheetImportResponse,
    RelationDiscoveryResponse,
    SessionTablesResponse,
    SharedCatalogMountResponse,
    SharedCatalogResponse,
    SourceTablesResponse,
    TableGrainResponse,
    TableReconcileResponse,
)

client = TestClient(app, headers={"X-API-Key": "test-api-key"})

_LEGACY_IMPORT_KEYS = {
    "status",
    "session_id",
    "dataset_name",
    "row_count",
    "column_count",
    "columns",
    "memory_bytes",
    "summary",
}


@pytest.fixture(autouse=True)
def _api_key():
    original = settings.API_KEYS
    settings.API_KEYS = "test-api-key"
    yield
    settings.API_KEYS = original


def _xml(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _col_letter(index: int) -> str:
    letters = ""
    number = index + 1
    while number:
        number, rem = divmod(number - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _sheet_xml(rows: list[dict]) -> str:
    if not rows:
        return "<worksheet><sheetData/></worksheet>"
    headers = list(rows[0].keys())
    body = ["<worksheet><sheetData>"]

    def emit(row_index: int, values: list, header: bool = False) -> None:
        cells = []
        for col_index, value in enumerate(values):
            if value is None:
                continue
            ref = f"{_col_letter(col_index)}{row_index}"
            if header or isinstance(value, str):
                cells.append(
                    f'<c r="{ref}" t="inlineStr"><is><t>{_xml(str(value))}</t></is></c>'
                )
            elif isinstance(value, bool):
                cells.append(f'<c r="{ref}" t="b"><v>{1 if value else 0}</v></c>')
            elif isinstance(value, float):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            else:
                cells.append(f'<c r="{ref}"><v>{int(value)}</v></c>')
        body.append(f'<row r="{row_index}">{"".join(cells)}</row>')

    emit(1, headers, header=True)
    for offset, row in enumerate(rows, start=2):
        emit(offset, [row.get(name) for name in headers])
    body.append("</sheetData></worksheet>")
    return "".join(body)


def _write_xlsx(path, sheets: list[tuple[str, list[dict]]]) -> None:
    sheet_tags = "".join(f'<sheet name="{_xml(name)}"/>' for name, _rows in sheets)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("xl/workbook.xml", f"<workbook><sheets>{sheet_tags}</sheets></workbook>")
        for index, (_name, rows) in enumerate(sheets, start=1):
            book.writestr(f"xl/worksheets/sheet{index}.xml", _sheet_xml(rows))


def _workbook_sheets() -> list[tuple[str, list[dict]]]:
    products = [f"p{i}" for i in range(8)]
    categories = ["Hardware"] + [f"Cat{i}" for i in range(1, 8)]
    fact_product = [products[0] if i % 10 else products[(i // 15) % 8] for i in range(120)]
    amounts = [1000 + (i % 7) if product == "p0" else 5 + (i % 3) for i, product in enumerate(fact_product)]
    firms = (
        [{"description": "Crypto exchange"} for _ in range(6)]
        + [{"description": "Weather API"} for _ in range(3)]
        + [{"description": "AI agent platform"}]
        + [{"description": "ERP"} for _ in range(10)]
    )
    return [
        ("Orders", [
            {"order_id": 1, "customer_id": 1, "amount": 10, "fee": 1},
            {"order_id": 2, "customer_id": 1, "amount": 20, "fee": 2},
            {"order_id": 3, "customer_id": 2, "amount": 30, "fee": 3},
            {"order_id": 4, "customer_id": 3, "amount": 40, "fee": 4},
        ]),
        ("OrderAttrs", [
            {"order_id": 1, "channel": "direct"},
            {"order_id": 2, "channel": "partner"},
            {"order_id": 3, "channel": "direct"},
            {"order_id": 4, "channel": "web"},
        ]),
        ("Notes", [
            {"customer_id": 1, "note": "n1"},
            {"customer_id": 1, "note": "n2"},
            {"customer_id": 2, "note": "n3"},
            {"customer_id": 3, "note": "n4"},
        ]),
        ("Accounts", [
            {"company": "TargetBay", "website": "https://www.TargetBay.com/pricing", "revenue": 10},
            {"company": "Acme", "website": "acme.io", "revenue": 20},
            {"company": "Ghost", "website": "ghost.xyz", "revenue": 30},
            {"company": "NoSite", "website": None, "revenue": 40},
        ]),
        ("Sites", [
            {"domain": "targetbay.com", "industry": "saas", "employees": 10},
            {"domain": "targetbay.com", "industry": "saas", "employees": 10},
            {"domain": "acme.io", "industry": "tool", "employees": 5},
            {"domain": "orphan.net", "industry": "misc", "employees": 1},
        ]),
        ("Hot", [
            {"title": "AI Agent boom", "heat": 100},
            {"title": "Agent copilot launches", "heat": 80},
            {"title": "Crypto crash", "heat": 10},
            {"title": "AI agent tools", "heat": 60},
            {"title": "Weather today", "heat": 5},
        ]),
        ("Firms", firms),
        ("Sales", [
            {"sale_id": i, "product_id": product, "amount": amount}
            for i, (product, amount) in enumerate(zip(fact_product, amounts))
        ]),
        ("Products", [
            {"product_id": product, "category": category}
            for product, category in zip(products, categories)
        ]),
        ("Empty", []),
    ]


def _table(sheet: str) -> str:
    return slugify_sheet_name("book", sheet)


def _join(fact: str, dim: str, left_key: str, right_key: str, select_col: str) -> list[dict]:
    return [{
        "dim_table": dim,
        "on": f"{fact}.{left_key} = {dim}.{right_key}",
        "select_cols": [f"{dim}.{select_col}"],
    }]


def _mcp(payload: str) -> dict:
    return json.loads(payload)


def _inventory(session_id: str) -> dict[str, dict]:
    response = client.get(f"/api/v1/session/{session_id}/tables")
    assert response.status_code == 200, response.text
    body = response.json()
    SessionTablesResponse(**body)
    return {item["dataset_name"]: item for item in body["tables"]}


@pytest.fixture
def book(tmp_path):
    path = tmp_path / "book.xlsx"
    _write_xlsx(path, _workbook_sheets())
    return path


def test_single_sheet_import_stays_compatible_and_star_requires_xlsx(book, tmp_path):
    single = client.post("/api/v1/import/file", data={
        "file_path": str(book),
        "dataset_name": "only_orders",
        "session_id": f"single-{uuid.uuid4().hex}",
        "sheet_name": "Orders",
    })
    assert single.status_code == 200, single.text
    body = single.json()
    assert set(body) == _LEGACY_IMPORT_KEYS
    assert body["status"] == "success"
    assert body["dataset_name"] == "only_orders"
    assert body["row_count"] == 4
    assert "order_id" in body["columns"] and "fee" in body["columns"]
    asset = get_meta_registry(body["session_id"]).get_table("only_orders")
    assert asset.tags == ["file_import", "raw"]
    assert asset.description.startswith("Imported from")

    csv_path = tmp_path / "rows.csv"
    csv_path.write_text("a\n1\n", encoding="utf-8")
    rejected = client.post("/api/v1/import/file", data={
        "file_path": str(csv_path),
        "dataset_name": "csv_star",
        "sheet_name": "*",
    })
    assert rejected.status_code == 400
    mcp_rejected = _mcp(import_excel_or_csv(str(csv_path), "csv_star_mcp", sheet_name="*"))
    assert mcp_rejected["status"] == "error"

    missing = client.get("/api/v1/session/missing-session-wave11/tables")
    assert missing.status_code == 404
    assert client.get("/api/v1/session/bad..id/tables").status_code == 400
    unknown = client.post("/api/v1/sources/tables", json={"conn_str": "clickhouse://localhost/db"})
    assert unknown.status_code == 400


def test_cross_table_http_and_mcp_flow(book, tmp_path, monkeypatch):
    orders, attrs, notes = _table("Orders"), _table("OrderAttrs"), _table("Notes")
    accounts, sites = _table("Accounts"), _table("Sites")
    hot, firms = _table("Hot"), _table("Firms")
    sales, products = _table("Sales"), _table("Products")
    sid = f"http-{uuid.uuid4().hex}"

    imported = client.post("/api/v1/import/file", data={
        "file_path": str(book),
        "dataset_name": "book",
        "session_id": sid,
        "sheet_name": "*",
    })
    assert imported.status_code == 200, imported.text
    imported_body = imported.json()
    assert set(imported_body) == {"status", "session_id", "imported_tables", "row_count"}
    MultiSheetImportResponse(**imported_body)
    assert imported_body["status"] == "success"
    assert imported_body["session_id"] == sid
    imported_names = {item["dataset_name"]: item for item in imported_body["imported_tables"]}
    assert set(imported_names) == {orders, attrs, notes, accounts, sites, hot, firms, sales, products}
    assert "Empty" not in {item["sheet_name"] for item in imported_body["imported_tables"]}
    assert imported_body["row_count"] == sum(item["row_count"] for item in imported_body["imported_tables"])
    assert imported_names[orders]["row_count"] == 4
    assert imported_names[sales]["row_count"] == 120
    asset = get_meta_registry(sid).get_table(orders)
    assert asset.row_count == 4 and "multi_sheet" in asset.tags

    listed = client.post("/api/v1/sources/tables", json={"conn_str": f"file://{book}"})
    assert listed.status_code == 200, listed.text
    SourceTablesResponse(**listed.json())
    assert listed.json()["count"] == 10
    assert "Empty" in listed.json()["tables"] and "Orders" in listed.json()["tables"]
    mcp_listed = _mcp(list_source_tables(str(book)))
    assert mcp_listed["status"] == "success"
    assert mcp_listed["tables"] == listed.json()["tables"]
    assert mcp_listed["count"] == 10

    tables = _inventory(sid)
    assert tables[orders]["storage_kind"] == "arrow_memory"
    assert tables[orders]["row_count"] == 4

    grain = client.post("/api/v1/tools/table-grain", json={
        "session_id": sid, "dataset_name": orders, "max_combo_size": 2,
    })
    assert grain.status_code == 200, grain.text
    grain_body = grain.json()
    TableGrainResponse(**grain_body)
    assert grain_body["table_role"] == "fact"
    assert "order_id" in grain_body["primary_key_candidates"]
    accounts_grain = client.post("/api/v1/tools/table-grain", json={
        "session_id": sid, "dataset_name": accounts,
    })
    assert accounts_grain.status_code == 200, accounts_grain.text
    assert "website" in accounts_grain.json()["domain_columns"]
    mcp_grain = _mcp(profile_table_grain_tool(sid, orders, max_combo_size=2))
    assert mcp_grain["status"] == "success"
    assert mcp_grain["grain"]["primary_key_candidates"] == grain_body["primary_key_candidates"]

    safe_join = _join(orders, attrs, "order_id", "order_id", "channel")
    fanout_join = _join(orders, notes, "customer_id", "customer_id", "note")
    one_to_one = client.post("/api/v1/tools/discover-relations", json={
        "session_id": sid, "left_table": orders, "right_table": attrs, "max_candidates": 8,
    })
    assert one_to_one.status_code == 200, one_to_one.text
    relation = one_to_one.json()
    RelationDiscoveryResponse(**relation)
    best = relation["best_candidate"]
    assert (best["left_col"], best["right_col"], best["cardinality"], best["fanout_risk"]) == (
        "order_id", "order_id", "1:1", "safe",
    )
    many = client.post("/api/v1/tools/discover-relations", json={
        "session_id": sid, "left_table": orders, "right_table": notes,
    })
    assert many.status_code == 200, many.text
    many_pair = next(
        item for item in many.json()["candidates"]
        if item["left_col"] == "customer_id" and item["right_col"] == "customer_id"
    )
    assert many_pair["cardinality"] == "M:N"
    assert many_pair["fanout_risk"] == "high_inflation_risk"
    assert many_pair["estimated_row_fanout"] > 1
    mcp_relation = _mcp(discover_table_relations_tool(sid, orders, attrs))
    assert mcp_relation["relations"]["best_candidate"]["cardinality"] == "1:1"

    blocked_safety = client.post("/api/v1/tools/join-safety", json={
        "session_id": sid, "fact_table": orders, "dimension_joins": fanout_join, "metric_col": "fee",
    })
    assert blocked_safety.status_code == 200, blocked_safety.text
    blocked_safety_body = blocked_safety.json()
    JoinSafetyResponse(**blocked_safety_body)
    assert blocked_safety_body["safe"] is False
    assert blocked_safety_body["verdict"] == "fanout_detected"
    assert blocked_safety_body["metric_col"] == "fee"
    allowed_safety = client.post("/api/v1/tools/join-safety", json={
        "session_id": sid, "fact_table": orders, "dimension_joins": safe_join, "metric_col": "fee",
    })
    assert allowed_safety.json()["safe"] is True
    assert _mcp(check_join_safety_tool(sid, orders, fanout_join, metric_col="fee"))["join_safety"]["safe"] is False

    blocked = client.post("/api/v1/transform/wide", json={
        "session_id": sid,
        "target_name": "orders_inflated",
        "fact_table": orders,
        "dimension_joins": fanout_join,
        "metric_col": "amount",
    })
    assert blocked.status_code == 400
    assert "Fan-out" in blocked.json()["detail"]
    assert "orders_inflated" not in _inventory(sid)

    forced = client.post("/api/v1/transform/wide", json={
        "session_id": sid,
        "target_name": "orders_forced",
        "fact_table": orders,
        "dimension_joins": fanout_join,
        "allow_fanout": True,
        "metric_col": "fee",
    })
    assert forced.status_code == 200, forced.text
    assert forced.json()["row_count"] > 4
    assert forced.json()["join_safety"]["verdict"] == "fanout_detected"

    wide = client.post("/api/v1/transform/wide", json={
        "session_id": sid,
        "target_name": "orders_wide",
        "fact_table": orders,
        "dimension_joins": safe_join,
        "allow_fanout": False,
        "metric_col": "fee",
    })
    assert wide.status_code == 200, wide.text
    wide_body = wide.json()
    assert wide_body["row_count"] == 4
    assert "channel" in wide_body["columns"]
    assert wide_body["join_safety"]["safe"] is True
    assert wide_body["join_safety"]["metric_col"] == "fee"
    tables = _inventory(sid)
    assert tables["orders_wide"]["storage_kind"] == "duckdb_table"
    assert tables["orders_wide"]["source_info"]["kind"] == "wide_table"
    assert tables["orders_wide"]["source_info"]["derived_from"] == orders
    assert tables["orders_forced"]["row_count"] > 4

    cleaned = client.post("/api/v1/transform/clean", json={
        "session_id": sid, "source_table": orders, "target_table": "orders_clean",
    })
    assert cleaned.status_code == 200, cleaned.text
    assert cleaned.json()["target_table"] == "orders_clean"
    dag_name = f"orders_dag_{uuid.uuid4().hex[:8]}"
    registered = client.post("/api/v1/transform/dag/models", params={"session_id": sid}, json={
        "name": dag_name,
        "sql": f"SELECT order_id, amount FROM {orders}",
        "materialization": "table",
    })
    assert registered.status_code == 200, registered.text
    ran = client.post("/api/v1/transform/dag/run", params={"session_id": sid})
    assert ran.status_code == 200, ran.text
    assert dag_name in ran.json()["execution_order"]
    tables = _inventory(sid)
    assert tables["orders_clean"]["storage_kind"] == "duckdb_table"
    assert tables["orders_clean"]["source_info"]["kind"] == "cleaned_table"
    assert tables[dag_name]["source_info"]["kind"] == "dag_model"

    reconciled = client.post("/api/v1/tools/reconcile-tables", json={
        "session_id": sid,
        "left_table": accounts,
        "right_table": sites,
        "left_key": "website",
        "right_key": "domain",
        "normalize_key": "domain",
        "right_select_cols": ["industry", "employees"],
        "materialize_matched_as": "accounts_enriched",
    })
    assert reconciled.status_code == 200, reconciled.text
    reconciled_body = reconciled.json()
    TableReconcileResponse(**reconciled_body)
    assert reconciled_body["left_rows"] == 4 and reconciled_body["right_rows"] == 4
    assert reconciled_body["left_null_keys"] == 1
    assert reconciled_body["right_duplicate_keys"] == 1
    assert reconciled_body["matched_distinct_keys"] == 2
    assert reconciled_body["left_only_distinct_keys"] == 1
    assert [row["key"] for row in reconciled_body["left_only_sample"]] == ["ghost.xyz"]
    assert [row["key"] for row in reconciled_body["right_only_sample"]] == ["orphan.net"]
    matched = {row["key"]: row for row in reconciled_body["matched_sample"]}
    assert matched["targetbay.com"]["right_rows"] == 2
    assert matched["targetbay.com"]["industry"] == "saas"
    assert reconciled_body["materialized"]["rows"] == 4
    assert reconciled_body["materialized"]["fanout_ratio"] == 1.0
    assert "industry" in reconciled_body["materialized"]["columns"]
    assert _inventory(sid)["accounts_enriched"]["storage_kind"] == "duckdb_table"
    mcp_reconcile = _mcp(reconcile_tables_tool(
        sid, accounts, sites, "website", "domain", normalize_key="domain",
        right_select_cols=["industry"], materialize_matched_as="accounts_enriched_mcp",
    ))
    assert mcp_reconcile["reconciliation"]["right_duplicate_keys"] == 1
    assert mcp_reconcile["reconciliation"]["materialized"]["fanout_ratio"] == 1.0

    key_join = client.post("/api/v1/tools/cross-table-olap", json={
        "session_id": sid,
        "mode": "key_join",
        "left_table": accounts,
        "right_table": sites,
        "left_key": "website",
        "right_key": "domain",
        "normalize_key": "domain",
        "join_type": "left",
        "dimensions": ["industry"],
        "metrics": {"revenue": "sum"},
    })
    assert key_join.status_code == 200, key_join.text
    key_body = key_join.json()
    CrossTableOlapResponse(**key_body)
    assert key_body["mode"] == "key_join" and key_body["fanout_ratio"] == 1.0
    assert key_body["left_rows"] == 4 and key_body["matched_left_rows"] == 2
    assert key_body["right_duplicate_rows_collapsed"] == 1
    assert sum(row["sum_revenue"] for row in key_body["rows"]) == 100
    topics = [
        {"topic": "AI Agent", "keywords": ["agent", "copilot"]},
        {"topic": "Crypto", "keywords": ["crypto"]},
        {"topic": "O'Reilly", "keywords": ["o'reilly"]},
    ]
    keyword = client.post("/api/v1/tools/cross-table-olap", json={
        "session_id": sid,
        "mode": "keyword_alignment",
        "left_table": hot,
        "right_table": firms,
        "topics": topics,
    })
    assert keyword.status_code == 200, keyword.text
    keyword_body = keyword.json()
    CrossTableOlapResponse(**keyword_body)
    by_topic = {row["topic"]: row for row in keyword_body["rows"]}
    assert keyword_body["top_opportunity"] == "AI Agent"
    assert by_topic["AI Agent"]["demand_rows"] == 3 and by_topic["AI Agent"]["supply_rows"] == 1
    assert by_topic["AI Agent"]["opportunity_gap_index"] == round(60.0 / 5.0, 3)
    weighted = client.post("/api/v1/tools/cross-table-olap", json={
        "session_id": sid,
        "mode": "keyword_alignment",
        "left_table": hot,
        "right_table": firms,
        "left_weight_col": "heat",
        "topics": [{"topic": "AI Agent", "keywords": ["agent"]}],
    })
    assert weighted.status_code == 200, weighted.text
    weighted_row = weighted.json()["rows"][0]
    assert weighted.json()["demand_basis"] == "weight"
    assert weighted_row["demand_weight"] == 240.0
    assert weighted_row["demand_weight_share_pct"] == round(240 / 255 * 100, 3)
    mcp_key = _mcp(cross_table_join_olap_tool(
        sid, mode="key_join", left_table=accounts, right_table=sites,
        left_key="website", right_key="domain", normalize_key="domain",
        dimensions=["industry"], metrics={"revenue": "sum"},
    ))
    assert mcp_key["olap"]["fanout_ratio"] == 1.0
    mcp_keyword = _mcp(cross_table_join_olap_tool(
        sid, mode="keyword_alignment", left_table=hot, right_table=firms, topics=topics,
    ))
    assert mcp_keyword["olap"]["top_opportunity"] == "AI Agent"

    for name in ("orders", "customers"):
        pq.write_table(pa.table({"id": [1, 2], "status": ["A", "B"]}), tmp_path / f"{name}.parquet")
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"tables": [
        {"dataset_name": "orders", "display_name": "Orders", "parquet_path": "orders.parquet", "tags": ["daily"]},
        {"dataset_name": "customers", "parquet_path": "customers.parquet"},
        {"dataset_name": "missing", "parquet_path": "missing.parquet"},
    ]}), encoding="utf-8")
    monkeypatch.setattr(settings, "SHARED_CATALOG_PATH", str(catalog))
    shared = client.get("/api/v1/catalog/shared")
    assert shared.status_code == 200, shared.text
    SharedCatalogResponse(**shared.json())
    shared_text = shared.text
    assert "parquet_path" not in shared_text
    assert str((tmp_path / "orders.parquet").resolve()) not in shared_text
    availability = {item["dataset_name"]: item["available"] for item in shared.json()["tables"]}
    assert availability == {"orders": True, "customers": True, "missing": False}
    mounted = client.post("/api/v1/catalog/shared/mount", json={
        "session_id": sid, "dataset_names": ["*"],
    })
    assert mounted.status_code == 200, mounted.text
    mounted_body = mounted.json()
    SharedCatalogMountResponse(**mounted_body)
    assert mounted_body["mounted"] == ["orders", "customers"]
    mounted_orders = next(item for item in mounted_body["tables"] if item["dataset_name"] == "orders")
    assert mounted_orders["storage_kind"] == "parquet_view"
    assert mounted_orders["memory_bytes"] == 0
    assert str((tmp_path / "orders.parquet").resolve()) not in json.dumps(mounted_orders)
    queried = client.post("/api/v1/tools/sql", json={
        "session_id": sid,
        "sql_query": "SELECT count(*) AS matches FROM orders JOIN customers USING (id)",
    })
    assert queried.status_code == 200, queried.text
    assert queried.json()["data_preview"] == [{"matches": 2}]
    mcp_shared = _mcp(list_shared_catalog())
    assert "parquet_path" not in json.dumps(mcp_shared)
    assert {item["dataset_name"] for item in mcp_shared["tables"]} == {"orders", "customers", "missing"}

    insight_joins = _join(sales, products, "product_id", "product_id", "category")
    discovered = client.post("/api/v1/insights/discover", json={
        "session_id": sid,
        "dataset_name": sales,
        "dimension_joins": insight_joins,
        "category_col": "category",
        "target_metric": "amount",
        "intent": "集中度",
    })
    assert discovered.status_code == 200, discovered.text
    discovered_body = discovered.json()
    assert discovered_body["dataset_name"] == sales
    assert discovered_body["source_tables"] == [sales, products]
    assert discovered_body["join_safety"]["safe"] is True
    dominance = [item for item in discovered_body["insights"] if item["type"] == "dominance"]
    assert dominance and "category" in dominance[0]["subject"]["columns"]
    assert not any(name.startswith("_star_") for name in _inventory(sid))

    mcp_import = _mcp(import_excel_or_csv(str(book), "book", sheet_name="*"))
    assert mcp_import["status"] == "success"
    mcp_sid = mcp_import["session_id"]
    assert {item["dataset_name"] for item in mcp_import["imported_tables"]} == set(imported_names)
    assert mcp_import["row_count"] == imported_body["row_count"]
    mcp_datasets = _mcp(list_session_datasets(mcp_sid))["datasets"]
    orders_row = next(row for row in mcp_datasets if row["dataset_name"] == orders)
    assert orders_row["name"] == orders
    assert "source" in orders_row
    blocked_mcp = _mcp(create_wide_table(mcp_sid, "mcp_inflated", orders, fanout_join, metric_col="fee"))
    assert blocked_mcp["status"] == "error" and "Fan-out" in blocked_mcp["message"]
    wide_mcp = _mcp(create_wide_table(
        mcp_sid, "mcp_orders_wide", orders, safe_join, allow_fanout=False, metric_col="fee",
    ))
    assert wide_mcp["status"] == "success"
    assert wide_mcp["wide_table"]["row_count"] == 4
    assert wide_mcp["wide_table"]["join_safety"]["metric_col"] == "fee"
    mcp_datasets = _mcp(list_session_datasets(mcp_sid))["datasets"]
    assert any(row["name"] == "mcp_orders_wide" for row in mcp_datasets)
    assert not any(row["name"] == "mcp_inflated" for row in mcp_datasets)
    mcp_mount = _mcp(mount_shared_catalog(mcp_sid, ["orders"]))
    assert mcp_mount["mounted"] == ["orders"]
    mounted_view = next(row for row in mcp_mount["tables"] if row["dataset_name"] == "orders")
    assert mounted_view["memory_bytes"] == 0 and mounted_view["storage_kind"] == "parquet_view"
    mcp_insight = _mcp(discover_insights(
        mcp_sid, sales, dimension_joins=insight_joins, category_col="category",
        target_metric="amount", intent="集中度",
    ))
    assert mcp_insight["status"] == "success"
    assert mcp_insight["insight_report"]["source_tables"] == [sales, products]
    assert mcp_insight["insight_report"]["join_safety"]["safe"] is True


def test_new_mcp_tools_publish_parameter_docs():
    from fastmcp import Client
    from app.mcp_server import mcp

    async def check():
        async with Client(mcp) as mcp_client:
            tools = {tool.name: tool for tool in await mcp_client.list_tools()}
        expected = [
            "list_source_tables",
            "list_shared_catalog",
            "mount_shared_catalog",
            "profile_table_grain",
            "discover_table_relations",
            "check_join_safety",
            "reconcile_tables",
            "cross_table_join_olap",
        ]
        for name in expected:
            assert name in tools
        grain_props = tools["profile_table_grain"].inputSchema["properties"]
        assert "表" in grain_props["dataset_name"]["description"]
        assert "allow_fanout" in tools["create_wide_table"].inputSchema["properties"]
        assert "metric_col" in tools["create_wide_table"].inputSchema["properties"]
        assert "dimension_joins" in tools["discover_insights"].inputSchema["properties"]
        sheet_doc = tools["import_excel_or_csv"].inputSchema["properties"]["sheet_name"]["description"]
        assert "*" in sheet_doc

    asyncio.run(check())
