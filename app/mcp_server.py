import os
from app.ontology.ontology_engine import get_ontology_engine
import json
import logging
import math
import sys
from typing import List, Optional, Dict, Any, Literal
from fastmcp import FastMCP
from starlette.middleware import Middleware
from app.cluster.session_manager import SessionManager
from app.connectors.factory import ConnectorFactory, read_source
from app.connectors.trace_importer import TraceImporter
from app.catalog.meta_registry import TableAsset as _TA, ColumnMeta as _CM
from app.config import settings
from app.engine.sql_guard import safe_ident, safe_model_sql
from app.logging_setup import configure_logging
from app.security import APIKeyPrefixMiddleware, is_loopback_host, validate_mcp_network_auth

logger = logging.getLogger("app.mcp_server")
from app.operators.eda import run_eda_profile
from app.operators.variance import run_variance_decomposition
from app.operators.correlation import run_correlation_analysis
from app.operators.olap import run_olap_query, run_pivot_table
from app.distributed_ops.dist_driver import DistributedDriverAnalysis
from app.operators.spss.hypothesis import run_spss_hypothesis_test
from app.operators.spss.regression import run_spss_regression
from app.operators.insights.outliers import detect_outliers
from app.operators.insights.trends import detect_trends
from app.operators.insights.dominance import detect_dominance
from app.operators.mining.clustering import run_kmeans_clustering, run_rfm_segmentation
from app.operators.mining.timeseries import run_timeseries_forecast
from app.operators.sandbox import run_duckdb_sql
from app.copilot.insight_engine import discover_insights as _discover_insights
from app.nlg.narrative_builder import NarrativeBuilder
from app.schemas.charts import ChartSpecBuilder

from app.operators.web_analytics.funnel import calculate_funnel
from app.operators.web_analytics.flow import calculate_user_flow
from app.operators.web_analytics.retention import calculate_retention
from app.operators.web_analytics.page_analytics import calculate_page_metrics
from app.operators.web_analytics.trace_replay import get_trace_waterfall, get_session_action_replay

from app.catalog.meta_registry import get_meta_registry, TableAsset, ColumnMeta
from app.catalog.lineage_tracker import get_lineage_tracker
from app.catalog.semantic_store import get_semantic_store, MetricDefinition, SemanticModel, EntityRef
from app.transform.data_cleaner import DataCleaner
from app.transform.materializer import Materializer
from app.transform.pipeline_dag import get_pipeline_engine, DAGModel
from app.retl.destination_sync import DestinationSync
from app.retl.audience_exporter import AudienceExporter
from app.retl.webhook_pusher import WebhookPusher
from app.observability.assertions import DataQualityAssertions
from app.observability.schema_drift import SchemaDrifter
from app.connectors.local import slugify_sheet_name
from app.catalog.shared_mounts import get_shared_catalog_registry
from app.operators.table_grain import profile_table_grain
from app.operators.cross_table import (
    check_join_safety,
    cross_table_join_olap,
    discover_table_relations,
    reconcile_tables,
)

mcp = FastMCP("data-analysis-service")

@mcp.tool(name="connect_and_load_db", description="Connect to MongoDB (read-only collection find with mongo_filter, select_cols and limit), PostgreSQL/MySQL/MSSQL/SQLite/File, load data into in-memory session with projection & predicate pushdown. mode='materialize' (ConnectorX, default) or 'scanner' (DuckDB ATTACH + pushdown, PG/MySQL).")
def connect_and_load_db(
    conn_str: str,
    query_or_table: str,
    dataset_name: str,
    session_id: Optional[str] = None,
    select_cols: Optional[List[str]] = None,
    filter_sql: Optional[str] = None,
    partition_col: Optional[str] = None,
    num_partitions: int = 1,
    limit: Optional[int] = None,
    mode: str = "materialize",
    mongo_filter: Optional[Dict[str, Any]] = None,
) -> str:
    try:
        mgr = SessionManager()
        sess = mgr.get_or_create_session(session_id)
        arrow_table, source_label = read_source(
            conn_str,
            mongo_filter=mongo_filter,
            query_or_table=query_or_table,
            filter_sql=filter_sql,
            select_cols=select_cols,
            partition_col=partition_col,
            num_partitions=num_partitions,
            limit=limit,
            mode=mode,
        )
        meta = sess.register_dataset(dataset_name, arrow_table, {"conn_str": source_label, "source": query_or_table})
    except (ValueError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    
    # Auto-register into Data Catalog
    cat = get_meta_registry(sess.session_id)
    cols = [ColumnMeta(name=c, data_type="UNKNOWN") for c in meta.column_names]
    cat.register_table(TableAsset(
        dataset_name=dataset_name,
        display_name=dataset_name,
        description=f"Imported from {source_label}",
        row_count=meta.row_count,
        column_count=meta.column_count,
        columns=cols,
        tags=["imported", "raw"]
    ))

    return json.dumps({
        "status": "success",
        "session_id": sess.session_id,
        "dataset_name": dataset_name,
        "row_count": meta.row_count,
        "column_count": meta.column_count,
        "columns": meta.column_names,
        "memory_bytes": meta.memory_bytes,
        "summary": f"Successfully loaded {meta.row_count:,} rows across {meta.column_count} columns into session '{sess.session_id}' (table '{dataset_name}')."
    }, ensure_ascii=False)

@mcp.tool(name="eda_profile", description="Run comprehensive EDA data profiling, distribution statistics, and data quality scoring. Tables over 100,000 rows label distinct_count_method and quantile_method as approximate. skewness, kurtosis, and std are null when the moment is undefined, not 0. When quantile_method is quantile_cont, p50 is also quantile_cont.")
def eda_profile(session_id: str, dataset_name: str) -> str:
    res = run_eda_profile(session_id, dataset_name)
    summary = NarrativeBuilder.generate_eda_narrative(res)
    return json.dumps({
        "status": "success",
        "summary": summary,
        "quality_score": res.get("quality_score"),
        "total_rows": res.get("total_rows"),
        "columns": res.get("columns")
    }, ensure_ascii=False)

@mcp.tool(name="driver_attribution_analysis", description="Drill a metric change by dimension. SUM uses an additive contribution that closes and a Sun-Shapley average over dimension order. Other aggregations leave sun_shapley null. rate_col + volume_col returns Laspeyres on the first dimension only, plus a two-ordering Sun-Shapley of rate and volume.")
def driver_attribution_analysis(
    session_id: str,
    dataset_name: str,
    target_metric: str,
    dimension_path: List[str],
    base_filter: str,
    current_filter: str,
    agg_func: str = "SUM",
    top_k: int = 5,
    rate_col: Optional[str] = None,
    volume_col: Optional[str] = None,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    res = DistributedDriverAnalysis.analyze_driver(
        con=con,
        table_name=dataset_name,
        target_metric=target_metric,
        dimension_path=dimension_path,
        base_filter=base_filter,
        current_filter=current_filter,
        agg_func=agg_func,
        top_k=top_k,
        rate_col=rate_col,
        volume_col=volume_col,
    )
    summary = NarrativeBuilder.generate_driver_narrative(res)
    chart_data = []
    if res.get("hierarchy"):
        first_layer = res["hierarchy"][0].get("branches", [])
        chart_data = [{"category": b["dimension_value"], "diff": b["diff_value"]} for b in first_layer]
    chart_spec = ChartSpecBuilder.build_waterfall_chart(chart_data, "category", "diff")
    return json.dumps({
        "status": "success",
        "summary": summary,
        "method": res.get("method"),
        "orderings_used": res.get("orderings_used"),
        "sun_shapley": res.get("sun_shapley"),
        "driver_hierarchy": res.get("hierarchy"),
        "chart_spec": chart_spec,
        "evidence": res.get("evidence"),
    }, ensure_ascii=False)

@mcp.tool(name="spss_hypothesis_test", description="Execute hypothesis tests: independent_t_test, paired_t_test, one_way_anova, two_way_anova (requires factor_b), chi_square, mann_whitney. one_way_anova and two_way_anova include statistics.variance_decomposition. mann_whitney errors unless there are exactly 2 groups. More than 5,000,000 scanned cells returns 请先聚合再检验.")
def spss_hypothesis_test(
    session_id: str,
    dataset_name: str,
    test_type: str,
    dependent_var: str,
    group_var: str,
    alpha: float = 0.05,
    factor_b: Optional[str] = None,
) -> str:
    res = run_spss_hypothesis_test(
        session_id, dataset_name, test_type, dependent_var, group_var, alpha, factor_b=factor_b
    )
    summary = NarrativeBuilder.generate_spss_narrative(res)
    return json.dumps({
        "status": "success",
        "summary": summary,
        "statistics": res
    }, ensure_ascii=False)

@mcp.tool(name="variance_decomposition", description="Decompose a numeric metric across categorical dimensions. Between-group and within-group sums of squares close. sun_shapley averages sequential increments over dimension order (at most 4 dimensions, 24 orderings). An interaction term is returned only for exactly two dimensions when the design is balanced.")
def variance_decomposition(
    session_id: str,
    dataset_name: str,
    metric: str,
    dimensions: List[str],
    filters: Optional[str] = None,
) -> str:
    res = run_variance_decomposition(session_id, dataset_name, metric, dimensions, filters)
    return json.dumps({"status": "success", "variance_decomposition": res}, ensure_ascii=False)

@mcp.tool(
    name="spss_regression_analysis",
    description=(
        "Run ols, logistic, or ridge regression. OLS reports F-test, centered VIF (non-finite VIF is null with vif_infinite=true), "
        "and residual diagnostics; VIF > 10 adds suggested_next naming this tool and the REST endpoint with model_type='ridge'. "
        "alpha must be finite and > 0 for every model_type when given (error otherwise); Ridge uses it as the L2 strength or selects one via RidgeCV when omitted for a non-constant target; a constant dependent variable with alpha omitted skips cross-validation and returns alpha=null, alpha_selection='not_applicable'. "
        "Ridge reports training R², the full-precision alpha and coefficients without coefficient p-values or confidence intervals "
        "(inference='not_provided'). Rejects > 40 predictors or > 5,000,000 cells before loading data."
    ),
)
def spss_regression_analysis(
    session_id: str,
    dataset_name: str,
    dependent_var: str,
    independent_vars: List[str],
    model_type: str = "ols",
    alpha: Optional[float] = None,
) -> str:
    res = run_spss_regression(session_id, dataset_name, dependent_var, independent_vars, model_type, alpha=alpha)
    summary = NarrativeBuilder.generate_regression_narrative(res)
    return json.dumps({
        "status": "success",
        "summary": summary,
        "model_report": res
    }, ensure_ascii=False, allow_nan=False)

def _sanitize_json(obj):
    """Recursively replace NaN/Inf floats with None so the payload is strict JSON."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj

@mcp.tool(name="detect_automated_insights", description="Detect anomaly outliers, temporal change points, and Gini dominance patterns. outlier_method is z_score (default), iqr, mad (robust modified z-score), or isolation_forest. Every method returns evaluable=false (not evaluable, outlier_count=0 is never a silent zero) when the column has no non-null rows or only non-finite values (NaN/Inf; dropped values are recorded as non_finite_dropped in evidence.caveats); mad also returns evaluable=false when MAD=0. group_col is passed only to the trend action. top_k limits outliers and dominance.")
def detect_automated_insights(
    session_id: str,
    dataset_name: str,
    metric: str,
    category_col: Optional[str] = None,
    time_col: Optional[str] = None,
    outlier_method: str = "z_score",
    threshold: float = 3.0,
    dimension_cols: Optional[List[str]] = None,
    top_k: int = 10,
    group_col: Optional[str] = None,
) -> str:
    insights = {}
    if metric:
        insights["outliers"] = detect_outliers(
            session_id, dataset_name, metric,
            dimension_cols=dimension_cols,
            method=outlier_method,
            threshold=threshold,
            top_k=top_k,
        )
    if category_col and metric:
        insights["dominance"] = detect_dominance(
            session_id, dataset_name, category_col, metric, top_k=top_k
        )
    if time_col and metric:
        insights["trends"] = detect_trends(
            session_id, dataset_name, time_col, metric, group_col=group_col
        )

    return json.dumps(_sanitize_json({"status": "success", "insights": insights}), ensure_ascii=False, allow_nan=False)

@mcp.tool(name="memory_olap_aggregation", description="Fast multi-dimensional OLAP aggregation (Rollup/Cube/Slice&Dice) in memory.")
def memory_olap_aggregation(
    session_id: str,
    dataset_name: str,
    dimensions: List[str],
    metrics: List[str],
    agg_funcs: Optional[List[str]] = None,
    filters: Optional[str] = None,
    rollup: bool = False,
    cube: bool = False,
    order_by: Optional[str] = None,
    limit: int = 100
) -> str:
    res = run_olap_query(
        session_id, dataset_name, dimensions, metrics, agg_funcs, filters,
        rollup=rollup, cube=cube, order_by=order_by, limit=limit,
    )
    return json.dumps({"status": "success", "result": res}, ensure_ascii=False)

def _mcp_endorsed(endorsed_only: Optional[bool]) -> bool:
    """Agent/MCP path fails closed. Only an explicit false opts out of endorsement."""
    return endorsed_only is not False


@mcp.tool(name="duckdb_sql_sandbox", description="Execute read-only SQL directly against DuckDB in-memory session. endorsed_only defaults to true on this MCP tool; pass false to opt out. Dashboard REST SQL is unchanged and still follows the workspace rule.")
def duckdb_sql_sandbox(session_id: str, sql_query: str, limit: int = 100, endorsed_only: Optional[bool] = None) -> str:
    try:
        res = run_duckdb_sql(session_id, sql_query, limit, endorsed_only=_mcp_endorsed(endorsed_only))
    except (ValueError, PermissionError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "result": res}, ensure_ascii=False)

@mcp.tool(name="correlation_analysis", description="Compute a Pearson/Spearman correlation matrix and surface strongly-correlated column pairs. When DATA_AGENT_RAY_ENABLED is set, a large Pearson scan merges hash partitions and records the backend in evidence caveats.")
def correlation_analysis(session_id: str, dataset_name: str, columns: Optional[List[str]] = None, method: str = "pearson", group_col: Optional[str] = None) -> str:
    res = run_correlation_analysis(session_id, dataset_name, columns, method, group_col=group_col)
    return json.dumps({"status": "success", "correlation": res}, ensure_ascii=False)

@mcp.tool(name="pivot_table", description="Build a multi-dimensional pivot table (rows x columns aggregated by a measure).")
def pivot_table(session_id: str, dataset_name: str, rows: List[str], columns: str, values: str, agg_func: str = "SUM", filters: Optional[str] = None, limit: int = 100) -> str:
    res = run_pivot_table(session_id, dataset_name, rows, columns, values, agg_func, filters, limit)
    return json.dumps({"status": "success", "pivot": res}, ensure_ascii=False)

@mcp.tool(name="kmeans_clustering", description="KMeans clustering with optional automatic k selection (silhouette) over feature columns.")
def kmeans_clustering(session_id: str, dataset_name: str, feature_cols: List[str], n_clusters: Optional[int] = None, auto_k_range: Optional[List[int]] = None) -> str:
    res = run_kmeans_clustering(session_id, dataset_name, feature_cols, n_clusters, auto_k_range or [2, 6])
    return json.dumps({"status": "success", "clustering": res}, ensure_ascii=False)

@mcp.tool(name="rfm_segmentation", description="RFM (Recency/Frequency/Monetary) customer value segmentation.")
def rfm_segmentation(session_id: str, dataset_name: str, user_col: str, date_col: str, amount_col: str) -> str:
    res = run_rfm_segmentation(session_id, dataset_name, user_col, date_col, amount_col)
    return json.dumps({"status": "success", "rfm": res}, ensure_ascii=False)

@mcp.tool(name="timeseries_forecast", description="Time-series forecast for a value column over a horizon. model_type 'arima' uses order='fixed' (ARIMA(1,1,1)) or order='auto' (lowest finite AIC on p,d,q in {0,1,2}x{0,1}x{0,1,2}, excluding (0,0,0), 5s budget checked before every fit, each fit capped at 50 iterations, prefers converged fits, else falls back to a bounded (1,1,1) fit that is recorded in candidates with fallback=true; order_selection.budget_exhausted reports a spent budget). The holdout re-selects the order on the training window only and never sees holdout values, even under gap_policy='interpolate' (holdout MAPE uses only observed holdout points). gap_policy 'zero' fills calendar gaps with 0, 'interpolate' linearly interpolates them, and 'error' raises if any period is missing. Daily, weekly (about 7 days, season 52), and monthly spines are recognized; if any observation falls off the weekly grid the calendar is reported as irregular (off_grid_points) and all observations are kept as observed. MAPE is null when holdout actuals are all zero. chart_spec is a Vega-Lite line with a 95% interval band built from historical_preview and forecasts.")
def timeseries_forecast(session_id: str, dataset_name: str, time_col: str, value_col: str, horizon: int = 12, model_type: str = "arima", order: Literal["fixed", "auto"] = "fixed", gap_policy: Literal["zero", "interpolate", "error"] = "zero") -> str:
    res = run_timeseries_forecast(
        session_id,
        dataset_name,
        time_col,
        value_col,
        horizon,
        model_type,
        order=order,
        gap_policy=gap_policy,
    )
    chart_spec = ChartSpecBuilder.build_time_series_forecast_chart(
        res.get("historical_preview") or [],
        res.get("forecasts") or [],
        time_col,
        value_col,
    )
    return json.dumps({"status": "success", "forecast": res, "chart_spec": chart_spec}, ensure_ascii=False)

@mcp.tool(name="discover_insights", description="Automated insight discovery: orchestrates Analysis Actions (anomaly/correlation/dominance/trend) into ranked insights, an Insight Graph, and a data-story narrative. Rank is severity unless DATA_AGENT_LLM_BASE_URL is set, in which case the endpoint reorders ids from evidence fields and falls back to severity. Optional intent biases which actions run. outlier_method is z_score (default), iqr, or mad (robust to heavy tails; any method on a column with no finite values, or mad with MAD=0, is reported in caveats as not evaluable). Each insight keeps legacy `evidence` and adds `evidence_v2` (schema_version 2.0, causal_claim=false). The result adds `next_actions`: request templates for compare_metric, decompose_change (mode=dimension, plus mode=ratio_dimension when ratio semantics are plausible) and analyze_sensitivity (method=mad). Each template lists `caller_must_fill` paths (window dates and time.complete_until); the engine never fills the completeness watermark, the caller must replace those placeholders before calling the tool. Optional dimension_joins builds a fan-out-free star table first; a 1:N fan-out is rejected. 可选 dimension_joins：先做抗膨胀跨表连接再发现洞察。")
def discover_insights(session_id: str, dataset_name: str, intent: Optional[str] = None, target_metric: Optional[str] = None, category_col: Optional[str] = None, time_col: Optional[str] = None, max_insights: int = 8, outlier_method: str = "z_score", dimension_joins: Optional[List[Dict[str, Any]]] = None) -> str:
    """Discover insights on one table or a fan-out-free star join.

    Args:
        session_id: 会话 ID。Session id returned by import or connect.
        dataset_name: 事实表或待分析表。Fact table or dataset name.
        intent: 可选意图，用来偏向要运行的分析动作。Optional intent bias.
        target_metric: 可选目标度量列。Optional metric column.
        category_col: 可选类别列。Optional category column.
        time_col: 可选时间列。Optional time column.
        max_insights: 最多返回的洞察条数。Maximum insights to return.
        outlier_method: z_score (default), iqr, or mad. 异常检测方法。
        dimension_joins: 可选跨表连接。Use dim_table/on/select_cols, or right_table/left_key/right_key/normalize_key/select_cols. Call discover_table_relations and check_join_safety first. 1:N fan-out is rejected.
    """
    try:
        res = _discover_insights(
            session_id, dataset_name, intent=intent, target_metric=target_metric,
            category_col=category_col, time_col=time_col, max_insights=max_insights,
            outlier_method=outlier_method, dimension_joins=dimension_joins,
        )
    except (ValueError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "insight_report": res}, ensure_ascii=False, default=str)

# ---------------- Trace Ingestion (Path B) ----------------

@mcp.tool(name="import_traces", description="Ingest trace/telemetry data (OTLP JSON, span JSON/NDJSON array, or CSV/Parquet) as a data source into an in-memory session table, so the full MDS pipeline (clean/model/EDA/OLAP/SPSS/funnel/waterfall/quality/reverse-ETL) can run on it — the same engine as the DB-connector path.")
def import_traces(
    source: Optional[str] = None,
    dataset_name: str = "traces",
    session_id: Optional[str] = None,
    fmt: Optional[str] = None,
    records: Optional[List[Dict[str, Any]]] = None,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_or_create_session(session_id)
    arrow_table = TraceImporter.load_source(source=source, records=records, fmt=fmt)
    meta = sess.register_dataset(dataset_name, arrow_table, {"source": source, "kind": "trace"})

    cat = get_meta_registry(sess.session_id)
    cols = [_CM(name=c, data_type="UNKNOWN") for c in meta.column_names]
    cat.register_table(_TA(
        dataset_name=dataset_name, display_name=dataset_name,
        description=f"Trace data imported from {source}",
        row_count=meta.row_count, column_count=meta.column_count,
        columns=cols, tags=["trace", "imported"]
    ))
    return json.dumps({
        "status": "success",
        "session_id": sess.session_id,
        "dataset_name": dataset_name,
        "row_count": meta.row_count,
        "columns": meta.column_names,
        "summary": f"Imported {meta.row_count:,} trace spans/events into session '{sess.session_id}' (table '{dataset_name}')."
    }, ensure_ascii=False)

# ---------------- Trace / Web Analytics (on a session-resident table) ----------------

@mcp.tool(name="analyze_conversion_funnel", description="Calculate sequential conversion funnel, drop-off and step conversion over a session-resident trace/event table. chart_spec is a Vega-Lite bar of step user counts.")
def analyze_conversion_funnel(session_id: str, dataset_name: str, steps: List[str], date_from: Optional[str] = None, date_to: Optional[str] = None) -> str:
    res = calculate_funnel(session_id, dataset_name, steps, date_from, date_to)
    chart_spec = ChartSpecBuilder.build_funnel_chart(res.get("steps") or [])
    return json.dumps({"status": "success", "funnel": res, "chart_spec": chart_spec}, ensure_ascii=False)

@mcp.tool(name="analyze_user_flow", description="Calculate page navigation transition matrix and an ECharts Sankey option over a session-resident trace/event table.")
def analyze_user_flow(session_id: str, dataset_name: str, limit_paths: int = 15) -> str:
    res = calculate_user_flow(session_id, dataset_name, limit_paths=limit_paths)
    chart_spec = ChartSpecBuilder.build_sankey_chart(res.get("nodes") or [], res.get("links") or [])
    return json.dumps({"status": "success", "user_flow": res, "chart_spec": chart_spec}, ensure_ascii=False)

@mcp.tool(name="analyze_cohort_retention", description="Calculate N-day cohort retention grid over a session-resident trace/event table. chart_spec is a Vega-Lite heatmap of day rates.")
def analyze_cohort_retention(session_id: str, dataset_name: str, days: int = 7) -> str:
    res = calculate_retention(session_id, dataset_name, days=days)
    chart_spec = ChartSpecBuilder.build_retention_heatmap(res.get("retention_matrix") or [])
    return json.dumps({"status": "success", "retention": res, "chart_spec": chart_spec}, ensure_ascii=False)

@mcp.tool(name="analyze_page_performance", description="Calculate PV/UV and average dwell by page path over a session-resident trace/event table.")
def analyze_page_performance(session_id: str, dataset_name: str, limit: int = 20) -> str:
    res = calculate_page_metrics(session_id, dataset_name, limit=limit)
    return json.dumps({"status": "success", "page_metrics": res}, ensure_ascii=False)

@mcp.tool(name="inspect_trace_and_replay", description="Retrieve an OpenTelemetry span waterfall (by trace_id) or a breadcrumb replay timeline (by telemetry session) from a session-resident trace table.")
def inspect_trace_and_replay(session_id: str, dataset_name: str, trace_id: Optional[str] = None, telemetry_session_id: Optional[str] = None) -> str:
    result = {}
    if trace_id:
        result["waterfall"] = get_trace_waterfall(session_id, dataset_name, trace_id)
    if telemetry_session_id:
        result["replay"] = get_session_action_replay(session_id, dataset_name, telemetry_session_id)
    return json.dumps({"status": "success", "data": result}, ensure_ascii=False)

# ---------------- Modern Data Stack (MDS) Tools ----------------

@mcp.tool(name="query_semantic_metric", description="Query standardized business metrics from Semantic Metric Store with auto-compiled SQL. endorsed_only defaults to true unless explicitly false. Pass as_of to compile the endorsed definition known at that time; overlapping definitions return UNDETERMINED and no SQL.")
def query_semantic_metric(
    session_id: str,
    metric_names: List[str],
    dimensions: Optional[List[str]] = None,
    filters: Optional[str] = None,
    order_by: Optional[str] = None,
    limit: int = 100,
    endorsed_only: Optional[bool] = None,
    as_of: Optional[str] = None,
) -> str:
    store = get_semantic_store(session_id)
    enforce_endorsed = _mcp_endorsed(endorsed_only)
    try:
        if as_of:
            decision = store.query_as_of(
                metric_names, as_of, dimensions, filters, order_by=order_by, limit=limit,
            )
            if decision["status"] == "UNDETERMINED":
                return json.dumps({
                    "status": "UNDETERMINED",
                    "conflicts": decision.get("conflicts") or [],
                    "sql": [],
                }, ensure_ascii=False)
            if decision["status"] != "ANSWERABLE":
                return json.dumps({
                    "status": "error",
                    "message": decision.get("reason"),
                    "answerability": {
                        "status": "UNANSWERABLE",
                        "metric_id": decision.get("metric_id"),
                        "sql": "",
                        "reason": decision.get("reason"),
                    },
                }, ensure_ascii=False)
            sql = decision["sql"]
            warnings = []
            enforce_endorsed = True
        elif enforce_endorsed:
            warnings = []
            for name in metric_names:
                gate = store.check_answerable(name)
                if gate["status"] != "ANSWERABLE":
                    return json.dumps({
                        "status": "error",
                        "message": gate["reason"],
                        "answerability": gate,
                    }, ensure_ascii=False)
            sql = store.compile_governed(metric_names, dimensions, filters, order_by=order_by, limit=limit)
        else:
            warnings = store.check_endorsement_warnings(metric_names, endorsed_only=False)
            sql = store.compile_governed(metric_names, dimensions, filters, order_by=order_by, limit=limit)
        res = run_duckdb_sql(session_id, sql, limit=limit, governed=True, endorsed_only=enforce_endorsed)
    except (ValueError, PermissionError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    versions = {name: store.metric_version(name) for name in metric_names}
    payload: Dict[str, Any] = {
        "status": "success",
        "compiled_sql": sql,
        "result": res,
        "governed": True,
        "metric_versions": versions,
    }
    if warnings or res.get("endorsement_warnings"):
        payload["endorsement_warnings"] = warnings + (res.get("endorsement_warnings") or [])
    return json.dumps(payload, ensure_ascii=False)

@mcp.tool(name="register_semantic_metric", description="Register a metric formula on a session table. On the single-table compile path, a non-empty dimension list is a whitelist; an empty list does not restrict the caller. A registered semantic model uses the governed join path.")
def register_semantic_metric(
    session_id: str,
    name: str,
    table_name: str,
    formula: str,
    aggregation_type: str = "SUM",
    dimensions: Optional[List[str]] = None,
    display_name: Optional[str] = None,
    description: str = "",
    numerator_metric: Optional[str] = None,
    denominator_metric: Optional[str] = None,
    endorsement_status: str = "draft",
    endorsement_note: str = "",
) -> str:
    metric = MetricDefinition(
        name=name,
        display_name=display_name,
        description=description,
        table_name=table_name,
        formula=formula,
        aggregation_type=aggregation_type,
        dimensions=dimensions or [],
        numerator_metric=numerator_metric,
        denominator_metric=denominator_metric,
        endorsement_status=endorsement_status,
        endorsement_note=endorsement_note,
    )
    get_semantic_store(session_id).register_metric(metric)
    return json.dumps({"status": "success", "metric": metric.model_dump()}, ensure_ascii=False)

@mcp.tool(name="list_semantic_metrics", description="List metric definitions registered in this session.")
def list_semantic_metrics(session_id: str) -> str:
    metrics = [m.model_dump() for m in get_semantic_store(session_id).list_metrics()]
    return json.dumps({"status": "success", "metrics": metrics}, ensure_ascii=False)

@mcp.tool(name="register_semantic_model", description="Register a semantic model: grain, columns, and many-to-one entities. Joins follow a foreign key toward a primary key, at most two hops.")
def register_semantic_model(
    session_id: str,
    name: str,
    table_name: str,
    grain: List[str],
    columns: Optional[List[str]] = None,
    entities: Optional[List[Dict[str, str]]] = None,
    agg_time_dimension: Optional[str] = None,
) -> str:
    model = SemanticModel(
        name=name,
        table_name=table_name,
        grain=grain,
        columns=columns or [],
        entities=[EntityRef(**entity) for entity in (entities or [])],
        agg_time_dimension=agg_time_dimension,
    )
    get_semantic_store(session_id).register_model(model)
    return json.dumps({"status": "success", "model": model.model_dump()}, ensure_ascii=False)

@mcp.tool(name="list_session_datasets", description="List every table in the session workspace: Arrow memory tables, materialized wide/clean/DAG tables, DuckDB views, and zero-copy Parquet views. Credentials and file paths in source are redacted. `columns` lists names; `column_schema` lists name/type pairs. 列出会话中的全部表。")
def list_session_datasets(session_id: str) -> str:
    """List the session workspace inventory.

    Args:
        session_id: 会话 ID。Session id.
    """
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    rows = []
    for item in sess.list_tables_inventory():
        row = dict(item)
        # `columns` stays a list of names (existing contract); typed schema is `column_schema`.
        row["column_schema"] = item.get("columns") or []
        row["columns"] = [col["name"] for col in row["column_schema"]]
        row["name"] = item.get("dataset_name")
        row["source"] = item.get("source_info") or {}
        rows.append(row)
    return json.dumps({"status": "success", "datasets": rows}, ensure_ascii=False, default=str)

@mcp.tool(name="execute_data_cleaning", description="Clean dirty data: deduplicate, fill missing values (mean/median/mode/constant), and clip outliers.")
def execute_data_cleaning(
    session_id: str,
    source_table: str,
    target_table: str,
    dedup_keys: Optional[List[str]] = None,
    fillna_rules: Optional[Dict[str, Any]] = None,
    outlier_clip_cols: Optional[Dict[str, Dict[str, float]]] = None
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    res = DataCleaner.clean_table(con, source_table, target_table, dedup_keys, fillna_rules, outlier_clip_cols)
    sess.sync_materialized_table(target_table, {"derived_from": source_table, "kind": "cleaned_table"})
    return json.dumps({"status": "success", "cleaning_result": res}, ensure_ascii=False)

@mcp.tool(name="create_wide_table", description="Join a fact table to dimension tables into one wide table. Refuses a 1:N fan-out unless allow_fanout is true. Call discover_table_relations and check_join_safety first. 连接事实表与维度表；默认拒绝行膨胀。请先调用 discover_table_relations / check_join_safety。Returns wide_table_name, row_count, columns, and join_safety.")
def create_wide_table(
    session_id: str,
    target_name: str,
    fact_table: str,
    dimension_joins: List[Dict[str, Any]],
    allow_fanout: bool = False,
    metric_col: Optional[str] = None,
) -> str:
    """Build a wide table and register it in the session inventory.

    Args:
        session_id: 会话 ID。Session id.
        target_name: 宽表名称。Name of the materialized wide table.
        fact_table: 事实表。Fact table that sets the row grain.
        dimension_joins: 维度连接，每项包含 dim_table、on，可选 select_cols。Dimension joins.
        allow_fanout: 为 true 时即使行数膨胀也物化。Materialize even when the join inflates fact rows.
        metric_col: 可选度量列，用于检测 SUM 被连接放大。Optional numeric fact column checked for SUM inflation.
    """
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    try:
        res = Materializer.create_wide_table(
            sess.get_duckdb_conn(), target_name, fact_table, dimension_joins,
            allow_fanout=allow_fanout, metric_col=metric_col,
        )
        sess.sync_materialized_table(target_name, {"derived_from": fact_table, "kind": "wide_table"})
    except (ValueError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "wide_table": res}, ensure_ascii=False, default=str)

@mcp.tool(
    name="register_dag_model",
    description=(
        "Register a named read-only SQL model for a session's dbt-style DAG. "
        "Defaults to table materialization and infers dependencies when depends_on is empty. "
        "Call run_dag_pipeline with the same session_id to materialize the model."
    ),
)
def register_dag_model(
    session_id: str,
    name: str,
    sql: str,
    materialization: str = "table",
    depends_on: Optional[List[str]] = None,
) -> str:
    try:
        safe_ident(name)
        safe_model_sql(sql)
        model = DAGModel(
            name=name,
            sql=sql,
            materialization=materialization,
            depends_on=depends_on or [],
        )
        registered = get_pipeline_engine(session_id).register_model(model)
    except ValueError as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "model": registered.model_dump()}, ensure_ascii=False)


@mcp.tool(name="run_dag_pipeline", description="Execute a dbt-style DAG. Models in the same stage run one after another on the session connection, not concurrently.")
def run_dag_pipeline(session_id: str) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    pipe = get_pipeline_engine(session_id)
    res = pipe.run_pipeline(con)
    for model_name in res.get("execution_order") or []:
        sess.sync_materialized_table(model_name, {"kind": "dag_model"})
    sess.list_tables_inventory()
    return json.dumps({"status": "success", "pipeline_execution": res}, ensure_ascii=False, default=str)

@mcp.tool(name="reverse_sync_destination", description="Reverse ETL: sync analytical table/RFM scores back to target database or file.")
def reverse_sync_destination(
    session_id: str,
    source_table: str,
    dest_conn_str: str,
    dest_table_name: str,
    mode: str = "replace",
    chunk_size: int = 50000,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    try:
        res = DestinationSync.sync_table_to_destination(
            con, source_table, dest_conn_str, dest_table_name, mode, chunk_size=chunk_size,
        )
    except (ValueError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "sync_result": res}, ensure_ascii=False)

@mcp.tool(name="export_audience_cohort", description="Export an audience segment to JSON or CSV. total_audience_count is the filtered total. exported_count is the returned page. truncated is true when the page is shorter than the total.")
def export_audience_cohort(
    session_id: str,
    source_table: str,
    filter_sql: Optional[str] = None,
    export_columns: Optional[List[str]] = None,
    format_type: str = "json",
    limit: int = 1000
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    res = AudienceExporter.export_cohort(con, source_table, filter_sql, export_columns, format_type, limit)
    return json.dumps({"status": "success", "audience": res}, ensure_ascii=False)

@mcp.tool(name="send_operational_webhook_alert", description="Send an alert. feishu is a post card, dingtalk and slack have their own bodies. wecom, wechat, weixin, qywx, wxwork, and wechat_work send WeCom markdown. Any other platform sends generic JSON. A failed send is status FAILED and still includes simulated_payload.")
def send_operational_webhook_alert(
    webhook_url: str,
    title: str,
    message: str,
    platform: str = "generic",
    extra_metrics: Optional[Dict[str, Any]] = None
) -> str:
    res = WebhookPusher.send_alert(webhook_url, title, message, platform, extra_metrics)
    return json.dumps({"status": "success", "alert_result": res}, ensure_ascii=False)

@mcp.tool(name="assert_data_quality", description="Run Great-Expectations style data quality assertions in one table scan. Supported rule types: not_null, unique, between, row_count, in_set (values list of 1-200 scalars, no null (use allow_null); unknown columns fail only that rule), regex (DuckDB RE2 pattern, max 500 characters, allow_null). Failures return unexpected counts and percents only, never sample values.")
def assert_data_quality(session_id: str, table: str, rules: List[Dict[str, Any]]) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    try:
        res = DataQualityAssertions.run_suite(con, table, rules)
    except ValueError as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    except Exception:
        # Never echo raw exception text: it may carry table cell values.
        # Do not log here: configure_logging() writes to stdout and would
        # break the MCP stdio JSON-RPC stream.
        return json.dumps({"status": "error", "message": "Quality assertion failed"})
    return json.dumps({"status": "success", "quality_report": res}, ensure_ascii=False)

@mcp.tool(name="detect_table_schema_drift", description="Detect column additions, removals, and type alterations against baseline schema.")
def detect_table_schema_drift(session_id: str, table: str, baseline_schema: Dict[str, str]) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    res = SchemaDrifter.detect_drift(con, table, baseline_schema)
    return json.dumps({"status": "success", "drift_report": res}, ensure_ascii=False)


# ---------------- Palantir-Style Agentic Ontology Tools ----------------

@mcp.tool(name="ontology_list_schema", description="List business interfaces (InterfaceTypes), entities (ObjectTypes), relation graphs (LinkTypes), actions (ActionTypes), and functions (FunctionTypes).")
def ontology_list_schema(session_id: Optional[str] = None) -> str:
    engine = get_ontology_engine(session_id or "_global")
    summary = engine.get_ontology_schema_summary()
    return json.dumps({"status": "success", "ontology_schema": summary}, ensure_ascii=False)

@mcp.tool(name="ontology_query_objects", description="Query business entity instances (or polymorphic InterfaceType) with property projections, filters, writeback overlay, and RBAC masking.")
def ontology_query_objects(
    session_id: str,
    object_type: str,
    filters: Optional[str] = None,
    properties: Optional[List[str]] = None,
    limit: int = 50,
    include_writeback: bool = True,
    actor_role: Optional[str] = None,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(session_id)
    try:
        res = engine.query_object_instances(
            con,
            object_type,
            filters,
            properties,
            limit,
            include_writeback=include_writeback,
            actor_role=actor_role,
        )
    except (ValueError, PermissionError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "data": res}, ensure_ascii=False)

@mcp.tool(name="ontology_query_interfaces", description="Polymorphically query all ObjectTypes implementing an InterfaceType, projecting mapped properties into the canonical interface schema.")
def ontology_query_interfaces(
    session_id: str,
    interface_name: str,
    filters: Optional[str] = None,
    properties: Optional[List[str]] = None,
    limit: int = 50,
    include_writeback: bool = True,
    actor_role: Optional[str] = None,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(session_id)
    try:
        res = engine.query_interface_instances(
            con,
            interface_name,
            filters=filters,
            properties=properties,
            limit=limit,
            include_writeback=include_writeback,
            actor_role=actor_role,
        )
    except (ValueError, PermissionError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "data": res}, ensure_ascii=False)

@mcp.tool(name="ontology_traverse_links", description="Graph-traverse from a source entity instance along relation links. Supports multi-hop link_path, symmetric links, transitive closure (include_transitive=True), and writeback overlay.")
def ontology_traverse_links(
    session_id: str,
    source_object_type: str,
    source_instance_id: str,
    link_name: str,
    limit: int = 50,
    link_path: Optional[List[str]] = None,
    max_hops: int = 4,
    include_transitive: bool = False,
    include_writeback: bool = True,
    actor_role: Optional[str] = None,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(session_id)
    try:
        res = engine.traverse_links(
            con, source_object_type, source_instance_id, link_name, limit,
            link_path=link_path, max_hops=max_hops,
            include_transitive=include_transitive,
            include_writeback=include_writeback,
            actor_role=actor_role,
        )
    except (ValueError, PermissionError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "traversal": res}, ensure_ascii=False)

@mcp.tool(name="ontology_entity_graph", description="Return the ontology entity graph: nodes, edges, broken_edges, and interfaces.")
def ontology_entity_graph(session_id: Optional[str] = None) -> str:
    graph = get_ontology_engine(session_id or "_global").entity_graph()
    return json.dumps({"status": "success", "entity_graph": graph}, ensure_ascii=False)

@mcp.tool(name="ontology_execute_action", description="Execute an atomic business action on an entity instance with parameter constraints, RBAC, closed-world precondition verification, and audit logging. dry_run defaults to true.")
def ontology_execute_action(
    session_id: str,
    action_name: str,
    instance_id: str,
    parameters: Dict[str, Any],
    dry_run: bool = True,
    target_object_type: Optional[str] = None,
    actor_role: Optional[str] = None,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(session_id)
    try:
        audit = engine.execute_action(
            con,
            action_name,
            instance_id,
            parameters,
            dry_run,
            target_object_type=target_object_type,
            actor_role=actor_role,
        )
    except (ValueError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "action_audit": audit}, ensure_ascii=False)

@mcp.tool(name="ontology_evaluate_function", description="Evaluate a registered Function on Objects (FunctionType) on an entity instance or filtered set of instances.")
def ontology_evaluate_function(
    session_id: str,
    function_name: str,
    instance_id: Optional[str] = None,
    parameters: Optional[Dict[str, Any]] = None,
    filters: Optional[str] = None,
    target_object_type: Optional[str] = None,
    limit: int = 50,
    include_writeback: bool = True,
    actor_role: Optional[str] = None,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(session_id)
    try:
        res = engine.evaluate_function(
            con,
            function_name,
            instance_id=instance_id,
            parameter_values=parameters or {},
            filters=filters,
            target_object_type=target_object_type,
            limit=limit,
            include_writeback=include_writeback,
            actor_role=actor_role,
        )
    except (ValueError, PermissionError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "function_evaluation": res}, ensure_ascii=False)

@mcp.tool(name="ontology_validate_commitment", description="Validate live session data against formal ontological commitments: PK uniqueness/non-null, SHACL-like property constraints, disjointness axioms (disjoint_with), and link cardinality.")
def ontology_validate_commitment(
    session_id: str,
    object_type: Optional[str] = None,
    include_writeback: bool = True,
) -> str:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        return json.dumps({"status": "error", "message": f"Session '{session_id}' not found"})
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(session_id)
    try:
        report = engine.validate_ontological_commitment(
            con,
            object_type_name=object_type,
            include_writeback=include_writeback,
        )
    except (ValueError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "commitment_report": report}, ensure_ascii=False)


@mcp.tool(name="import_excel_or_csv", description="Ingest .xlsx or CSV into a session. Omitting sheet_name reads the first worksheet. sheet_name='*' loads every non-empty .xlsx sheet into the same session. A sheet name that is not in the workbook is an error. Legacy .xls is rejected. 整本导入使用 sheet_name='*'。")
def import_excel_or_csv(
    file_path: str,
    dataset_name: str,
    session_id: Optional[str] = None,
    sheet_name: Optional[str] = None,
    limit: Optional[int] = None
) -> str:
    """Import a CSV or Excel file.

    Args:
        file_path: 本地文件路径。Filesystem path of the .xlsx or CSV file.
        dataset_name: 单表导入时的表名；整本导入时作为每张表名的前缀。Dataset name, or the prefix used for each sheet.
        session_id: 可选会话 ID，省略则新建。Optional session id. A new session is created when omitted.
        sheet_name: 工作表名。省略读取第一张；'*' 把所有非空 Sheet 导入同一 session。Sheet name. Omit for the first sheet. '*' imports every non-empty sheet.
        limit: 每个 Sheet 或单表最多读取的行数。Maximum rows per sheet or table.
    """
    try:
        mgr = SessionManager()
        sess = mgr.get_or_create_session(session_id)
        conn_str = f"file://{file_path}"
        connector = ConnectorFactory.get_connector(conn_str)
        if (sheet_name or "").strip() == "*":
            imported_tables = []
            total_rows = 0
            base_name = os.path.basename(file_path)
            for sheet, sheet_table in connector.fetch_all_sheets_to_arrow(limit=limit):
                if sheet_table.num_rows == 0:
                    continue
                table_name = slugify_sheet_name(dataset_name, sheet)
                meta = sess.register_dataset(
                    table_name, sheet_table, {"source_file": file_path, "sheet_name": sheet},
                )
                get_meta_registry(sess.session_id).register_table(TableAsset(
                    dataset_name=table_name,
                    display_name=table_name,
                    description=f"Imported sheet {sheet} from {base_name}",
                    row_count=meta.row_count,
                    column_count=meta.column_count,
                    columns=[ColumnMeta(name=column, data_type="UNKNOWN") for column in meta.column_names],
                    tags=["file_import", "excel_csv", "multi_sheet"],
                ))
                imported_tables.append({
                    "sheet_name": sheet,
                    "dataset_name": table_name,
                    "row_count": meta.row_count,
                    "column_count": meta.column_count,
                    "columns": meta.column_names,
                })
                total_rows += meta.row_count
            return json.dumps({
                "status": "success",
                "session_id": sess.session_id,
                "imported_tables": imported_tables,
                "row_count": total_rows,
                "summary": (
                    f"Imported {len(imported_tables)} non-empty sheets ({total_rows:,} rows) "
                    f"from {base_name} into session '{sess.session_id}'."
                ),
            }, ensure_ascii=False)
        arrow_table = connector.fetch_to_arrow(
            query_or_table=sheet_name or "",
            limit=limit
        )
        meta = sess.register_dataset(dataset_name, arrow_table, {"source_file": file_path})
    except (ValueError, FileNotFoundError) as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)

    # Register into Catalog
    cat = get_meta_registry(sess.session_id)
    cols = [ColumnMeta(name=c, data_type="UNKNOWN") for c in meta.column_names]
    cat.register_table(TableAsset(
        dataset_name=dataset_name,
        display_name=dataset_name,
        description=f"Imported from {os.path.basename(file_path)}",
        row_count=meta.row_count,
        column_count=meta.column_count,
        columns=cols,
        tags=["file_import", "excel_csv"]
    ))

    return json.dumps({
        "status": "success",
        "session_id": sess.session_id,
        "dataset_name": dataset_name,
        "row_count": meta.row_count,
        "column_count": meta.column_count,
        "columns": meta.column_names,
        "memory_bytes": meta.memory_bytes,
        "summary": f"Successfully loaded {os.path.basename(file_path)} with {meta.row_count:,} rows and {meta.column_count} columns into session '{sess.session_id}'."
    }, ensure_ascii=False)


@mcp.tool(name='discover_business_report', description="Inspect a session dataset and suggest field mappings and latest comparison windows. Returns ranked metric_candidates/time_candidates (ID-like columns and unparseable time names are excluded from the preferred metric and time column), table endorsement status and context_hints (guides and registered metrics). Suggestions are candidates, not business semantics. closing_balance and distinct_count are not additive: use compare_metric, never decompose_change. ratio may use compare_metric or decompose_change (mode=ratio or mode=ratio_dimension). Additive sum may use decompose_change (mode=dimension). Reuse session_id from import/connect. No external writes.")
def discover_business_report(session_id: str, dataset_name: str, grain: str = 'month') -> str:
    from app.operators.business_report import discover_report
    return json.dumps(discover_report(session_id,dataset_name,grain),ensure_ascii=False,default=str)

@mcp.tool(name='generate_business_report', description='Generate a general evidence report for an uploaded/session dataset: SUM metric changes, selected time grain, up to two separate dimension contributions, Z-score anomalies, checks and next steps. Pass config matching BusinessReportRequest: metric, time_column, dimensions, grain, base_start/base_end/current_start/current_end (ISO dates, end-exclusive); optional mapping product/quantity/price/discount/sales/cost/order and discount_scale 1 or 100 enables validated profit midpoint decomposition. Optional filter_dimension/filter_value enables iterative drilldown. Reports are accounting evidence, not causal proof; missing capabilities are explicit; no writes.')
def generate_business_report_tool(session_id: str, dataset_name: str, config: Dict[str, Any]) -> str:
    from app.schemas.requests import BusinessReportRequest
    from app.operators.business_report import generate_business_report
    req=BusinessReportRequest(**{**config,'session_id':session_id,'dataset_name':dataset_name})
    return json.dumps(generate_business_report(req),ensure_ascii=False,default=str)



from app.schemas.requests import MetricCompareRequest, DecompositionRequest, SensitivityRequest

@mcp.tool(name='compare_metric', description='Compare a typed metric (sum, ratio of sums, distinct_count, closing_balance) across explicit end-exclusive windows and calendar buckets. Strict mode requires caller completeness watermark; aware timestamps require offsets and IANA timezone. Returns v2 evidence identical to REST. No writes or Agent loop.')
def compare_metric_tool(request: MetricCompareRequest) -> dict:
    from app.operators.analytical_tools import compare_metric
    if request.endorsed_only is not False:
        request = request.model_copy(update={"endorsed_only": True})
    return compare_metric(request)

@mcp.tool(name='decompose_change', description='Independent change decomposition: additive dimension (sum only), numerator/denominator ratio midpoint, ratio_dimension (any ratio metric by one dimension: exact-midpoint within-member rate effect + denominator-share mix effect; requires ratio metric, dimension and non-negative denominators; accounting allocation not causal; per-dimension results are not additive across dimensions), or validated hierarchical profit midpoint with field mapping. Returns full reconciliation and Top-K omitted contribution, v2 evidence. Contribution is not causality. Uses the same metric/time contract as compare_metric.')
def decompose_change_tool(request: DecompositionRequest) -> dict:
    from app.operators.analytical_tools import decompose_change
    if request.endorsed_only is not False:
        request = request.model_copy(update={"endorsed_only": True})
    return decompose_change(request)

@mcp.tool(name='analyze_sensitivity', description='Independent read-only anomaly sensitivity: baseline-fitted Z-score/IQR/MAD, optional group cohorts, row or entity exclusion, original versus reviewed typed metric comparisons. Zero dispersion/missing reference groups are unscored and retained; no source rows are deleted. Returns candidate truncation, population counts and v2 evidence.')
def analyze_sensitivity_tool(request: SensitivityRequest) -> dict:
    from app.operators.analytical_tools import analyze_sensitivity
    if request.endorsed_only is not False:
        request = request.model_copy(update={"endorsed_only": True})
    return analyze_sensitivity(request)

from app.schemas.requests import OrderInvestigationRequest

@mcp.tool(name='investigate_orders', description='Read-only order investigation with shared metric/time contracts and evidence v2. Requires SUM profit, complete order/product/quantity/price/discount/sales/cost mapping and anomaly_column. Reproduces MAD/IQR/Z-score candidates; classifies order-periods by amount/ledger mismatch, baseline product discount outlier, insufficient evidence, or large/other orders passing checks. Returns additive category contributions, overlap flags and drilldown requests. order_ids filters detail only, preserving references. Passing checks is not proof of normal business or causal impact.')
def investigate_orders_tool(request: OrderInvestigationRequest) -> dict:
    from app.operators.order_investigation import investigate_orders
    return investigate_orders(request)

from app.schemas.requests import OrderReconciliationRequest

@mcp.tool(name='reconcile_order_amounts', description='Read-only forensic amount checks and exact-order exclusion profit bridges. Requires SUM profit and full order/product/quantity/price/discount/sales/cost mapping. Empty order_ids selects all amount/ledger mismatches without Top-K bias; explicit IDs select those orders. Optional line_id detects repeated IDs; adjustments are signed line-level tax/freight columns, never inferred tax rates. Returns duplicate features, observed/candidate multipliers, alternative discount formulas, original/excluding-selected midpoint bridges and effect differences with v2 evidence. Hypotheses are not verified errors; source data unchanged.')
def reconcile_order_amounts_tool(request: OrderReconciliationRequest) -> dict:
    from app.operators.order_reconciliation import reconcile_order_amounts
    return reconcile_order_amounts(request)

from app.schemas.requests import DiscountDriversRequest

@mcp.tool(name='analyze_discount_drivers', description='Read-only discount driver decomposition after whole-order accounting-mismatch exclusion or explicit excluded IDs. SUM profit and complete mapping required. Splits the shared midpoint profit-bridge discount effect into within-SKU member rate deepening versus list-amount sales mix, across product plus up to four dimensions. Each view independently reconciles to the same effect; never add views. New/disappearing member rates are carried from the observed period as an allocation convention. focus_dimension/member drill evidence without refitting coefficients. Returns exclusion counts, omitted contribution, stable-context order evidence and v2 evidence, not causal proof.')
def analyze_discount_drivers_tool(request: DiscountDriversRequest) -> dict:
    from app.operators.discount_drivers import analyze_discount_drivers
    return analyze_discount_drivers(request)

from app.schemas.requests import DiscountOrderAuditRequest

@mcp.tool(name='audit_discount_orders', description='Read-only prioritized discount order audit. Requires SUM profit, complete mapping, customer_column and channel_column; optional product_ids and filters target the review. Excludes accounting-mismatch whole orders by default. Baseline hierarchy: product/customer/channel, product/channel, product; min_reference_orders counts distinct IDs. Returns current-volume discount burden, reference coverage, selected-product versus all-product scoped order profit, configurable P0/P1/P2/P3 checks, and stable focus_order_id/focus_customer/focus_channel drilldowns. Positive burden is not period profit attribution or recoverable loss. v2 evidence, no Agent or writes.')
def audit_discount_orders_tool(request: DiscountOrderAuditRequest) -> dict:
    from app.operators.discount_order_audit import audit_discount_orders
    return audit_discount_orders(request)

from app.schemas.requests import DiscountScenarioRequest

@mcp.tool(name='simulate_discount_scenarios', description='Read-only discount caps and volume-loss stress. Shared metric/time/mapping and hierarchical baseline audit contracts. discount_caps/volume_reductions are fractions; zero volume loss always included. variable_cost_share defines how much mapped cost falls with volume; other cost stays fixed. Returns full-population cap grid, per-product grid, detail-only order_ids with target/scoped-order break-even rates and baseline restore uplift, coverage, rounding residual, SQL evidence v2 and audit drilldowns. cost_share_cases (default 0/0.5/1) returns total and per-product preserve-profit/nonloss feasible boundaries and raw zero-profit roots. robustness_volume_drop compares all configured cost cases and individual products; robust means no loss and no deterioration under those assumptions, not demand evidence. No estimated elasticity, guaranteed recovery or writes. Missing baseline yields null restore result; incompatible accounting rejected.')
def simulate_discount_scenarios_tool(request: DiscountScenarioRequest) -> dict:
    from app.operators.discount_scenarios import simulate_discount_scenarios
    return simulate_discount_scenarios(request)

# ---------------- Hex-Style Context Studio, dbt YAML, Trail Playbooks & Health Tools ----------------
from app.catalog.context_studio import get_context_studio, ContextGuide
from app.copilot.analysis_trail import get_trail_ledger, AnalysisTrailLedger
from app.observability.context_health import ContextHealthAuditor

@mcp.tool(name="set_workspace_context_rules", description="Configure Hex Context Studio Layer 1 workspace rules: global/session system instructions, naming conventions, and endorsed_only_default guardrail.")
def set_workspace_context_rules(
    session_id: str = "_global",
    system_rules: str = "",
    endorsed_only_default: bool = False,
    naming_conventions: Optional[Dict[str, str]] = None,
) -> str:
    studio = get_context_studio(session_id)
    rule = studio.set_workspace_rules(
        system_rules=system_rules,
        endorsed_only_default=endorsed_only_default,
        naming_conventions=naming_conventions,
    )
    return json.dumps({"status": "success", "rule": rule.model_dump()}, ensure_ascii=False)

@mcp.tool(name="register_context_guide", description="Register a Hex Context Studio Layer 2 Markdown business guide/SOP bound to workspace, table, metric, or model.")
def register_context_guide(
    name: str,
    title: str,
    content: str,
    session_id: str = "_global",
    scope: str = "workspace",
    target_names: Optional[List[str]] = None,
    tags: Optional[List[str]] = None,
    endorsement_status: str = "endorsed",
) -> str:
    studio = get_context_studio(session_id)
    guide = ContextGuide(
        name=name,
        title=title,
        content=content,
        scope=scope,  # type: ignore[arg-type]
        target_names=target_names or [],
        tags=tags or [],
        endorsement_status=endorsement_status,  # type: ignore[arg-type]
    )
    saved = studio.register_guide(guide)
    return json.dumps({"status": "success", "guide": saved.model_dump()}, ensure_ascii=False)

@mcp.tool(name="endorse_context_asset", description="Set Hex Context Studio Layer 4 trust tier ('endorsed', 'draft', 'deprecated', 'warning') on a table, metric, model, or guide.")
def endorse_context_asset(
    asset_type: str,
    name: str,
    status: str = "endorsed",
    endorsement_note: str = "",
    endorsed_by: Optional[str] = None,
    session_id: str = "_global",
) -> str:
    studio = get_context_studio(session_id)
    try:
        res = studio.endorse_asset(
            asset_type=asset_type,  # type: ignore[arg-type]
            name=name,
            status=status,  # type: ignore[arg-type]
            endorsement_note=endorsement_note,
            endorsed_by=endorsed_by,
        )
    except ValueError as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", **res}, ensure_ascii=False)

@mcp.tool(name="resolve_session_context", description="Traverse the 4-layer Context Studio hierarchy (1. Workspace Context -> 2. Business Guides -> 3. Semantic Models/Metrics -> 4. Endorsements & proactive warnings) for a session.")
def resolve_session_context(
    session_id: str = "_global",
    dataset_name: Optional[str] = None,
    metric_names: Optional[List[str]] = None,
    endorsed_only: Optional[bool] = None,
) -> str:
    studio = get_context_studio(session_id)
    res = studio.resolve_hierarchy(
        dataset_name=dataset_name,
        metric_names=metric_names,
        endorsed_only=endorsed_only,
    )
    return json.dumps({"status": "success", **res}, ensure_ascii=False)

@mcp.tool(name="import_dbt_semantic_yaml", description="Import dbt Semantic Layer (MetricFlow) / OSI YAML definitions (semantic_models, measures, simple/ratio/derived/cumulative metrics) into the session SemanticMetricStore.")
def import_dbt_semantic_yaml(
    yaml_content: str,
    session_id: str = "_global",
    default_endorsement_status: str = "draft",
) -> str:
    store = get_semantic_store(session_id)
    try:
        res = store.import_dbt_semantic_yaml(
            yaml_content=yaml_content,
            default_endorsement_status=default_endorsement_status,
        )
    except ValueError as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", **res}, ensure_ascii=False)

@mcp.tool(name="export_dbt_semantic_yaml", description="Export registered SemanticModels and MetricDefinitions from SemanticMetricStore as dbt MetricFlow YAML.")
def export_dbt_semantic_yaml(session_id: str = "_global") -> str:
    store = get_semantic_store(session_id)
    yaml_str = store.export_dbt_semantic_yaml()
    return json.dumps({"status": "success", "session_id": session_id, "yaml_content": yaml_str}, ensure_ascii=False)

@mcp.tool(name="list_analysis_trail", description="List the ordered AnalysisStep ledger recorded in a session (Hex Threads-style inspectable trail).")
def list_analysis_trail(session_id: str, limit: int = 100) -> str:
    ledger = get_trail_ledger(session_id)
    steps = [s.model_dump() for s in ledger.list_steps(limit=limit)]
    return json.dumps({"status": "success", "session_id": session_id, "step_count": len(steps), "steps": steps}, ensure_ascii=False)

@mcp.tool(name="export_analysis_playbook", description="Promote a session's recorded analysis trail (or selected step_ids) into a reusable, parameterizable AnalysisPlaybook.")
def export_analysis_playbook(
    session_id: str,
    title: str,
    description: str = "",
    step_ids: Optional[List[str]] = None,
    parameters: Optional[Dict[str, Any]] = None,
    playbook_id: Optional[str] = None,
    endorsement_status: str = "endorsed",
) -> str:
    ledger = get_trail_ledger(session_id)
    try:
        pb = ledger.export_playbook(
            title=title,
            description=description,
            step_ids=step_ids,
            parameters=parameters,
            playbook_id=playbook_id,
            endorsement_status=endorsement_status,
        )
    except ValueError as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "success", "playbook": pb.model_dump()}, ensure_ascii=False)

@mcp.tool(name="replay_analysis_playbook", description="Replay a saved AnalysisPlaybook deterministically with optional parameter_overrides (e.g. new base/current dates, dataset_name, or filters).")
def replay_analysis_playbook(
    playbook_id: str,
    target_session_id: Optional[str] = None,
    parameter_overrides: Optional[Dict[str, Any]] = None,
) -> str:
    try:
        res = AnalysisTrailLedger.replay_playbook(
            playbook_id=playbook_id,
            target_session_id=target_session_id,
            parameter_overrides=parameter_overrides,
        )
    except ValueError as exc:
        return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    return json.dumps(res, ensure_ascii=False, default=str)

@mcp.tool(name="audit_agent_context_health", description="Run Hex Context Studio-style proactive observability audit over a session: computes context_health_score, ungoverned SQL ratio, unendorsed table queries, frequent caveats, and governance recommendations.")
def audit_agent_context_health(session_id: str = "_global") -> str:
    res = ContextHealthAuditor.audit_session_health(session_id)
    return json.dumps({"status": "success", **res}, ensure_ascii=False)

def _mcp_ok(payload: Dict[str, Any]) -> str:
    return json.dumps({"status": "success", **payload}, ensure_ascii=False, default=str)


def _mcp_err(exc: Exception) -> str:
    return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)


@mcp.tool(name="list_source_tables", description="List tables or worksheets in a connection string or local file. Excel returns sheet names; databases return user tables; a single file returns its file name. 列出数据源中的表或工作表。")
def list_source_tables(conn_str: str) -> str:
    """List source tables before importing them.

    Args:
        conn_str: 连接串或本地文件路径。Connection string or filesystem path.
    """
    try:
        tables = ConnectorFactory.get_connector(conn_str).list_tables()
    except (ValueError, FileNotFoundError) as exc:
        return _mcp_err(exc)
    return _mcp_ok({"tables": tables, "count": len(tables)})


@mcp.tool(name="list_shared_catalog", description="List server-configured shared Parquet datasets. Filesystem paths are redacted. 列出共享目录，不返回文件绝对路径。")
def list_shared_catalog() -> str:
    """List shared catalog datasets available for a zero-copy mount."""
    try:
        tables = get_shared_catalog_registry().list_shared_tables(redact_paths=True)
    except (ValueError, FileNotFoundError) as exc:
        return _mcp_err(exc)
    return _mcp_ok({"tables": tables})


@mcp.tool(name="mount_shared_catalog", description="Mount shared Parquet datasets into a session as zero-copy DuckDB views. Omit dataset_names or pass ['*'] to mount every available table. 把共享 Parquet 以零拷贝视图挂进会话。")
def mount_shared_catalog(
    session_id: Optional[str] = None,
    dataset_names: Optional[List[str]] = None,
) -> str:
    """Mount shared tables without copying them into Arrow memory.

    Args:
        session_id: 可选会话 ID，省略则新建。Optional session id. A new session is created when omitted.
        dataset_names: 要挂载的共享表名。省略或 ['*'] 挂载全部可用表。Shared dataset names; omit or ['*'] to mount every available table.
    """
    try:
        mounted = get_shared_catalog_registry().mount_shared_tables(session_id, dataset_names)
    except (ValueError, FileNotFoundError) as exc:
        return _mcp_err(exc)
    return _mcp_ok(mounted)


@mcp.tool(name="profile_table_grain", description="Profile a table's grain: candidate keys, table role, domain columns, and snapshot additivity hints. Do not SUM a periodic snapshot across periods. 表粒度与快照可加性画像。")
def profile_table_grain_tool(
    session_id: str,
    dataset_name: str,
    max_combo_size: int = 2,
) -> str:
    """Profile table grain from a full-table scan.

    Args:
        session_id: 会话 ID。Session id.
        dataset_name: 表名。Table name in the session.
        max_combo_size: 组合键最多包含的列数，取 1 到 3。Maximum columns in a composite key, from 1 to 3.
    """
    try:
        grain = profile_table_grain(session_id, dataset_name, max_combo_size=max_combo_size)
    except (ValueError, FileNotFoundError) as exc:
        return _mcp_err(exc)
    return _mcp_ok({"grain": grain})


@mcp.tool(name="discover_table_relations", description="Discover candidate join keys between two tables, including cardinality, coverage, orphan rate, and fan-out risk. When no key overlaps, recommend keyword_alignment. 发现两表候选连接键、基数和膨胀风险。")
def discover_table_relations_tool(
    session_id: str,
    left_table: str,
    right_table: str,
    max_candidates: int = 8,
) -> str:
    """Score empirical join-key candidates.

    Args:
        session_id: 会话 ID。Session id.
        left_table: 左表，通常是事实表。Left table, usually the fact table.
        right_table: 右表，通常是维度表。Right table, usually a dimension.
        max_candidates: 最多返回的候选键对数。Maximum candidate key pairs to return.
    """
    try:
        relations = discover_table_relations(
            session_id, left_table, right_table, max_candidates=max_candidates,
        )
    except (ValueError, FileNotFoundError) as exc:
        return _mcp_err(exc)
    return _mcp_ok({"relations": relations})


@mcp.tool(name="check_join_safety", description="Check whether dimension joins inflate fact rows or a metric SUM before building a wide table. 检查维度连接会不会放大事实表行数或度量合计。")
def check_join_safety_tool(
    session_id: str,
    fact_table: str,
    dimension_joins: List[Dict[str, Any]],
    metric_col: Optional[str] = None,
) -> str:
    """Verify row and metric fan-out for a proposed star join.

    Args:
        session_id: 会话 ID。Session id.
        fact_table: 事实表。Fact table that sets the expected grain.
        dimension_joins: 维度连接，每项包含 dim_table 和 on，可选 select_cols。Dimension joins.
        metric_col: 可选度量列，用于比较连接前后的 SUM。Optional numeric column checked for SUM inflation.
    """
    try:
        safety = check_join_safety(session_id, fact_table, dimension_joins, metric_col=metric_col)
    except (ValueError, FileNotFoundError) as exc:
        return _mcp_err(exc)
    return _mcp_ok({"join_safety": safety})


@mcp.tool(name="reconcile_tables", description="Reconcile two tables on an exact, trimmed, or domain key. Duplicate right keys are collapsed so materialization cannot inflate the left grain. 按精确、去空白或域名键对账，右侧重复键会折叠，避免行膨胀。")
def reconcile_tables_tool(
    session_id: str,
    left_table: str,
    right_table: str,
    left_key: str,
    right_key: str,
    normalize_key: str = "exact",
    left_metric: Optional[str] = None,
    right_metric: Optional[str] = None,
    right_select_cols: Optional[List[str]] = None,
    amount_tolerance: float = 0.01,
    sample_limit: int = 20,
    materialize_matched_as: Optional[str] = None,
) -> str:
    """Reconcile two tables and optionally materialize the matched left grain.

    Args:
        session_id: 会话 ID。Session id.
        left_table: 左表，物化时保持这张表的行粒度。Left table. Materialization keeps this grain.
        right_table: 右表。Right table. Duplicate keys on this side are collapsed.
        left_key: 左表连接列。Left key column.
        right_key: 右表连接列。Right key column.
        normalize_key: exact、lower_trim 或 domain。Key normalization mode.
        left_metric: 可选左表金额列。Optional left amount column.
        right_metric: 可选右表金额列。Optional right amount column.
        right_select_cols: 要从右表带到结果中的列。Right-side columns to carry onto the match.
        amount_tolerance: 金额容差，小于等于该值视为相等。Absolute amount tolerance.
        sample_limit: 匹配、只在左侧、只在右侧样本的最大行数。Maximum sample rows.
        materialize_matched_as: 可选，把左表粒度的对账结果物化为新表。Optional table name for the left-grain result.
    """
    try:
        reconciliation = reconcile_tables(
            session_id,
            left_table,
            right_table,
            left_key,
            right_key,
            normalize_key=normalize_key,
            left_metric=left_metric,
            right_metric=right_metric,
            right_select_cols=right_select_cols,
            amount_tolerance=amount_tolerance,
            sample_limit=sample_limit,
            materialize_matched_as=materialize_matched_as,
        )
    except (ValueError, FileNotFoundError) as exc:
        return _mcp_err(exc)
    return _mcp_ok({"reconciliation": reconciliation})


@mcp.tool(name="cross_table_join_olap", description="Fan-out-proof cross-table OLAP. key_join deduplicates the right key before aggregating at the left grain. keyword_alignment compares topic demand and supply when the tables share no key. 抗膨胀跨表 OLAP：键连接或关键词供需对齐。")
def cross_table_join_olap_tool(
    session_id: str,
    left_table: str,
    right_table: str,
    mode: str = "key_join",
    left_key: Optional[str] = None,
    right_key: Optional[str] = None,
    normalize_key: str = "exact",
    join_type: str = "left",
    dimensions: Optional[List[str]] = None,
    metrics: Optional[Dict[str, str]] = None,
    left_filter_sql: Optional[str] = None,
    right_filter_sql: Optional[str] = None,
    left_text_col: Optional[str] = None,
    right_text_col: Optional[str] = None,
    left_weight_col: Optional[str] = None,
    topics: Optional[List[Dict[str, Any]]] = None,
    limit: int = 50,
) -> str:
    """Run key-join OLAP or keyword supply-demand alignment.

    Args:
        session_id: 会话 ID。Session id.
        left_table: 左表。Left table. key_join aggregates at this grain.
        right_table: 右表。Right table. Its key is deduplicated in key_join mode.
        mode: key_join 或 keyword_alignment。key_join or keyword_alignment.
        left_key: key_join 的左表键。Left key column for key_join.
        right_key: key_join 的右表键。Right key column for key_join.
        normalize_key: exact、lower_trim 或 domain。Key normalization mode.
        join_type: left 或 inner。Left keeps unmatched left rows; inner drops them.
        dimensions: 分组列，可用 left. 或 right. 前缀。Group-by columns, optionally prefixed with left. or right.
        metrics: 左表度量到聚合函数的映射，如 sum、avg、count、min、max、count_distinct。Left-grain metric aggregations.
        left_filter_sql: 可选左表过滤谓词。Optional left-table filter predicate.
        right_filter_sql: 可选右表过滤谓词。Optional right-table filter predicate.
        left_text_col: keyword_alignment 的左表文本列。Left text column. Omit to auto-detect.
        right_text_col: keyword_alignment 的右表文本列。Right text column. Omit to auto-detect.
        left_weight_col: 可选需求权重列。Optional left weight column for demand share.
        topics: 主题列表，每项包含 topic 和 keywords。省略则从左表文本自动抽取。Topic definitions.
        limit: 返回行数上限。Maximum result rows.
    """
    try:
        olap = cross_table_join_olap(
            session_id,
            mode=mode,
            left_table=left_table,
            right_table=right_table,
            left_key=left_key,
            right_key=right_key,
            normalize_key=normalize_key,
            join_type=join_type,
            dimensions=dimensions,
            metrics=metrics,
            left_filter_sql=left_filter_sql,
            right_filter_sql=right_filter_sql,
            left_text_col=left_text_col,
            right_text_col=right_text_col,
            left_weight_col=left_weight_col,
            topics=topics,
            limit=limit,
        )
    except (ValueError, FileNotFoundError) as exc:
        return _mcp_err(exc)
    return _mcp_ok({"olap": olap})


def _redirect_stdout_log_handlers_to_stderr() -> None:
    """stdio 的 stdout 只能承载 JSON-RPC 帧：把指向 stdout 的日志 handler 改写到 stderr。"""
    loggers = [logging.getLogger()]
    loggers += [lg for lg in logging.Logger.manager.loggerDict.values() if isinstance(lg, logging.Logger)]
    for lg in loggers:
        for handler in lg.handlers:
            if isinstance(handler, logging.StreamHandler) and handler.stream in (sys.stdout, sys.__stdout__):
                handler.setStream(sys.stderr)


def run_mcp_server(
    transport: Optional[str] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    path: Optional[str] = None,
) -> None:
    transport = (transport or settings.MCP_TRANSPORT or "stdio").strip().lower()
    if not any(getattr(handler, "_data_agent_handler", False) for handler in logging.getLogger().handlers):
        configure_logging()

    if transport == "stdio":
        _redirect_stdout_log_handlers_to_stderr()
        mcp.run()
    elif transport in {"streamable-http", "http", "sse"}:
        resolved_host = host or settings.MCP_HOST
        validate_mcp_network_auth(resolved_host, settings.api_key_list)
        options: Dict[str, Any] = {}
        if not is_loopback_host(resolved_host):
            # SSE has separate stream and message URLs. Guard the whole listener.
            options["middleware"] = [Middleware(APIKeyPrefixMiddleware, path_prefix="/")]
        if transport != "sse":
            options["path"] = path or settings.MCP_PATH
        mcp.run(
            transport="sse" if transport == "sse" else "streamable-http",
            host=resolved_host,
            port=port or settings.MCP_SSE_PORT,
            **options,
        )
    else:
        raise ValueError(
            f"Unsupported MCP transport {transport!r}. "
            "Expected stdio, streamable-http, http, or sse."
        )


if __name__ == "__main__":
    run_mcp_server()
