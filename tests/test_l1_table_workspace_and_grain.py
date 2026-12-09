import json
import sqlite3
import uuid
import zipfile
from datetime import datetime

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.catalog.meta_registry import get_meta_registry
from app.catalog.shared_mounts import SharedCatalogRegistry
from app.cluster.session_manager import SessionManager
from app.connectors.local import LocalFileConnector, slugify_sheet_name
from app.engine.sql_guard import safe_ident
from app.operators.sandbox import run_duckdb_sql
from app.operators.table_grain import profile_table_grain


@pytest.fixture
def workspace():
    manager = SessionManager()
    session = manager.get_or_create_session(f"l1-{uuid.uuid4().hex}")
    yield session
    manager.drop_session(session.session_id)


def test_parquet_workspace_query_uses_zero_arrow_memory_and_json_safe_sum(workspace, tmp_path):
    parquet_path = tmp_path / "customer's sales.parquet"
    pq.write_table(pa.table({"客户编号": [1, 1, 2], "金额": [2**60, 11, 15]}), parquet_path)
    meta = workspace.register_parquet_view(
        "订单表", str(parquet_path), {"conn_str": "postgresql://user:secret@server/db"}
    )
    workspace.register_dataset("客户表", pa.table({"客户编号": [1, 2], "有效": [True, False]}))

    assert (meta.table, meta.storage_kind, meta.memory_bytes, meta.row_count) == (None, "parquet_view", 0, 3)
    assert meta.source_info["conn_str"] == "***"
    assert safe_ident("客户编号") == '"客户编号"'
    result = run_duckdb_sql(
        workspace.session_id,
        'SELECT SUM("金额") AS "合计" FROM "订单表" JOIN "客户表" USING ("客户编号") WHERE "有效"',
    )
    assert result["data"] == [{"合计": 2**60 + 11}]
    assert json.loads(json.dumps(result, allow_nan=False)) == result

    another_path = tmp_path / "balances.parquet"
    pq.write_table(pa.table({"客户编号": [1, 2]}), another_path)
    late = workspace.register_parquet_view("余额表", str(another_path))
    assert late.memory_bytes == 0
    result = run_duckdb_sql(
        workspace.session_id,
        'SELECT count(*) AS matches FROM "订单表" JOIN "余额表" USING ("客户编号")',
    )
    assert result["data"] == [{"matches": 3}]
    for path in (parquet_path, another_path):
        literal = str(path).replace("'", "''")
        with pytest.raises((PermissionError, duckdb.PermissionException)):
            run_duckdb_sql(workspace.session_id, f"SELECT * FROM '{literal}'")


def test_inventory_registers_materialized_relations_and_preserves_endorsement(workspace):
    con = workspace.get_duckdb_conn()
    con.execute('CREATE TABLE "清洗明细" AS SELECT 1 AS "编号"')
    con.execute('CREATE VIEW "对账明细" AS SELECT * FROM "清洗明细"')
    tables = {item["dataset_name"]: item for item in workspace.list_tables_inventory()}
    assert tables["清洗明细"]["storage_kind"] == "duckdb_table"
    assert tables["对账明细"]["storage_kind"] == "duckdb_view"
    assert tables["对账明细"]["columns"] == [{"name": "编号", "type": "INTEGER"}]
    assert tables["清洗明细"]["memory_bytes"] == 0

    registry = get_meta_registry(workspace.session_id)
    assert registry.get_table("清洗明细").row_count == 1
    with pytest.raises(PermissionError, match="endorsed"):
        run_duckdb_sql(workspace.session_id, 'TABLE "清洗明细"', endorsed_only=True)
    registry.endorse_table("清洗明细", "endorsed")
    con.execute('INSERT INTO "清洗明细" VALUES (2)')
    assert workspace.sync_materialized_table("清洗明细").row_count == 2
    assert registry.get_table("清洗明细").row_count == 2
    result = run_duckdb_sql(
        workspace.session_id, 'SELECT count(*) AS total FROM "清洗明细"', endorsed_only=True
    )
    assert result["data"] == [{"total": 2}]
    assert workspace.sync_materialized_table("missing") is None


def test_local_connector_lists_and_loads_populated_sheets(tmp_path):
    workbook = tmp_path / "report.xlsx"
    with zipfile.ZipFile(workbook, "w") as book:
        book.writestr(
            "xl/workbook.xml",
            '<workbook><sheets><sheet name="January Sales"/><sheet name="账户 余额"/>'
            '<sheet name="Empty"/></sheets></workbook>',
        )
        for index, value in enumerate((1, 2), start=1):
            book.writestr(
                f"xl/worksheets/sheet{index}.xml",
                '<worksheet><sheetData><row><c r="A1" t="inlineStr"><is><t>id</t></is></c></row>'
                f'<row><c r="A2"><v>{value}</v></c></row>'
                '<row><c r="A3"><v>9</v></c></row></sheetData></worksheet>',
            )
        book.writestr("xl/worksheets/sheet3.xml", "<worksheet><sheetData/></worksheet>")

    connector = LocalFileConnector(str(workbook))
    assert connector.list_tables() == ["January Sales", "账户 余额", "Empty"]
    sheets = connector.fetch_all_sheets_to_arrow(limit=1)
    assert [(name, table.to_pylist()) for name, table in sheets] == [
        ("January Sales", [{"id": 1}]),
        ("账户 余额", [{"id": 2}]),
    ]
    assert slugify_sheet_name("2026 report", "账户 余额") == "_2026_report__账户_余额"
    assert safe_ident(slugify_sheet_name("报告", "年度 汇总")) == '"报告__年度_汇总"'


def test_local_connector_lists_user_tables_and_single_files(tmp_path):
    sqlite_path = tmp_path / "名字.db"
    con = sqlite3.connect(sqlite_path)
    con.execute('CREATE TABLE "订单" (id INTEGER PRIMARY KEY AUTOINCREMENT)')
    con.close()
    assert LocalFileConnector(str(sqlite_path)).list_tables() == ["订单"]

    duckdb_path = tmp_path / "names.duckdb"
    with duckdb.connect(str(duckdb_path)) as con:
        con.execute("CREATE TABLE orders (id INT)")
        con.execute("CREATE TABLE customers (id INT)")
    assert LocalFileConnector(str(duckdb_path)).list_tables() == ["customers", "orders"]

    for extension in ("csv", "json", "parquet"):
        path = tmp_path / f"single.{extension}"
        path.touch()
        assert LocalFileConnector(str(path)).list_tables() == [path.name]


def test_shared_catalog_uses_footers_redacts_paths_and_mounts_tables(workspace, tmp_path, monkeypatch):
    for name in ("orders", "customers"):
        pq.write_table(pa.table({"id": [1, 2], "status": ["A", "B"]}), tmp_path / f"{name}.parquet")
    config = tmp_path / "catalog.json"
    config.write_text(json.dumps({"tables": [
        {
            "dataset_name": "orders", "display_name": "Orders", "description": "Daily orders",
            "parquet_path": "orders.parquet", "primary_key": ["id"], "grain": "order", "tags": ["daily"],
        },
        {"dataset_name": "customers", "parquet_path": str(tmp_path / "customers.parquet")},
        {"dataset_name": "missing", "parquet_path": str(tmp_path / "missing.parquet")},
    ]}), encoding="utf-8")

    def reject_full_read(*args, **kwargs):
        pytest.fail("Catalog must not load Parquet data into Arrow tables")

    monkeypatch.setattr(pq, "read_table", reject_full_read)
    registry = SharedCatalogRegistry(str(config))
    orders, customers, missing = registry.list_shared_tables()
    assert orders["file_name"] == "orders.parquet" and orders["row_count"] == 2
    assert orders["columns"] == [{"name": "id", "type": "int64"}, {"name": "status", "type": "string"}]
    assert orders["size_bytes"] == (tmp_path / "orders.parquet").stat().st_size
    assert datetime.fromisoformat(orders["updated_at"]).tzinfo is not None
    assert orders["available"] and customers["available"] and not missing["available"]
    assert not any("parquet_path" in table for table in (orders, customers, missing))
    assert registry.list_shared_tables(redact_paths=False)[0]["parquet_path"] == str(
        (tmp_path / "orders.parquet").resolve()
    )
    assert SharedCatalogRegistry(str(tmp_path / "absent.json")).list_shared_tables() == []
    with pytest.raises(ValueError, match="Unknown shared table"):
        registry.mount_shared_tables(workspace.session_id, ["unknown"])
    with pytest.raises(ValueError, match="unavailable"):
        registry.mount_shared_tables(workspace.session_id, ["missing"])

    mounted = registry.mount_shared_tables(workspace.session_id, ["*"])
    assert mounted["session_id"] == workspace.session_id
    assert mounted["mounted"] == ["orders", "customers"]
    assert all(entry["memory_bytes"] == 0 for entry in mounted["tables"])
    assert str(tmp_path) not in json.dumps(mounted)
    asset = get_meta_registry(workspace.session_id).get_table("orders")
    assert asset.display_name == "Orders"
    assert asset.tags == ["daily"] and asset.columns[0].is_primary_key
    result = run_duckdb_sql(
        workspace.session_id, "SELECT count(*) AS matches FROM orders JOIN customers USING (id)"
    )
    assert result["data"] == [{"matches": 2}]


def test_grain_detects_dimension_key_domain_and_compound_key(workspace):
    workspace.register_dataset("customers", pa.table({
        "客户编号": [1, 2, 3], "客户类型": ["B", "C", "B"],
        "endpoint": ["example.com", "https://shop.example.net/path", "sub.example.org"],
    }))
    profile = profile_table_grain(workspace.session_id, "customers")
    assert profile["table_role"] == "dimension_or_entity"
    assert "客户编号" in profile["primary_key_candidates"]
    assert profile["domain_columns"] == ["endpoint"]

    workspace.register_dataset("line_items", pa.table({
        "order_id": [1, 1, 2, 2], "line_id": [1, 2, 1, 2], "quantity": [10, 11, 10, 11],
    }))
    profile = profile_table_grain(workspace.session_id, "line_items")
    assert profile["table_role"] == "fact"
    assert not profile["primary_key_candidates"]
    assert {"order_id", "line_id"} in [set(combo) for combo in profile["composite_key_candidates"]]


def test_grain_profiles_all_rows_and_verifies_three_column_keys(workspace):
    con = workspace.get_duckdb_conn()
    con.execute(
        "CREATE TABLE dimensions AS SELECT i % 20 AS store_id, (i // 20) % 20 AS group_id, "
        "i // 400 AS sku_id, CASE WHEN i = 8000 THEN 0 ELSE i END AS code FROM range(8001) t(i)"
    )
    profile = profile_table_grain(workspace.session_id, "dimensions", max_combo_size=3)
    assert profile["row_count"] == 8001
    assert "code" not in profile["primary_key_candidates"]
    assert next(col for col in profile["columns"] if col["name"] == "code")["distinct_count"] == 8000
    assert {"store_id", "group_id", "sku_id"} in [set(combo) for combo in profile["composite_key_candidates"]]


def test_grain_warns_about_summing_six_period_balance_snapshots(workspace):
    records = [
        {"客户编号": customer, "账期": f"2026-{month:02d}", "余额": customer * month % 13}
        for customer in range(1, 21)
        for month in range(1, 7)
    ]
    workspace.register_dataset("snapshots", pa.Table.from_pylist(records))
    profile = profile_table_grain(workspace.session_id, "snapshots")
    assert profile["table_role"] == "periodic_snapshot"
    assert profile["row_count"] == 120
    assert {"客户编号", "账期"} in [set(combo) for combo in profile["composite_key_candidates"]]
    assert any(
        all(word in hint for word in ("不可", "跨", "SUM", "客户编号", "账期"))
        for hint in profile["additivity_hints"]
    )

    workspace.register_dataset("near_snapshot", pa.Table.from_pylist([*records, records[0]]))
    profile = profile_table_grain(workspace.session_id, "near_snapshot")
    assert profile["table_role"] == "periodic_snapshot"
    assert not profile["composite_key_candidates"]


def test_event_timestamp_does_not_make_a_snapshot_grid(workspace):
    con = workspace.get_duckdb_conn()
    con.execute(
        "CREATE TABLE events AS SELECT i AS event_id, i % 3 AS customer_id, "
        "TIMESTAMP '2026-01-01 00:00:00' + i * INTERVAL 1 MINUTE AS event_time, i % 7 AS amount "
        "FROM range(20) t(i)"
    )
    profile = profile_table_grain(workspace.session_id, "events")
    assert profile["table_role"] == "event_stream"
    assert profile["temporal_columns"] == ["event_time"]
    assert not profile["additivity_hints"]
