from typing import List, Dict, Any, Optional
from pydantic import BaseModel, ConfigDict, Field

OUTLIER_EVALUABLE_DOC = (
    "Outlier endpoints (z_score/iqr/mad/isolation_forest) return evaluable=false when there are no non-null rows "
    "or all values are non-finite (NaN/Inf; a non_finite_dropped caveat is recorded); outlier_count=0 then does NOT "
    "mean the data is clean. method=mad also returns evaluable=false with baseline_median and baseline_mad=0 when MAD=0."
)

class InsightItem(BaseModel):
    type: str  # driver, outlier, trend, dominance, anomaly
    title: str
    summary: str
    significance_score: float = 1.0
    details: Dict[str, Any] = Field(default_factory=dict, description=OUTLIER_EVALUABLE_DOC)

class StatSummary(BaseModel):
    test_name: Optional[str] = None
    statistic_value: Optional[float] = None
    p_value: Optional[float] = None
    significant: Optional[bool] = None
    effect_size: Optional[Dict[str, Any]] = None

class AnalysisResponse(BaseModel):
    status: str = "success"
    session_id: Optional[str] = None
    summary_text: str = Field(..., description="HTTP narrative from NarrativeBuilder. MCP tools expose the same text as summary.")
    insights: List[InsightItem] = Field(default_factory=list)
    statistics: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "Operator-specific statistics. "
            + OUTLIER_EVALUABLE_DOC
            + " POST /api/v1/tools/timeseries returns the forecast payload here: "
            "forecasts, selected_order ([p,d,q] or null for non-ARIMA), "
            "order_selection (mode, selected_order, selected_aic, budget_exhausted, candidates[order, aic, converged, optional fallback]), "
            "calendar (status, step, seasonal_period, missing_periods, gap_policy; irregular calendars add off_grid_points), "
            "and holdout (model_mape, naive_mape, seasonal_naive_mape are null when undefined; "
            "holdout_selected_order is the order re-selected on the training window only). "
            "spss_regression: Ridge adds `alpha` (full precision float), "
            "`alpha_selection` ('fixed'|'ridge_cv'|'not_applicable'; a constant target without `alpha` gives alpha=null, 'not_applicable', no cross-validation) and `inference`='not_provided' (no p-values/CIs). "
            "OLS adds `multicollinearity_vif` (centered VIF; perfect collinearity gives vif=null, "
            "multicollinearity_warning=true, vif_infinite=true) and, when any VIF > 10, `suggested_next` "
            "{tool:'spss_regression_analysis', endpoint:'/api/v1/tools/spss_regression', model_type:'ridge', "
            "dependent_var, independent_vars, reason}. Regression reports are strict JSON: non-finite numbers are null."
        ),
    )
    data_preview: Optional[List[Dict[str, Any]]] = None
    chart_spec: Optional[Dict[str, Any]] = Field(None, description="Vega-Lite v5 ($schema) or ECharts option. Driver waterfall, forecast, funnel, retention heatmap, and user-flow sankey attach one.")
    metadata: Dict[str, Any] = Field(default_factory=dict)

class BusinessReportResponse(BaseModel):
    session_id: str
    dataset_name: str
    summary: str
    statistics: Dict[str, Any]
    series: List[Dict[str, Any]]
    dimensions: List[Dict[str, Any]]
    anomalies: List[Dict[str, Any]]
    profit_bridge: List[Dict[str, Any]] = Field(default_factory=list)
    checks: List[str] = Field(default_factory=list)
    next_steps: List[str] = Field(default_factory=list)
    skipped: List[str] = Field(default_factory=list)
    evidence: Dict[str, Any] = Field(default_factory=dict)

class ToolEvidence(BaseModel):
    schema_version: str = '2.0'
    operator: str
    method: str
    session_id: str
    dataset_name: str
    parameters: Dict[str, Any]
    population: Dict[str, Any]
    metric_semantics: Dict[str, Any]
    time_semantics: Dict[str, Any]
    assumptions: List[str]
    warnings: List[str]
    truncation: Dict[str, Any]
    sql: List[str]
    query_sha256: str
    duration_ms: float
    causal_claim: bool = False

class AnalyticalToolResponse(BaseModel):
    """Evidence v2 envelope shared by compare_metric / decompose_change / analyze_sensitivity.

    decompose_change with method `ratio_dimension_midpoint` returns result = {mode, dimension, comparison,
    members[], reconciliation}. members[] items: member, base/current_numerator, base/current_denominator,
    base/current_rate (None when the member denominator is 0 in that period), base/current_share,
    rate_effect, mix_effect, total_effect, status (retained|entered|exited). reconciliation: total_members,
    zero_denominator_members_excluded, retained/entered/exited_members, total_rate_effect, total_mix_effect,
    all/shown/omitted_contributions, shown/omitted_rate_effect, shown/omitted_mix_effect, reconciliation_error.
    Effects are midpoint accounting allocations, not causal; do not add them across dimensions.
    """
    status: str = 'success'
    summary: str
    result: Dict[str, Any]
    evidence: ToolEvidence

class OrderInvestigationResponse(AnalyticalToolResponse):
    """Evidence v2; result includes categories, orders, line_evidence and reconciliation.

    Category contributions cover all scoped order-periods; order_ids limits details only.
    Checks-passed labels are provisional, never a claim of business approval.
    """
    result: Dict[str, Any] = Field(description="comparison, categories (mutually exclusive contributions), reconciliation, orders (flags and drilldown requests), line_evidence, line_evidence_truncated, next_checks")

class OrderReconciliationResponse(AnalyticalToolResponse):
    result: Dict[str, Any] = Field(description='comparison, selection, orders, line_evidence, tax_fee_status, duplicate_id_status, profit_bridges, effect_changes, exclusion_summary, skipped; evidence hypotheses are not verified root causes')

class DiscountDriversResponse(AnalyticalToolResponse):
    result: Dict[str, Any] = Field(description='original_comparison, comparison (retained scope), selection, excluded_order_ids, profit_bridge, views (within-SKU rate/structure contributions and closure), focus (stable-reference cells and orders)')

class DiscountOrderAuditResponse(AnalyticalToolResponse):
    result: Dict[str, Any] = Field(description='original_comparison, selection, audit_summary, orders with priorities/drilldown, breakdown, reference_coverage, priority_rules, focus; burden is a current-volume benchmark, not period-change attribution')

class DiscountScenarioResponse(AnalyticalToolResponse):
    result: Dict[str, Any] = Field(description='scenario_selection, scenarios, product_scenarios, scenario_orders with break-even and restore uplift, scenario_lines, variable_cost_share, risk_frontiers (bounded preserve-profit/nonloss limits, algebraic roots and initial-loss status), robustness (all configured cost cases and products), next_checks; demand stress is assumed, not forecast')


class ContextHierarchyResponse(BaseModel):
    status: str = "success"
    session_id: str
    endorsed_mode: bool
    hierarchy: Dict[str, Any]
    proactive_warnings: List[str] = Field(default_factory=list)


class PlaybookReplayResponse(BaseModel):
    status: str = "success"
    playbook_id: str
    title: str
    session_id: str
    steps_executed: int
    parameter_overrides: Dict[str, Any] = Field(default_factory=dict)
    results: List[Dict[str, Any]] = Field(default_factory=list)


class ContextHealthResponse(BaseModel):
    status: str = "success"
    session_id: str
    context_health_score: float
    coverage: Dict[str, Any]
    trail_telemetry: Dict[str, Any]
    proactive_warnings: List[Dict[str, Any]] = Field(default_factory=list)
    recommendations: List[str] = Field(default_factory=list)


class OntologyCommitmentResponse(BaseModel):
    conforms: bool
    violation_count: int
    violations: List[Dict[str, Any]] = Field(default_factory=list)
    checked_objects: List[str] = Field(default_factory=list)
    checked_links: List[str] = Field(default_factory=list)


class InsightDiscoverResponse(BaseModel):
    """OpenAPI body for POST /api/v1/insights/discover. Nested operator payloads stay open dicts."""
    dataset_name: str
    intent: Optional[str] = None
    actions_run: List[str]
    total_insights: int
    insights: List[Dict[str, Any]]
    insight_graph: Dict[str, Any]
    narrative: Dict[str, Any]
    next_actions: List[Dict[str, Any]]
    caveats: List[Dict[str, Any]]
    ranking_method: str
    ranking_caveat: Optional[str] = None
    source_tables: Optional[List[str]] = None
    join_safety: Optional[Dict[str, Any]] = None
    dimension_columns: Optional[List[str]] = None


class ReportDiscoverResponse(BaseModel):
    """OpenAPI body for POST /api/v1/reports/discover."""
    columns: List[Dict[str, Any]]
    numeric_columns: List[str]
    suggestions: Dict[str, Any]
    periods: Optional[Dict[str, Any]] = None
    metric_candidates: List[Dict[str, Any]]
    time_candidates: List[Dict[str, Any]]
    endorsement: Dict[str, Any]
    context_hints: Dict[str, Any]
    notice: str


class QualitySuiteResponse(BaseModel):
    table_name: str
    total_assertions: int
    passed_assertions: int
    failed_assertions: int
    data_health_score: float
    all_passed: bool
    scan_duration_ms: float
    assertion_results: List[Dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "One result per rule, in request order. Failed in_set/regex/unknown-column "
            "rules carry a message; counts and percents only, never cell sample values."
        ),
    )


# Cross-table and multi-table workspace payloads.
# Routes return the operator dict directly, so these models document the contract
# and keep additional operator keys (extra="allow").


class SourceTablesResponse(BaseModel):
    """POST /api/v1/sources/tables and MCP list_source_tables.

    Excel workbooks return sheet names. Databases return user tables.
    A single CSV, Parquet, or JSON file returns its file name.
    """

    model_config = ConfigDict(extra="allow")
    tables: List[str]
    count: int


class SessionTablesResponse(BaseModel):
    """GET /api/v1/session/{session_id}/tables and MCP list_session_datasets.

    Includes Arrow memory tables, DuckDB tables and views produced by wide/clean/DAG
    materialization, and zero-copy Parquet views (storage_kind parquet_view, memory_bytes 0).
    """

    model_config = ConfigDict(extra="allow")
    session_id: str
    tables: List[Dict[str, Any]] = Field(default_factory=list)


class SharedCatalogResponse(BaseModel):
    """GET /api/v1/catalog/shared and MCP list_shared_catalog. Parquet paths are omitted."""

    model_config = ConfigDict(extra="allow")
    tables: List[Dict[str, Any]] = Field(default_factory=list)


class SharedCatalogMountResponse(BaseModel):
    """POST /api/v1/catalog/shared/mount and MCP mount_shared_catalog.

    Mounted datasets are views over Parquet, not copies in Arrow memory.
    """

    model_config = ConfigDict(extra="allow")
    session_id: str
    mounted: List[str] = Field(default_factory=list)
    tables: List[Dict[str, Any]] = Field(default_factory=list)


class MultiSheetImportResponse(BaseModel):
    """POST /api/v1/import/file and MCP import_excel_or_csv when sheet_name is '*'.

    Only an .xlsx workbook takes this shape. Each non-empty sheet is registered in the
    same session under slugify_sheet_name(dataset_name, sheet). A single-sheet import
    keeps the legacy body: dataset_name, column_count, columns, memory_bytes, summary.
    """

    model_config = ConfigDict(extra="allow")
    status: str
    session_id: str
    imported_tables: List[Dict[str, Any]] = Field(default_factory=list)
    row_count: int


class TableGrainColumn(BaseModel):
    """role is temporal, domain, identifier, measure, or attribute."""

    model_config = ConfigDict(extra="allow")
    name: str
    type: str
    role: str
    non_null_count: int
    distinct_count: int
    null_rate: float


class TableGrainResponse(BaseModel):
    """POST /api/v1/tools/table-grain and MCP profile_table_grain.

    table_role is fact, dimension_or_entity, periodic_snapshot, event_stream,
    or summary_or_lookup. periodic_snapshot additivity_hints say not to SUM
    snapshot measures across periods.
    """

    model_config = ConfigDict(extra="allow")
    dataset_name: str
    row_count: int
    column_count: int
    table_role: str
    grain_summary: str
    primary_key_candidates: List[str] = Field(default_factory=list)
    composite_key_candidates: List[List[str]] = Field(default_factory=list)
    domain_columns: List[str] = Field(default_factory=list)
    temporal_columns: List[str] = Field(default_factory=list)
    additivity_hints: List[str] = Field(default_factory=list)
    columns: List[TableGrainColumn] = Field(default_factory=list)


class RelationDiscoveryResponse(BaseModel):
    """POST /api/v1/tools/discover-relations and MCP discover_table_relations.

    status ok includes best_candidate and recommended_join (cardinality, fan-out).
    status no_direct_key sets recommended_mode to keyword_alignment.
    fanout_risk on a candidate is safe or high_inflation_risk.
    """

    model_config = ConfigDict(extra="allow")
    left_table: str
    right_table: str
    left_rows: int
    right_rows: int
    status: str
    candidates: List[Dict[str, Any]] = Field(default_factory=list)
    best_candidate: Optional[Dict[str, Any]] = None
    recommended_join: Optional[Dict[str, Any]] = None
    recommended_mode: Optional[str] = None
    advice: Optional[str] = None


class JoinSafetyResponse(BaseModel):
    """POST /api/v1/tools/join-safety and MCP check_join_safety.

    safe is true only when joined rows equal fact rows. verdict is safe or
    fanout_detected. metric_inflation_ratio compares SUM(metric_col) before and after the join.
    """

    model_config = ConfigDict(extra="allow")
    safe: bool
    verdict: str
    fact_table: str
    base_rows: int
    joined_rows: int
    fanout_ratio: float
    metric_col: Optional[str] = None
    base_metric_sum: Optional[float] = None
    joined_metric_sum: Optional[float] = None
    metric_inflation_ratio: Optional[float] = None
    inflating_joins: List[str] = Field(default_factory=list)
    joins: List[Dict[str, Any]] = Field(default_factory=list)


class TableReconcileResponse(BaseModel):
    """POST /api/v1/tools/reconcile-tables and MCP reconcile_tables.

    Keys match with normalize_key exact, lower_trim, or domain. Duplicate right keys
    (a domain collision) are collapsed, so materialize_matched_as stays at the left grain
    and materialized.fanout_ratio is 1.
    """

    model_config = ConfigDict(extra="allow")
    left_table: str
    right_table: str
    normalize_key: str
    left_rows: int
    right_rows: int
    matched_distinct_keys: int
    left_only_distinct_keys: int
    right_only_distinct_keys: int
    left_matched_rows: int
    right_matched_rows: int
    right_duplicate_keys: int
    materialized: Optional[Dict[str, Any]] = None


class CrossTableOlapResponse(BaseModel):
    """POST /api/v1/tools/cross-table-olap and MCP cross_table_join_olap.

    key_join aggregates at the left grain after deduplicating the right key, so
    fanout_ratio stays 1. keyword_alignment compares topic demand and supply when
    the tables share no key; rows include opportunity_gap_index.
    """

    model_config = ConfigDict(extra="allow")
    mode: str
    left_table: str
    right_table: str
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    columns: List[str] = Field(default_factory=list)
    fanout_ratio: Optional[float] = None
    top_opportunity: Optional[str] = None
