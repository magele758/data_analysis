"""Automated insight discovery — an orchestration layer over the deterministic operators.

This is the local-implementable slice of the newer "automated insight" paradigm
(InsightPilot / DataSage / Insight Graph / data storytelling): it treats the
existing operators as *Analysis Actions*, runs an intent-biased subset of them
over a dataset, normalizes every finding into a structured Insight, wires the
Insights into an **Insight Graph** (relationships between findings), and composes
a coherent **data story** (narrative).

Deliberate boundary (matches this repo's philosophy — deterministic compute in
operators, LLM reasoning in the caller): the semantic *intent understanding*,
multi-agent debating, and RAG business-context layers are left to the calling
Agent. This engine provides the deterministic actions, the insight graph, and the
narrative scaffold that such an Agent orchestrates. `intent` here is only a light
keyword bias, not full NLU.
"""

import copy
import math
import re
import uuid
from typing import Any, Dict, List, Optional

import duckdb

from app.cluster.session_manager import SessionManager
from app.copilot.llm_ranker import rank_insights
from app.engine.multiple_testing import benjamini_hochberg
from app.operators.eda import run_eda_profile
from app.operators.correlation import run_correlation_analysis
from app.operators.insights.outliers import detect_outliers
from app.operators.insights.trends import detect_trends
from app.operators.insights.dominance import detect_dominance
from app.engine.evidence import structured_evidence
from app.engine.schema_infer import SemanticType
from app.engine.sql_guard import safe_table_ref

# Bound the fan-out so discovery stays fast on wide tables.
_MAX_MEASURES = 5
_MAX_DIMS = 3

_OUTLIER_METHODS = ("z_score", "iqr", "mad")
_RATIO_NAME = re.compile(r"(rate|ratio|pct|percent|share|率|占比|比例)", re.I)
# Window dates and the completeness watermark are business facts. The engine never fills them.
_TIME_MUST_FILL = ["time.base_start", "time.base_end", "time.current_start", "time.current_end", "time.complete_until"]


def _roles(profile: Dict[str, Any]):
    measures, dims_cat, dims_time = [], [], []
    cols = profile.get("columns", [])
    # EDA returns columns as a {name: report} dict; tolerate a list too.
    col_reports = list(cols.values()) if isinstance(cols, dict) else cols
    for col in col_reports:
        st = col.get("semantic_type")
        name = col.get("column_name")
        if st == SemanticType.MEASURE.value:
            measures.append(name)
        elif st == SemanticType.DIMENSION_CATEGORICAL.value:
            dims_cat.append(name)
        elif st == SemanticType.DIMENSION_TEMPORAL.value:
            dims_time.append(name)
    return measures[:_MAX_MEASURES], dims_cat[:_MAX_DIMS], dims_time[:1]


def _all_cat_dims(profile: Dict[str, Any]) -> List[str]:
    cols = profile.get("columns", [])
    reports = list(cols.values()) if isinstance(cols, dict) else cols
    return [c.get("column_name") for c in reports
            if c.get("semantic_type") == SemanticType.DIMENSION_CATEGORICAL.value]


def _intent_actions(intent: Optional[str]) -> set:
    """Map a free-text intent to the action types to prioritize (light bias)."""
    all_actions = {"anomaly", "correlation", "dominance", "trend"}
    if not intent:
        return all_actions
    text = intent.lower()
    wanted = set()
    if any(k in text for k in ["异常", "outlier", "anomal"]):
        wanted.add("anomaly")
    if any(k in text for k in ["相关", "correl", "关系"]):
        wanted.add("correlation")
    if any(k in text for k in ["集中", "占比", "头部", "dominance", "concentrat", "pareto"]):
        wanted.add("dominance")
    if any(k in text for k in ["趋势", "trend", "增长", "下降", "时间"]):
        wanted.add("trend")
    return wanted or all_actions


_FAMILIES = ("anomaly", "correlation", "dominance", "trend")
_Q_ALPHA = 0.05


def _insight_p(insight: Dict[str, Any]) -> Optional[float]:
    evidence = insight.get("evidence") if isinstance(insight.get("evidence"), dict) else {}
    for source in (evidence, evidence.get("evidence") if isinstance(evidence.get("evidence"), dict) else {}):
        if isinstance(source, dict) and source.get("p_value") is not None:
            try:
                return float(source["p_value"])
            except (TypeError, ValueError):
                return None
    return None


def _sql_list(insight: Dict[str, Any]) -> List[str]:
    evidence = insight.get("evidence") if isinstance(insight.get("evidence"), dict) else {}
    found: List[str] = []
    if isinstance(evidence.get("sql"), list):
        found.extend(str(item) for item in evidence["sql"] if item)
    nested = evidence.get("evidence")
    if isinstance(nested, dict) and isinstance(nested.get("sql"), list):
        found.extend(str(item) for item in nested["sql"] if item)
    return found


def apply_family_bh(insights: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Benjamini-Hochberg within each insight family, before ranking or narration.

    Insights with no p-value are selection=rule and are never called significant.
    Dominance without aggregate SQL cannot enter a claim sentence.
    """
    families: Dict[str, List[Dict[str, Any]]] = {}
    for insight in insights:
        family = insight.get("type") if insight.get("type") in _FAMILIES else "other"
        insight["family"] = family
        families.setdefault(family, []).append(insight)
    for group in families.values():
        tested = []
        for insight in group:
            p_value = _insight_p(insight)
            if p_value is None:
                insight["selection"] = "rule"
                insight["q_value"] = None
            else:
                insight["_p"] = p_value
                tested.append(insight)
        m = len(tested)
        q_values = benjamini_hochberg([item["_p"] for item in tested]) if tested else []
        for insight, q_value in zip(tested, q_values):
            insight["selection"] = "bh"
            insight["q_value"] = round(float(q_value), 6)
            insight["m"] = m
            insight.pop("_p", None)
        for insight in group:
            if insight.get("selection") == "rule":
                insight["m"] = m
                if insight.get("family") == "dominance" and not _sql_list(insight):
                    insight["claim_eligible"] = False
                else:
                    insight["claim_eligible"] = True
            else:
                q_value = insight.get("q_value")
                insight["claim_eligible"] = q_value is not None and q_value <= _Q_ALPHA
            if insight.get("selection") == "rule" or not insight.get("claim_eligible"):
                statement = str(insight.get("statement") or "")
                insight["statement"] = statement.replace("显著", "")
    return insights


def _mk(insight_id, itype, title, detail, severity, columns, evidence):
    return {
        "id": insight_id,
        "type": itype,
        "title": title,
        "statement": detail,
        "severity": round(max(0.0, min(1.0, severity)), 3),
        "subject": {"columns": [c for c in columns if c]},
        "evidence": evidence,
    }


def _baseline_text(r: Dict[str, Any], method: str) -> str:
    if method == "mad":
        return f"中位数 {r.get('baseline_median')}, MAD {r.get('baseline_mad')}, 修正 z≥阈值"
    if method == "iqr":
        return "IQR 1.5 倍四分位距规则"
    return f"均值 {r.get('baseline_mean')}, 标准差 {r.get('baseline_std')}"


_NUMERIC_TYPE = re.compile(r"^(U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|DOUBLE|FLOAT\d*|REAL|DECIMAL(\(.*\))?|NUMERIC(\(.*\))?)$")


def _fallback_profile(session_id: str, dataset_name: str) -> Dict[str, Any]:
    """Role-only profile from DESCRIBE + COUNT(*). Never runs STDDEV_SAMP/SKEWNESS, which DuckDB
    rejects on all-Inf/NaN or +-1e308 columns, so MAD can still apply its own finite filtering."""
    sess = SessionManager().get_session(session_id)
    if not sess:
        raise ValueError(f"Session '{session_id}' not found")
    con = sess.get_duckdb_conn()
    ref = safe_table_ref(dataset_name)
    with sess._lock:
        described = con.execute(f"DESCRIBE {ref}").fetchall()
        total = int(con.execute(f"SELECT COUNT(*) FROM {ref}").fetchone()[0] or 0)
    columns: Dict[str, Any] = {}
    for row in described:
        name, ctype = str(row[0]), str(row[1]).upper()
        if _NUMERIC_TYPE.match(ctype):
            role = SemanticType.MEASURE.value
        elif ctype.startswith(("DATE", "TIMESTAMP", "TIME")):
            role = SemanticType.DIMENSION_TEMPORAL.value
        elif ctype.startswith(("VARCHAR", "CHAR", "TEXT", "STRING")):
            role = SemanticType.DIMENSION_CATEGORICAL.value
        else:
            continue
        columns[name] = {"column_name": name, "physical_type": ctype, "semantic_type": role}
    return {"dataset_name": dataset_name, "total_rows": total, "columns": columns, "profile_fallback": True}


def _sanitize_json(value: Any) -> Any:
    """Recursively replace non-finite floats with None so the payload is strict JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    return value


def discover_insights(
    session_id: str,
    dataset_name: str,
    intent: Optional[str] = None,
    target_metric: Optional[str] = None,
    category_col: Optional[str] = None,
    time_col: Optional[str] = None,
    max_insights: int = 8,
    outlier_method: str = "z_score",
    dimension_joins: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run intent-biased Analysis Actions and assemble insights + graph + story.

    With ``dimension_joins`` the fact table is first joined to its dimension tables into a
    temporary, fan-out-free star table (Materializer-style ``{'dim_table','on'}`` or safe-key
    style ``{'right_table','left_key','right_key','normalize_key'}``), the full discovery runs on
    it, and ``source_tables`` / ``join_safety`` are reported. Without it the behavior is unchanged.
    """
    if outlier_method not in _OUTLIER_METHODS:
        raise ValueError(f"outlier_method must be one of {list(_OUTLIER_METHODS)}, got {outlier_method!r}")
    if dimension_joins:
        return _discover_on_star(
            session_id, dataset_name, dimension_joins, intent, target_metric,
            category_col, time_col, max_insights, outlier_method,
        )
    return _discover(
        session_id, dataset_name, intent, target_metric, category_col, time_col, max_insights, outlier_method,
    )


def _discover_on_star(session_id, dataset_name, dimension_joins, intent, target_metric,
                      category_col, time_col, max_insights, outlier_method) -> Dict[str, Any]:
    from app.operators.cross_table import build_star_table

    sess = SessionManager().get_session(session_id)
    if sess is None:
        raise ValueError(f"Session '{session_id}' not found")
    con = sess.get_duckdb_conn()
    star = f"_star_{uuid.uuid4().hex[:10]}"
    built = build_star_table(con, star, dataset_name, dimension_joins)
    try:
        result = _discover(
            session_id, star, intent, target_metric, category_col, time_col, max_insights, outlier_method,
            display_name=dataset_name, preferred_dims=built["dimension_columns"],
        )
    finally:
        try:
            con.execute(f'DROP TABLE IF EXISTS "{star}"')
        except Exception:
            pass
    result.update(_sanitize_json({
        "source_tables": built["source_tables"],
        "join_safety": built["join_safety"],
        "dimension_columns": built["dimension_columns"],
    }))
    return result


def _discover(
    session_id: str,
    dataset_name: str,
    intent: Optional[str],
    target_metric: Optional[str],
    category_col: Optional[str],
    time_col: Optional[str],
    max_insights: int,
    outlier_method: str = "z_score",
    display_name: Optional[str] = None,
    preferred_dims: Optional[List[str]] = None,
) -> Dict[str, Any]:
    caveats: List[Dict[str, Any]] = []
    try:
        profile = run_eda_profile(session_id, dataset_name)
    except (ValueError, duckdb.CatalogException):
        raise
    except duckdb.Error as exc:
        # Numeric overflow in EDA moments must not block outlier detection (e.g. MAD on 1e308 / Inf).
        caveats.append({"action": "eda_profile", "column": None, "error": str(exc)})
        profile = _fallback_profile(session_id, dataset_name)
    measures, dims_cat, dims_time = _roles(profile)
    if preferred_dims:
        # Star mode: surface dimension-table attributes first so cross-table concentration is found.
        pref = [c for c in _all_cat_dims(profile) if c in preferred_dims]
        dims_cat = (pref + [c for c in dims_cat if c not in pref])[:_MAX_DIMS]
    if target_metric and target_metric not in measures:
        measures = [target_metric] + measures
    cat = category_col or (dims_cat[0] if dims_cat else None)
    tcol = time_col or (dims_time[0] if dims_time else None)
    actions = _intent_actions(intent)

    insights: List[Dict[str, Any]] = []
    v2_ctx: Dict[str, Any] = {}
    n = 0

    def _fail(action: str, column: Optional[str], exc: Exception) -> None:
        caveats.append({"action": action, "column": column, "error": str(exc)})

    # Action: anomalies (per measure)
    anomaly_measures: List[str] = []
    if "anomaly" in actions:
        for m in measures:
            try:
                r = detect_outliers(session_id, dataset_name, m, method=outlier_method)
                if r.get("evaluable") is False:
                    reason = next((c for c in (r.get("evidence") or {}).get("caveats", []) if "not evaluable" in c), "not evaluable")
                    caveats.append({"action": "anomaly", "column": m, "evaluable": False, "note": reason})
                    continue
                cnt = r.get("outlier_count", 0)
                if cnt > 0:
                    total = max(1, profile.get("total_rows", 1))
                    insights.append(_mk(f"i{n}", "anomaly",
                        f"指标 {m} 存在 {cnt} 个异常点",
                        f"「{m}」检出 {cnt} 个离群点（{_baseline_text(r, outlier_method)}），需关注数据质量或业务突发。",
                        cnt / total * 5, [m], r))
                    v2_ctx[f"i{n}"] = (r.get("evidence"), {"outlier_method": outlier_method, "metric": m})
                    anomaly_measures.append(m); n += 1
            except Exception as exc:
                _fail("anomaly", m, exc)

    # Action: correlation (across measures)
    if "correlation" in actions and len(measures) >= 2:
        try:
            r = run_correlation_analysis(session_id, dataset_name, columns=measures, group_col=cat)
            for note in r.get("evidence", {}).get("caveats", []):
                if note.startswith("Simpson:"):
                    caveats.append({"action": "correlation", "column": None, "note": note})
            for p in r.get("high_correlation_pairs", []):
                if not p.get("fdr_significant"):
                    continue
                q = p.get("q_value")
                insights.append(_mk(f"i{n}", "correlation",
                    f"{p['col1']} 与 {p['col2']} {p['strength']} 线性相关 (r={p['r']})",
                    f"「{p['col1']}」与「{p['col2']}」呈 {p['strength']} 线性相关（r={p['r']}, p={p['p_value']}, q={q}）。这是相关，不是因果效应。",
                    abs(p["r"]), [p["col1"], p["col2"]], p))
                v2_ctx[f"i{n}"] = (r.get("evidence"), {"columns": [p["col1"], p["col2"]], "group_col": cat})
                n += 1
        except Exception as exc:
            _fail("correlation", None, exc)

    # Action: dominance (category x metric)
    if "dominance" in actions and cat:
        for m in measures[:2]:
            try:
                r = detect_dominance(session_id, dataset_name, cat, m)
                gini = r.get("gini_coefficient", 0)
                n_cats = r.get("total_categories", 0)
                share = r.get("top_k_concentration_share_pct", 0)
                # Only a real concentration signal: high Gini, or a genuine top-K
                # share that isn't just "K >= number of categories" (which is ~100%
                # and always trivially true).
                concentrated = gini >= 0.4 or (share >= 60 and n_cats > 5)
                if concentrated:
                    insights.append(_mk(f"i{n}", "dominance",
                        f"{m} 在 {cat} 上高度集中 (Gini={gini})",
                        f"按「{cat}」看「{m}」头部集中：Gini={gini}，{r.get('pareto_80_rule_ratio')}。",
                        gini, [cat, m], r))
                    v2_ctx[f"i{n}"] = (r.get("evidence"), {"category_col": cat, "metric": m})
                    n += 1
            except Exception as exc:
                _fail("dominance", m, exc)

    # Action: trend (time x metric)
    if "trend" in actions and tcol:
        for m in measures[:2]:
            try:
                r = detect_trends(session_id, dataset_name, tcol, m)
                if r.get("statistically_significant"):
                    insights.append(_mk(f"i{n}", "trend",
                        f"{m} 随 {tcol} 呈{r.get('trend_direction')}趋势",
                        f"「{m}」随「{tcol}」呈显著{r.get('trend_direction')}趋势（斜率 {r.get('slope')}, R²={r.get('r_squared')}）。",
                        r.get("r_squared", 0), [tcol, m], r))
                    v2_ctx[f"i{n}"] = (r.get("evidence"), {"time_col": tcol, "metric": m})
                    n += 1
            except Exception as exc:
                _fail("trend", m, exc)

    apply_family_bh(insights)
    claim_ids = [item["id"] for item in insights if item.get("claim_eligible")]
    insights, rank_meta = rank_insights(insights, allowed_ids=claim_ids)
    insights = insights[:max_insights]
    for ins in insights:
        src, params = v2_ctx.get(ins["id"], (None, {}))
        ins["evidence_v2"] = _evidence_v2(session_id, display_name or dataset_name, ins, src, params, tcol, profile)

    next_actions = _build_next_actions(session_id, display_name or dataset_name, measures, cat, tcol, anomaly_measures, target_metric)
    graph = _build_graph(insights)
    shown_name = display_name or dataset_name
    narrative = _build_narrative(shown_name, profile, insights, graph, intent, next_actions)

    return _sanitize_json({
        "dataset_name": shown_name,
        "intent": intent,
        "actions_run": sorted(actions),
        "total_insights": len(insights),
        "insights": insights,
        "insight_graph": graph,
        "narrative": narrative,
        "next_actions": next_actions,
        "caveats": caveats,
        "ranking_method": rank_meta["ranking_method"],
        "ranking_caveat": rank_meta["caveat"],
    })


def _evidence_v2(session_id, dataset_name, insight, src, params, tcol, profile) -> Dict[str, Any]:
    """Versioned evidence for one insight. The legacy `evidence` field stays untouched."""
    src = src if isinstance(src, dict) else {}
    itype = insight["type"]
    columns = insight["subject"]["columns"]
    rows_total = profile.get("total_rows")
    caveats = [str(c) for c in (src.get("caveats") or [])]
    time_related = itype == "trend"
    try:
        duration = float(src.get("duration_ms") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    ev = structured_evidence(
        operator=str(src.get("operator") or f"discover_insights.{itype}"),
        method=str(src.get("method") or itype),
        session_id=session_id,
        dataset_name=dataset_name,
        parameters={"insight_id": insight["id"], "insight_type": itype, **params},
        population={
            "total_rows": rows_total,
            "rows_scanned": src.get("rows_scanned"),
            "rows_used": src.get("rows_used"),
            "nulls_dropped": src.get("nulls_dropped"),
        },
        metric_semantics={"kind": "unspecified", "columns": columns, "additive_over_time": None, "unit": "source_unit"},
        time_semantics={
            "column": tcol if time_related else None,
            "completeness": "unknown" if time_related else "not_applicable",
            "contract": "descriptive_insight",
        },
        assumptions=[
            "Insight is a descriptive statistical signal over the loaded table, not a causal claim.",
            "Metric additivity is not verified; confirm semantics before using compare_metric or decompose_change.",
        ],
        warnings=caveats,
        truncation=_truncation_block(insight),
        sql=[str(q) for q in (src.get("sql") or [])],
        duration_ms=duration,
    )
    ev["family"] = insight.get("family")
    ev["m"] = insight.get("m")
    ev["q_value"] = insight.get("q_value")
    ev["selection"] = insight.get("selection")
    return ev


def _truncation_block(insight: Dict[str, Any]) -> Dict[str, Any]:
    """Report whether the operator returned a sample of a larger population."""
    payload = insight.get("evidence") if isinstance(insight.get("evidence"), dict) else {}
    itype = insight.get("type")
    block: Dict[str, Any] = {"truncated": False, "outlier_sample_limit": 10, "returned_samples": None}
    if itype == "anomaly":
        sample = payload.get("outliers") or []
        total = int(payload.get("outlier_count") or 0)
        returned = payload.get("outlier_sample_size")
        if returned is None:
            returned = len(sample)
        returned = int(returned)
        block.update({
            "truncated": bool(total > returned),
            "returned_samples": returned,
            "total_outliers": total,
        })
    elif itype == "dominance":
        shown = payload.get("top_contributors") or []
        total = int(payload.get("total_categories") or 0)
        returned = len(shown)
        block.update({
            "truncated": bool(total > returned),
            "returned_samples": returned,
            "total_categories": total,
        })
    elif itype == "trend":
        preview = payload.get("series_preview") or []
        nested = payload.get("evidence") if isinstance(payload.get("evidence"), dict) else {}
        returned = len(preview)
        raw_total = nested.get("rows_used")
        try:
            total = int(raw_total) if raw_total is not None else returned
        except (TypeError, ValueError):
            total = returned
        block.update({
            "truncated": bool(total > returned),
            "returned_samples": returned,
            "total_rows": total,
        })
    return block


def _next_time_template(time_col: Optional[str]) -> Dict[str, Any]:
    # Dates stay None on purpose: the caller fills them. complete_until is a business watermark.
    return {
        "column": time_col, "input_mode": "date", "timezone": "UTC", "grain": "month",
        "base_start": None, "base_end": None, "current_start": None, "current_end": None,
        "completeness": "strict", "complete_until": None,
        "require_aligned": True, "require_equal_buckets": True,
    }


def _build_next_actions(session_id, dataset_name, measures, cat, tcol, anomaly_measures, target_metric) -> List[Dict[str, Any]]:
    """Hand-off templates for the contract tools. Never fills `time.complete_until` or window dates."""
    if not measures:
        return []
    focus = target_metric or (anomaly_measures[0] if anomaly_measures else measures[0])
    must_fill = list(_TIME_MUST_FILL)
    if not tcol:
        must_fill.insert(0, "time.column")

    def base(metric: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "session_id": session_id, "dataset_name": dataset_name, "metric": metric,
            "time": _next_time_template(tcol), "filters": {}, "invalid_rows": "reject",
        }

    sum_metric = {"kind": "sum", "column": focus, "unit": "source_unit"}
    actions: List[Dict[str, Any]] = [{
        "tool": "compare_metric",
        "reason": f"先用严格时间契约比较「{focus}」基期与当期；确认它是可加总的流量指标（不是比例/余额/去重人数），并核对窗口完整性。",
        "request_template": base(dict(sum_metric)),
        "caller_must_fill": list(must_fill),
    }]
    if cat:
        tpl = base(dict(sum_metric))
        tpl.update({"mode": "dimension", "dimension": cat, "top_k": 50})
        actions.append({
            "tool": "decompose_change",
            "reason": f"按「{cat}」把「{focus}」的总变化拆成加法贡献（仅适用于可加总的 sum 指标）。",
            "request_template": tpl, "caller_must_fill": list(must_fill),
        })
        ratio_named = [m for m in measures if _RATIO_NAME.search(str(m))]
        if len(measures) >= 2 or ratio_named:
            num, den = (measures[0], measures[1]) if len(measures) >= 2 else (None, None)
            rtpl = base({"kind": "ratio", "numerator": num, "denominator": den, "unit": "ratio"})
            rtpl.update({"mode": "ratio_dimension", "dimension": cat, "top_k": 50})
            rfill = list(must_fill) + ["metric.numerator", "metric.denominator"]
            actions.append({
                "tool": "decompose_change",
                "reason": f"若关心的是率/占比（分子/分母），按「{cat}」做率效应与结构效应拆解；请确认分子分母列，不要对率直接求和。",
                "request_template": rtpl, "caller_must_fill": rfill,
            })
    anomaly_col = anomaly_measures[0] if anomaly_measures else focus
    stpl = base(dict(sum_metric))
    stpl.update({"method": "mad", "anomaly_column": anomaly_col, "reference": "base", "removal": "row", "limit": 20})
    actions.append({
        "tool": "analyze_sensitivity",
        "reason": ("已检出异常点，" if anomaly_measures else "") + f"用 MAD 稳健法检查「{anomaly_col}」中的极端记录对期间变化的影响。",
        "request_template": stpl, "caller_must_fill": list(must_fill),
    })
    return copy.deepcopy(actions)


def _build_graph(insights: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Insight Graph: link insights that share a column/metric (relationship network)."""
    nodes = [{"id": i["id"], "type": i["type"], "title": i["title"], "severity": i["severity"]} for i in insights]
    edges = []
    for a in range(len(insights)):
        for b in range(a + 1, len(insights)):
            shared = set(insights[a]["subject"]["columns"]) & set(insights[b]["subject"]["columns"])
            if shared:
                edges.append({
                    "source": insights[a]["id"],
                    "target": insights[b]["id"],
                    "relation": "shares:" + ",".join(sorted(shared)),
                })
    return {"nodes": nodes, "edges": edges}


def _is_claim(insight: Dict[str, Any]) -> bool:
    if "claim_eligible" in insight:
        return bool(insight["claim_eligible"])
    return True


def _build_narrative(dataset_name, profile, insights, graph, intent, next_actions=None) -> Dict[str, Any]:
    """Compose a data story. Only q-passing or evidenced rule insights open the story.

    Statistical insights with q > 0.05 stay in the appendix and are not called significant.
    """
    rows = profile.get("total_rows", "?")
    score = profile.get("quality_score", "?")
    headline = f"【数据故事 · {dataset_name}】{rows} 行，数据质量 {score}/100。"
    if intent:
        headline += f" 围绕意图「{intent}」的自动洞察："
    claims = [item for item in insights if _is_claim(item)]
    appendix = [item for item in insights if not _is_claim(item)]
    if not insights:
        return {"headline": headline, "sections": ["未发现显著洞察（可放宽阈值或指定 target_metric/time_col/category_col）。"], "recommendation": None}

    sections = []
    by_type: Dict[str, List[str]] = {}
    for item in claims:
        text = item["statement"]
        if item.get("selection") == "rule":
            text = text.replace("显著", "")
        by_type.setdefault(item["type"], []).append(text)
    type_label = {"anomaly": "异常", "correlation": "相关性", "dominance": "集中度", "trend": "趋势"}
    for kind, stmts in by_type.items():
        sections.append(f"{type_label.get(kind, kind)}：" + " ".join(stmts))
    if not claims:
        sections.append("未发现通过族内 BH 校正（q≤0.05）的主张。下列信号只放附录，不得称为显著。")

    claim_ids = {item["id"] for item in claims}
    claim_edges = [edge for edge in graph.get("edges") or [] if edge["source"] in claim_ids and edge["target"] in claim_ids]
    if claim_edges:
        rel = "；".join(f"{edge['source']}↔{edge['target']}（{edge['relation']}）" for edge in claim_edges[:5])
        sections.append(f"洞察关联：{rel}。多条洞察围绕同一指标/维度，提示存在共同的业务驱动因子，可进一步做归因下钻。")

    if appendix:
        notes = []
        for item in appendix:
            text = str(item.get("statement") or "").replace("显著", "")
            q_value = item.get("q_value")
            tag = f"q={q_value}" if q_value is not None else "无校正 p 值"
            notes.append(f"{item.get('title')}（{tag}）：{text}")
        sections.append("附录（未进入主张，不得称为显著）：" + " ".join(notes))

    if claims:
        top = claims[0]
        if next_actions:
            tools = " → ".join(dict.fromkeys(action["tool"] for action in next_actions))
            recommendation = (
                f"优先关注「{top['title']}」（严重度 {top['severity']}），建议按 next_actions 中的契约工具核查：{tools}。"
                "调用前由调用方补齐 caller_must_fill（含 time.complete_until 数据完整性水位，引擎不代填）。"
            )
        else:
            recommendation = f"优先关注「{top['title']}」（严重度 {top['severity']}），未识别到数值指标，请指定 target_metric 后再生成契约工具调用模板。"
    else:
        recommendation = "没有通过族内 BH 校正的主张句。附录中的信号不得称为显著。"
    return {"headline": headline, "sections": sections, "recommendation": recommendation}
