"""L2: cross-table relation discovery, fan-out guard, reconciliation, join OLAP, star insights."""
import json
import uuid

import duckdb
import pyarrow as pa
import pytest

from app.cluster.session_manager import SessionManager
from app.copilot.insight_engine import discover_insights
from app.operators.cross_table import (
    check_join_safety,
    cross_table_join_olap,
    discover_table_relations,
    normalize_key_sql,
    reconcile_tables,
)
from app.transform.materializer import Materializer


def _session(**tables):
    sid = f"l2-{uuid.uuid4().hex[:8]}"
    sess = SessionManager().get_or_create_session(sid)
    for name, data in tables.items():
        sess.register_dataset(name, pa.table(data))
    return sid, sess


def _cand(res, lcol, rcol):
    return next(c for c in res["candidates"] if c["left_col"] == lcol and c["right_col"] == rcol)


# ---------------------------------------------------------------- normalization

def test_normalize_key_sql_modes():
    con = duckdb.connect(":memory:")
    cases = [
        "https://www.TargetBay.com:443/pricing?ref=1",
        "targetbay.com/",
        "@targetbay.com",
        "  WWW.TargetBay.com.  ",
        "http://user:pw@targetbay.com#x",
    ]
    for raw in cases:
        got = con.execute(f"SELECT {normalize_key_sql('?', 'domain')}", [raw]).fetchone()[0]
        assert got == "targetbay.com", raw
    assert con.execute(f"SELECT {normalize_key_sql('?', 'domain')}", ["   "]).fetchone()[0] is None
    assert con.execute(f"SELECT {normalize_key_sql('?', 'domain')}", [None]).fetchone()[0] is None
    assert con.execute(f"SELECT {normalize_key_sql('?', 'lower_trim')}", [" AbC "]).fetchone()[0] == "abc"
    assert con.execute(f"SELECT {normalize_key_sql('?', 'lower_trim')}", [" "]).fetchone()[0] is None
    assert con.execute(f"SELECT {normalize_key_sql('?', 'exact')}", [12]).fetchone()[0] == "12"
    with pytest.raises(ValueError):
        normalize_key_sql("x", "bogus")


# ---------------------------------------------------------------- fan-out guard

def _orders_con(dim_dupes: int):
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE orders AS SELECT i AS order_id, (i % 10) + 1 AS customer_id, 100 AS amount FROM range(200) t(i)")
    con.execute(
        f"CREATE TABLE customers AS SELECT (i % 10) + 1 AS customer_id, 'c' || (i % 10) AS city "
        f"FROM range({10 * dim_dupes}) t(i)"
    )
    return con


_JOIN = [{
    "dim_table": "customers",
    "on": "orders.customer_id = customers.customer_id",
    "select_cols": ["customers.city"],
}]


def test_wide_table_rejects_duplicated_dimension_keys():
    con = _orders_con(dim_dupes=2)
    assert con.execute("SELECT SUM(amount) FROM orders").fetchone()[0] == 20000
    with pytest.raises(ValueError, match="Fan-out detected") as exc:
        Materializer.create_wide_table(con, "wide", "orders", _JOIN)
    msg = str(exc.value)
    assert "200 -> 400" in msg and "customers" in msg and "allow_fanout" in msg
    assert "wide" not in {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}


def test_wide_table_unique_dimension_passes_and_reports_safety():
    con = _orders_con(dim_dupes=1)
    res = Materializer.create_wide_table(con, "wide", "orders", _JOIN)
    assert res["status"] == "SUCCESS" and res["row_count"] == 200
    assert res["columns"] == ["order_id", "customer_id", "amount", "city"]
    js = res["join_safety"]
    assert js["safe"] and js["verdict"] == "safe" and js["fanout_ratio"] == 1.0
    assert js["joins"][0]["matched_rows"] == 200
    json.dumps(res, allow_nan=False)


def test_wide_table_allow_fanout_override():
    con = _orders_con(dim_dupes=2)
    res = Materializer.create_wide_table(con, "wide", "orders", _JOIN, allow_fanout=True)
    assert res["row_count"] == 400 and res["join_safety"]["verdict"] == "fanout_detected"


def test_check_join_safety_metrics_and_inputs():
    con = _orders_con(dim_dupes=2)
    res = check_join_safety(con, "orders", _JOIN)
    assert res["metric_col"] == "amount"
    assert res["base_rows"] == 200 and res["joined_rows"] == 400 and res["fanout_ratio"] == 2.0
    assert res["base_metric_sum"] == 20000 and res["joined_metric_sum"] == 40000
    assert res["metric_inflation_ratio"] == 2.0
    assert res["inflating_joins"] == ["customers"]
    assert res["joins"][0]["single_join_rows"] == 400
    with pytest.raises(ValueError, match="dim_table"):
        check_join_safety(con, "orders", [{"dim_table": "customers"}])
    with pytest.raises(ValueError, match="Invalid"):
        check_join_safety(con, "orders; DROP TABLE orders", _JOIN)
    with pytest.raises(ValueError, match="Invalid"):
        check_join_safety(con, "orders", [{"dim_table": "customers", "on": "1=1; DROP TABLE orders"}])


def test_check_join_safety_accepts_session_id_and_context():
    sid, sess = _session(
        orders={"order_id": [1, 2, 3], "customer_id": [1, 1, 2], "amount": [10, 20, 30]},
        customers={"customer_id": [1, 2], "city": ["a", "b"]},
    )
    joins = [{"dim_table": "customers", "on": "orders.customer_id = customers.customer_id"}]
    assert check_join_safety(sid, "orders", joins)["safe"] is True
    assert check_join_safety(sess, "orders", joins)["safe"] is True
    with pytest.raises(ValueError, match="Session not found"):
        check_join_safety("no-such-session-xyz", "orders", joins)


# ---------------------------------------------------------------- relation discovery

def test_discover_relations_cardinalities():
    sid, _ = _session(
        users={"id": [1, 2, 3, 4, 5], "name": ["a", "b", "c", "d", "e"]},
        profiles={"user_id": [1, 2, 3, 4, 5], "bio": ["x"] * 5},
        orders={"order_id": list(range(8)), "user_id": [1, 1, 2, 2, 3, 3, 4, 5], "amount": [1.5] * 8},
        islands={"code": ["z1", "z2"], "note": ["n1", "n2"]},
    )
    one_one = discover_table_relations(sid, "users", "profiles")
    c = _cand(one_one, "id", "user_id")
    assert one_one["status"] == "ok" and c["cardinality"] == "1:1" and c["fanout_risk"] == "safe"
    assert c["left_key_unique"] and c["right_key_unique"] and c["jaccard"] == 1.0

    n_one = discover_table_relations(sid, "orders", "users")
    c = _cand(n_one, "user_id", "id")
    assert c["cardinality"] == "N:1" and c["fanout_risk"] == "safe"
    assert c["estimated_row_fanout"] == 1.0 and c["left_row_coverage_pct"] == 100.0
    assert n_one["best_candidate"]["left_col"] == "user_id"

    one_n = discover_table_relations(sid, "users", "orders")
    c = _cand(one_n, "id", "user_id")
    assert c["cardinality"] == "1:N" and c["fanout_risk"] == "high_inflation_risk"
    assert c["joined_rows"] == 8 and c["estimated_row_fanout"] == 1.6
    assert c["left_orphan_pct"] == 0.0 and c["right_orphan_pct"] == 0.0
    assert one_n["recommended_join"]["left_join_safe"] is False

    miss = discover_table_relations(sid, "users", "islands")
    assert miss["status"] == "no_direct_key" and miss["recommended_mode"] == "keyword_alignment"
    json.dumps([one_one, n_one, one_n, miss], allow_nan=False)

    with pytest.raises(ValueError, match="Session not found"):
        discover_table_relations("missing-session", "users", "orders")


def test_discover_relations_many_to_many_and_orphans():
    sid, _ = _session(
        a={"k": [1, 1, 2, 9], "v": [1, 2, 3, 4]},
        b={"k": [1, 1, 2, 7, 8], "w": [1, 2, 3, 4, 5]},
    )
    c = _cand(discover_table_relations(sid, "a", "b"), "k", "k")
    assert c["cardinality"] == "M:N" and c["intersection_distinct"] == 2
    assert c["left_orphan_pct"] == 25.0 and c["right_orphan_pct"] == 40.0
    assert c["joined_rows"] == 6  # key 1: 2x2, key 2: 1x1, key 9 unmatched
    assert c["fanout_risk"] == "high_inflation_risk"


def test_discover_relations_domain_normalization():
    sid, _ = _session(
        leads={
            "lead_id": [1, 2, 3],
            "website": ["https://www.TargetBay.com/pricing", "HTTP://acme.io:8080/x?y=1", "nowhere.dev"],
        },
        sites={"domain": ["targetbay.com", "acme.io", "other.org"], "industry": ["saas", "tool", "misc"]},
    )
    res = discover_table_relations(sid, "leads", "sites")
    best = res["best_candidate"]
    assert (best["left_col"], best["right_col"], best["normalize_key"]) == ("website", "domain", "domain")
    assert best["intersection_distinct"] == 2 and best["cardinality"] == "1:1"
    assert best["left_orphan_pct"] == round(100 / 3, 2)


# ---------------------------------------------------------------- reconciliation

def test_reconcile_domain_collision_and_zero_fanout_materialization():
    sid, sess = _session(
        customers={
            "company": ["TargetBay", "Acme", "Ghost", "NoSite"],
            "website": ["https://www.TargetBay.com/pricing", "acme.io", "ghost.xyz", None],
        },
        sites={
            "domain": ["targetbay.com", "targetbay.com", "acme.io", "orphan.net"],
            "industry": ["saas", "saas", "tool", "misc"],
            "employees": [10, 10, 5, 1],
        },
    )
    res = reconcile_tables(
        sid, "customers", "sites", "website", "domain", normalize_key="domain",
        right_select_cols=["industry", "employees"], materialize_matched_as="customers_enriched",
    )
    assert res["left_rows"] == 4 and res["right_rows"] == 4
    assert res["left_null_keys"] == 1 and res["left_distinct_keys"] == 3 and res["right_distinct_keys"] == 3
    assert res["right_duplicate_keys"] == 1 and res["left_duplicate_keys"] == 0
    assert res["matched_distinct_keys"] == 2
    assert res["left_only_distinct_keys"] == 1 and res["right_only_distinct_keys"] == 1
    assert res["left_matched_rows"] == 2 and res["right_matched_rows"] == 3
    assert res["match_rate_left_pct"] == round(200 / 3, 2)
    assert [r["key"] for r in res["left_only_sample"]] == ["ghost.xyz"]
    assert [r["key"] for r in res["right_only_sample"]] == ["orphan.net"]
    matched = {r["key"]: r for r in res["matched_sample"]}
    assert matched["targetbay.com"]["right_rows"] == 2 and matched["targetbay.com"]["industry"] == "saas"
    mat = res["materialized"]
    assert mat["rows"] == 4 and mat["fanout_ratio"] == 1.0 and mat["matched_rows"] == 2
    assert "_reconcile_matched" in mat["columns"] and "industry" in mat["columns"]
    con = sess.get_duckdb_conn()
    rows = con.execute(
        "SELECT company, industry, _reconcile_matched FROM customers_enriched ORDER BY company"
    ).fetchall()
    assert rows == [
        ("Acme", "tool", True), ("Ghost", None, False), ("NoSite", None, False), ("TargetBay", "saas", True),
    ]
    json.dumps(res, allow_nan=False)


def test_reconcile_amount_differences_and_validation():
    sid, _ = _session(
        invoices={"ref": ["A1", "a2 ", "B3", "C4"], "amount": [100.0, 200.0, 50.0, 10.0]},
        payments={"ref": ["a1", "A2", "b3", "D5"], "paid": [100.0, 150.0, 50.004, 7.0]},
    )
    res = reconcile_tables(
        sid, "invoices", "payments", "ref", "ref", normalize_key="lower_trim",
        left_metric="amount", right_metric="paid", amount_tolerance=0.01,
    )
    assert res["matched_distinct_keys"] == 3
    assert res["exact_amount_match_keys"] == 2 and res["amount_mismatch_keys"] == 1
    assert res["total_left_sum"] == 360.0 and res["total_right_sum"] == 307.004
    assert res["net_diff"] == round(360.0 - 307.004, 6)
    sample = res["amount_mismatches_sample"]
    assert [s["key"] for s in sample] == ["a2"] and sample[0]["diff"] == 50.0
    assert res["left_only_amount"] == 10.0 and res["right_only_amount"] == 7.0

    exact = reconcile_tables(sid, "invoices", "payments", "ref", "ref")
    assert exact["matched_distinct_keys"] == 0
    with pytest.raises(ValueError, match="not found"):
        reconcile_tables(sid, "invoices", "payments", "nope", "ref")
    with pytest.raises(ValueError, match="normalize_key"):
        reconcile_tables(sid, "invoices", "payments", "ref", "ref", normalize_key="fuzzy")
    with pytest.raises(ValueError, match="Invalid"):
        reconcile_tables(sid, "invoices; DROP", "payments", "ref", "ref")


# ---------------------------------------------------------------- cross-table OLAP

def test_key_join_olap_is_fanout_proof():
    sid, _ = _session(
        leads={
            "id": [1, 2, 3, 4, 5],
            "website": ["a.com", "https://www.B.com/x", "c.org", "zzz.net", None],
            "revenue": [10, 20, 30, 40, 50],
            "stage": ["new", "new", "won", "won", "won"],
        },
        web={
            "domain": ["a.com", "a.com", "a.com", "b.com", "c.org"],
            "tld": ["com", "com", "com", "com", "org"],
            "tier": ["x", "x", "x", "y", "z"],
        },
    )
    res = cross_table_join_olap(
        sid, mode="key_join", left_table="leads", right_table="web",
        left_key="website", right_key="domain", normalize_key="domain",
        dimensions=["tld"], metrics={"revenue": "sum", "*": "count"},
    )
    assert res["mode"] == "key_join" and res["fanout_ratio"] == 1.0
    assert res["left_rows"] == 5 and res["matched_left_rows"] == 3 and res["unmatched_left_rows"] == 2
    assert res["match_rate_pct"] == 60.0 and res["right_duplicate_rows_collapsed"] == 2
    by = {r["tld"]: r for r in res["rows"]}
    assert by["com"]["sum_revenue"] == 30 and by["com"]["row_count"] == 2
    assert by["org"]["sum_revenue"] == 30
    assert by[None]["sum_revenue"] == 90  # unmatched left rows kept by LEFT JOIN
    assert sum(r["sum_revenue"] for r in res["rows"]) == 150
    assert res["group_count"] == 3 and res["columns"] == ["tld", "sum_revenue", "row_count"]

    inner = cross_table_join_olap(
        sid, left_table="leads", right_table="web", left_key="website", right_key="domain",
        normalize_key="domain", join_type="inner", dimensions=["right.tier", "left.stage"],
        metrics={"revenue": "avg", "id": "count_distinct"}, left_filter_sql="revenue >= 20",
        right_filter_sql="tier <> 'z'",
    )
    assert inner["fanout_ratio"] == 1.0 and inner["columns"] == ["tier", "stage", "avg_revenue", "count_distinct_id"]
    assert [(r["tier"], r["stage"], r["avg_revenue"]) for r in inner["rows"]] == [("y", "new", 20.0)]

    default = cross_table_join_olap(
        sid, left_table="leads", right_table="web", left_key="website", right_key="domain",
        normalize_key="domain",
    )
    assert default["rows"] == [{"row_count": 5}]
    json.dumps([res, inner, default], allow_nan=False)


def test_key_join_olap_validation():
    sid, _ = _session(l={"k": [1], "v": [1]}, r={"k": [1], "w": [1]})
    base = dict(session_id=sid, left_table="l", right_table="r", left_key="k", right_key="k")
    with pytest.raises(ValueError, match="not found"):
        cross_table_join_olap(dimensions=["ghost"], **base)
    with pytest.raises(ValueError, match="Unsupported aggregation"):
        cross_table_join_olap(metrics={"v": "median"}, **base)
    with pytest.raises(ValueError, match="Invalid"):
        cross_table_join_olap(left_filter_sql="v > 0; DROP TABLE l", **base)
    with pytest.raises(ValueError, match="requires left_key"):
        cross_table_join_olap(session_id=sid, left_table="l", right_table="r")
    with pytest.raises(ValueError, match="Unknown mode"):
        cross_table_join_olap(mode="nope", **base)


def test_keyword_alignment_supply_demand_gap():
    sid, _ = _session(
        hot={
            "title": ["AI Agent boom", "Agent copilot launches", "Crypto crash", "AI agent tools", "Weather today"],
            "heat": [100.0, 80.0, 10.0, 60.0, 5.0],
        },
        firms={"description": ["Crypto exchange"] * 6 + ["Weather API"] * 3 + ["AI agent platform"] + ["ERP"] * 10},
    )
    res = cross_table_join_olap(
        sid, mode="keyword_alignment", left_table="hot", right_table="firms",
        topics=[
            {"topic": "AI Agent", "keywords": ["agent", "copilot"]},
            {"topic": "Crypto", "keywords": ["crypto"]},
            {"topic": "O'Reilly", "keywords": ["o'reilly"]},
        ],
    )
    assert res["topic_source"] == "provided" and res["left_text_col"] == "title" and res["right_text_col"] == "description"
    by = {r["topic"]: r for r in res["rows"]}
    ai = by["AI Agent"]
    assert ai["demand_rows"] == 3 and ai["supply_rows"] == 1
    assert ai["demand_share_pct"] == 60.0 and ai["supply_share_pct"] == 5.0
    assert ai["opportunity_gap_index"] == round(60.0 / 5.0, 3)
    assert by["Crypto"]["opportunity_gap_index"] == round(20.0 / 30.0, 3)
    assert by["O'Reilly"]["demand_rows"] == 0
    assert res["rows"][0]["topic"] == "AI Agent" and res["top_opportunity"] == "AI Agent"

    weighted = cross_table_join_olap(
        sid, mode="keyword_alignment", left_table="hot", right_table="firms",
        left_weight_col="heat", topics=[{"topic": "AI Agent", "keywords": ["agent"]}],
    )
    row = weighted["rows"][0]
    assert weighted["demand_basis"] == "weight" and row["demand_weight"] == 240.0
    assert row["demand_weight_share_pct"] == round(240 / 255 * 100, 3)

    auto = cross_table_join_olap(sid, mode="keyword_alignment", left_table="hot", right_table="firms")
    assert auto["topic_source"] == "auto_extracted"
    assert auto["rows"][0]["topic"] == "agent" and auto["rows"][0]["demand_rows"] == 3
    json.dumps([res, weighted, auto], allow_nan=False)


# ---------------------------------------------------------------- multi-table insights

def _star_session():
    n = 120
    products = [f"p{i}" for i in range(8)]
    cats = ["Hardware"] + [f"Cat{i}" for i in range(1, 8)]
    fact_product = [products[0] if i % 10 else products[i // 15 % 8] for i in range(n)]
    amount = [1000.0 + (i % 7) if p == "p0" else 5.0 + (i % 3) for i, p in enumerate(fact_product)]
    sid, sess = _session(
        sales={"sale_id": list(range(n)), "product_id": fact_product, "amount": amount},
        products={"product_id": products, "category": cats},
        products_dup={"product_id": products + products, "category": cats + cats},
    )
    return sid, sess


def test_discover_insights_with_dimension_joins_materializer_style():
    sid, sess = _star_session()
    joins = [{
        "dim_table": "products",
        "on": "sales.product_id = products.product_id",
        "select_cols": ["products.category"],
    }]
    res = discover_insights(sid, "sales", dimension_joins=joins, category_col="category",
                            target_metric="amount", intent="集中度")
    assert res["dataset_name"] == "sales"
    assert res["source_tables"] == ["sales", "products"]
    assert res["join_safety"]["safe"] and res["join_safety"]["fanout_ratio"] == 1.0
    dom = [i for i in res["insights"] if i["type"] == "dominance"]
    assert dom and "category" in dom[0]["subject"]["columns"]
    # temp star table must not leak into the session
    tables = {r[0] for r in sess.get_duckdb_conn().execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    assert not any(t.startswith("_star_") for t in tables)
    json.dumps(res, allow_nan=False, default=str)

    bad = [{**joins[0], "dim_table": "products_dup", "on": "sales.product_id = products_dup.product_id",
            "select_cols": ["products_dup.category"]}]
    with pytest.raises(ValueError, match="Fan-out detected"):
        discover_insights(sid, "sales", dimension_joins=bad)


def test_discover_insights_with_safe_key_join_dedupes_dimension():
    sid, _ = _star_session()
    joins = [{
        "right_table": "products_dup", "left_key": "product_id", "right_key": "product_id",
        "normalize_key": "lower_trim", "select_cols": ["category"],
    }]
    res = discover_insights(sid, "sales", dimension_joins=joins, target_metric="amount", intent="集中度")
    assert res["join_safety"]["fanout_ratio"] == 1.0 and res["join_safety"]["dedup_applied"] is True
    assert res["source_tables"] == ["sales", "products_dup"]
    assert "category" in res["dimension_columns"]
    dom = [i for i in res["insights"] if i["type"] == "dominance"]
    assert dom and dom[0]["subject"]["columns"][0] == "category"


def test_discover_insights_without_joins_is_unchanged():
    sid, _ = _star_session()
    res = discover_insights(sid, "sales", intent="集中度")
    assert "source_tables" not in res and "join_safety" not in res
    assert res["dataset_name"] == "sales"
