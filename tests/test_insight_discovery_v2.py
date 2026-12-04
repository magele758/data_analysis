import copy
import datetime as dt
import json
import math

import numpy as np
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from app.config import settings

settings.API_KEYS = "test-api-key"

from app.catalog.context_studio import ContextGuide, get_context_studio
from app.catalog.meta_registry import TableAsset, get_meta_registry
from app.cluster.session_manager import SessionManager
from app.copilot.insight_engine import discover_insights
from app.copilot.llm_ranker import rank_insights
from app.main import app
from app.mcp_server import detect_automated_insights, discover_business_report, discover_insights as mcp_discover_insights
from app.operators.business_report import discover_report
from app.operators.insights.outliers import detect_outliers
from app.schemas.requests import DecompositionRequest, MetricCompareRequest, SensitivityRequest

client = TestClient(app, headers={"X-API-Key": "test-api-key"})

REQUEST_MODELS = {
    "compare_metric": MetricCompareRequest,
    "decompose_change": DecompositionRequest,
    "analyze_sensitivity": SensitivityRequest,
}
FILL_DATES = {
    "time.base_start": "2024-01-01",
    "time.base_end": "2024-02-01",
    "time.current_start": "2024-02-01",
    "time.current_end": "2024-03-01",
    "time.complete_until": "2024-03-01",
}


def _heavy_tail_values():
    rng = np.random.default_rng(20240607)
    base = rng.normal(100, 5, 300).round(2).tolist()
    spikes = [150.0, 160.0, 170.0, 180.0, 500.0, 900.0, 2000.0, 5000.0]
    return base + spikes, spikes


def _hit_injected(outliers, targets, tol=1e-6):
    values = [item["value"] for item in outliers]
    return [target for target in targets if any(abs(value - target) <= tol for value in values)]


def _session(name):
    return SessionManager().get_or_create_session(name)


def _heavy_session(name="p1a_heavy"):
    vals, _ = _heavy_tail_values()
    n = len(vals)
    start = dt.date(2024, 1, 1)
    tbl = pa.table({
        "region": [["East", "West", "North"][i % 3] for i in range(n)],
        "order_date": [start + dt.timedelta(days=i % 60) for i in range(n)],
        "sales": vals,
        "cost": [v * 0.6 + (i % 5) for i, v in enumerate(vals)],
    })
    _session(name).register_dataset("heavy", tbl)
    return name


def _set_path(obj, path, value):
    parts = path.split(".")
    for part in parts[:-1]:
        obj = obj[part]
    obj[parts[-1]] = value


def _fill(action):
    tpl = copy.deepcopy(action["request_template"])
    for path in action["caller_must_fill"]:
        if path in FILL_DATES:
            _set_path(tpl, path, FILL_DATES[path])
        elif path == "time.column":
            _set_path(tpl, path, "order_date")
    return tpl


# ① MAD beats z_score on heavy tails
def test_mad_detects_more_true_outliers_than_z_score_on_heavy_tails():
    sid = _heavy_session()
    _, injected = _heavy_tail_values()
    z = detect_outliers(sid, "heavy", "sales", method="z_score", top_k=50)
    m = detect_outliers(sid, "heavy", "sales", method="mad", top_k=50)
    assert m["evaluable"] is True
    assert m["outlier_count"] > z["outlier_count"]
    assert m["outlier_count"] >= len(injected)
    z_hit = _hit_injected(z["outliers"], injected)
    m_hit = _hit_injected(m["outliers"], injected)
    assert len(m_hit) > len(z_hit)
    assert len(m_hit) / len(injected) > len(z_hit) / len(injected)
    assert set(m_hit) == set(injected)
    assert m["baseline_mad"] > 0 and 95 < m["baseline_median"] < 105
    top = m["outliers"][0]
    assert top["value"] == 5000.0 and {"modified_z_score", "deviation_from_median"} <= set(top)
    zs = [abs(o["modified_z_score"]) for o in m["outliers"]]
    assert zs == sorted(zs, reverse=True)
    assert z["method"] == "z_score" and "z_score" in z["outliers"][0]  # legacy shape unchanged


def test_mad_top_k_truncates_but_count_is_population():
    sid = _heavy_session()
    m = detect_outliers(sid, "heavy", "sales", method="mad", top_k=3)
    assert m["outlier_sample_size"] == 3 and m["outlier_count"] > 3


# ② MAD == 0 is not evaluable
def test_mad_zero_is_not_evaluable_never_silent_zero():
    sid = "p1a_const"
    tbl = pa.table({"x": [7.0] * 30 + [7.0, 7.0, 7.0, 900.0], "region": ["a"] * 34})
    _session(sid).register_dataset("const", tbl)
    r = detect_outliers(sid, "const", "x", method="mad")
    assert r["evaluable"] is False
    assert r["outlier_count"] == 0 and r["outlier_sample_size"] == 0 and r["outliers"] == []
    assert r["baseline_mad"] == 0.0 and r["baseline_median"] == 7.0
    text = " ".join(r["evidence"]["caveats"])
    assert "MAD=0" in text and "not evaluable" in text

    rep = discover_insights(sid, "const", outlier_method="mad")
    assert any(c.get("evaluable") is False and c.get("column") == "x" for c in rep["caveats"])
    assert not any(i["type"] == "anomaly" for i in rep["insights"])


def test_invalid_outlier_method_rejected():
    sid = _heavy_session()
    with pytest.raises(ValueError):
        discover_insights(sid, "heavy", outlier_method="bogus")
    resp = client.post("/api/v1/insights/discover", json={"session_id": sid, "dataset_name": "heavy", "outlier_method": "bogus"})
    assert resp.status_code == 422


# ③ evidence + evidence_v2
def test_every_insight_keeps_evidence_and_adds_evidence_v2():
    sid = _heavy_session()
    rep = discover_insights(sid, "heavy", category_col="region", outlier_method="mad")
    assert rep["insights"]
    for key in ["dataset_name", "intent", "actions_run", "total_insights", "insights", "insight_graph",
                "narrative", "caveats", "ranking_method", "ranking_caveat", "next_actions"]:
        assert key in rep
    for ins in rep["insights"]:
        assert isinstance(ins["evidence"], dict)
        v2 = ins["evidence_v2"]
        assert v2["schema_version"] == "2.0"
        assert v2["causal_claim"] is False
        assert v2["session_id"] == sid and v2["dataset_name"] == "heavy"
        assert v2["query_sha256"]
    anomalies = [i for i in rep["insights"] if i["type"] == "anomaly"]
    assert anomalies and anomalies[0]["evidence_v2"]["method"] == "mad"


def test_default_outlier_method_is_z_score_for_back_compat():
    sid = _heavy_session()
    rep = discover_insights(sid, "heavy")
    for ins in rep["insights"]:
        if ins["type"] == "anomaly":
            assert ins["evidence"]["method"] == "z_score"


# ④ next_actions templates validate and never fill the watermark
def test_next_actions_templates_validate_after_caller_fills_placeholders():
    sid = _heavy_session()
    rep = discover_insights(sid, "heavy", category_col="region", time_col="order_date", outlier_method="mad")
    actions = rep["next_actions"]
    tools = [a["tool"] for a in actions]
    assert {"compare_metric", "decompose_change", "analyze_sensitivity"} <= set(tools)
    modes = {a["request_template"].get("mode") for a in actions if a["tool"] == "decompose_change"}
    assert {"dimension", "ratio_dimension"} <= modes
    assert any(a["request_template"].get("method") == "mad" for a in actions if a["tool"] == "analyze_sensitivity")

    for a in actions:
        assert set(a) >= {"tool", "reason", "request_template", "caller_must_fill"}
        tpl = a["request_template"]
        assert tpl["time"]["completeness"] == "strict"
        assert tpl["time"]["complete_until"] is None
        assert "time.complete_until" in a["caller_must_fill"]
        # Unfilled templates must not pass: the engine does not guess the watermark.
        with pytest.raises(Exception):
            REQUEST_MODELS[a["tool"]].model_validate(tpl)
        filled = _fill(a)
        model = REQUEST_MODELS[a["tool"]].model_validate(filled)
        assert model.time.complete_until.isoformat() == "2024-03-01"
    ratio = next(a for a in actions if a["request_template"].get("mode") == "ratio_dimension")
    assert ratio["request_template"]["metric"]["kind"] == "ratio"
    assert ratio["request_template"]["metric"]["numerator"]
    assert ratio["request_template"]["metric"]["denominator"]
    assert {"metric.numerator", "metric.denominator"} <= set(ratio["caller_must_fill"])
    ratio_model = REQUEST_MODELS["decompose_change"].model_validate(_fill(ratio))
    assert ratio_model.mode == "ratio_dimension"
    assert ratio_model.metric.kind == "ratio"
    assert ratio_model.metric.numerator == ratio["request_template"]["metric"]["numerator"]
    assert ratio_model.metric.denominator == ratio["request_template"]["metric"]["denominator"]
    broken = _fill(ratio)
    broken["metric"]["numerator"] = None
    broken["metric"]["denominator"] = None
    with pytest.raises(Exception):
        REQUEST_MODELS["decompose_change"].model_validate(broken)


def test_narrative_points_to_next_actions_not_driver_attribution():
    sid = _heavy_session()
    rep = discover_insights(sid, "heavy", category_col="region")
    rec = rep["narrative"]["recommendation"]
    assert "next_actions" in rec and "compare_metric" in rec
    assert "driver_attribution_analysis" not in rec


def test_next_actions_without_time_column_requires_time_column():
    sid = "p1a_notime"
    tbl = pa.table({"region": ["a", "b"] * 20, "sales": [float(i) for i in range(40)], "cost": [float(i % 7) for i in range(40)]})
    _session(sid).register_dataset("notime", tbl)
    rep = discover_insights(sid, "notime", category_col="region")
    for a in rep["next_actions"]:
        assert "time.column" in a["caller_must_fill"] and a["request_template"]["time"]["column"] is None


# ⑤ LLM ranker payload
def test_llm_ranker_payload_excludes_evidence_v2_and_detail_rows():
    sid = _heavy_session()
    rep = discover_insights(sid, "heavy", category_col="region", outlier_method="mad")
    insights = copy.deepcopy(rep["insights"])
    assert any(i["type"] == "anomaly" for i in insights)
    seen = {}

    def transport(brief):
        seen["payload"] = json.dumps(list(brief), ensure_ascii=False)
        seen["brief"] = list(brief)
        return [b["id"] for b in reversed(list(brief))]

    ranked, meta = rank_insights(insights, transport=transport)
    assert meta["ranking_method"] == "llm"
    payload = seen["payload"]
    for forbidden in ["evidence_v2", "next_actions", "schema_version", "query_sha256", "modified_z_score",
                      "deviation_from_median", "outliers", "request_template"]:
        assert forbidden not in payload
    for item in seen["brief"]:
        assert set(item) == {"id", "type", "title", "severity", "evidence"}
        assert set(item["evidence"]) == {"operator", "method", "rows_scanned", "rows_used", "caveats"}
        assert len(item["evidence"]["caveats"]) <= 3
    assert len(ranked) == len(insights)


# ⑥ discover_report
def _id_session(name="p1a_report"):
    n = 60
    start = dt.date(2024, 1, 1)
    rng = np.random.default_rng(7)
    tbl = pa.table({
        "id": list(range(1, n + 1)),
        "customer_no": [f"C{i%9}" for i in range(n)],
        "row_key": list(range(1000, 1000 + n)),
        "created_at": [start + dt.timedelta(days=i) for i in range(n)],
        "latency": rng.normal(250.0, 40.0, n).round(4).tolist(),
        "region": [["a", "b", "c"][i % 3] for i in range(n)],
    })
    _session(name).register_dataset("events", tbl)
    return name


def test_discover_report_excludes_id_columns_and_keeps_continuous_float():
    sid = _id_session()
    rep = discover_report(sid, "events")
    for key in ["columns", "numeric_columns", "suggestions", "periods", "notice"]:
        assert key in rep
    assert rep["suggestions"]["metric"] == "latency"
    assert rep["suggestions"]["time_column"] == "created_at"
    by_col = {c["column"]: c for c in rep["metric_candidates"]}
    assert by_col["id"]["excluded_as_id"] and by_col["row_key"]["excluded_as_id"]
    assert not by_col["latency"]["excluded_as_id"]
    assert rep["metric_candidates"][0]["column"] == "latency"
    assert all({"column", "type", "score", "reason"} <= set(c) for c in rep["metric_candidates"] + rep["time_candidates"])
    assert rep["time_candidates"][0]["column"] == "created_at"
    assert rep["endorsement"]["registered"] is False
    assert rep["context_hints"] == {"guides": [], "metrics": []}
    assert "compare_metric" in rep["notice"] and "ratio_dimension" in rep["notice"]
    assert "closing_balance" in rep["notice"] and "distinct_count" in rep["notice"]
    assert "不要使用 decompose_change" in rep["notice"]
    assert "mode='dimension'" in rep["notice"]


def test_discover_report_only_id_numeric_gives_no_metric():
    sid = "p1a_onlyid"
    _session(sid).register_dataset("only", pa.table({"id": list(range(30)), "name": ["x"] * 30}))
    rep = discover_report(sid, "only")
    assert rep["suggestions"]["metric"] is None


def test_discover_report_endorsement_and_context_hints():
    sid = _id_session("p1a_report_ctx")
    get_meta_registry(sid).register_table(TableAsset(dataset_name="events", endorsement_status="endorsed", endorsement_note="ok", endorsed_by="qa"))
    get_context_studio(sid).register_guide(ContextGuide(name="events_guide", title="Events", content="latency is ms", scope="table", target_names=["events"]))
    rep = discover_report(sid, "events")
    assert rep["endorsement"] == {"registered": True, "status": "endorsed", "note": "ok", "endorsed_by": "qa"}
    assert [g["name"] for g in rep["context_hints"]["guides"]] == ["events_guide"]


# ⑦ REST == MCP
def test_rest_and_mcp_agree_for_discover_insights_and_report():
    sid = _heavy_session("p1a_parity")
    body = {"session_id": sid, "dataset_name": "heavy", "category_col": "region", "time_col": "order_date", "outlier_method": "mad"}
    rest = client.post("/api/v1/insights/discover", json=body)
    assert rest.status_code == 200
    mcp = json.loads(mcp_discover_insights(sid, "heavy", category_col="region", time_col="order_date", outlier_method="mad"))["insight_report"]
    rest = rest.json()
    assert [i["id"] for i in rest["insights"]] == [i["id"] for i in mcp["insights"]]
    assert [i["title"] for i in rest["insights"]] == [i["title"] for i in mcp["insights"]]
    assert rest["next_actions"] == mcp["next_actions"]
    assert rest["actions_run"] == mcp["actions_run"]

    rr = client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": "heavy"})
    assert rr.status_code == 200
    mr = json.loads(discover_business_report(sid, "heavy"))
    assert rr.json()["suggestions"] == mr["suggestions"]
    assert rr.json()["metric_candidates"] == mr["metric_candidates"]

    out = client.post("/api/v1/insights/outliers", json={"session_id": sid, "dataset_name": "heavy", "metric": "sales", "method": "mad"})
    assert out.status_code == 200 and out.json()["statistics"]["evaluable"] is True
    mcp_out = json.loads(detect_automated_insights(sid, "heavy", "sales", outlier_method="mad"))
    assert out.json()["statistics"]["outlier_count"] == mcp_out["insights"]["outliers"]["outlier_count"]
    assert out.json()["statistics"]["evaluable"] == mcp_out["insights"]["outliers"]["evaluable"]
    assert out.json()["statistics"]["outliers"] == mcp_out["insights"]["outliers"]["outliers"]
    assert out.json()["statistics"]["baseline_median"] == mcp_out["insights"]["outliers"]["baseline_median"]
    assert out.json()["statistics"]["baseline_mad"] == mcp_out["insights"]["outliers"]["baseline_mad"]

    spec = client.get("/openapi.json").json()

    def _schema(path):
        body = spec["paths"][path]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
        if "$ref" in body:
            name = body["$ref"].rsplit("/", 1)[-1]
            body = spec["components"]["schemas"][name]
        return body

    discover_schema = _schema("/api/v1/insights/discover")
    report_schema = _schema("/api/v1/reports/discover")
    assert {"dataset_name", "insights", "insight_graph", "narrative", "next_actions", "caveats", "ranking_method"} <= set(discover_schema["properties"])
    assert {"columns", "numeric_columns", "suggestions", "periods", "metric_candidates", "time_candidates", "endorsement", "context_hints", "notice"} <= set(report_schema["properties"])


def _assert_json_safe(payload):
    json.dumps(payload, allow_nan=False)


def test_discover_report_skips_id_like_sales_and_unparseable_date_name():
    sid = "p1a_alias_trap"
    n = 40
    start = dt.date(2024, 3, 1)
    _session(sid).register_dataset("trap", pa.table({
        "sales": list(range(n)),
        "revenue": [1000.0 + i * 3.5 for i in range(n)],
        "date": ["not-a-date"] * n,
        "event_day": [start + dt.timedelta(days=i) for i in range(n)],
    }))
    rep = discover_report(sid, "trap")
    by_metric = {c["column"]: c for c in rep["metric_candidates"]}
    assert by_metric["sales"]["excluded_as_id"] is True
    assert rep["suggestions"]["metric"] == "revenue"
    assert "revenue" in [c["column"] for c in rep["metric_candidates"]]
    by_time = {c["column"]: c for c in rep["time_candidates"]}
    assert by_time["date"]["parseable_dates"] == 0
    assert by_time["event_day"]["parseable_dates"] > 0
    assert rep["suggestions"]["time_column"] == "event_day"
    periods = rep["periods"]
    assert periods is not None
    for key in ("base_start", "base_end", "current_start", "current_end"):
        assert periods[key] is not None


def test_discover_report_wide_table_keeps_metric_past_column_200():
    sid = "p1a_wide"
    n = 24
    columns = {f"flag_{i:03d}": [i % 2 == 0 for _ in range(n)] for i in range(200)}
    columns["latency"] = [float(i) + 0.25 for i in range(n)]
    _session(sid).register_dataset("wide", pa.table(columns))
    rep = discover_report(sid, "wide")
    names = [c["column"] for c in rep["metric_candidates"]]
    assert "latency" in names
    assert rep["suggestions"]["metric"] == "latency"
    assert rep["metric_candidates"][0]["excluded_as_id"] is False


def test_mad_not_evaluable_for_zero_empty_null_and_inf():
    sid = "p1a_mad_limits"

    def _check(table_name, column, table):
        _session(sid).register_dataset(table_name, table)
        res = detect_outliers(sid, table_name, column, method="mad")
        assert res["evaluable"] is False
        assert res["outlier_count"] == 0 and res["outlier_sample_size"] == 0 and res["outliers"] == []
        _assert_json_safe(res)
        body = {"session_id": sid, "dataset_name": table_name, "metric": column, "method": "mad"}
        http = client.post("/api/v1/insights/outliers", json=body)
        assert http.status_code == 200
        payload = http.json()
        assert "found 0 outliers" not in payload["summary_text"]
        assert "not evaluable" in payload["summary_text"]
        assert payload["statistics"]["evaluable"] is False
        _assert_json_safe(payload["statistics"])
        mcp = json.loads(detect_automated_insights(sid, table_name, column, outlier_method="mad"))
        assert mcp["insights"]["outliers"]["evaluable"] is False
        assert mcp["insights"]["outliers"]["outlier_count"] == 0
        _assert_json_safe(mcp)

    _check("const0", "x", pa.table({"x": [4.0] * 12}))
    _check("empty", "x", pa.table({"x": pa.array([], type=pa.float64())}))
    _check("nulls", "x", pa.table({"x": pa.array([None] * 6, type=pa.float64())}))
    _check("infs", "x", pa.table({"x": [float("inf")] * 5}))
    inf_res = detect_outliers(sid, "infs", "x", method="mad")
    assert inf_res["baseline_mean"] is None and inf_res["baseline_std"] is None
    assert inf_res["baseline_median"] is None and inf_res["baseline_mad"] is None
    assert any("non_finite_dropped" in c for c in inf_res["evidence"]["caveats"])
    const_res = detect_outliers(sid, "const0", "x", method="mad")
    assert const_res["baseline_mad"] == 0.0 and const_res["baseline_median"] == 4.0
    assert const_res["baseline_mean"] == 4.0 and const_res["baseline_std"] is None


def test_mad_keeps_source_values_when_metric_is_named_mod_z():
    sid = "p1a_mod_z_name"
    base = np.random.default_rng(9).normal(10, 1, 40).round(2).tolist()
    values = base + [100.0, -80.0]
    _session(sid).register_dataset("named", pa.table({
        "_mod_z": values,
        "region": ["east"] * len(values),
    }))
    res = detect_outliers(sid, "named", "_mod_z", dimension_cols=["region"], method="mad")
    assert res["evaluable"] is True
    reported = {item["value"] for item in res["outliers"]}
    assert {100.0, -80.0} <= reported
    for item in res["outliers"]:
        assert item["dimensions"]["region"] == "east"
        if item["value"] in (100.0, -80.0):
            assert abs(item["deviation_from_median"] - (item["value"] - res["baseline_median"])) < 0.02
            assert item["value"] != item["modified_z_score"]
    _assert_json_safe(res)

    _session(sid).register_dataset("absname", pa.table({"_abs_mod_z": values}))
    other = detect_outliers(sid, "absname", "_abs_mod_z", method="mad")
    assert {100.0, -80.0} <= {item["value"] for item in other["outliers"]}


def test_evidence_v2_marks_anomaly_truncation_when_count_exceeds_top_k():
    sid = "p1a_trunc"
    base = np.random.default_rng(3).normal(0, 1, 60).round(4).tolist()
    spikes = [40.0 + i for i in range(15)]
    _session(sid).register_dataset("spikes", pa.table({
        "region": ["a", "b", "c"] * 25,
        "amount": base + spikes,
    }))
    direct = detect_outliers(sid, "spikes", "amount", method="mad", top_k=10)
    assert direct["outlier_count"] >= 15
    assert direct["outlier_sample_size"] == 10
    rep = discover_insights(sid, "spikes", intent="异常", target_metric="amount", outlier_method="mad")
    anomalies = [item for item in rep["insights"] if item["type"] == "anomaly"]
    assert anomalies
    trunc = anomalies[0]["evidence_v2"]["truncation"]
    assert trunc["truncated"] is True
    assert trunc["returned_samples"] == 10
    assert trunc["total_outliers"] == direct["outlier_count"]
    assert trunc["total_outliers"] > trunc["returned_samples"]


def test_mcp_combined_mad_with_category_is_strict_json_on_non_finite_columns():
    sid = "p1a_combo_nonfinite"
    for name, value in (("pinf", float("inf")), ("ninf", float("-inf")), ("nan", float("nan"))):
        _session(sid).register_dataset(name, pa.table({"cat": ["a", "b", "c", "d", "e"], "x": [value] * 5}))
        raw = detect_automated_insights(sid, name, "x", category_col="cat", outlier_method="mad")
        payload = json.loads(raw, parse_constant=lambda c: pytest.fail(f"non-strict constant {c}"))
        out = payload["insights"]["outliers"]
        assert out["evaluable"] is False and out["outlier_count"] == 0 and out["outliers"] == []
        assert out["baseline_mean"] is None and out["baseline_median"] is None


def test_mad_overflow_safe_median_on_extreme_magnitudes():
    sid = "p1a_overflow"
    _session(sid).register_dataset("const_big", pa.table({"x": [1e308] * 4}))
    res = detect_outliers(sid, "const_big", "x", method="mad")
    assert res["evaluable"] is False and res["baseline_median"] == 1e308 and res["baseline_mad"] == 0.0
    _assert_json_safe(res)

    normal = [-9e307 + i * 1e305 for i in range(10)]
    _session(sid).register_dataset("both_ends", pa.table({"x": normal + [-1.7e308, 1.7e308]}))
    res = detect_outliers(sid, "both_ends", "x", method="mad")
    assert res["evaluable"] is True
    assert {-1.7e308, 1.7e308} <= {item["value"] for item in res["outliers"]}
    _assert_json_safe(res)
    json.loads(detect_automated_insights(sid, "both_ends", "x", outlier_method="mad"),
               parse_constant=lambda c: pytest.fail(c))

    _session(sid).register_dataset("five", pa.table({"x": [-1.7e308, -1e308, -9e307, -8e307, 1.7e308]}))
    res = detect_outliers(sid, "five", "x", method="mad", threshold=1.0)
    assert 1.7e308 in {item["value"] for item in res["outliers"]}
    _assert_json_safe(res)


def test_every_method_drops_non_finite_without_error():
    sid = "p1a_nonfinite_all"
    for name, value in (("pinf", float("inf")), ("ninf", float("-inf")), ("nan", float("nan"))):
        _session(sid).register_dataset(name, pa.table({"x": [value] * 6}))
        for method in ("z_score", "iqr", "mad", "isolation_forest"):
            res = detect_outliers(sid, name, "x", method=method)
            assert res["evaluable"] is False
            assert res["outlier_count"] == 0 and res["outlier_sample_size"] == 0 and res["outliers"] == []
            assert res["baseline_mean"] is None and res["baseline_std"] is None
            assert any("non_finite_dropped" in c for c in res["evidence"]["caveats"])
            _assert_json_safe(res)

    vals = np.random.default_rng(5).normal(10, 1, 50).round(3).tolist() + [500.0]
    _session(sid).register_dataset("mixed", pa.table({"x": vals + [float("inf")] * 3}))
    for method in ("z_score", "iqr", "mad", "isolation_forest"):
        res = detect_outliers(sid, "mixed", "x", method=method)
        assert all(math.isfinite(item["value"]) for item in res["outliers"])
        assert 500.0 in {item["value"] for item in res["outliers"]} or method == "isolation_forest"
        _assert_json_safe(res)
        json.loads(detect_automated_insights(sid, "mixed", "x", outlier_method=method),
                   parse_constant=lambda c: pytest.fail(c))


def test_evidence_v2_truncation_flags_dominance_beyond_top_k():
    sid = "p1a_dom_trunc"
    cats = [f"c{i:02d}" for i in range(12)]
    amounts = [10000.0 * 0.5 ** i for i in range(12)]
    _session(sid).register_dataset("dom", pa.table({"cat": cats * 3, "amount": amounts * 3}))
    rep = discover_insights(sid, "dom", intent="集中度", target_metric="amount")
    doms = [item for item in rep["insights"] if item["type"] == "dominance"]
    assert doms
    trunc = doms[0]["evidence_v2"]["truncation"]
    assert trunc["truncated"] is True
    assert trunc["total_categories"] > trunc["returned_samples"]


def test_discover_report_describes_all_2501_columns():
    sid = "p1a_wide_2501"
    n = 12
    columns = {f"flag_{i:04d}": [i % 2 == 0] * n for i in range(2500)}
    columns["latency"] = [float(i) + 0.25 for i in range(n)]
    _session(sid).register_dataset("wide2501", pa.table(columns))
    rep = discover_report(sid, "wide2501")
    assert "latency" in [c["column"] for c in rep["metric_candidates"]]
    assert rep["suggestions"]["metric"] == "latency"


def test_analyze_js_has_not_evaluable_branch():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "app/web/static/sections/analyze.js").read_text(encoding="utf-8")
    assert "evaluable === false" in src and "不可评估" in src


def test_mad_extreme_two_cluster_keeps_mantissa_and_detects_spike():
    a, b = -8.799999999999999e307, -8.799999999999998e307
    assert a != b
    sid = "p1a_r3_mad_clusters"
    _session(sid).register_dataset("t", pa.table({"x": [a, a, b, b, 1.7e308]}))
    res = detect_outliers(sid, "t", "x", method="mad")
    assert res["evaluable"] is True
    assert res["outlier_count"] == 1
    assert [item["value"] for item in res["outliers"]] == [1.7e308]
    assert res["baseline_mad"] is not None and res["baseline_mad"] > 0
    json.dumps(res, allow_nan=False)
    _assert_json_safe(res)


def test_iqr_endpoints_not_misreported_for_ordinary_magnitudes():
    sid = "p1a_r3_iqr_endpoints"
    _session(sid).register_dataset("t", pa.table({"x": [1.0, 3.0, 3.0, 5.0]}))
    res = detect_outliers(sid, "t", "x", method="iqr")
    assert res["outlier_count"] == 0 and res["outliers"] == []
    for method in ("z_score", "mad"):
        assert detect_outliers(sid, "t", "x", method=method)["outlier_count"] == 0
    # [1,3,3,5] -> q25=2.5, q75=3.5, fences [1.0, 5.0] exactly (endpoints 1 and 5 are inliers).
    # Fence values below come from unscaled percentile arithmetic: q25=3, q75=5 -> [0.0, 8.0].
    _session(sid).register_dataset("t2", pa.table({"x": [1.0, 3.0, 3.0, 5.0, 100.0]}))
    res = detect_outliers(sid, "t2", "x", method="iqr")
    assert res["outlier_count"] == 1
    assert res["outliers"][0]["lower_bound"] == 0.0 and res["outliers"][0]["upper_bound"] == 8.0
    json.dumps(res, allow_nan=False)


def test_scaling_is_exact_power_of_two_and_json_safe_on_extremes():
    sid = "p1a_r3_extremes"
    _session(sid).register_dataset("t", pa.table({"x": [-1.7e308, -1.7e308, -1.7e308, 1.7e308]}))
    for method in ("z_score", "iqr", "mad", "isolation_forest"):
        res = detect_outliers(sid, "t", "x", method=method)
        json.dumps(res, allow_nan=False)
    # tiny magnitudes keep working (exact power-of-two scale up)
    _session(sid).register_dataset("tiny", pa.table({"x": [1e-200, 1e-200, 1.1e-200, 1.2e-200, 1e-190]}))
    res = detect_outliers(sid, "tiny", "x", method="mad")
    assert res["evaluable"] is True and 1e-190 in {item["value"] for item in res["outliers"]}
    json.dumps(res, allow_nan=False)


def test_schema_uses_independent_cursor_under_session_lock():
    import threading
    from app.cluster.session_manager import _SessionConn
    from app.operators.business_report import _schema

    class TrackingLock:
        def __init__(self):
            self._lock = threading.Lock()
            self.held = False

        def __enter__(self):
            self._lock.acquire()
            self.held = True
            return self

        def __exit__(self, *exc):
            self.held = False
            self._lock.release()

    sid = "p1a_r4_schema_lock"
    sess = _session(sid)
    sess.register_dataset("t", pa.table({"a": [1, 2], "b": [1.0, 2.0]}))
    tracker = TrackingLock()
    seen = []
    orig_cursor = _SessionConn.cursor if "cursor" in _SessionConn.__dict__ else None

    def cursor(self):
        seen.append(tracker.held)
        return self._con.cursor()

    sess._lock = tracker
    mp = pytest.MonkeyPatch()
    mp.setattr(_SessionConn, "cursor", cursor, raising=False)
    try:
        _, schema = _schema(sid, "t")
    finally:
        mp.undo()
        sess._lock = tracker._lock
    assert orig_cursor is None
    assert [r["column_name"] for r in schema] == ["a", "b"]
    assert seen == [True]
    assert not tracker.held


def test_schema_keeps_external_access_enabled():
    from app.operators.business_report import _schema

    sid = "p1a_r4_external_access"
    sess = _session(sid)
    pa_tbl = pa.table({"x": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0], "d": list(range(12))})
    sess.register_dataset("t", pa_tbl)
    con = sess.get_duckdb_conn()
    before = con.execute("SELECT current_setting('enable_external_access')").fetchone()[0]
    _schema(sid, "t")
    after = con.execute("SELECT current_setting('enable_external_access')").fetchone()[0]
    assert before is True and after is True


def test_schema_survives_unlocked_select_between_description_and_fetchall():
    from app.cluster.session_manager import _SessionConn
    from app.operators.business_report import _schema

    sid = "p1a_r4_schema_interleave"
    sess = _session(sid)
    columns = {f"c_{i:04d}": [1.0, 2.0] for i in range(2500)}
    columns["latency"] = [1.0, 2.0]
    sess.register_dataset("wide", pa.table(columns))
    sess.register_dataset("other", pa.table({"x": [1.0, 2.0, 3.0, 4.0, 100.0]}))
    con = sess.get_duckdb_conn()
    calls = []

    class Res:
        def __init__(self, real):
            self._real = real

        @property
        def description(self):
            desc = self._real.description
            # unlocked operators on the shared connection between description and fetchall
            calls.append(detect_outliers(sid, "other", "x", method="z_score", threshold=1.5))
            calls.append(con.execute("SELECT 1").fetchone())
            return desc

        def fetchall(self):
            return self._real.fetchall()

    class Cur:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *a, **k):
            return Res(self._real.execute(sql, *a, **k))

        def register(self, *a, **k):
            return self._real.register(*a, **k)

        def close(self):
            self._real.close()

    mp = pytest.MonkeyPatch()
    mp.setattr(_SessionConn, "cursor", lambda self: Cur(self._con.cursor()), raising=False)
    try:
        _, schema = _schema(sid, "wide")
    finally:
        mp.undo()
    assert len(calls) == 2 and calls[1] == (1,)
    assert len(schema) == 2501


def test_mad_no_underflow_or_overflow_on_huge_dynamic_range():
    sid = "p1a_r4_mad_range"
    _session(sid).register_dataset("t", pa.table({"x": [1e-200, 1e-200, 2e-200, 2e-200, 1e308]}))
    res = detect_outliers(sid, "t", "x", method="mad")
    assert res["evaluable"] is True and res["outlier_count"] == 1
    assert [item["value"] for item in res["outliers"]] == [1e308]
    assert res["baseline_mad"] == 1e-200
    json.dumps(res, allow_nan=False)
    _assert_json_safe(res)


def test_mad_two_cluster_modified_z_magnitude():
    a, b = -8.799999999999999e307, -8.799999999999998e307
    sid = "p1a_r4_mad_clusters"
    _session(sid).register_dataset("t", pa.table({"x": [a, a, b, b, 1.7e308]}))
    res = detect_outliers(sid, "t", "x", method="mad")
    assert res["evaluable"] is True and res["outlier_count"] == 1
    assert res["outliers"][0]["value"] == 1.7e308
    assert res["outliers"][0]["modified_z_score"] == pytest.approx(1.74e16, rel=0.05)
    json.dumps(res, allow_nan=False)


def test_isolation_forest_detects_spike_above_float32_range():
    sid = "p1a_r4_if_float32"
    _session(sid).register_dataset("t", pa.table({"x": [1e40] * 100 + [5e40]}))
    res = detect_outliers(sid, "t", "x", method="isolation_forest")
    assert 5e40 in [item["value"] for item in res["outliers"]]
    json.dumps(res, allow_nan=False)


def test_openapi_documents_outlier_evaluable_contract():
    schema = app.openapi()["components"]["schemas"]
    for model, field in (("AnalysisResponse", "statistics"), ("InsightItem", "details")):
        desc = schema[model]["properties"][field]["description"]
        assert "evaluable=false" in desc and "non_finite_dropped" in desc


def test_schema_concurrent_with_run_duckdb_sql_never_loses_result_set():
    import threading
    from app.operators.business_report import _schema
    from app.operators.sandbox import run_duckdb_sql

    sid = "p1a_r3_schema_concurrent"
    n = 8
    columns = {f"c_{i:03d}": [float(i)] * n for i in range(300)}
    _session(sid).register_dataset("wide", pa.table(columns))
    errors = []

    def describe_loop():
        try:
            for _ in range(40):
                _, schema = _schema(sid, "wide")
                assert len(schema) == 300
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def select_loop():
        try:
            for _ in range(40):
                run_duckdb_sql(sid, 'SELECT * FROM "wide"', limit=5, governed=True, endorsed_only=False, record_trail=False)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=describe_loop) for _ in range(2)] + [threading.Thread(target=select_loop) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors[:3]


def test_discover_report_keeps_external_access_enabled_full_flow():
    sid = "p1a_r5_external_access"
    sess = _session(sid)
    sess.register_dataset("t", pa.table({
        "amount": [float(i) for i in range(1, 13)],
        "order_date": [dt.date(2024, 1, 1) + dt.timedelta(days=30 * i) for i in range(12)],
    }))
    con = sess.get_duckdb_conn()
    rep = discover_report(sid, "t")
    assert rep["periods"] is not None and rep["suggestions"]["time_column"] == "order_date"
    assert con.execute("SELECT current_setting('enable_external_access')").fetchone()[0] is True


def test_discover_report_table_name_is_case_insensitive_via_rest():
    sid = "p1a_r5_case"
    _session(sid).register_dataset("Sales", pa.table({
        "amount": [float(i) for i in range(1, 13)],
        "order_date": [dt.date(2024, 1, 1) + dt.timedelta(days=30 * i) for i in range(12)],
    }))
    resp = client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": "sales"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["suggestions"]["metric"] == "amount"
    assert any(c["column"] == "amount" for c in resp.json()["metric_candidates"])


def test_mad_subnormal_and_tiny_baselines_are_preserved():
    sid = "p1a_r5_mad_tiny"
    u = float(np.nextafter(0.0, 1.0))
    _session(sid).register_dataset("sub", pa.table({"x": [u, u, 2 * u, 2 * u, 1e308]}))
    res = detect_outliers(sid, "sub", "x", method="mad")
    assert res["evaluable"] is True and res["outlier_count"] == 1
    assert res["outliers"][0]["value"] == 1e308
    assert res["baseline_median"] == 2 * u and res["baseline_mad"] == u
    _assert_json_safe(res)

    _session(sid).register_dataset("tiny", pa.table({"x": [1e-200, 1e-200, 2e-200, 2e-200, 1e308]}))
    res = detect_outliers(sid, "tiny", "x", method="mad")
    assert res["evaluable"] is True and res["outlier_count"] == 1
    assert res["baseline_median"] == 2e-200 and res["baseline_mad"] == 1e-200
    _assert_json_safe(res)


def test_discover_report_blocks_external_file_replacement_scan(tmp_path):
    csv_file = tmp_path / "secret_external.csv"
    csv_file.write_text("col_a,col_b\n1,2\n", encoding="utf-8")
    mgr = SessionManager()
    sid = "p1a-no-external-scan"
    mgr.get_or_create_session(sid)
    try:
        with pytest.raises(ValueError, match="数据表不存在"):
            discover_report(sid, str(csv_file))
    finally:
        mgr.drop_session(sid)


def _report_frame(extra=None):
    cols = {
        "amount": [float(i) for i in range(1, 13)],
        "order_date": [dt.date(2024, 1, 1) + dt.timedelta(days=30 * i) for i in range(12)],
    }
    cols.update(extra or {})
    return pa.table(cols)


def test_discover_report_sandboxes_sql_views_external_rejected_memory_allowed(tmp_path):
    csv_file = tmp_path / "ext_secret.csv"
    csv_file.write_text("amount,order_date\n1,2024-01-01\n2,2024-02-01\n", encoding="utf-8")
    sid = "p1a_fix_views"
    sess = _session(sid)
    sess.register_dataset("t", _report_frame())
    con = sess.get_duckdb_conn()
    con.execute(f"CREATE VIEW ext_v AS SELECT * FROM read_csv_auto('{csv_file.as_posix()}')")
    con.execute("CREATE TEMP VIEW mem_v AS SELECT * FROM t")
    with pytest.raises(ValueError, match="数据表不存在"):
        discover_report(sid, "ext_v")
    resp = client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": "EXT_V"})
    assert resp.status_code == 400, resp.text
    assert "ext_secret" not in resp.text
    ok = client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": "mem_v"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["suggestions"]["metric"] == "amount"


@pytest.mark.parametrize("name,values", [
    ("all_inf", [float("inf")] * 12),
    ("all_nan", [float("nan")] * 12),
    ("pm_max", [1e308, -1e308] * 6),
    ("const_max", [1e308] * 12),
])
def test_rest_mad_discover_survives_pre_eda_overflow(name, values):
    sid = f"p1a_fix_mad_{name}"
    _session(sid).register_dataset(name, pa.table({
        "x": values,
        "g": [["a", "b", "c"][i % 3] for i in range(12)],
        "d": [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(12)],
    }))
    resp = client.post("/api/v1/insights/discover", json={"session_id": sid, "dataset_name": name, "outlier_method": "mad"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    json.dumps(body, allow_nan=False)
    assert body["dataset_name"] == name


def test_discover_insights_missing_table_still_raises_catalog_error():
    import duckdb

    sid = "p1a_fix_mad_missing"
    _session(sid)
    with pytest.raises((duckdb.CatalogException, ValueError)):
        discover_insights(sid, "nope", outlier_method="mad")


@pytest.mark.parametrize("hook", ["_describe", "_profile_columns"])
def test_discover_report_single_snapshot_under_concurrent_reregistration(hook):
    import threading
    import app.operators.business_report as br

    sid = f"p1a_fix_snapshot_{hook}"
    sess = _session(sid)
    sess.register_dataset("t", _report_frame({"qty": [float(i) for i in range(12)]}))
    other = pa.table({"brand_new": [1.0, 2.0, 3.0], "brand_date": [dt.date(2025, 1, 1)] * 3})
    errors, threads = [], []
    real = getattr(br, hook)

    def swap():
        try:
            sess.register_dataset("t", other)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def wrapped(*args, **kwargs):
        out = real(*args, **kwargs)
        th = threading.Thread(target=swap)
        th.start()
        threads.append(th)
        return out

    mp = pytest.MonkeyPatch()
    mp.setattr(br, hook, wrapped)
    try:
        rep = discover_report(sid, "t")
    finally:
        mp.undo()
        for th in threads:
            th.join(30)
    assert not errors, errors
    cols = [c["column"] for c in rep["metric_candidates"]]
    assert [r["column_name"] for r in rep["columns"]] == ["amount", "order_date", "qty"]
    assert {"amount", "qty"} <= set(cols) and "brand_new" not in cols
    assert rep["suggestions"]["time_column"] == "order_date" and rep["periods"] is not None


def test_discover_report_case_variant_reregistration_uses_latest():
    sid = "p1a_fix_case_latest"
    sess = _session(sid)
    sess.register_dataset("Sales", _report_frame({"v1": [1.0] * 12}))
    sess.register_dataset("sales", _report_frame({"v2": [1.0] * 12}))
    sess.register_dataset("Sales", _report_frame({"v3": [1.0] * 12}))
    for name in ("Sales", "sales", "SALES"):
        rep = discover_report(sid, name)
        assert [c["column_name"] for c in rep["columns"]] == ["amount", "order_date", "v3"], name


def _ext_access(con):
    return con.execute("SELECT current_setting('enable_external_access')").fetchone()[0]


def test_external_fn_regex_function_call_only():
    from app.operators.sandbox import _EXTERNAL_FN

    for sql in ("SELECT * FROM read_csv('x')", "SELECT * FROM \"read_csv\"('x')", "SELECT * FROM read_csv ('x')",
                "SELECT * FROM main.read_csv('x')", "SELECT * FROM read_csv/*c*/('x')",
                "SELECT * FROM read_csv -- c\n('x')", "SELECT * FROM READ_PARQUET('x')"):
        assert _EXTERNAL_FN.search(sql), sql
    for sql in ('SELECT "read_csv", y FROM "v_read"', 'SELECT COUNT("read_csv") FROM "v_read"',
                'SELECT TRY_CAST("read_csv" AS DATE) FROM "v_read"'):
        assert not _EXTERNAL_FN.search(sql), sql


def test_view_with_read_csv_column_discover_and_sql_ok():
    from app.operators.sandbox import run_duckdb_sql

    sid = "p1a_fix_readcsv_col"
    sess = _session(sid)
    sess.register_dataset("base", _report_frame({"read_csv": [float(i) for i in range(12)], "y": [1.0] * 12}))
    sess.get_duckdb_conn().execute('CREATE VIEW v_read AS SELECT read_csv, y, order_date AS dt FROM base')
    rep = discover_report(sid, "v_read")
    assert "read_csv" in [c["column_name"] for c in rep["columns"]]
    resp = client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": "v_read"})
    assert resp.status_code == 200, resp.text
    assert "read_csv" in [c["column_name"] for c in resp.json()["columns"]]
    out = run_duckdb_sql(sid, 'SELECT COUNT("read_csv") AS n FROM "v_read"', record_trail=False)
    assert out["row_count"] == 1 and 12 in (out["data"][0].values() if isinstance(out["data"][0], dict) else out["data"][0])
    for bad in ("SELECT * FROM read_csv('x.csv')", "SELECT * FROM \"read_csv\"('x.csv')",
                "SELECT * FROM read_csv/*c*/('x.csv')"):
        with pytest.raises(PermissionError):
            run_duckdb_sql(sid, bad, record_trail=False)


def test_discover_view_keeps_shared_connection_external_access(tmp_path):
    csv_file = tmp_path / "dag.csv"
    csv_file.write_text("amount,order_date\n1,2024-01-01\n2,2024-02-01\n", encoding="utf-8")
    sid = "p1a_fix_ext_access"
    sess = _session(sid)
    sess.register_dataset("t", _report_frame())
    con = sess.get_duckdb_conn()
    con.execute(f"CREATE VIEW ext_v AS SELECT * FROM read_csv_auto('{csv_file.as_posix()}')")
    con.execute("CREATE VIEW nested_ext_v AS SELECT * FROM ext_v")
    con.execute("CREATE VIEW v_mem AS SELECT * FROM t")
    assert _ext_access(con) is True
    assert client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": "v_mem"}).status_code == 200
    for name in ("ext_v", "nested_ext_v"):
        assert client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": name}).status_code == 400
        with pytest.raises(ValueError, match="数据表不存在"):
            discover_report(sid, name)
    assert _ext_access(con) is True
    assert len(con.execute(f"SELECT * FROM read_csv_auto('{csv_file.as_posix()}')").fetchall()) == 2


def test_discover_memory_view_snapshot_under_concurrent_reregistration():
    import threading
    import app.operators.business_report as br

    sid = "p1a_fix_view_snapshot"
    sess = _session(sid)
    sess.register_dataset("t", _report_frame({"qty": [float(i) for i in range(12)]}))
    sess.get_duckdb_conn().execute("CREATE VIEW v_snap AS SELECT * FROM t")
    other = pa.table({"brand_new": [1.0, 2.0, 3.0]})
    errors, threads = [], []
    real = br._profile_columns

    def wrapped(*args, **kwargs):
        out = real(*args, **kwargs)

        def swap():
            try:
                sess.register_dataset("t", other)
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        th = threading.Thread(target=swap)
        th.start()
        threads.append(th)
        return out

    mp = pytest.MonkeyPatch()
    mp.setattr(br, "_profile_columns", wrapped)
    try:
        rep = discover_report(sid, "v_snap")
    finally:
        mp.undo()
        for th in threads:
            th.join(30)
    assert not errors, errors
    assert [r["column_name"] for r in rep["columns"]] == ["amount", "order_date", "qty"]
    assert rep["periods"] is not None


def test_malicious_temp_external_view_does_not_fall_back_to_persistent(tmp_path):
    csv_file = tmp_path / "shadow.csv"
    csv_file.write_text("amount,order_date\n1,2024-01-01\n", encoding="utf-8")
    sid = "p1a_fix_shadow"
    sess = _session(sid)
    sess.register_dataset("t", _report_frame())
    con = sess.get_duckdb_conn()
    con.execute("CREATE VIEW shadowed AS SELECT * FROM t")
    con.execute(f"CREATE TEMP VIEW shadowed AS SELECT * FROM read_csv_auto('{csv_file.as_posix()}')")
    with pytest.raises(ValueError, match="数据表不存在"):
        discover_report(sid, "shadowed")
    assert client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": "shadowed"}).status_code == 400
    assert _ext_access(con) is True


def test_discover_bare_registered_relation_rejected(tmp_path):
    csv_file = tmp_path / "bare.csv"
    csv_file.write_text("amount,order_date\n1,2024-01-01\n", encoding="utf-8")
    sid = "p1a_fix_bare_reg"
    con = _session(sid).get_duckdb_conn()
    con.register("r", con.read_csv(csv_file.as_posix()))
    with pytest.raises(ValueError, match="数据表不存在"):
        discover_report(sid, "r")


def _discover(sid, name):
    return client.post("/api/v1/reports/discover", json={"session_id": sid, "dataset_name": name})


def _dated_base(con, name, start):
    con.execute(f"CREATE TABLE {name} AS SELECT i::DOUBLE AS amount, DATE '{start}' AS order_date FROM range(1, 13) t(i)")


def test_temp_view_shadowing_persistent_base_is_replayed_not_overridden():
    sid = "p1a_native_shadow"
    con = _session(sid).get_duckdb_conn()
    _dated_base(con, "base", "2024-01-01")
    con.execute("CREATE TEMP VIEW base AS SELECT amount, order_date + INTERVAL 2 MONTH AS order_date FROM memory.main.base")
    con.execute("CREATE VIEW v_upper AS SELECT * FROM base")
    resp = _discover(sid, "v_upper")
    assert resp.status_code == 200, resp.text
    assert resp.json()["periods"]["current_start"] == "2024-03-01"


def test_qualified_persistent_ref_and_view_over_temp_view_replay_in_one_pass():
    sid = "p1a_native_mixed"
    con = _session(sid).get_duckdb_conn()
    _dated_base(con, "base", "2024-01-01")
    _dated_base(con, "tv_src", "2024-04-01")
    con.execute("CREATE TEMP VIEW base AS SELECT amount, order_date + INTERVAL 2 MONTH AS order_date FROM memory.main.base")
    con.execute("CREATE TEMP VIEW tv_dep AS SELECT * FROM tv_src")
    con.execute("CREATE VIEW v_qual AS SELECT * FROM memory.main.base")
    con.execute("CREATE VIEW v_over_tv AS SELECT * FROM tv_dep")
    r = _discover(sid, "v_qual")
    assert r.status_code == 200, r.text
    assert r.json()["periods"]["current_start"] == "2024-01-01"
    r = _discover(sid, "v_over_tv")
    assert r.status_code == 200, r.text
    assert r.json()["periods"]["current_start"] == "2024-04-01"


def test_native_variant_hugeint_timetz_preserved_in_view_sandbox():
    sid = "p1a_native_types"
    con = _session(sid).get_duckdb_conn()
    con.execute("CREATE TABLE nat(amount DOUBLE, order_date DATE, v VARIANT, h HUGEINT, tz TIME WITH TIME ZONE)")
    con.execute("INSERT INTO nat SELECT i::DOUBLE, DATE '2024-01-01' + (i * 30)::INT, "
                "CASE i % 3 WHEN 0 THEN NULL WHEN 1 THEN i::VARIANT ELSE 's'::VARIANT END, "
                "i::HUGEINT * 1000000000000000000000, TIMETZ '10:00:00+02' FROM range(1, 13) t(i)")
    con.execute("CREATE VIEW v_native AS SELECT * FROM nat")
    resp = _discover(sid, "v_native")
    assert resp.status_code == 200, resp.text
    types = {c["column_name"]: c["column_type"] for c in resp.json()["columns"]}
    assert (types["v"], types["h"], types["tz"]) == ("VARIANT", "HUGEINT", "TIME WITH TIME ZONE")
    assert _ext_access(con) is True


def test_malicious_temp_external_view_shadowing_persistent_base_rejects_upper_view(tmp_path):
    csv_file = tmp_path / "shadow_base.csv"
    csv_file.write_text("amount,order_date\n1,2024-01-01\n", encoding="utf-8")
    sid = "p1a_native_malicious"
    con = _session(sid).get_duckdb_conn()
    _dated_base(con, "base", "2024-01-01")
    con.execute(f"CREATE TEMP VIEW base AS SELECT * FROM read_csv_auto('{csv_file.as_posix()}')")
    con.execute("CREATE VIEW v_upper AS SELECT * FROM base")
    assert _discover(sid, "v_upper").status_code == 400
    with pytest.raises(ValueError, match="数据表不存在"):
        discover_report(sid, "v_upper")
    assert _ext_access(con) is True


def test_view_over_table_with_generated_columns_and_sequence_default_returns_200():
    sid = "p1a_plain_col_mirror"
    con = _session(sid).get_duckdb_conn()
    con.execute("CREATE SEQUENCE p1a_order_seq START 100")
    con.execute(
        "CREATE TABLE gen_seq_base ("
        "id INTEGER DEFAULT nextval('p1a_order_seq'), "
        "amount DOUBLE, "
        "doubled DOUBLE GENERATED ALWAYS AS (amount * 2) VIRTUAL, "
        "tz TIME WITH TIME ZONE, "
        "order_date DATE)"
    )
    con.execute(
        "INSERT INTO gen_seq_base (amount, tz, order_date) "
        "SELECT i::DOUBLE * 10.0, TIMETZ '01:02:03-05:00', DATE '2024-01-01' + (i * 15)::INT "
        "FROM range(1, 13) t(i)"
    )
    con.execute("CREATE VIEW v_gen_seq AS SELECT id, amount, doubled, tz, order_date FROM gen_seq_base")
    resp = _discover(sid, "v_gen_seq")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    types = {c["column_name"]: c["column_type"] for c in body["columns"]}
    assert types["id"] == "INTEGER"
    assert types["doubled"] == "DOUBLE"
    assert types["tz"] == "TIME WITH TIME ZONE"
    assert body["periods"] is not None
    assert _ext_access(con) is True


def test_replay_views_word_boundary_does_not_deadlock_prefix_view_names():
    sid = "p1a_word_boundary_views"
    con = _session(sid).get_duckdb_conn()
    _dated_base(con, "src_tbl", "2024-02-01")
    # Persistent view `vv` has no dependency on temp view `v`; `v` reads `vv`.
    # Even with a persistent table `v` present (making `v` a shadowed name),
    # `vv` must not falsely wait on `v` due to substring matching (`v` in `vv` or `VIEW`).
    _dated_base(con, "v", "2024-01-01")
    con.execute("CREATE VIEW vv AS SELECT amount, order_date FROM src_tbl")
    con.execute("CREATE TEMP VIEW v AS SELECT amount * 2 AS amount, order_date FROM vv")
    r_vv = _discover(sid, "vv")
    assert r_vv.status_code == 200, r_vv.text
    assert r_vv.json()["periods"]["current_start"] == "2024-02-01"
    r_v = _discover(sid, "v")
    assert r_v.status_code == 200, r_v.text
    assert r_v.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True


def test_view_sandbox_preserves_column_collate_and_ignores_collate_in_defaults():
    from app.operators.business_report import _extract_column_collations

    sid = "p1a_collate_mirror"
    con = _session(sid).get_duckdb_conn()
    con.execute("CREATE SEQUENCE p1a_collate_seq START 1")
    con.execute(
        "CREATE TABLE col_base ("
        "id INTEGER DEFAULT nextval('p1a_collate_seq'), "
        "category VARCHAR COLLATE NOCASE, "
        "tag VARCHAR COLLATE NOACCENT.NOCASE, "
        '"a, (b)" VARCHAR COLLATE NOCASE NOT NULL, '
        "note VARCHAR DEFAULT 'COLLATE POSIX', "
        "amount DOUBLE, "
        "doubled DOUBLE GENERATED ALWAYS AS (amount * 2) VIRTUAL, "
        "order_date DATE)"
    )
    for m, cat, tag in ((1, "retail", "Café"), (2, "RETAIL", "cafe")):
        con.execute(
            "INSERT INTO col_base (category, tag, \"a, (b)\", amount, order_date) "
            f"SELECT '{cat}', '{tag}', 'x', i::DOUBLE, DATE '2024-0{m}-01' FROM range(1, 7) t(i)"
        )
    con.execute("CREATE VIEW v_cat AS SELECT * FROM col_base WHERE category = 'retail'")
    con.execute("CREATE VIEW v_tag AS SELECT * FROM col_base WHERE tag = 'cafe'")
    for name in ("v_cat", "v_tag"):
        resp = _discover(sid, name)
        assert resp.status_code == 200, resp.text
        assert resp.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True

    tsql = con.execute("SELECT sql FROM duckdb_tables() WHERE table_name = 'col_base'").fetchone()[0]
    assert _extract_column_collations(tsql) == {
        "category": "NOCASE", "tag": "NOACCENT.NOCASE", "a, (b)": "NOCASE"}
    synthetic = (
        'CREATE TABLE t(x VARCHAR DEFAULT(\'a, COLLATE NOCASE\'), y INTEGER CHECK(y > 0), '
        '"c""d" VARCHAR /* COLLATE X */ COLLATE "NOACCENT.NOCASE" DEFAULT(\'z\'), '
        'w VARCHAR CHECK(w COLLATE NOCASE = \'a\'), PRIMARY KEY(x), q VARCHAR COLLATE a.b -- COLLATE c\n);'
    )
    assert _extract_column_collations(synthetic) == {'c"d': '"NOACCENT.NOCASE"', "q": "a.b"}


def test_view_ref_ignores_string_literals_comments_and_aliases_but_keeps_real_deps():
    from app.operators.business_report import _view_body_refs_unqualified as refs

    assert not refs("CREATE VIEW vv AS SELECT 'v' AS label, 'a''v''b' AS esc, /* v */ amount AS v FROM t -- v", "v")
    assert not refs("CREATE VIEW vv AS SELECT $$v$$ AS x, 'foo v bar' AS y FROM base AS v", "v")
    assert refs('CREATE VIEW x AS SELECT * FROM "v"', "v")
    assert refs("CREATE VIEW x AS SELECT * FROM v", "v")
    assert refs("CREATE VIEW x AS SELECT 'q' AS l FROM v", "v")

    sid = "p1a_literal_views"
    con = _session(sid).get_duckdb_conn()
    _dated_base(con, "src_tbl", "2024-02-01")
    _dated_base(con, "v", "2024-01-01")
    con.execute(
        "CREATE VIEW vv AS SELECT 'v' AS label, 'a''v''b' AS esc, amount AS v, order_date, amount "
        "/* v */ FROM src_tbl"
    )
    con.execute("CREATE TEMP VIEW v AS SELECT amount * 2 AS amount, order_date FROM vv")
    con.execute("CREATE VIEW v_uses_v AS SELECT * FROM v")
    for name in ("vv", "v", "v_uses_v"):
        r = _discover(sid, name)
        assert r.status_code == 200, r.text
        assert r.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True


def test_view_ref_quoted_table_name_containing_as_is_atomic_token():
    from app.operators.business_report import _view_body_refs_unqualified as refs

    def body(frm):
        return f"CREATE VIEW forward_view AS SELECT amount, order_date FROM {frm}"

    assert refs(body('"as sales"'), "as sales")
    assert refs(body('main."as sales"'), "as sales")
    assert refs(body('"temp".main."as sales"'), "as sales")
    assert not refs(body('memory.main."as sales"'), "as sales")
    assert not refs(body('analytics."as sales"'), "as sales")
    assert not refs('CREATE VIEW d AS SELECT "net sales amount" AS amount, "sales" AS raw_sales, order_date FROM src', "sales")
    assert not refs("CREATE VIEW d AS SELECT 'v' AS label, 'a''v''b' AS esc, $$v$$, /* v */ amount AS v FROM t -- v", "v")
    assert refs("CREATE VIEW d AS SELECT * FROM base, v", "v")
    assert refs("CREATE VIEW d AS SELECT * FROM a JOIN b ON a.id = b.id, v", "v")
    assert refs('CREATE VIEW d AS SELECT * FROM a INNER JOIN "temp".main.v ON a.id = v.id', "v")
    assert refs('CREATE VIEW d AS SELECT * FROM (v JOIN b ON v.id = b.id)', "v")
    assert refs('CREATE VIEW d AS SELECT * FROM t WHERE id IN (SELECT id FROM "as sales")', "as sales")
    assert refs('CREATE VIEW d AS SELECT my FROM "my""view"', 'my"view')
    assert not refs("CREATE VIEW d AS SELECT EXTRACT(YEAR FROM v) AS y, TRIM('x' FROM v) AS t FROM base", "v")
    assert not refs("CREATE VIEW d AS SELECT * FROM v(1)", "v")

    sid = "p1a_quoted_as_table"
    con = _session(sid).get_duckdb_conn()
    con.execute('CREATE TABLE "as sales" (old_amount DOUBLE, order_date DATE)')
    con.execute("INSERT INTO \"as sales\" SELECT i::DOUBLE, DATE '2024-01-01' FROM range(1, 13) t(i)")
    _dated_base(con, "provider", "2024-02-01")
    con.execute('CREATE TEMP VIEW "as sales" AS SELECT amount, order_date FROM provider')
    con.execute('CREATE VIEW forward_view AS SELECT amount, order_date FROM "as sales"')
    resp = _discover(sid, "forward_view")
    assert resp.status_code == 200, resp.text
    assert resp.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True


def test_quoted_multiword_column_and_same_name_column_do_not_trigger_mutual_wait():
    from app.operators.business_report import _view_body_refs_unqualified as refs

    sid = "p1a_quoted_cols"
    con = _session(sid).get_duckdb_conn()
    _dated_base(con, "sales", "2024-01-01")
    con.execute(
        'CREATE TABLE src_detail ("net sales amount" DOUBLE, "sales" DOUBLE, order_date DATE)')
    con.execute("INSERT INTO src_detail SELECT i::DOUBLE, i::DOUBLE, DATE '2024-02-01' FROM range(1, 13) t(i)")
    vsql = ('CREATE VIEW detail_view AS SELECT "net sales amount" AS amount, "sales" AS raw_sales, '
            'order_date FROM src_detail')
    con.execute(vsql)
    con.execute("CREATE TEMP VIEW sales AS SELECT amount, order_date FROM detail_view")
    assert refs(vsql, "sales") is False
    for name in ("detail_view", "sales"):
        resp = _discover(sid, name)
        assert resp.status_code == 200, resp.text
        assert resp.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True


def test_local_cte_same_name_as_shadowed_temp_view_does_not_deadlock():
    from app.operators.business_report import _view_body_refs_unqualified as refs

    def body(sql):
        return f"CREATE VIEW detail_view AS {sql}"

    assert refs(body("WITH sales AS (SELECT * FROM src) SELECT * FROM sales"), "sales") is False
    assert refs(body("WITH sales AS (SELECT * FROM sales) SELECT * FROM sales"), "sales") is True
    assert refs(body("WITH RECURSIVE sales(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM sales WHERE n < 3) "
                     "SELECT * FROM sales"), "sales") is False
    assert refs(body("WITH sales AS (SELECT * FROM src) SELECT * FROM main.sales"), "sales") is True
    assert refs(body("WITH sales AS (SELECT * FROM src) SELECT * FROM temp.main.sales"), "sales") is True
    assert refs(body("SELECT * FROM (WITH sales AS (SELECT 1 AS x) SELECT * FROM sales) q JOIN sales ON TRUE"),
                "sales") is True
    assert refs(body("WITH a AS (SELECT * FROM sales), sales AS (SELECT * FROM src) SELECT * FROM sales"),
                "sales") is True
    assert refs(body("WITH a(x) AS MATERIALIZED (SELECT 1), sales AS (SELECT * FROM src) SELECT * FROM a, sales"),
                "sales") is False
    assert refs(body("SELECT CAST(x AS TIME WITH TIME ZONE) AS t FROM sales"), "sales") is True
    assert refs(body("SELECT CAST(x AS TIMESTAMP WITH TIME ZONE) AS t FROM sales"), "sales") is True

    sid = "p1a_local_cte"
    con = _session(sid).get_duckdb_conn()
    _dated_base(con, "sales", "2024-01-01")
    _dated_base(con, "src", "2024-02-01")
    con.execute("CREATE VIEW detail_view AS WITH sales AS (SELECT amount, order_date FROM src) "
                "SELECT amount, order_date FROM sales")
    con.execute("CREATE TEMP VIEW sales AS SELECT amount, order_date FROM detail_view")
    for name in ("detail_view", "sales"):
        resp = _discover(sid, name)
        assert resp.status_code == 200, resp.text
        assert resp.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True


def test_temp_view_waits_for_other_shadowed_temp_view_before_binding():
    sid = "p1a_temp_to_temp"
    con = _session(sid).get_duckdb_conn()
    con.execute("CREATE TABLE z_shadow (old_amount DOUBLE, order_date DATE)")
    con.execute("INSERT INTO z_shadow SELECT i::DOUBLE, DATE '2024-01-01' FROM range(1, 13) t(i)")
    _dated_base(con, "provider_src", "2024-02-01")
    con.execute("CREATE VIEW provider AS SELECT amount, order_date FROM provider_src")
    con.execute("CREATE TEMP VIEW z_shadow AS SELECT amount, order_date FROM provider")
    con.execute("CREATE TEMP VIEW a_top AS SELECT amount, order_date FROM z_shadow")
    resp = _discover(sid, "a_top")
    assert resp.status_code == 200, resp.text
    assert resp.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True


def test_recursive_cte_anchor_outer_dependency_waits_for_shadowed_temp_view():
    from app.operators.business_report import _view_body_refs_unqualified as refs

    def body(sql):
        return f"CREATE VIEW detail_view AS {sql}"

    def rec(inner):
        return body(f"WITH RECURSIVE sales(n) AS ({inner}) SELECT * FROM sales")

    assert refs(rec("SELECT n FROM sales UNION ALL SELECT n FROM sales WHERE FALSE"), "sales") is True
    assert refs('CREATE VIEW a_detail(amount, order_date) AS WITH RECURSIVE sales (amount, order_date) AS '
                '(SELECT sales.amount, sales.order_date FROM sales UNION ALL SELECT amount, order_date '
                'FROM sales WHERE (1 = 0)) SELECT amount, order_date FROM sales', "sales") is True
    assert refs(rec("SELECT n FROM (SELECT 1 AS n UNION ALL SELECT 2) q JOIN sales ON TRUE "
                    "UNION ALL SELECT n + 1 FROM sales WHERE n < 3"), "sales") is True
    assert refs(rec("SELECT 1 UNION ALL SELECT n FROM sales UNION ALL SELECT n + 1 FROM sales WHERE n < 3"),
                "sales") is True
    assert refs(rec("SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT n + 1 FROM sales WHERE n < 3"), "sales") is False
    assert refs(rec("SELECT 1 UNION ALL (SELECT n FROM sales UNION ALL SELECT n FROM sales)"), "sales") is False
    assert refs(rec("SELECT 1 AS n UNION ALL BY NAME SELECT n FROM sales"), "sales") is True
    assert refs(rec("SELECT 1 INTERSECT SELECT n FROM sales"), "sales") is True
    assert refs(rec("SELECT 1 EXCEPT SELECT n FROM sales"), "sales") is True
    assert refs(rec("SELECT 1 UNION ALL SELECT 2 EXCEPT SELECT n FROM sales"), "sales") is True
    assert refs(rec("SELECT 1 UNION ALL SELECT n FROM sales INTERSECT SELECT 2"), "sales") is False
    assert refs(body("WITH RECURSIVE sales AS (SELECT * FROM sales) SELECT * FROM sales"), "sales") is True
    assert refs(body("WITH RECURSIVE sales AS (SELECT * FROM src) SELECT * FROM sales"), "sales") is False
    assert refs(rec("(SELECT 1 UNION ALL SELECT n + 1 FROM sales WHERE n < 3)"), "sales") is False
    assert refs(body("WITH RECURSIVE sales(n) AS ((SELECT 1 UNION ALL SELECT n + 1 FROM sales WHERE n < 3)) "
                     "SELECT * FROM sales"), "sales") is False
    assert refs(rec("SELECT 1 UNION ALL SELECT n FROM main.sales"), "sales") is True
    assert refs(rec("SELECT 1 UNION ALL WITH x AS (SELECT n FROM sales) SELECT n FROM x"), "sales") is False
    assert refs(rec("SELECT * FROM (WITH sales AS (SELECT 1 AS n) SELECT * FROM sales) q "
                    "UNION ALL SELECT n FROM sales"), "sales") is False
    assert refs(rec("SELECT * FROM (WITH x AS (SELECT 1 AS n) SELECT n FROM x, sales) q "
                    "UNION ALL SELECT n FROM sales WHERE FALSE"), "sales") is True

    sid = "p1a_rec_anchor"
    con = _session(sid).get_duckdb_conn()
    con.execute("CREATE TABLE sales (old_amount DOUBLE, order_date DATE)")
    con.execute("INSERT INTO sales SELECT i::DOUBLE, DATE '2024-01-01' FROM range(1, 13) t(i)")
    _dated_base(con, "src", "2024-02-01")
    con.execute("CREATE VIEW provider AS SELECT amount, order_date FROM src")
    con.execute("CREATE TEMP VIEW sales AS SELECT amount, order_date FROM provider")
    con.execute("CREATE VIEW a_detail AS WITH RECURSIVE sales(amount, order_date) AS ("
                "SELECT amount, order_date FROM sales UNION ALL "
                "SELECT amount, order_date FROM sales WHERE FALSE) SELECT amount, order_date FROM sales")
    resp = _discover(sid, "a_detail")
    assert resp.status_code == 200, resp.text
    assert resp.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True


def test_recursive_cte_using_key_syntax_recognized_and_scoped():
    from app.operators.business_report import _view_body_refs_unqualified as refs

    def body(sql):
        return f"CREATE VIEW detail_view AS {sql}"

    rb = "SELECT id, amount FROM src UNION SELECT id, amount FROM sales WHERE FALSE"
    assert refs(body(f"WITH RECURSIVE sales(id, amount, order_date) USING KEY (id) AS ({rb}) "
                     "SELECT * FROM sales"), "sales") is False
    assert refs(body(f"WITH RECURSIVE sales USING KEY (id) AS ({rb}) SELECT * FROM sales"), "sales") is False
    assert refs(body(f"WITH RECURSIVE sales(id, amount) USING KEY (id) AS MATERIALIZED ({rb}) "
                     "SELECT * FROM sales"), "sales") is False
    assert refs(body(f"WITH RECURSIVE sales(id, amount) USING KEY (id) AS NOT MATERIALIZED ({rb}) "
                     "SELECT * FROM sales"), "sales") is False
    assert refs(body("WITH RECURSIVE sales(id, amount) USING KEY (id) AS ("
                     "SELECT id, amount FROM src UNION SELECT id, amount FROM recurring.sales) "
                     "SELECT * FROM sales"), "sales") is False
    assert refs(body(f"WITH RECURSIVE a(id, amount) USING KEY (id) AS ({rb.replace('sales', 'a')}), "
                     f"sales(id, amount) USING KEY (id, amount) AS ({rb}) SELECT * FROM a, sales"),
                "sales") is False
    assert refs(body("WITH sales USING KEY (id) AS (SELECT id, amount FROM src) SELECT * FROM sales"),
                "sales") is False
    assert refs(body("WITH RECURSIVE sales(id, amount) USING KEY (id) AS ("
                     "SELECT id, amount FROM sales UNION SELECT id, amount FROM sales WHERE FALSE) "
                     "SELECT * FROM sales"), "sales") is True

    sid = "p1a_using_key_a"
    con = _session(sid).get_duckdb_conn()
    _dated_base(con, "sales", "2024-01-01")
    con.execute("CREATE TABLE src (id INTEGER, amount DOUBLE, order_date DATE)")
    con.execute("INSERT INTO src SELECT i, i::DOUBLE, DATE '2024-02-01' FROM range(1, 13) t(i)")
    con.execute("CREATE VIEW detail_uk AS WITH RECURSIVE sales(id, amount, order_date) USING KEY (id) AS ("
                "SELECT id, amount, order_date FROM src UNION "
                "SELECT id, amount, order_date FROM sales WHERE FALSE) SELECT amount, order_date FROM sales")
    con.execute("CREATE TEMP VIEW sales AS SELECT amount, order_date FROM detail_uk")
    for name in ("detail_uk", "sales"):
        resp = _discover(sid, name)
        assert resp.status_code == 200, resp.text
        assert resp.json()["periods"]["current_start"] == "2024-02-01"

    sid = "p1a_using_key_b"
    con = _session(sid).get_duckdb_conn()
    con.execute("CREATE TABLE sales (old_amount DOUBLE, order_date DATE)")
    con.execute("INSERT INTO sales SELECT i::DOUBLE, DATE '2024-01-01' FROM range(1, 13) t(i)")
    con.execute("CREATE TABLE src (id INTEGER, amount DOUBLE, order_date DATE)")
    con.execute("INSERT INTO src SELECT i, i::DOUBLE, DATE '2024-02-01' FROM range(1, 13) t(i)")
    con.execute("CREATE VIEW provider AS SELECT id, amount, order_date FROM src")
    con.execute("CREATE TEMP VIEW sales AS SELECT id, amount, order_date FROM provider")
    con.execute("CREATE VIEW a_detail_uk AS WITH RECURSIVE sales(id, amount, order_date) USING KEY (id) AS ("
                "SELECT id, amount, order_date FROM sales UNION "
                "SELECT id, amount, order_date FROM sales WHERE FALSE) SELECT amount, order_date FROM sales")
    resp = _discover(sid, "a_detail_uk")
    assert resp.status_code == 200, resp.text
    assert resp.json()["periods"]["current_start"] == "2024-02-01"
    assert _ext_access(con) is True
