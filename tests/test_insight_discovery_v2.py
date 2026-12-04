import copy
import datetime as dt
import json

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
from app.mcp_server import discover_business_report, discover_insights as mcp_discover_insights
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
    return base + spikes, len(spikes)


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
    z = detect_outliers(sid, "heavy", "sales", method="z_score")
    m = detect_outliers(sid, "heavy", "sales", method="mad")
    assert m["evaluable"] is True
    assert m["outlier_count"] > z["outlier_count"]
    assert m["outlier_count"] >= injected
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
    assert {"metric.numerator", "metric.denominator"} <= set(ratio["caller_must_fill"])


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
