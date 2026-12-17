from app.ontology.ontology_engine import get_ontology_engine
from app.ontology.object_type import ObjectType
from app.ontology.interface_type import InterfaceType
from app.ontology.link_type import LinkType
from app.ontology.action_type import ActionType, FunctionType
import logging
import math
import os
import re
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from fastapi import FastAPI, HTTPException, Depends, Request, Query, UploadFile, File, Form
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.datastructures import MutableHeaders
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from typing import Optional

from app.config import settings
from app.logging_setup import configure_logging, set_request_id, get_request_id
from app.security import (
    APIKeyPrefixMiddleware,
    require_api_key,
    validate_auth_config,
    validate_mcp_mount_auth,
)
from app.schemas.requests import (
    ConnectDBRequest, EDARequest, CorrelationRequest, OLAPRequest, PivotRequest,
    DriverAnalysisRequest, HypothesisTestRequest, RegressionRequest,
    OutliersRequest, TrendsRequest, DominanceRequest, VarianceDecompositionRequest,
    ClusteringRequest, TimeSeriesRequest, SQLSandboxRequest, RFMRequest,
    InsightDiscoverRequest, RunExampleRequest, FunnelRequest, SemanticQueryRequest,
    CleanTableRequest, ReverseSyncRequest, WideTableRequest, AudienceExportRequest, WebhookAlertRequest,
    QualitySuiteRequest, SchemaDriftRequest, OntologyQueryRequest, OntologyInterfaceQueryRequest,
    OntologyTraverseRequest, OntologyActionExecRequest, OntologyFunctionEvalRequest,
    OntologyValidateCommitmentRequest, TraceImportRequest,
    SourceTablesRequest, SharedCatalogMountRequest, TableGrainRequest,
    DiscoverRelationsRequest, JoinSafetyRequest, TableReconcileRequest,
    CrossTableOlapRequest,
)
from app.schemas.responses import AnalysisResponse, InsightDiscoverResponse, QualitySuiteResponse
from app.cluster.session_manager import SessionManager
from app.connectors.factory import ConnectorFactory, read_source
from app.connectors.trace_importer import TraceImporter
from app.operators.eda import run_eda_profile
from app.operators.variance import run_variance_decomposition
from app.operators.correlation import run_correlation_analysis
from app.operators.olap import run_olap_query, run_pivot_table
from app.distributed_ops.dist_driver import DistributedDriverAnalysis
from app.operators.spss.hypothesis import run_spss_hypothesis_test
from app.operators.spss.regression import ConcurrentScanError, run_spss_regression
from app.operators.insights.outliers import detect_outliers
from app.operators.insights.trends import detect_trends
from app.operators.insights.dominance import detect_dominance
from app.operators.mining.clustering import run_kmeans_clustering, run_rfm_segmentation
from app.operators.mining.timeseries import run_timeseries_forecast
from app.operators.sandbox import run_duckdb_sql
from app.copilot.insight_engine import discover_insights
from app import examples as builtin_examples
from app.nlg.narrative_builder import NarrativeBuilder
from app.schemas.charts import ChartSpecBuilder

from app.operators.web_analytics.funnel import calculate_funnel
from app.operators.web_analytics.flow import calculate_user_flow
from app.operators.web_analytics.retention import calculate_retention
from app.operators.web_analytics.page_analytics import calculate_page_metrics
from app.operators.web_analytics.trace_replay import get_trace_waterfall, get_session_action_replay, list_recent_sessions

from app.catalog.meta_registry import get_meta_registry, TableAsset, ColumnMeta
from app.catalog.lineage_tracker import get_lineage_tracker
from app.catalog.semantic_store import get_semantic_store, MetricDefinition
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

configure_logging()
logger = logging.getLogger("app.main")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Validated at startup rather than import so the failure surfaces as a
    # refused boot with a readable error. Raises when auth is required but no
    # keys are configured. See app/security.py.
    validate_auth_config()
    logger.info(
        "%s v%s starting (auth_required=%s, keys_configured=%d)",
        settings.APP_NAME,
        settings.APP_VERSION,
        settings.REQUIRE_AUTH,
        len(settings.api_key_list),
    )
    yield


app = FastAPI(
    lifespan=lifespan,
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="High-performance, stateless, distributed in-memory data analysis and automated insight engine for AI Agents.",
    # One registration covers every /api/v1 route, including routers included
    # later. require_api_key exempts non-/api/v1 paths itself.
    dependencies=[Depends(require_api_key)],
)

# Explicit origins only: allow_credentials with allow_origins=["*"] is rejected
# by browsers, so the old config was both over-permissive and non-functional.
_cors_origins = settings.cors_origin_list
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    # Safe only because the origin list is explicit and never "*".
    allow_credentials=True,
    # dashboard.js uses GET and POST; OPTIONS is the preflight itself.
    allow_methods=["GET", "POST", "OPTIONS"],
    # Content-Type: dashboard.js + tracker.js JSON posts. X-API-Key: auth.
    # X-Request-ID: lets a caller supply its own correlation id.
    allow_headers=["Content-Type", "X-API-Key", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)

# Static assets for the pipeline dashboard. Telemetry collection is NOT part of
# this service; it lives in examples/telemetry-collector-demo and feeds data in
# via the trace import endpoint below.
os.makedirs("app/web/static", exist_ok=True)
app.mount("/static", StaticFiles(directory="app/web/static"), name="static")


class RequestContextMiddleware:
    """Log HTTP requests and add a request ID without wrapping body streams."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        set_request_id(request_id)
        started = time.perf_counter()
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
                logger.info(
                    "%s %s -> %d in %.2fms",
                    request.method,
                    request.url.path,
                    message["status"],
                    (time.perf_counter() - started) * 1000,
                )
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            if response_started:
                raise
            logger.error(
                "%s %s failed after %.2fms",
                request.method,
                request.url.path,
                (time.perf_counter() - started) * 1000,
                exc_info=True,
            )
            response = JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "detail": "Internal server error",
                    "request_id": request_id,
                },
                headers={"X-Request-ID": request_id},
            )
            await response(scope, receive, send)


app.add_middleware(RequestContextMiddleware)


def _json_safe(value):
    """Recursively replace non-finite floats so error payloads stay JSON-compliant."""
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


@app.exception_handler(RequestValidationError)
async def request_validation_handler(request: Request, exc: RequestValidationError):
    """Standard 422 whose errors never carry inf/nan floats (e.g. `1e999`, `NaN`)."""
    return JSONResponse(status_code=422, content={"detail": _json_safe(exc.errors())})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Generic 500 carrying only the request id, never the stack trace."""
    request_id = get_request_id()
    logger.error(
        "Unhandled exception on %s %s", request.method, request.url.path, exc_info=exc
    )
    return JSONResponse(
        status_code=500,
        content={
            "status": "error",
            "detail": "Internal server error",
            "request_id": request_id,
        },
        headers={"X-Request-ID": request_id},
    )


@app.get("/health")
def health_check():
    return {"status": "ok", "version": settings.APP_VERSION}

@app.get("/dashboard", response_class=HTMLResponse)
def get_dashboard():
    with open("app/web/templates/dashboard.html", "r", encoding="utf-8") as f:
        return f.read()


@app.get("/dashboard/", include_in_schema=False)
def redirect_dashboard_trailing_slash(request: Request):
    target = "../dashboard" + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(url=target, status_code=307)

# ----------------- Core IQuery Analysis Endpoints -----------------

def _client_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def _upload_basename(filename: str) -> str:
    if not filename or ".." in filename.replace("\\", "/"):
        raise HTTPException(status_code=400, detail="Invalid upload filename")
    normalized = filename.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise HTTPException(status_code=400, detail="Invalid upload filename")
    name = os.path.basename(normalized)
    if not name or name in {".", ".."}:
        raise HTTPException(status_code=400, detail="Invalid upload filename")
    return name


@app.post("/api/v1/connect", response_model=AnalysisResponse)
def connect_db(req: ConnectDBRequest):
    try:
        mgr = SessionManager()
        sess = mgr.get_or_create_session(req.session_id)
        arrow_table, source_label = read_source(
            req.conn_str,
            mongo_filter=req.mongo_filter,
            query_or_table=req.query_or_table,
            filter_sql=req.filter_sql,
            select_cols=req.select_cols,
            partition_col=req.partition_col,
            num_partitions=req.num_partitions,
            limit=req.limit,
            mode=req.mode
        )
        meta = sess.register_dataset(req.dataset_name, arrow_table, {"conn_str": source_label, "source": req.query_or_table})
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc
    
    # Auto-register into Data Catalog
    cat = get_meta_registry(sess.session_id)
    cols = [ColumnMeta(name=c, data_type="UNKNOWN") for c in meta.column_names]
    cat.register_table(TableAsset(
        dataset_name=req.dataset_name,
        display_name=req.dataset_name,
        description=f"Loaded from {source_label}",
        row_count=meta.row_count,
        column_count=meta.column_count,
        columns=cols,
        tags=["raw", "imported"]
    ))

    return AnalysisResponse(
        status="success",
        session_id=sess.session_id,
        summary_text=f"Successfully loaded dataset '{req.dataset_name}' with {meta.row_count:,} rows into session '{sess.session_id}'.",
        metadata={"row_count": meta.row_count, "columns": meta.column_names, "memory_bytes": meta.memory_bytes}
    )

@app.post("/api/v1/tools/eda", response_model=AnalysisResponse)
def api_eda(req: EDARequest):
    res = run_eda_profile(req.session_id, req.dataset_name)
    summary = NarrativeBuilder.generate_eda_narrative(res)
    return AnalysisResponse(
        status="success",
        session_id=req.session_id,
        summary_text=summary,
        statistics=res
    )

@app.post("/api/v1/tools/driver_analysis", response_model=AnalysisResponse)
def api_driver_analysis(req: DriverAnalysisRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    res = DistributedDriverAnalysis.analyze_driver(
        con=con,
        table_name=req.dataset_name,
        target_metric=req.target_metric,
        dimension_path=req.dimension_path,
        base_filter=req.base_filter,
        current_filter=req.current_filter,
        agg_func=req.agg_func,
        top_k=req.top_k,
        rate_col=req.rate_col,
        volume_col=req.volume_col,
    )
    summary = NarrativeBuilder.generate_driver_narrative(res)
    chart_data = []
    if res.get("hierarchy"):
        first_layer = res["hierarchy"][0].get("branches", [])
        chart_data = [{"category": b["dimension_value"], "diff": b["diff_value"]} for b in first_layer]
    chart_spec = ChartSpecBuilder.build_waterfall_chart(chart_data, "category", "diff")
    return AnalysisResponse(
        status="success",
        session_id=req.session_id,
        summary_text=summary,
        statistics=res,
        chart_spec=chart_spec
    )

@app.post("/api/v1/tools/spss_test", response_model=AnalysisResponse)
def api_spss_test(req: HypothesisTestRequest):
    res = run_spss_hypothesis_test(
        session_id=req.session_id,
        dataset_name=req.dataset_name,
        test_type=req.test_type,
        dependent_var=req.dependent_var,
        group_var=req.group_var,
        alpha=req.alpha,
        factor_b=req.factor_b,
    )
    summary = NarrativeBuilder.generate_spss_narrative(res)
    return AnalysisResponse(
        status="success",
        session_id=req.session_id,
        summary_text=summary,
        statistics=res
    )

@app.post("/api/v1/tools/spss_regression", response_model=AnalysisResponse)
def api_spss_regression(req: RegressionRequest):
    try:
        res = run_spss_regression(
            session_id=req.session_id,
            dataset_name=req.dataset_name,
            dependent_var=req.dependent_var,
            independent_vars=req.independent_vars,
            model_type=req.model_type,
            alpha=req.alpha,
        )
    except ConcurrentScanError as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "1"}) from exc
    except ValueError as exc:
        raise _client_error(exc) from exc
    summary = NarrativeBuilder.generate_regression_narrative(res)
    return AnalysisResponse(
        status="success",
        session_id=req.session_id,
        summary_text=summary,
        statistics=res
    )

@app.post("/api/v1/tools/variance_decomposition", response_model=AnalysisResponse)
def api_variance_decomposition(req: VarianceDecompositionRequest):
    res = run_variance_decomposition(
        req.session_id, req.dataset_name, req.metric, req.dimensions, req.filters,
    )
    return AnalysisResponse(
        status="success",
        session_id=req.session_id,
        summary_text=f"{res['method']} of {req.metric}: n={res['n']}, ss_total={res['ss_total']}.",
        statistics=res,
    )

@app.post("/api/v1/tools/olap", response_model=AnalysisResponse)
def api_olap(req: OLAPRequest):
    res = run_olap_query(
        session_id=req.session_id,
        dataset_name=req.dataset_name,
        dimensions=req.dimensions,
        metrics=req.metrics,
        agg_funcs=req.agg_funcs,
        filters=req.filters,
        rollup=req.rollup,
        cube=req.cube,
        order_by=req.order_by,
        limit=req.limit
    )
    return AnalysisResponse(
        status="success",
        session_id=req.session_id,
        summary_text=f"Aggregated {res['total_records']} multi-dimensional rows.",
        data_preview=res["records"],
        metadata={"columns": res["schema"]}
    )

@app.post("/api/v1/tools/sql", response_model=AnalysisResponse)
def api_sql(req: SQLSandboxRequest):
    try:
        res = run_duckdb_sql(req.session_id, req.sql_query, req.limit, endorsed_only=req.endorsed_only)
    except (ValueError, PermissionError) as exc:
        raise _client_error(exc) from exc
    meta = {"columns": res["columns"]}
    if res.get("endorsement_warnings"):
        meta["endorsement_warnings"] = res["endorsement_warnings"]
    return AnalysisResponse(
        status="success",
        session_id=req.session_id,
        summary_text=f"SQL executed successfully returning {res['row_count']} rows.",
        data_preview=res["data"],
        metadata=meta
    )

# ----------------- Analysis operators (correlation / pivot / mining) -----------------

@app.post("/api/v1/tools/correlation", response_model=AnalysisResponse)
def api_correlation(req: CorrelationRequest):
    res = run_correlation_analysis(req.session_id, req.dataset_name, req.columns, req.method, group_col=req.group_col)
    return AnalysisResponse(
        status="success", session_id=req.session_id,
        summary_text=f"{req.method} correlation over {len(res['columns'])} columns; {len(res['high_correlation_pairs'])} strong pairs.",
        statistics=res,
    )

@app.post("/api/v1/tools/pivot", response_model=AnalysisResponse)
def api_pivot(req: PivotRequest):
    res = run_pivot_table(req.session_id, req.dataset_name, req.rows, req.columns, req.values, req.agg_func, req.filters, req.limit)
    return AnalysisResponse(
        status="success", session_id=req.session_id,
        summary_text="Pivot table computed.",
        data_preview=res.get("records"), statistics=res,
    )

@app.post("/api/v1/tools/clustering", response_model=AnalysisResponse)
def api_clustering(req: ClusteringRequest):
    res = run_kmeans_clustering(req.session_id, req.dataset_name, req.feature_cols, req.n_clusters, req.auto_k_range)
    return AnalysisResponse(
        status="success", session_id=req.session_id,
        summary_text=f"KMeans clustering into {res.get('optimal_k', res.get('n_clusters', '?'))} clusters.",
        statistics=res,
    )

@app.post("/api/v1/tools/rfm", response_model=AnalysisResponse)
def api_rfm(req: RFMRequest):
    res = run_rfm_segmentation(req.session_id, req.dataset_name, req.user_col, req.date_col, req.amount_col)
    return AnalysisResponse(
        status="success", session_id=req.session_id,
        summary_text="RFM segmentation computed.", statistics=res,
    )

@app.post("/api/v1/tools/timeseries", response_model=AnalysisResponse)
def api_timeseries(req: TimeSeriesRequest):
    try:
        res = run_timeseries_forecast(
            req.session_id,
            req.dataset_name,
            req.time_col,
            req.value_col,
            req.horizon,
            req.model_type,
            order=req.order,
            gap_policy=req.gap_policy,
        )
    except ValueError as exc:
        raise _client_error(exc) from exc
    chart_spec = ChartSpecBuilder.build_time_series_forecast_chart(
        res.get("historical_preview") or [],
        res.get("forecasts") or [],
        req.time_col,
        req.value_col,
    )
    return AnalysisResponse(
        status="success", session_id=req.session_id,
        summary_text=f"{req.model_type} forecast for {req.horizon} periods.",
        statistics=res,
        chart_spec=chart_spec,
    )

# ----------------- Insight Copilot: automated insight discovery -----------------

@app.post("/api/v1/insights/outliers", response_model=AnalysisResponse)
def api_outliers(req: OutliersRequest):
    res = detect_outliers(
        req.session_id, req.dataset_name, req.metric,
        dimension_cols=req.dimension_cols, method=req.method,
        threshold=req.threshold, top_k=req.top_k,
    )
    if res.get("evaluable") is False:
        summary = (
            f"{req.method} is not evaluable on {req.metric} "
            "(MAD=0 or no finite values); cannot report outlier count."
        )
    else:
        summary = f"{req.method} found {res['outlier_count']} outliers on {req.metric}."
    return AnalysisResponse(
        status="success", session_id=req.session_id,
        summary_text=summary,
        statistics=res,
        data_preview=res.get("outliers"),
    )

@app.post("/api/v1/insights/trends", response_model=AnalysisResponse)
def api_trends(req: TrendsRequest):
    res = detect_trends(
        req.session_id, req.dataset_name, req.time_col, req.metric, group_col=req.group_col,
    )
    return AnalysisResponse(
        status="success", session_id=req.session_id,
        summary_text=f"{res['trend_direction']} on {req.metric}.",
        statistics=res,
        data_preview=res.get("series_preview"),
    )

@app.post("/api/v1/insights/dominance", response_model=AnalysisResponse)
def api_dominance(req: DominanceRequest):
    res = detect_dominance(
        req.session_id, req.dataset_name, req.category_col, req.metric, top_k=req.top_k,
    )
    return AnalysisResponse(
        status="success", session_id=req.session_id,
        summary_text=f"Gini {res['gini_coefficient']} across {res['total_categories']} categories of {req.metric}.",
        statistics=res,
        data_preview=res.get("top_contributors"),
    )

@app.post("/api/v1/insights/discover", response_model=InsightDiscoverResponse)
def api_discover_insights(req: InsightDiscoverRequest):
    """Orchestrate Analysis Actions into structured insights + an Insight Graph + a data story."""
    try:
        return discover_insights(
            req.session_id, req.dataset_name, intent=req.intent,
            target_metric=req.target_metric, category_col=req.category_col,
            time_col=req.time_col, max_insights=req.max_insights,
            outlier_method=req.outlier_method,
            dimension_joins=req.dimension_joins,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

# ----------------- Built-in runnable examples (industry demos) -----------------

@app.get("/api/v1/examples")
def api_list_examples():
    """List built-in end-to-end analysis examples runnable from the dashboard."""
    return {"examples": builtin_examples.list_examples()}

@app.post("/api/v1/examples/{example_id}/run")
def api_run_example(example_id: str, req: RunExampleRequest = RunExampleRequest()):
    """Generate the example dataset into a session, run the full pipeline, and
    return a structured result (incl. a Markdown report). The data lands in the
    given session so the user can keep exploring it in the other stages."""
    try:
        return builtin_examples.run_example(example_id, session_id=req.session_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

# ----------------- Trace / Web Analytics (on a session-resident table) -----------------
# These run on an imported trace dataset inside an analytical session, the same
# engine the DB-connector path uses. The DB path and the trace path thus share
# one analysis core rather than each maintaining a separate silo.

@app.post("/api/v1/analytics/funnel")
def api_funnel(req: FunnelRequest):
    res = dict(calculate_funnel(req.session_id, req.dataset_name, req.steps, req.date_from, req.date_to))
    res["chart_spec"] = ChartSpecBuilder.build_funnel_chart(res.get("steps") or [])
    return res

@app.get("/api/v1/analytics/flow")
def api_flow(session_id: str, dataset_name: str, limit: int = 15):
    res = dict(calculate_user_flow(session_id, dataset_name, limit_paths=limit))
    res["chart_spec"] = ChartSpecBuilder.build_sankey_chart(res.get("nodes") or [], res.get("links") or [])
    return res

@app.get("/api/v1/analytics/retention")
def api_retention(session_id: str, dataset_name: str, days: int = 7):
    res = dict(calculate_retention(session_id, dataset_name, days=days))
    res["chart_spec"] = ChartSpecBuilder.build_retention_heatmap(res.get("retention_matrix") or [])
    return res

@app.get("/api/v1/analytics/pages")
def api_pages(session_id: str, dataset_name: str, limit: int = 20):
    return calculate_page_metrics(session_id, dataset_name, limit=limit)

@app.get("/api/v1/analytics/trace/{trace_id}")
def api_trace_waterfall(trace_id: str, session_id: str, dataset_name: str):
    return get_trace_waterfall(session_id, dataset_name, trace_id)

@app.get("/api/v1/analytics/replay/{telemetry_session_id}")
def api_session_replay(telemetry_session_id: str, session_id: str, dataset_name: str):
    return get_session_action_replay(session_id, dataset_name, telemetry_session_id)

@app.get("/api/v1/analytics/sessions")
def api_list_sessions(session_id: str, dataset_name: str, limit: int = 20):
    return {"sessions": list_recent_sessions(session_id, dataset_name, limit=limit)}

# ----------------- Modern Data Stack: Catalog & Lineage -----------------

@app.get("/api/v1/catalog/tables")
def api_list_catalog_tables(
    tag: Optional[str] = None,
    keyword: Optional[str] = None,
    endorsement_status: Optional[str] = None,
    session_id: str = "_global",
):
    cat = get_meta_registry(session_id)
    return {"tables": cat.list_tables(tag=tag, keyword=keyword, endorsement_status=endorsement_status)}

@app.post("/api/v1/catalog/tables")
def api_register_catalog_table(asset: TableAsset, session_id: str = "_global"):
    cat = get_meta_registry(session_id)
    return cat.register_table(asset)

@app.get("/api/v1/catalog/lineage")
def api_get_lineage(session_id: str = "_global"):
    lineage = get_lineage_tracker(session_id)
    return lineage.get_lineage_graph()

@app.get("/api/v1/catalog/metrics")
def api_list_semantic_metrics(session_id: str = "_global"):
    store = get_semantic_store(session_id)
    return {"metrics": store.list_metrics()}

@app.post("/api/v1/catalog/metrics")
def api_register_semantic_metric(metric: MetricDefinition, session_id: str = "_global"):
    store = get_semantic_store(session_id)
    return store.register_metric(metric)

@app.post("/api/v1/catalog/metrics/query")
def api_query_semantic_metrics(req: SemanticQueryRequest):
    from app.catalog.context_studio import get_context_studio
    store = get_semantic_store(req.session_id)
    studio = get_context_studio(req.session_id)
    enforce_endorsed = (
        studio.get_workspace_rules().endorsed_only_default
        if req.endorsed_only is None
        else bool(req.endorsed_only)
    )
    try:
        if req.as_of:
            decision = store.query_as_of(
                req.metric_names, req.as_of, req.dimensions, req.filters, req.order_by, req.limit,
            )
            if decision["status"] == "UNDETERMINED":
                return {"status": "UNDETERMINED", "conflicts": decision.get("conflicts") or [], "sql": []}
            if decision["status"] != "ANSWERABLE":
                raise ValueError(decision.get("reason") or "Metric is not answerable")
            sql = decision["sql"]
            warnings = []
            enforce_endorsed = True
        else:
            warnings = store.check_endorsement_warnings(req.metric_names, endorsed_only=enforce_endorsed)
            sql = store.compile_governed(req.metric_names, req.dimensions, req.filters, req.order_by, req.limit)
        res = run_duckdb_sql(req.session_id, sql, limit=req.limit, governed=True, endorsed_only=enforce_endorsed)
    except (ValueError, PermissionError) as exc:
        raise _client_error(exc) from exc
    versions = {name: store.metric_version(name) for name in req.metric_names}
    out = {
        "compiled_sql": sql,
        "data": res["data"],
        "columns": res["columns"],
        "governed": True,
        "metric_versions": versions,
    }
    if warnings or res.get("endorsement_warnings"):
        out["endorsement_warnings"] = warnings + (res.get("endorsement_warnings") or [])
    return out

# ----------------- Modern Data Stack: Transform & ELT DAG -----------------

@app.post("/api/v1/transform/wide")
def api_create_wide_table(req: WideTableRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    try:
        result = Materializer.create_wide_table(
            sess.get_duckdb_conn(), req.target_name, req.fact_table, req.dimension_joins,
            allow_fanout=req.allow_fanout, metric_col=req.metric_col,
        )
        sess.sync_materialized_table(
            req.target_name, {"derived_from": req.fact_table, "kind": "wide_table"},
        )
        return result
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

@app.post("/api/v1/transform/clean")
def api_clean_table(req: CleanTableRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    res = DataCleaner.clean_table(con, req.source_table, req.target_table, req.dedup_keys, req.fillna_rules, req.outlier_clip_cols)
    sess.sync_materialized_table(
        req.target_table, {"derived_from": req.source_table, "kind": "cleaned_table"},
    )
    return res

@app.post("/api/v1/transform/dag/models")
def api_register_dag_model(model: DAGModel, session_id: str = "_global"):
    pipe = get_pipeline_engine(session_id)
    return pipe.register_model(model)

@app.get("/api/v1/transform/dag/models")
def api_list_dag_models(session_id: str = "_global"):
    pipe = get_pipeline_engine(session_id)
    return {"models": pipe.list_models(), "execution_order": pipe.get_execution_order() if pipe.list_models() else []}

@app.post("/api/v1/transform/dag/run")
def api_run_dag_pipeline(session_id: str):
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    pipe = get_pipeline_engine(session_id)
    result = pipe.run_pipeline(con)
    for model_name in result.get("execution_order") or []:
        sess.sync_materialized_table(model_name, {"kind": "dag_model"})
    sess.list_tables_inventory()
    return result

# ----------------- Modern Data Stack: Reverse ETL & Activation -----------------

@app.post("/api/v1/retl/sync")
def api_reverse_sync(req: ReverseSyncRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    return DestinationSync.sync_table_to_destination(
        con, req.source_table, req.dest_conn_str, req.dest_table_name, req.mode, chunk_size=req.chunk_size,
    )

@app.post("/api/v1/retl/audience")
def api_export_audience(req: AudienceExportRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    return AudienceExporter.export_cohort(con, req.source_table, req.filter_sql, req.export_columns, req.format_type, req.limit)

@app.post("/api/v1/retl/alert")
def api_send_webhook_alert(req: WebhookAlertRequest):
    return WebhookPusher.send_alert(req.webhook_url, req.title, req.message, req.platform, req.extra_metrics)

# ----------------- Modern Data Stack: Observability & Quality -----------------

@app.post("/api/v1/observability/assert", response_model=QualitySuiteResponse)
def api_run_quality_assertions(req: QualitySuiteRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    try:
        return DataQualityAssertions.run_suite(con, req.table, req.rules)
    except ValueError as exc:
        raise _client_error(exc)
    except Exception as exc:
        # Never echo raw exception text: it may carry table cell values.
        logger.error("quality assertion failed: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Quality assertion failed")

@app.post("/api/v1/observability/drift")
def api_detect_schema_drift(req: SchemaDriftRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    return SchemaDrifter.detect_drift(con, req.table, req.baseline_schema)

# ----------------- Palantir-Style Agentic Ontology Endpoints -----------------

@app.get("/api/v1/ontology/entity_graph")
def api_entity_graph():
    return get_ontology_engine().entity_graph()

@app.get("/api/v1/ontology/schema")
def api_get_ontology_schema():
    engine = get_ontology_engine()
    return engine.get_ontology_schema_summary()

@app.get("/api/v1/ontology/interfaces")
def api_list_ontology_interfaces():
    engine = get_ontology_engine()
    return {"interface_types": engine.list_interface_types()}

@app.post("/api/v1/ontology/interfaces")
def api_register_ontology_interface(iface: InterfaceType):
    engine = get_ontology_engine()
    try:
        return engine.register_interface_type(iface)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.get("/api/v1/ontology/objects")
def api_list_ontology_objects():
    engine = get_ontology_engine()
    return {"object_types": engine.list_object_types()}

@app.post("/api/v1/ontology/objects")
def api_register_ontology_object(obj: ObjectType):
    engine = get_ontology_engine()
    try:
        return engine.register_object_type(obj)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.get("/api/v1/ontology/links")
def api_list_ontology_links():
    engine = get_ontology_engine()
    return {"link_types": engine.list_link_types()}

@app.post("/api/v1/ontology/links")
def api_register_ontology_link(link: LinkType):
    engine = get_ontology_engine()
    try:
        return engine.register_link_type(link)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.get("/api/v1/ontology/actions")
def api_list_ontology_actions(target_object_type: Optional[str] = None):
    engine = get_ontology_engine()
    return {"action_types": engine.list_action_types(target_object_type=target_object_type)}

@app.post("/api/v1/ontology/actions")
def api_register_ontology_action(action: ActionType):
    engine = get_ontology_engine()
    try:
        return engine.register_action_type(action)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.get("/api/v1/ontology/functions")
def api_list_ontology_functions(target_object_type: Optional[str] = None):
    engine = get_ontology_engine()
    return {"function_types": engine.list_function_types(target_object_type=target_object_type)}

@app.post("/api/v1/ontology/functions")
def api_register_ontology_function(fn: FunctionType):
    engine = get_ontology_engine()
    try:
        return engine.register_function_type(fn)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.post("/api/v1/ontology/instances/query")
def api_query_ontology_instances(req: OntologyQueryRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(req.session_id)
    try:
        return engine.query_object_instances(
            con,
            req.object_type,
            req.filters,
            req.properties,
            req.limit,
            include_writeback=req.include_writeback,
            actor_role=req.actor_role,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

@app.post("/api/v1/ontology/interfaces/query")
def api_query_ontology_interface_instances(req: OntologyInterfaceQueryRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(req.session_id)
    try:
        return engine.query_interface_instances(
            con,
            req.interface_name,
            req.filters,
            req.properties,
            req.limit,
            include_writeback=req.include_writeback,
            actor_role=req.actor_role,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

@app.post("/api/v1/ontology/instances/traverse")
def api_traverse_ontology_links(req: OntologyTraverseRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(req.session_id)
    try:
        return engine.traverse_links(
            con,
            req.source_object_type,
            req.source_instance_id,
            req.link_name,
            req.limit,
            link_path=req.link_path,
            max_hops=req.max_hops,
            include_transitive=req.include_transitive,
            include_writeback=req.include_writeback,
            actor_role=req.actor_role,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

@app.post("/api/v1/ontology/actions/execute")
def api_execute_ontology_action(req: OntologyActionExecRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(req.session_id)
    try:
        return engine.execute_action(
            con,
            req.action_name,
            req.instance_id,
            req.parameters,
            req.dry_run,
            target_object_type=req.target_object_type,
            actor_role=req.actor_role,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

@app.post("/api/v1/ontology/functions/evaluate")
def api_evaluate_ontology_function(req: OntologyFunctionEvalRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(req.session_id)
    try:
        return engine.evaluate_function(
            con,
            req.function_name,
            instance_id=req.instance_id,
            parameter_values=req.parameters,
            filters=req.filters,
            target_object_type=req.target_object_type,
            limit=req.limit,
            include_writeback=req.include_writeback,
            actor_role=req.actor_role,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

@app.post("/api/v1/ontology/validate")
def api_validate_ontology_commitment(req: OntologyValidateCommitmentRequest):
    mgr = SessionManager()
    sess = mgr.get_session(req.session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    con = sess.get_duckdb_conn()
    engine = get_ontology_engine(req.session_id)
    try:
        return engine.validate_ontological_commitment(
            con,
            object_type_name=req.object_type,
            include_writeback=req.include_writeback,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

@app.get("/api/v1/ontology/audit")
def api_list_ontology_audits(limit: int = 50):
    engine = get_ontology_engine()
    return {"audits": engine.list_action_audits(limit=limit)}

# ----------------- Excel & CSV High-Performance Ingestion Endpoints -----------------

@app.post("/api/v1/import/file")
async def api_import_file(
    file: Optional[UploadFile] = File(None),
    file_path: Optional[str] = Form(None),
    dataset_name: str = Form("uploaded_dataset"),
    session_id: Optional[str] = Form(None),
    sheet_name: Optional[str] = Form(None),
    limit: Optional[int] = Form(None)
):
    mgr = SessionManager()
    target_path = file_path
    try:
        sess = mgr.get_or_create_session(session_id)
        if file:
            os.makedirs("data/uploads", exist_ok=True)
            target_path = f"data/uploads/{_upload_basename(file.filename or '')}"
            with open(target_path, "wb") as f_out:
                while chunk := await file.read(1024 * 1024 * 5): # 5MB stream chunks
                    f_out.write(chunk)

        if not target_path or not os.path.exists(target_path):
            raise HTTPException(status_code=400, detail="Invalid file or file_path provided")

        conn_str = f"file://{target_path}"
        connector = ConnectorFactory.get_connector(conn_str)
        if (sheet_name or "").strip() == "*":
            imported_tables = []
            total_rows = 0
            base_name = os.path.basename(target_path)
            for sheet, arrow_table in connector.fetch_all_sheets_to_arrow(limit=limit):
                if arrow_table.num_rows == 0:
                    continue
                table_name = slugify_sheet_name(dataset_name, sheet)
                meta = sess.register_dataset(
                    table_name, arrow_table, {"source_file": target_path, "sheet_name": sheet},
                )
                get_meta_registry(sess.session_id).register_table(TableAsset(
                    dataset_name=table_name,
                    display_name=table_name,
                    description=f"Imported sheet {sheet} from {base_name}",
                    row_count=meta.row_count,
                    column_count=meta.column_count,
                    columns=[ColumnMeta(name=column, data_type="UNKNOWN") for column in meta.column_names],
                    tags=["file_import", "raw", "multi_sheet"],
                ))
                imported_tables.append({
                    "sheet_name": sheet,
                    "dataset_name": table_name,
                    "row_count": meta.row_count,
                    "column_count": meta.column_count,
                    "columns": meta.column_names,
                })
                total_rows += meta.row_count
            return {
                "status": "success",
                "session_id": sess.session_id,
                "imported_tables": imported_tables,
                "row_count": total_rows,
            }
        arrow_table = connector.fetch_to_arrow(
            query_or_table=sheet_name or "",
            limit=limit
        )
        meta = sess.register_dataset(dataset_name, arrow_table, {"source_file": target_path})
    except HTTPException:
        raise
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc

    # Register into Catalog
    cat = get_meta_registry(sess.session_id)
    cols = [ColumnMeta(name=c, data_type="UNKNOWN") for c in meta.column_names]
    cat.register_table(TableAsset(
        dataset_name=dataset_name,
        display_name=dataset_name,
        description=f"Imported from {os.path.basename(target_path)}",
        row_count=meta.row_count,
        column_count=meta.column_count,
        columns=cols,
        tags=["file_import", "raw"]
    ))

    return {
        "status": "success",
        "session_id": sess.session_id,
        "dataset_name": dataset_name,
        "row_count": meta.row_count,
        "column_count": meta.column_count,
        "columns": meta.column_names,
        "memory_bytes": meta.memory_bytes,
        "summary": f"Successfully loaded {os.path.basename(target_path)} ({meta.row_count:,} rows, {meta.column_count} cols) into dataset '{dataset_name}'."
    }

# ----------------- Trace Ingestion (Path B): import traces as a data source -----------------

@app.post("/api/v1/import/traces")
def api_import_traces(req: TraceImportRequest):
    """Ingest OTLP/JSON/NDJSON/CSV/Parquet trace data into an analytical session.

    Traces become an ordinary session table, so the whole MDS pipeline
    (clean/model/EDA/OLAP/SPSS/funnel/waterfall/quality/reverse-ETL) applies —
    the same engine used by the DB-connector path.
    """
    mgr = SessionManager()
    try:
        sess = mgr.get_or_create_session(req.session_id)
        arrow_table = TraceImporter.load_source(source=req.source, records=req.records, fmt=req.format)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))

    meta = sess.register_dataset(req.dataset_name, arrow_table, {"source": req.source or "inline", "kind": "trace"})

    cat = get_meta_registry(sess.session_id)
    cols = [ColumnMeta(name=c, data_type="UNKNOWN") for c in meta.column_names]
    cat.register_table(TableAsset(
        dataset_name=req.dataset_name,
        display_name=req.dataset_name,
        description=f"Trace data imported from {req.source or 'inline records'}",
        row_count=meta.row_count,
        column_count=meta.column_count,
        columns=cols,
        tags=["trace", "imported"]
    ))

    return {
        "status": "success",
        "session_id": sess.session_id,
        "dataset_name": req.dataset_name,
        "row_count": meta.row_count,
        "column_count": meta.column_count,
        "columns": meta.column_names,
        "summary": f"Imported {meta.row_count:,} trace spans/events into session '{sess.session_id}' (table '{req.dataset_name}'). Ready for the full MDS pipeline."
    }


# ----------------- Table workspace, shared catalog, and cross-table tools -----------------

@app.post("/api/v1/sources/tables")
def api_list_source_tables(req: SourceTablesRequest):
    """List tables or worksheets available on a connection string or local file."""
    try:
        tables = ConnectorFactory.get_connector(req.conn_str).list_tables()
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc
    return {"tables": tables, "count": len(tables)}


@app.get("/api/v1/session/{session_id}/tables")
def api_list_session_tables(session_id: str):
    """Inventory Arrow tables, materialized DuckDB relations, and zero-copy Parquet views."""
    try:
        sess = SessionManager().get_session(session_id)
    except ValueError as exc:
        raise _client_error(exc) from exc
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"session_id": session_id, "tables": sess.list_tables_inventory()}


@app.get("/api/v1/catalog/shared")
def api_list_shared_catalog():
    """List server-configured shared Parquet datasets. Filesystem paths are redacted."""
    return {"tables": get_shared_catalog_registry().list_shared_tables(redact_paths=True)}


@app.post("/api/v1/catalog/shared/mount")
def api_mount_shared_catalog(req: SharedCatalogMountRequest):
    """Mount shared Parquet datasets into a session as zero-copy views."""
    try:
        return get_shared_catalog_registry().mount_shared_tables(req.session_id, req.dataset_names)
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc


@app.post("/api/v1/tools/table-grain")
def api_table_grain(req: TableGrainRequest):
    """Profile candidate keys, grain, domain columns, and snapshot additivity."""
    try:
        return profile_table_grain(req.session_id, req.dataset_name, max_combo_size=req.max_combo_size)
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc


@app.post("/api/v1/tools/discover-relations")
def api_discover_relations(req: DiscoverRelationsRequest):
    """Score candidate join keys, cardinality, coverage, and fan-out risk."""
    try:
        return discover_table_relations(
            req.session_id, req.left_table, req.right_table, max_candidates=req.max_candidates,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc


@app.post("/api/v1/tools/join-safety")
def api_join_safety(req: JoinSafetyRequest):
    """Check whether dimension joins inflate fact rows or a metric sum."""
    try:
        return check_join_safety(
            req.session_id, req.fact_table, req.dimension_joins, metric_col=req.metric_col,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc


@app.post("/api/v1/tools/reconcile-tables")
def api_reconcile_tables(req: TableReconcileRequest):
    """Reconcile two tables by exact, trimmed, or domain key without row fan-out."""
    try:
        return reconcile_tables(
            req.session_id,
            req.left_table,
            req.right_table,
            req.left_key,
            req.right_key,
            normalize_key=req.normalize_key,
            left_metric=req.left_metric,
            right_metric=req.right_metric,
            right_select_cols=req.right_select_cols,
            amount_tolerance=req.amount_tolerance,
            sample_limit=req.sample_limit,
            materialize_matched_as=req.materialize_matched_as,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc


@app.post("/api/v1/tools/cross-table-olap")
def api_cross_table_olap(req: CrossTableOlapRequest):
    """Fan-out-proof key-join OLAP, or keyword alignment when the tables share no key."""
    try:
        return cross_table_join_olap(
            req.session_id,
            mode=req.mode,
            left_table=req.left_table,
            right_table=req.right_table,
            left_key=req.left_key,
            right_key=req.right_key,
            normalize_key=req.normalize_key,
            join_type=req.join_type,
            dimensions=req.dimensions,
            metrics=req.metrics,
            left_filter_sql=req.left_filter_sql,
            right_filter_sql=req.right_filter_sql,
            left_text_col=req.left_text_col,
            right_text_col=req.right_text_col,
            left_weight_col=req.left_weight_col,
            topics=req.topics,
            limit=req.limit,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise _client_error(exc) from exc


# Reusable business report APIs share the same engine as MCP.
from app.schemas.requests import BusinessReportRequest, ReportDiscoverRequest
from app.schemas.responses import BusinessReportResponse, ReportDiscoverResponse
from app.operators.business_report import discover_report, generate_business_report

@app.post('/api/v1/reports/discover', response_model=ReportDiscoverResponse)
def api_report_discover(req: ReportDiscoverRequest):
    try:
        return discover_report(req.session_id, req.dataset_name, req.grain)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.post('/api/v1/reports/generate', response_model=BusinessReportResponse)
def api_report_generate(req: BusinessReportRequest):
    try:
        return generate_business_report(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.get('/api/v1/reports/datasets')
def api_report_datasets(session_id: str):
    from app.operators.sandbox import run_duckdb_sql
    try:
        rows=run_duckdb_sql(session_id, "SELECT table_name FROM information_schema.tables WHERE table_schema='main' ORDER BY table_name", 500)['data']
        return {'datasets':[r['table_name'] for r in rows]}
    except ValueError as exc:
        raise _client_error(exc) from exc

# Independent tools for external Agent composition; no orchestration loop here.
from app.schemas.requests import MetricCompareRequest, DecompositionRequest, SensitivityRequest
from app.schemas.responses import AnalyticalToolResponse
from app.operators.analytical_tools import compare_metric, decompose_change, analyze_sensitivity

@app.post('/api/v1/tools/compare_metric', response_model=AnalyticalToolResponse)
def api_compare_metric(req: MetricCompareRequest):
    try:
        return compare_metric(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.post('/api/v1/tools/decompose_change', response_model=AnalyticalToolResponse)
def api_decompose_change(req: DecompositionRequest):
    try:
        return decompose_change(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

@app.post('/api/v1/tools/analyze_sensitivity', response_model=AnalyticalToolResponse)
def api_analyze_sensitivity(req: SensitivityRequest):
    try:
        return analyze_sensitivity(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

from app.schemas.requests import OrderInvestigationRequest
from app.operators.order_investigation import investigate_orders

from app.schemas.responses import OrderInvestigationResponse

@app.post('/api/v1/tools/investigate_orders', response_model=OrderInvestigationResponse)
def api_investigate_orders(req: OrderInvestigationRequest):
    try:
        return investigate_orders(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

from app.schemas.requests import OrderReconciliationRequest
from app.schemas.responses import OrderReconciliationResponse
from app.operators.order_reconciliation import reconcile_order_amounts

@app.post('/api/v1/tools/reconcile_order_amounts', response_model=OrderReconciliationResponse)
def api_reconcile_order_amounts(req: OrderReconciliationRequest):
    try:
        return reconcile_order_amounts(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

from app.schemas.requests import DiscountDriversRequest
from app.schemas.responses import DiscountDriversResponse
from app.operators.discount_drivers import analyze_discount_drivers

@app.post('/api/v1/tools/analyze_discount_drivers', response_model=DiscountDriversResponse)
def api_analyze_discount_drivers(req: DiscountDriversRequest):
    try:
        return analyze_discount_drivers(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

from app.schemas.requests import DiscountOrderAuditRequest
from app.schemas.responses import DiscountOrderAuditResponse
from app.operators.discount_order_audit import audit_discount_orders

@app.post('/api/v1/tools/audit_discount_orders', response_model=DiscountOrderAuditResponse)
def api_audit_discount_orders(req: DiscountOrderAuditRequest):
    try:
        return audit_discount_orders(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

from app.schemas.requests import DiscountScenarioRequest
from app.schemas.responses import DiscountScenarioResponse
from app.operators.discount_scenarios import simulate_discount_scenarios

@app.post('/api/v1/tools/simulate_discount_scenarios', response_model=DiscountScenarioResponse)
def api_simulate_discount_scenarios(req: DiscountScenarioRequest):
    try:
        return simulate_discount_scenarios(req)
    except ValueError as exc:
        raise _client_error(exc) from exc

# ----------------- Hex-Style Context Studio, dbt YAML, Trail Playbooks & Health -----------------
from app.schemas.requests import (
    WorkspaceRuleRequest,
    ContextGuideRequest,
    EndorseAssetRequest,
    ContextResolveRequest,
    DbtSemanticYamlImportRequest,
    ExportPlaybookRequest,
    ReplayPlaybookRequest,
)
from app.schemas.responses import (
    ContextHierarchyResponse,
    PlaybookReplayResponse,
    ContextHealthResponse,
)
from app.catalog.context_studio import get_context_studio, ContextGuide
from app.copilot.analysis_trail import get_trail_ledger, AnalysisTrailLedger
from app.observability.context_health import ContextHealthAuditor

@app.post("/api/v1/context/rules")
def api_set_workspace_rules(req: WorkspaceRuleRequest):
    studio = get_context_studio(req.session_id)
    rule = studio.set_workspace_rules(
        system_rules=req.system_rules,
        endorsed_only_default=req.endorsed_only_default,
        naming_conventions=req.naming_conventions,
    )
    return {"status": "success", "rule": rule.model_dump()}

@app.get("/api/v1/context/rules")
def api_get_workspace_rules(session_id: str = "_global"):
    studio = get_context_studio(session_id)
    return {"status": "success", "rule": studio.get_workspace_rules().model_dump()}

@app.post("/api/v1/context/guides")
def api_register_context_guide(req: ContextGuideRequest):
    studio = get_context_studio(req.session_id)
    guide = ContextGuide(
        name=req.name,
        title=req.title,
        content=req.content,
        scope=req.scope,
        target_names=req.target_names,
        tags=req.tags,
        endorsement_status=req.endorsement_status,
    )
    saved = studio.register_guide(guide)
    return {"status": "success", "guide": saved.model_dump()}

@app.get("/api/v1/context/guides")
def api_list_context_guides(
    session_id: str = "_global",
    scope: Optional[str] = None,
    target_name: Optional[str] = None,
    endorsed_only: bool = False,
):
    studio = get_context_studio(session_id)
    guides = [g.model_dump() for g in studio.list_guides(scope=scope, target_name=target_name, endorsed_only=endorsed_only)]
    return {"status": "success", "guides": guides}

@app.post("/api/v1/context/endorse")
def api_endorse_asset(req: EndorseAssetRequest):
    studio = get_context_studio(req.session_id)
    try:
        res = studio.endorse_asset(
            asset_type=req.asset_type,
            name=req.name,
            status=req.status,
            endorsement_note=req.endorsement_note,
            endorsed_by=req.endorsed_by,
        )
    except ValueError as exc:
        raise _client_error(exc) from exc
    return {"status": "success", **res}

@app.post("/api/v1/context/resolve", response_model=ContextHierarchyResponse)
def api_resolve_context(req: ContextResolveRequest):
    studio = get_context_studio(req.session_id)
    res = studio.resolve_hierarchy(
        dataset_name=req.dataset_name,
        metric_names=req.metric_names,
        endorsed_only=req.endorsed_only,
    )
    return ContextHierarchyResponse(**res)

@app.post("/api/v1/catalog/semantic/import_yaml")
def api_import_dbt_semantic_yaml(req: DbtSemanticYamlImportRequest):
    store = get_semantic_store(req.session_id)
    try:
        res = store.import_dbt_semantic_yaml(
            yaml_content=req.yaml_content,
            default_endorsement_status=req.default_endorsement_status,
        )
    except ValueError as exc:
        raise _client_error(exc) from exc
    return {"status": "success", **res}

@app.get("/api/v1/catalog/semantic/export_yaml")
def api_export_dbt_semantic_yaml(session_id: str = "_global"):
    store = get_semantic_store(session_id)
    yaml_str = store.export_dbt_semantic_yaml()
    return {"status": "success", "session_id": session_id, "yaml_content": yaml_str}

@app.get("/api/v1/trail/steps")
def api_list_trail_steps(session_id: str, limit: int = 100):
    ledger = get_trail_ledger(session_id)
    steps = [s.model_dump() for s in ledger.list_steps(limit=limit)]
    return {"status": "success", "session_id": session_id, "step_count": len(steps), "steps": steps}

@app.post("/api/v1/trail/playbooks/export")
def api_export_playbook(req: ExportPlaybookRequest):
    ledger = get_trail_ledger(req.session_id)
    try:
        pb = ledger.export_playbook(
            title=req.title,
            description=req.description,
            step_ids=req.step_ids,
            parameters=req.parameters,
            playbook_id=req.playbook_id,
            endorsement_status=req.endorsement_status,
        )
    except ValueError as exc:
        raise _client_error(exc) from exc
    return {"status": "success", "playbook": pb.model_dump()}

@app.get("/api/v1/trail/playbooks")
def api_list_playbooks(session_id: Optional[str] = None):
    pbs = [p.model_dump() for p in AnalysisTrailLedger.list_playbooks(session_id=session_id)]
    return {"status": "success", "playbooks": pbs}

@app.post("/api/v1/trail/playbooks/replay", response_model=PlaybookReplayResponse)
def api_replay_playbook(req: ReplayPlaybookRequest):
    try:
        res = AnalysisTrailLedger.replay_playbook(
            playbook_id=req.playbook_id,
            target_session_id=req.target_session_id,
            parameter_overrides=req.parameter_overrides,
        )
    except ValueError as exc:
        raise _client_error(exc) from exc
    return PlaybookReplayResponse(**res)

@app.get("/api/v1/observability/context_health", response_model=ContextHealthResponse)
def api_audit_context_health(session_id: str = "_global"):
    res = ContextHealthAuditor.audit_session_health(session_id)
    return ContextHealthResponse(**res)


def normalize_mcp_mount_path(path: str) -> str:
    normalized = "/" + path.strip().strip("/")
    if not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)+", normalized) or any(
        segment in {".", ".."} for segment in normalized.split("/")
    ):
        raise ValueError(f"Invalid MCP mount path: {path!r}")

    for reserved in ("/api/v1", "/health", "/dashboard", "/static", "/docs", "/redoc", "/openapi.json"):
        if (normalized == reserved or normalized.startswith(reserved + "/")
                or reserved.startswith(normalized + "/")):
            raise ValueError(f"MCP mount path {normalized!r} conflicts with {reserved!r}")
    return normalized


def mount_mcp_on_app(target_app: FastAPI, mount_path: Optional[str] = None) -> None:
    """Register the MCP ASGI endpoint and manage it alongside the parent lifespan."""
    path = normalize_mcp_mount_path(settings.MCP_MOUNT_PATH if mount_path is None else mount_path)

    from app.mcp_server import mcp

    mcp_asgi = mcp.http_app(path=path, transport="streamable-http")
    parent_lifespan = target_app.router.lifespan_context

    @asynccontextmanager
    async def combined_lifespan(lifespan_app: FastAPI):
        validate_mcp_mount_auth()
        async with AsyncExitStack() as stack:
            state = await stack.enter_async_context(parent_lifespan(lifespan_app))
            await stack.enter_async_context(mcp_asgi.lifespan(lifespan_app))
            yield state

    # Defense in depth: the outer middleware guards the prefix, and the endpoint
    # itself is wrapped so anything the router dispatches to MCP is authenticated
    # even if route matching and the prefix check disagree (e.g. "/mcp%0A").
    guarded_mcp = APIKeyPrefixMiddleware(mcp_asgi, path_prefix="/", require_keys=True)
    target_app.add_middleware(APIKeyPrefixMiddleware, path_prefix=path, require_keys=True)
    # An exact ASGI route serves POST at the configured URL without a redirect
    # and lets the rest of the FastAPI router keep handling unrelated paths.
    target_app.router.routes.append(Route(path, guarded_mcp, name="mcp", include_in_schema=False))
    target_app.router.lifespan_context = combined_lifespan


if settings.MCP_MOUNT_ENABLED:
    mount_mcp_on_app(app)
